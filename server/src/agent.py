"""
Agent — MCP Recipe

High-level API for managing Agora Conversational AI Agents with OpenAI Pipeline
or Realtime MCP tool calling on the V3 Platform API. Agora cloud orchestrates
the MCP server: the model emits a tool call, Agora invokes the public
MCP_ENDPOINT, returns the result, and the model speaks it.

Pipeline mode is managed by default and optionally accepts BYO OpenAI credentials.
OPENAI_REALTIME_API_KEY is required only for Realtime mode.
MCP_ENDPOINT must be PUBLIC — Agora cloud (not this server) calls it.
"""
import logging
import os
from typing import Any, Dict, Literal

from agora_agent import AsyncAgora
from agora_agent.agentkit import Agent as AgoraAgent
from agora_agent.agentkit.vendors import (
    DeepgramSTT,
    MiniMaxTTS,
    OpenAI,
    OpenAIRealtime,
)
from mcp_config import build_mcp_servers

logger = logging.getLogger("uvicorn.error")

AGENT_GREETING = "Hi! Ask me what time it is."
AGENT_INSTRUCTIONS = (
    "You are a helpful voice assistant. When the user asks what time it is, "
    "you MUST call the get_time tool, then say the time out loud. Do not guess."
)
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1/chat/completions"
AgentMode = Literal["pipeline", "realtime"]

# Limits of the v3 API for RTC sessions.
MAX_CHANNEL_NAME_BYTES = 64
MAX_RTC_UID = 2147483647

# Pipeline mode: Agora VAD decides when the user starts and stops speaking.
TURN_DETECTION = {
    "speech_threshold": 0.5,
    "start_of_speech": {
        "type": "vad",
        "interrupt_duration_ms": 160,
        "prefix_padding_ms": 300,
    },
    "end_of_speech": {"type": "vad", "silence_duration_ms": 480},
}
# Realtime mode: the OpenAI Realtime model owns turn detection.
REALTIME_TURN_DETECTION = {"type": "server_vad"}


def validate_session_args(channel_name: str, agent_uid: int, user_uid: int) -> None:
    """Reject values the v3 API would refuse before calling it."""
    if not channel_name or not str(channel_name).strip():
        raise ValueError("channel_name is required and cannot be empty")
    if len(str(channel_name).encode("utf-8")) > MAX_CHANNEL_NAME_BYTES:
        raise ValueError(f"channel_name must be at most {MAX_CHANNEL_NAME_BYTES} bytes")
    if agent_uid <= 0:
        raise ValueError("agent_uid is required and cannot be empty")
    if user_uid <= 0:
        raise ValueError("user_uid is required and cannot be empty")
    if agent_uid > MAX_RTC_UID or user_uid > MAX_RTC_UID:
        raise ValueError(f"agent_uid and user_uid must be at most {MAX_RTC_UID}")


