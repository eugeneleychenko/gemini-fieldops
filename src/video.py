"""
video.py — Video capture pipeline

Handles JPEG frame processing for the Gemini Live API.

Design constraints from SOUL.md:
  - Video frames: JPEG, 768×768, 1 FPS
  - Video sessions burn ~258 tokens/sec → ~2 min context limit
  - Strategy: use camera in short bursts (identify/read), then switch to audio-only
  - Video mode auto-disables after VIDEO_BURST_SECONDS of continuous video

The browser sends base64-encoded JPEG frames. This module validates and
forwards them to the Gemini Live API, and manages the burst timer.
"""

import asyncio
import base64
import io
import logging
import time
from typing import Optional

from PIL import Image

logger = logging.getLogger(__name__)

# After this many seconds of video, automatically stop capturing
# to avoid burning the ~2-min context limit
VIDEO_BURST_SECONDS = 90
VIDEO_WIDTH = 768
VIDEO_HEIGHT = 768


class VideoProcessor:
    """
    Validates, resizes, and rate-limits JPEG frames before sending to Gemini.

    Tracks when video mode started and enforces the burst time limit.
    """

    def __init__(self, on_video_timeout: Optional[callable] = None):
        """
        Args:
            on_video_timeout: Callback invoked when VIDEO_BURST_SECONDS is exceeded.
        """
        self._on_video_timeout = on_video_timeout
        self._video_started_at: Optional[float] = None
        self._active = False

    def start_video(self) -> None:
        """Mark video mode as active."""
        if not self._active:
            self._active = True
            self._video_started_at = time.monotonic()
            logger.info("Video mode started")

    def stop_video(self) -> None:
        """Mark video mode as inactive."""
        self._active = False
        self._video_started_at = None
        logger.info("Video mode stopped")

    @property
    def is_active(self) -> bool:
        return self._active

    def process_frame(self, jpeg_b64: str) -> Optional[bytes]:
        """
        Decode, validate, and resize a base64 JPEG frame.

        Returns raw JPEG bytes ready for Gemini, or None if frame should be dropped.
        Fires on_video_timeout and stops video if burst limit exceeded.
        """
        if not self._active:
            return None

        # Check burst time limit
        if self._video_started_at is not None:
            elapsed = time.monotonic() - self._video_started_at
            if elapsed > VIDEO_BURST_SECONDS:
                logger.warning(
                    "Video burst limit reached (%.0fs). Stopping video.", elapsed
                )
                self.stop_video()
                if self._on_video_timeout:
                    self._on_video_timeout()
                return None

        try:
            raw = base64.b64decode(jpeg_b64)
            img = Image.open(io.BytesIO(raw))

            # Resize to 768×768 if needed (maintain aspect via center-crop)
            if img.size != (VIDEO_WIDTH, VIDEO_HEIGHT):
                img = _center_crop_resize(img, VIDEO_WIDTH, VIDEO_HEIGHT)

            # Re-encode as JPEG
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=85)
            return buf.getvalue()

        except Exception as e:
            logger.warning("Frame processing error (dropping): %s", e)
            return None


def _center_crop_resize(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Center-crop then resize to target dimensions."""
    w, h = img.size
    # Scale to fill target
    scale = max(target_w / w, target_h / h)
    new_w, new_h = int(w * scale), int(h * scale)
    img = img.resize((new_w, new_h), Image.LANCZOS)
    # Center crop
    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return img.crop((left, top, left + target_w, top + target_h))
