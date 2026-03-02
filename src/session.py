"""
session.py — FieldOps session management

Adapted from MedInterp. Key additions:
  - Tool call dispatch: routes Gemini tool_call messages to tools.py
  - Sends tool responses back to Gemini via LiveAPIClient.send_tool_response()
  - Tracks current procedure state (equipment_id, current_step)
  - Forwards compliance log events to the browser for the compliance panel

Session flow:
  Browser WS ──► SessionManager.handle_browser_message()
                      │
                      ▼
              LiveAPIClient.send_audio/video/text()
                      │
                      ▼ (callbacks)
              AudioBuffer.put()       ──► browser (playback)
              on_text()               ──► browser (transcript)
              on_interrupt()          ──► flush audio buffer
              on_tool_call()          ──► dispatch_tool() ──► send_tool_response()
                                          │
                                          └─► notify browser (compliance_log event)
"""

import asyncio
import logging
import time
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from agent import FieldOpsConfig, FIELDOPS_TOOLS, build_system_prompt
from audio import AudioBuffer, base64_to_pcm, pcm_to_base64
from live_api import LiveAPIClient
from tools import dispatch_tool, get_compliance_log
from video import VideoProcessor

logger = logging.getLogger(__name__)

SESSION_RECONNECT_DELAY_S = 2.0
SESSION_MAX_RECONNECT_ATTEMPTS = 5
SESSION_PROACTIVE_RECONNECT_S = 9 * 60  # reconnect at 9 min, before 10-min limit


class SessionState(Enum):
    IDLE = "idle"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    DISCONNECTED = "disconnected"