class Agent:
    """
    High-level wrapper for an Agora agent with Pipeline or Realtime MCP tools.

    When the user asks what time it is, the selected model emits a tool call,
    Agora invokes the mcp/ server at MCP_ENDPOINT, and the result is returned
    to the model so it can speak the answer.

    IMPORTANT: MCP_ENDPOINT must be publicly accessible for the Agora
    Conversational AI Engine (cloud) to reach the mcp/ server. For local
    development, use a tunnel (ngrok) — e.g. ngrok http 8000 — and paste
    the public URL here. Agora loads the MCP tools a few seconds after the
    session starts, so a turn in the first moments may not see them yet.
    """

    def __init__(self):
        self.app_id = os.getenv("AGORA_APP_ID")
        self.app_certificate = os.getenv("AGORA_APP_CERTIFICATE")
        self.greeting = os.getenv("AGENT_GREETING", AGENT_GREETING)

        # Pipeline is managed unless BYO credentials are supplied.
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.openai_base_url = os.getenv("OPENAI_BASE_URL")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.openai_realtime_api_key = os.getenv("OPENAI_REALTIME_API_KEY")
        self.openai_realtime_model = os.getenv(
            "OPENAI_REALTIME_MODEL", "gpt-realtime"
        )
        # MCP_ENDPOINT must be PUBLIC — Agora cloud calls the mcp/ server directly.
        self.mcp_endpoint = os.getenv("MCP_ENDPOINT")
        if not self.mcp_endpoint:
            raise ValueError(
                "MCP_ENDPOINT is required (public URL of your mcp/ server, "
                "e.g. https://<tunnel>/mcp)"
            )

        if not self.app_id or not self.app_certificate:
            raise ValueError("AGORA_APP_ID and AGORA_APP_CERTIFICATE are required")

        self.client = AsyncAgora(
            app_id=self.app_id,
            app_certificate=self.app_certificate,
        )

        # Track active sessions by session ID
        self._sessions: Dict[str, Any] = {}

    def _pipeline_llm(self) -> OpenAI:
        # Without a key the LLM uses Agora-managed credentials. A BYO key needs the endpoint.
        byok = (
            {
                "api_key": self.openai_api_key,
                "base_url": self.openai_base_url or DEFAULT_OPENAI_BASE_URL,
            }
            if self.openai_api_key
            else {}
        )
        return OpenAI(
            model=self.openai_model,
            failure_message="Please wait a moment.",
            max_history=50,
            # Sent as llm.mcp_servers; Agora enables tool calling when MCP servers exist.
            mcp_servers=build_mcp_servers(self.mcp_endpoint),
            **byok,
        )

    def configuration(self, agent_mode: AgentMode = "pipeline") -> AgoraAgent:
        if agent_mode == "realtime":
            mllm = OpenAIRealtime(
                api_key=self.openai_realtime_api_key,
                model=self.openai_realtime_model,
                turn_detection=REALTIME_TURN_DETECTION,
                # Sent as mllm.mcp_servers.
                mcp_servers=build_mcp_servers(self.mcp_endpoint),
            )
            return AgoraAgent(
                client=self.client,
                instructions=AGENT_INSTRUCTIONS,
                greeting=self.greeting,
            ).with_mllm(mllm)

        stt = DeepgramSTT(model="nova-3", language="en")
        tts = MiniMaxTTS(
            model="speech-2.6-turbo",
            voice_id="English_captivating_female1",
        )
        return (
            AgoraAgent(
                client=self.client,
                instructions=AGENT_INSTRUCTIONS,
                greeting=self.greeting,
                turn_detection=TURN_DETECTION,
            )
            .with_stt(stt)
            .with_llm(self._pipeline_llm())
            .with_tts(tts)
        )

    async def start(
        self,
        channel_name: str,
        agent_uid: int,
        user_uid: int,
        agent_mode: AgentMode = "pipeline",
    ) -> Dict[str, Any]:
        """Start a Pipeline or Realtime agent with MCP tool calling."""
        validate_session_args(channel_name, agent_uid, user_uid)
        if agent_mode not in ("pipeline", "realtime"):
            raise ValueError("agent_mode must be 'pipeline' or 'realtime'")
        if agent_mode == "realtime" and not self.openai_realtime_api_key:
            raise ValueError("OPENAI_REALTIME_API_KEY is required for realtime mode")

        session = self.configuration(agent_mode).create_async_session(
            channel=channel_name,
            agent_uid=str(agent_uid),
            remote_uids=[str(user_uid)],
            idle_timeout=30,
            max_duration=3600,  # hard stop after one hour (seconds)
            audio_scenario="chorus",  # web client → ultra-low-latency chorus profile
        )

        logger.info(
            "Starting MCP agent channel=%s agent_uid=%s user_uid=%s mode=%s mcp_endpoint=%s",
            channel_name,
            agent_uid,
            user_uid,
            agent_mode,
            self.mcp_endpoint,
        )

        try:
            # start() returns the session ID, which /stopAgent needs.
            agent_id = await session.start()
        except Exception:
            logger.exception(
                "Failed to start MCP agent channel=%s agent_uid=%s user_uid=%s",
                channel_name,
                agent_uid,
                user_uid,
            )
            raise

        # Save session for later stop
        self._sessions[agent_id] = session

        logger.info(
            "Started MCP agent agent_id=%s channel=%s",
            agent_id,
            channel_name,
        )

        return {
            "agent_id": agent_id,
            "channel_name": channel_name,
            "status": "started",
            "agent_mode": agent_mode,
        }

    async def stop(self, agent_id: str) -> None:
        """Stop a session. Succeeds if it has already ended or is already stopping."""
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")

        session = self._sessions.pop(agent_id, None)
        try:
            if session:
                await session.stop()
            else:
                # Not started by this process, for example after a restart.
                await self.client.stop_agent(agent_id)
        except Exception:
            # The agent may still be running. Keep the session so the caller can retry.
            if session:
                self._sessions[agent_id] = session
            logger.exception("Failed to stop agent agent_id=%s", agent_id)
            raise

        logger.info("Stopped agent agent_id=%s", agent_id)
