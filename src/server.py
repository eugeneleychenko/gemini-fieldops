"""
server.py — FieldOps WebSocket proxy server (FastAPI + uvicorn)

Accepts browser WebSocket connections and proxies audio/video to Gemini Live API.
Adds FieldOps-specific endpoints for compliance log access.

Endpoints:
  GET  /              → serves frontend/index.html
  GET  /health        → health check (Cloud Run probe)
  GET  /api/config    → returns FieldOps session config
  POST /api/config    → updates session config (takes effect on next session)
  GET  /api/logs      → returns today's compliance log entries
  GET  /api/logs/{date} → returns compliance log for a specific date (YYYY-MM-DD)
  WS   /ws            → main WebSocket endpoint

Architecture:
  Browser ──WS──► /ws handler ──► FieldOpsSession ──► LiveAPIClient ──► Gemini
                       │                   │
                       │             tool_call callbacks
                       │                   │
                       │              tools.py (lookup_manual, log_compliance_step, get_equipment_info)
                       │                   │
                       └──────────── compliance log events → browser panel

Cloud Run requirements:
  - Session affinity required (--session-affinity flag)
  - Timeout 3600s (--timeout=3600)
  - Min instances 1 (avoid cold starts)
"""

import asyncio
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Dict

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from agent import FieldOpsConfig, config_from_env
from session import FieldOpsSession
from tools import get_compliance_log

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(title="FieldOps", version="1.0.0")

FRONTEND_DIR = Path(__file__).parent.parent / "frontend"

# Active sessions: session_id → FieldOpsSession
_sessions: Dict[str, FieldOpsSession] = {}

# Global config (updated via POST /api/config)
_global_config: FieldOpsConfig = config_from_env()


# ---------------------------------------------------------------------------
# REST routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    """Cloud Run health probe."""
    return {
        "status": "ok",
        "service": "fieldops",
        "sessions": len(_sessions),
    }


@app.get("/api/config")
async def get_config():
    """Return current FieldOps configuration."""
    return {
        "voice": _global_config.voice,
        "enable_video": _global_config.enable_video,
        "technician_name": _global_config.technician_name,
        "facility_id": _global_config.facility_id,
        "shift": _global_config.shift,
        "available_voices": [
            {"id": "Fenrir", "label": "Fenrir (deep, male) — recommended"},
            {"id": "Charon", "label": "Charon (neutral, male)"},
            {"id": "Aoede",  "label": "Aoede (warm, female)"},
            {"id": "Kore",   "label": "Kore (clear, female)"},
            {"id": "Puck",   "label": "Puck (energetic)"},
        ],
    }


@app.post("/api/config")
async def set_config(body: dict):
    """Update FieldOps configuration (takes effect for new sessions)."""
    global _global_config
    _global_config = FieldOpsConfig(
        voice=body.get("voice", _global_config.voice),
        enable_video=body.get("enable_video", _global_config.enable_video),
        technician_name=body.get("technician_name", _global_config.technician_name),
        facility_id=body.get("facility_id", _global_config.facility_id),
        shift=body.get("shift", _global_config.shift),
    )
    logger.info("Config updated: %s", _global_config)
    return {"status": "ok"}


@app.get("/api/logs")
async def get_logs_today():
    """Return today's compliance log entries."""
    entries = get_compliance_log()
    return {"entries": entries, "count": len(entries)}


@app.get("/api/logs/{date}")
async def get_logs_for_date(date: str):
    """Return compliance log entries for a specific date (YYYY-MM-DD)."""
    # Basic validation
    import re
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return JSONResponse({"error": "Invalid date format. Use YYYY-MM-DD"}, status_code=400)
    entries = get_compliance_log(date)
    return {"date": date, "entries": entries, "count": len(entries)}


@app.get("/")
async def serve_frontend():
    """Serve the single-page frontend."""
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return {"error": "Frontend not found"}


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """
    Main WebSocket handler.

    Protocol (JSON messages):
      Client → Server:
        {"type": "audio", "data": "<base64 PCM 16kHz>"}
        {"type": "video", "data": "<base64 JPEG>"}
        {"type": "video_start"}
        {"type": "video_stop"}
        {"type": "text", "data": "..."}
        {"type": "get_logs"}

      Server → Client:
        {"type": "audio", "data": "<base64 PCM 24kHz>", "sample_rate": 24000}
        {"type": "text", "text": "..."}
        {"type": "interrupted"}
        {"type": "connected", "session_id": "..."}
        {"type": "reconnecting", "attempt": N}
        {"type": "tool_call", "tool": "...", "args": {...}, "result": {...}}
        {"type": "compliance_log", "entries": [...]}
        {"type": "status", ...}
        {"type": "error", "message": "..."}
    """
    global _global_config
    await ws.accept()

    session_id = str(uuid.uuid4())[:8]
    api_key = os.getenv("GEMINI_API_KEY", "")

    if not api_key:
        await ws.send_json({"type": "error", "message": "GEMINI_API_KEY not configured"})
        await ws.close()
        return

    async def send_to_browser(msg: dict):
        try:
            await ws.send_json(msg)
        except Exception:
            pass

    session = FieldOpsSession(
        session_id=session_id,
        api_key=api_key,
        config=_global_config,
        send_to_browser=send_to_browser,
    )
    _sessions[session_id] = session

    try:
        await session.start()
        logger.info("[%s] Browser connected to FieldOps", session_id)

        while True:
            try:
                raw = await ws.receive_text()
                msg = json.loads(raw)
            except WebSocketDisconnect:
                logger.info("[%s] Browser disconnected", session_id)
                break
            except json.JSONDecodeError:
                logger.warning("[%s] Invalid JSON from browser", session_id)
                continue

            await session.handle_browser_message(msg)

    except Exception as e:
        logger.error("[%s] WebSocket error: %s", session_id, e, exc_info=True)
    finally:
        await session.stop()
        _sessions.pop(session_id, None)
        logger.info("[%s] Session cleaned up", session_id)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        ws_ping_interval=30,
        ws_ping_timeout=60,
    )
