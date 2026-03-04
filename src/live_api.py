"""
live_api.py — Gemini Live API client wrapper (FieldOps edition)

Adapted from MedInterp. Key differences:
  - Accepts a `tools` parameter (list of FunctionDeclaration) for tool use
  - Handles tool_call messages from Gemini and dispatches via on_tool_call callback
  - Sends tool responses back via LiveClientToolResponse

Key constraints from SOUL.md:
  - Model: gemini-live-2.5-flash-native-audio (GA)
  - SDK: google-genai (NOT google-generativeai)
  - Async-only: everything here is asyncio
  - Audio in: 16kHz PCM
  - Audio out: 24kHz PCM
  - Video in: JPEG @ 1 FPS, 768×768
"""

import asyncio
import logging
from typing import Callable, List, Optional

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
GEMINI_MODEL = "models/gemini-2.5-flash-native-audio-latest"
AUDIO_SAMPLE_RATE_IN = 16000    # mic input to API
AUDIO_SAMPLE_RATE_OUT = 24000   # API output to speaker
VIDEO_FPS = 1
VIDEO_WIDTH = 768
VIDEO_HEIGHT = 768


# ---------------------------------------------------------------------------
# LiveAPIClient
# ---------------------------------------------------------------------------
class LiveAPIClient:
    """
    Manages a single Gemini Live API bidi-streaming session with tool support.

    Usage:
        client = LiveAPIClient(
            api_key=...,
            system_prompt=...,
            tools=FIELDOPS_TOOLS,
            on_audio=...,
            on_text=...,
            on_interrupt=...,
            on_tool_call=...,
        )
        await client.connect()
        await client.send_audio(pcm_bytes)
        await client.send_tool_response(call_id, fn_name, result_dict)
        await client.disconnect()
    """

    def __init__(
        self,
        api_key: str,
        system_prompt: str,
        on_audio: Callable[[bytes], None],
        on_text: Callable[[str], None],
        on_interrupt: Callable[[], None],
        on_tool_call: Optional[Callable[[str, str, dict], None]] = None,
        tools: Optional[List[types.Tool]] = None,
        voice: str = "Fenrir",
    ):
        self.api_key = api_key
        self.system_prompt = system_prompt
        self.on_audio = on_audio
        self.on_text = on_text
        self.on_interrupt = on_interrupt
        self.on_tool_call = on_tool_call  # (call_id, fn_name, fn_args) → None
        self.tools = tools or []
        self.voice = voice

        self._client: Optional[genai.Client] = None
        self._session = None
        self._session_ctx = None
        self._recv_task: Optional[asyncio.Task] = None
        self._connected = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Open a live session with Gemini."""
        logger.info("Connecting to Gemini Live API (model=%s)", GEMINI_MODEL)

        self._client = genai.Client(api_key=self.api_key)

        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=types.Content(
                parts=[types.Part(text=self.system_prompt)]
            ),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.voice
                    )
                )
            ),
            tools=self.tools if self.tools else None,
        )

        self._session_ctx = self._client.aio.live.connect(
            model=GEMINI_MODEL, config=config
        )
        self._session = await self._session_ctx.__aenter__()
        self._connected = True

        # Start background receive loop
        self._recv_task = asyncio.create_task(self._receive_loop())
        logger.info("Gemini Live API session open (with %d tool sets)", len(self.tools))

    async def disconnect(self) -> None:
        """Close the live session gracefully."""
        if not self._connected:
            return
        self._connected = False
        if self._recv_task:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
        if self._session_ctx:
            try:
                await self._session_ctx.__aexit__(None, None, None)
            except Exception:
                pass
        logger.info("Gemini Live API session closed")

    async def send_audio(self, pcm_bytes: bytes) -> None:
        """Send a chunk of 16kHz PCM audio to Gemini."""
        if not self._connected or not self._session:
            return
        try:
            await self._session.send(
                input=types.LiveClientRealtimeInput(
                    media_chunks=[
                        types.Blob(
                            data=pcm_bytes,
                            mime_type=f"audio/pcm;rate={AUDIO_SAMPLE_RATE_IN}",
                        )
                    ]
                )
            )
        except Exception as e:
            logger.warning("send_audio error: %s", e)

    async def send_video(self, jpeg_bytes: bytes) -> None:
        """Send a JPEG frame to Gemini (768×768, 1 FPS)."""
        if not self._connected or not self._session:
            return
        try:
            await self._session.send(
                input=types.LiveClientRealtimeInput(
                    media_chunks=[
                        types.Blob(
                            data=jpeg_bytes,
                            mime_type="image/jpeg",
                        )
                    ]
                )
            )
        except Exception as e:
            logger.warning("send_video error: %s", e)

    async def send_text(self, text: str) -> None:
        """Send a text turn to Gemini."""
        if not self._connected or not self._session:
            return
        try:
            await self._session.send(
                input=types.LiveClientContent(
                    turns=[
                        types.Content(
                            role="user",
                            parts=[types.Part(text=text)],
                        )
                    ],
                    turn_complete=True,
                )
            )
        except Exception as e:
            logger.warning("send_text error: %s", e)

    async def send_tool_response(
        self,
        call_id: str,
        fn_name: str,
        result: dict,
    ) -> None:
        """
        Send a tool result back to Gemini after executing a function call.

        Args:
            call_id:  The id from the tool_call message.
            fn_name:  Function name (for logging).
            result:   The tool's return value (must be JSON-serialisable).
        """
        if not self._connected or not self._session:
            return
        try:
            import json
            response_part = types.Part(
                function_response=types.FunctionResponse(
                    id=call_id,
                    name=fn_name,
                    response=result,
                )
            )
            await self._session.send(
                input=types.LiveClientToolResponse(
                    function_responses=[
                        types.FunctionResponse(
                            id=call_id,
                            name=fn_name,
                            response=result,
                        )
                    ]
                )
            )
            logger.debug("Sent tool response for %s (id=%s)", fn_name, call_id)
        except Exception as e:
            logger.error("send_tool_response error: %s", e)

    @property
    def is_connected(self) -> bool:
        return self._connected

    # ------------------------------------------------------------------
    # Internal receive loop
    # ------------------------------------------------------------------

    async def _receive_loop(self) -> None:
        """Continuously read server messages and dispatch callbacks."""
        try:
            async for message in self._session.receive():
                await self._handle_server_message(message)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Receive loop error: %s", e, exc_info=True)
            self._connected = False

    async def _handle_server_message(self, message) -> None:
        """Dispatch a server message to the appropriate callback."""

        # --- Raw audio bytes ---
        if message.data:
            self.on_audio(message.data)
            return

        # --- Tool call from model ---
        if message.tool_call:
            await self._handle_tool_call(message.tool_call)
            return

        # --- Server content (text + inline audio) ---
        if message.server_content:
            sc = message.server_content

            # Barge-in
            if sc.interrupted:
                logger.debug("Barge-in detected — flushing audio buffer")
                self.on_interrupt()
                return

            # Model turn parts
            if sc.model_turn and sc.model_turn.parts:
                for part in sc.model_turn.parts:
                    if part.inline_data and part.inline_data.data:
                        self.on_audio(part.inline_data.data)
                    elif part.text:
                        self.on_text(part.text)

            # Standalone text delta
            if hasattr(sc, "text") and sc.text:
                self.on_text(sc.text)

    async def _handle_tool_call(self, tool_call) -> None:
        """
        Process a tool_call from Gemini.

        Dispatches to on_tool_call callback which handles execution
        and calls send_tool_response when done.
        """
        if not tool_call.function_calls:
            return

        for fn_call in tool_call.function_calls:
            call_id = fn_call.id or ""
            fn_name = fn_call.name or ""
            fn_args = dict(fn_call.args) if fn_call.args else {}

            logger.info("Tool call: %s(%s) id=%s", fn_name, list(fn_args.keys()), call_id)

            if self.on_tool_call:
                # Non-blocking: session manager handles execution and response
                self.on_tool_call(call_id, fn_name, fn_args)
            else:
                # No handler — send empty response to unblock the model
                await self.send_tool_response(call_id, fn_name, {"error": "No tool handler registered"})
