"""
tools.py — FieldOps custom ADK tools

Implements the three FieldOps-specific tools that Gemini can call:

  1. lookup_manual(equipment_id)
     Searches the local procedures database for step-by-step repair instructions.

  2. log_compliance_step(step_description, status)
     Writes a compliance log entry to a local JSON log file (Cloud Logging format).

  3. get_equipment_info(visual_description)
     Maps a visual description to a known equipment ID and returns metadata.

These are server-side tool implementations. The tool declarations (for Gemini's
function-calling schema) live in agent.py.
"""

import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_DATA_DIR = Path(__file__).parent.parent / "data"
_LOGS_DIR = Path(__file__).parent.parent / "logs"
_PROCEDURES_FILE = _DATA_DIR / "procedures.json"
_LOGS_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# Load procedures database
# ---------------------------------------------------------------------------
def _load_procedures() -> dict:
    try:
        with open(_PROCEDURES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error("Failed to load procedures database: %s", e)
        return {"procedures": {}, "equipment_aliases": {}}


_PROCEDURES_DB = _load_procedures()


# ---------------------------------------------------------------------------
# Tool 1: lookup_manual
# ---------------------------------------------------------------------------

def lookup_manual(equipment_id: str) -> Dict[str, Any]:
    """
    Look up repair procedures for a given equipment ID.

    Args:
        equipment_id: Equipment ID (e.g. "HVAC-AHU-001") or alias (e.g. "air handler").

    Returns:
        Dict with procedure info including steps, or an error dict.
    """
    equipment_id = equipment_id.strip()
    db = _PROCEDURES_DB

    # Try direct ID lookup first
    procedure = db["procedures"].get(equipment_id)

    # Try alias lookup
    if not procedure:
        alias_id = db["equipment_aliases"].get(equipment_id.lower())
        if alias_id:
            equipment_id = alias_id
            procedure = db["procedures"].get(alias_id)

    if not procedure:
        # Fuzzy match: find any procedure whose name contains the query
        query_lower = equipment_id.lower()
        for pid, proc in db["procedures"].items():
            if query_lower in proc["name"].lower() or query_lower in proc["category"].lower():
                equipment_id = pid
                procedure = proc
                break

    if not procedure:
        return {
            "found": False,
            "equipment_id": equipment_id,
            "error": f"No procedure found for '{equipment_id}'. Available IDs: {list(db['procedures'].keys())}",
        }

    return {
        "found": True,
        "equipment_id": equipment_id,
        "name": procedure["name"],
        "category": procedure["category"],
        "estimated_time": procedure["estimated_time"],
        "safety_rating": procedure["safety_rating"],
        "ppe_required": procedure["ppe_required"],
        "tools_required": procedure["tools_required"],
        "total_steps": len(procedure["steps"]),
        "steps": procedure["steps"],
    }


# ---------------------------------------------------------------------------
# Tool 2: log_compliance_step
# ---------------------------------------------------------------------------

def log_compliance_step(
    step_description: str,
    status: str,
    equipment_id: Optional[str] = None,
    step_number: Optional[int] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Log a compliance step to the local JSON log file (Cloud Logging format).

    Args:
        step_description: Human-readable description of the step completed.
        status:           "completed", "skipped", "failed", or "in_progress".
        equipment_id:     Optional equipment ID for traceability.
        step_number:      Optional step number in the procedure.
        session_id:       Optional session ID for grouping.

    Returns:
        Dict with log entry details including log_id and timestamp.
    """
    valid_statuses = {"completed", "skipped", "failed", "in_progress"}
    if status not in valid_statuses:
        status = "completed"  # default

    timestamp = datetime.now(timezone.utc)
    log_id = str(uuid.uuid4())[:12]

    entry = {
        "log_id": log_id,
        "timestamp": timestamp.isoformat(),
        "timestamp_unix": int(timestamp.timestamp()),
        "severity": "INFO" if status in ("completed", "in_progress") else "WARNING",
        "jsonPayload": {
            "type": "compliance_step",
            "session_id": session_id or "unknown",
            "equipment_id": equipment_id or "unknown",
            "step_number": step_number,
            "step_description": step_description,
            "status": status,
        },
        "labels": {
            "app": "gemini-fieldops",
            "equipment_id": equipment_id or "unknown",
            "session_id": session_id or "unknown",
        },
    }

    # Write to daily log file
    log_file = _LOGS_DIR / f"compliance_{timestamp.strftime('%Y-%m-%d')}.json"
    try:
        existing: List[dict] = []
        if log_file.exists():
            with open(log_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
        existing.append(entry)
        with open(log_file, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)
        logger.info("[compliance] Logged step %s: %s (%s)", log_id, step_description[:60], status)
    except Exception as e:
        logger.error("Failed to write compliance log: %s", e)
        return {"success": False, "error": str(e)}

    return {
        "success": True,
        "log_id": log_id,
        "timestamp": timestamp.isoformat(),
        "status": status,
        "message": f"Step logged successfully (ID: {log_id})",
    }


# ---------------------------------------------------------------------------
# Tool 3: get_equipment_info
# ---------------------------------------------------------------------------

def get_equipment_info(visual_description: str) -> Dict[str, Any]:
    """
    Map a visual description of equipment to a known equipment ID and metadata.

    Uses keyword matching against the procedures database.
    In production this would call a Vertex AI Search or Vision API endpoint.

    Args:
        visual_description: Text description of what the camera sees.

    Returns:
        Dict with matched equipment info, or suggestions if no match.
    """
    visual_lower = visual_description.lower()
    db = _PROCEDURES_DB

    # Score each procedure based on keyword overlap
    scores: Dict[str, float] = {}

    # Check aliases
    for alias, eq_id in db["equipment_aliases"].items():
        if alias in visual_lower:
            scores[eq_id] = scores.get(eq_id, 0) + 2.0

    # Check procedure names and categories
    for eq_id, proc in db["procedures"].items():
        name_words = proc["name"].lower().split()
        cat_words = proc["category"].lower().split()
        for word in name_words + cat_words:
            if len(word) > 3 and word in visual_lower:
                scores[eq_id] = scores.get(eq_id, 0) + 1.0

    if scores:
        best_id = max(scores, key=lambda k: scores[k])
        proc = db["procedures"][best_id]
        confidence = min(0.95, scores[best_id] / 5.0)
        return {
            "identified": True,
            "equipment_id": best_id,
            "name": proc["name"],
            "category": proc["category"],
            "confidence": round(confidence, 2),
            "safety_rating": proc["safety_rating"],
            "ppe_required": proc["ppe_required"],
            "message": f"Identified as {proc['name']} (ID: {best_id}). Confidence: {confidence:.0%}",
        }

    # No match — return all available equipment as suggestions
    suggestions = [
        {"id": eid, "name": p["name"], "category": p["category"]}
        for eid, p in db["procedures"].items()
    ]
    return {
        "identified": False,
        "equipment_id": None,
        "message": "Could not identify equipment from description. Please specify the equipment ID or describe it more specifically.",
        "available_equipment": suggestions,
    }


# ---------------------------------------------------------------------------
# Tool dispatcher
# ---------------------------------------------------------------------------

TOOL_REGISTRY = {
    "lookup_manual": lookup_manual,
    "log_compliance_step": log_compliance_step,
    "get_equipment_info": get_equipment_info,
}


def dispatch_tool(name: str, args: dict) -> dict:
    """
    Execute a tool by name with the given arguments.

    Returns the tool result as a dict (always JSON-serialisable).
    """
    fn = TOOL_REGISTRY.get(name)
    if not fn:
        logger.warning("Unknown tool called: %s", name)
        return {"error": f"Unknown tool: {name}"}

    try:
        result = fn(**args)
        logger.info("Tool %s called with %s → success", name, list(args.keys()))
        return result
    except TypeError as e:
        logger.error("Tool %s argument error: %s", name, e)
        return {"error": f"Invalid arguments for {name}: {e}"}
    except Exception as e:
        logger.error("Tool %s execution error: %s", name, e, exc_info=True)
        return {"error": f"Tool execution failed: {e}"}


# ---------------------------------------------------------------------------
# Compliance log reader (for frontend panel)
# ---------------------------------------------------------------------------

def get_compliance_log(date: Optional[str] = None) -> List[dict]:
    """
    Read compliance log entries for a given date (default: today).

    Args:
        date: Date string in YYYY-MM-DD format. Defaults to today.

    Returns:
        List of log entry dicts.
    """
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    log_file = _LOGS_DIR / f"compliance_{date}.json"
    if not log_file.exists():
        return []

    try:
        with open(log_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error("Failed to read compliance log: %s", e)
        return []