class FieldOpsSession:
    """
    Manages one browser WebSocket ↔ Gemini Live API session pair for FieldOps.

    Extends the MedInterp SessionManager with:
      - Tool call dispatch and response
      - Procedure state tracking
      - Compliance event forwarding to browser
    """

    def __init__(
        self,
        session_id: str,
        api_key: str,
        config: FieldOpsConfig,
        send_to_browser: Callable[[dict], Any],
    ):
        self.session_id = session_id
        self.api_key = api_key
        self.config = config
        self._send_to_browser = send_to_browser

        # Build system prompt from config
        self.system_prompt = build_system_prompt(config)

        self.state = SessionState.IDLE
        self._client: Optional[LiveAPIClient] = None
        self._audio_buffer = AudioBuffer()
        self._video_processor = VideoProcessor(
            on_video_timeout=self._on_video_timeout
        )
        self._audio_sender_task: Optional[asyncio.Task] = None
        self._reconnect_timer_task: Optional[asyncio.Task] = None
        self._session_start_time: Optional[float] = None
        self._reconnect_attempts = 0

        # FieldOps procedure state
        self._current_equipment_id: Optional[str] = None
        self._current_step: int = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Open the Gemini session and start the audio sender loop."""
        self.state = SessionState.CONNECTING
        await self._connect()

    async def stop(self) -> None:
        """Gracefully shut down everything."""
        self.state = SessionState.DISCONNECTED
        self._cancel_task(self._reconnect_timer_task)
        self._cancel_task(self._audio_sender_task)
        if self._client:
            await self._client.disconnect()
        await self._audio_buffer.put_sentinel()
        logger.info("[%s] FieldOps session stopped", self.session_id)

    # ------------------------------------------------------------------
    # Browser → Gemini
    # ------------------------------------------------------------------

    async def handle_browser_message(self, msg: dict) -> None:
        """
        Process a JSON message from the browser WebSocket.

        Supported types: audio, video, video_start, video_stop, text, get_logs
        """
        msg_type = msg.get("type")

        if msg_type == "audio":
            pcm = base64_to_pcm(msg["data"])
            if self._client and self._client.is_connected:
                await self._client.send_audio(pcm)

        elif msg_type == "video":
            if self._video_processor.is_active:
                jpeg = self._video_processor.process_frame(msg["data"])
                if jpeg and self._client and self._client.is_connected:
                    await self._client.send_video(jpeg)

        elif msg_type == "video_start":
            self._video_processor.start_video()
            await self._notify_browser("status", {"video": "started"})

        elif msg_type == "video_stop":
            self._video_processor.stop_video()
            await self._notify_browser("status", {"video": "stopped"})

        elif msg_type == "text":
            if self._client and self._client.is_connected:
                await self._client.send_text(msg.get("data", ""))

        elif msg_type == "get_logs":
            # Browser requesting compliance log
            logs = get_compliance_log()
            await self._notify_browser("compliance_log", {"entries": logs})

        else:
            logger.debug("[%s] Unknown message type: %s", self.session_id, msg_type)

    # ------------------------------------------------------------------
    # Gemini → Browser callbacks
    # ------------------------------------------------------------------

    def _on_audio(self, pcm_bytes: bytes) -> None:
        asyncio.create_task(self._audio_buffer.put(pcm_bytes))

    def _on_text(self, text: str) -> None:
        asyncio.create_task(
            self._notify_browser("text", {"text": text})
        )

    def _on_interrupt(self) -> None:
        logger.info("[%s] Barge-in — flushing audio buffer", self.session_id)
        self._audio_buffer.flush()
        asyncio.create_task(
            self._notify_browser("interrupted", {})
        )

    def _on_video_timeout(self) -> None:
        asyncio.create_task(
            self._notify_browser("status", {
                "video": "auto_stopped",
                "reason": "burst_limit",
                "message": "Camera auto-stopped after burst limit. Continuing audio-only.",
            })
        )

    def _on_tool_call(self, call_id: str, fn_name: str, fn_args: dict) -> None:
        """
        Called by LiveAPIClient when Gemini requests a tool call.

        Schedules async tool execution (non-blocking from the receive loop).
        """
        asyncio.create_task(
            self._execute_tool(call_id, fn_name, fn_args)
        )

    async def _execute_tool(self, call_id: str, fn_name: str, fn_args: dict) -> None:
        """
        Execute a tool, send the result to Gemini, and notify the browser.
        """
        logger.info("[%s] Executing tool: %s(%s)", self.session_id, fn_name, fn_args)

        # Inject session context into tool calls where applicable
        if fn_name == "log_compliance_step":
            fn_args.setdefault("session_id", self.session_id)
            if self._current_equipment_id and "equipment_id" not in fn_args:
                fn_args["equipment_id"] = self._current_equipment_id

        # Execute the tool (sync, run in executor to avoid blocking the event loop)
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, lambda: dispatch_tool(fn_name, fn_args))

        # Update local procedure state
        self._update_procedure_state(fn_name, fn_args, result)

        # Notify browser of tool activity
        await self._notify_browser("tool_call", {
            "tool": fn_name,
            "args": fn_args,
            "result": result,
        })

        # If it was a compliance log, also push a fresh log snapshot to the panel
        if fn_name == "log_compliance_step":
            logs = get_compliance_log()
            await self._notify_browser("compliance_log", {"entries": logs})

        # Send result back to Gemini
        if self._client and self._client.is_connected:
            await self._client.send_tool_response(call_id, fn_name, result)
        else:
            logger.warning("[%s] Client disconnected before tool response could be sent", self.session_id)

    def _update_procedure_state(self, fn_name: str, args: dict, result: dict) -> None:
        """Update local state based on tool call outcomes."""
        if fn_name == "get_equipment_info" and result.get("identified"):
            self._current_equipment_id = result.get("equipment_id")
            logger.info("[%s] Equipment identified: %s", self.session_id, self._current_equipment_id)

        elif fn_name == "lookup_manual" and result.get("found"):
            self._current_equipment_id = result.get("equipment_id")
            self._current_step = 0
            logger.info("[%s] Procedure loaded: %s (%d steps)",
                        self.session_id, result.get("name"), result.get("total_steps", 0))

        elif fn_name == "log_compliance_step":
            step_num = args.get("step_number")
            if step_num is not None:
                self._current_step = step_num

    # ------------------------------------------------------------------
    # Audio sender loop
    # ------------------------------------------------------------------

    async def _audio_sender_loop(self) -> None:
        """Drain audio buffer and forward chunks to browser."""
        while True:
            chunk = await self._audio_buffer.get()
            if chunk is None:
                break
            try:
                await self._send_to_browser({
                    "type": "audio",
                    "data": pcm_to_base64(chunk),
                    "sample_rate": 24000,
                })
            except Exception as e:
                logger.warning("[%s] Failed to send audio to browser: %s", self.session_id, e)

    # ------------------------------------------------------------------
    # Connection management + resumption
    # ------------------------------------------------------------------

    async def _connect(self) -> None:
        """Create a new LiveAPIClient and open a Gemini session."""
        self._client = LiveAPIClient(
            api_key=self.api_key,
            system_prompt=self.system_prompt,
            on_audio=self._on_audio,
            on_text=self._on_text,
            on_interrupt=self._on_interrupt,
            on_tool_call=self._on_tool_call,
            tools=FIELDOPS_TOOLS,
            voice=self.config.voice,
        )
        await self._client.connect()
        self.state = SessionState.CONNECTED
        self._session_start_time = time.monotonic()
        self._reconnect_attempts = 0

        # Start audio sender
        if self._audio_sender_task and not self._audio_sender_task.done():
            self._audio_sender_task.cancel()
        self._audio_sender_task = asyncio.create_task(self._audio_sender_loop())

        # Schedule proactive reconnect
        self._cancel_task(self._reconnect_timer_task)
        self._reconnect_timer_task = asyncio.create_task(
            self._proactive_reconnect_timer()
        )

        logger.info("[%s] FieldOps connected to Gemini", self.session_id)
        await self._notify_browser("connected", {
            "session_id": self.session_id,
            "voice": self.config.voice,
        })

    async def _reconnect(self) -> None:
        """Reconnect to Gemini after a drop or proactive refresh."""
        if self.state == SessionState.DISCONNECTED:
            return

        self._reconnect_attempts += 1
        if self._reconnect_attempts > SESSION_MAX_RECONNECT_ATTEMPTS:
            logger.error("[%s] Max reconnect attempts reached", self.session_id)
            await self._notify_browser("error", {"message": "Max reconnect attempts reached"})
            return

        self.state = SessionState.RECONNECTING
        await self._notify_browser("reconnecting", {"attempt": self._reconnect_attempts})

        if self._client:
            await self._client.disconnect()

        await asyncio.sleep(SESSION_RECONNECT_DELAY_S)
        try:
            await self._connect()
        except Exception as e:
            logger.error("[%s] Reconnect failed: %s", self.session_id, e)
            await asyncio.sleep(SESSION_RECONNECT_DELAY_S * self._reconnect_attempts)
            asyncio.create_task(self._reconnect())

    async def _proactive_reconnect_timer(self) -> None:
        await asyncio.sleep(SESSION_PROACTIVE_RECONNECT_S)
        logger.info("[%s] Proactive reconnect (9-min timer)", self.session_id)
        await self._reconnect()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _notify_browser(self, msg_type: str, payload: dict) -> None:
        try:
            await self._send_to_browser({"type": msg_type, **payload})
        except Exception as e:
            logger.debug("[%s] notify_browser error: %s", self.session_id, e)

    def _cancel_task(self, task: Optional[asyncio.Task]) -> None:
        if task and not task.done():
            task.cancel()
