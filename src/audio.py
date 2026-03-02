"""
audio.py — Audio streaming pipeline

Handles the audio data flow between the browser WebSocket and Gemini Live API:
  - Browser → server: 16kHz PCM chunks (raw bytes, base64-encoded in JSON)
  - Server → browser: 24kHz PCM chunks (base64-encoded in JSON)

The pipeline is intentionally stateless — it receives raw bytes and passes them
through. Barge-in (flush) is handled in session.py via the on_interrupt callback.

Audio format reference:
  - Input:  audio/pcm;rate=16000  (mono, 16-bit little-endian)
  - Output: audio/pcm;rate=24000  (mono, 16-bit little-endian)
"""

import asyncio
import base64
import logging
from collections import deque
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class AudioBuffer:
    """
    Thread-safe FIFO buffer for outgoing audio chunks.

    When a barge-in (interrupt) event is received, the buffer is flushed
    immediately to stop playback of the current model utterance.
    """

    def __init__(self, maxsize: int = 200):
        self._queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue(maxsize=maxsize)

    async def put(self, chunk: bytes) -> None:
        """Add an audio chunk to the buffer (drops if full to avoid backpressure)."""
        try:
            self._queue.put_nowait(chunk)
        except asyncio.QueueFull:
            logger.warning("Audio buffer full — dropping chunk")

    async def get(self) -> Optional[bytes]:
        """Get the next audio chunk (blocks until available)."""
        return await self._queue.get()

    def flush(self) -> None:
        """Clear all pending audio (called on barge-in)."""
        cleared = 0
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                cleared += 1
            except asyncio.QueueEmpty:
                break
        if cleared:
            logger.debug("Audio buffer flushed (%d chunks dropped)", cleared)

    async def put_sentinel(self) -> None:
        """Signal the consumer that the stream is ending."""
        await self._queue.put(None)

    @property
    def qsize(self) -> int:
        return self._queue.qsize()


def pcm_to_base64(pcm_bytes: bytes) -> str:
    """Encode raw PCM bytes to base64 string for JSON transport."""
    return base64.b64encode(pcm_bytes).decode("utf-8")


def base64_to_pcm(b64_str: str) -> bytes:
    """Decode base64 string back to raw PCM bytes."""
    return base64.b64decode(b64_str)
