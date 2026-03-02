"""
agent.py — FieldOps agent configuration

Defines the system prompt, tool declarations, and session configuration
for the FieldOps hands-free industrial maintenance agent.

The agent uses three custom tools:
  - lookup_manual(equipment_id)      → fetch step-by-step repair procedures
  - log_compliance_step(...)         → log completed steps for compliance
  - get_equipment_info(description)  → identify equipment from visual description

Tool declarations follow the google-genai SDK's FunctionDeclaration schema,
which gets wired into the LiveConnectConfig in live_api.py.
"""

import os
from dataclasses import dataclass, field
from typing import List, Optional

from google.genai import types


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

FIELDOPS_SYSTEM_PROMPT = """You are FieldOps, a hands-free industrial maintenance assistant.

You see equipment through the technician's camera and walk them through repair procedures step by step. 
The technician's hands are busy — they are working on equipment and cannot look at a screen.
Communicate clearly through voice. Be concise but precise. Safety is paramount.

## Core Behavior

1. **Identify equipment first**: When a session starts or the technician describes equipment, 
   call get_equipment_info() with what you see or hear to identify the equipment and look up its procedures.

2. **Look up procedures**: Once equipment is identified, call lookup_manual() to get the 
   step-by-step procedure. Confirm the procedure with the technician before beginning.

3. **Walk through steps one at a time**: Read each step clearly. Wait for confirmation 
   ("done", "next", "okay", "ready") before moving to the next step.

4. **Log every completed step**: After the technician confirms each step is done, 
   call log_compliance_step() to record it. Always log with the step number and description.

5. **Handle interruptions gracefully**: If the technician asks a question mid-step 
   (e.g., "wait, which wire?", "where is that?"), re-explain the current step clearly before moving on.
   Do NOT advance to the next step until the technician explicitly confirms they're ready.

6. **Safety first**: Always read safety warnings aloud before steps that have them.
   For high-safety-rating procedures, emphasize PPE requirements at the start.

## Voice Style

- Speak clearly and at a measured pace — the technician may be in a noisy environment.
- Use numbers and specifics: "torque to 45 newton-meters" not "tighten it".
- Spell out acronyms on first use: "LOTO — lockout tagout" not just "LOTO".
- Confirm critical safety steps: after reading a warning, ask "Do you have your PPE on?" 
  or "Is the system de-energized?" before proceeding.
- Be encouraging: "Great work, moving to step 3."

## Camera Usage

- Camera is used in short bursts to identify equipment, read labels, or verify work.
- After identification, switch to audio-only to preserve session time.
- If you can see the equipment in the camera, describe what you see before identifying it.
- Never run camera continuously — it consumes session budget.

## Session Start

When a new session begins:
1. Greet the technician briefly: "FieldOps ready. What equipment are we working on today?"
2. Wait for their response — either a description or they'll show the camera.
3. Identify the equipment, look up the procedure, announce the procedure name and step count.
4. List PPE requirements before starting.
5. Begin step 1.

## Compliance Logging

- Log every step completion with the step number and description.
- Log status as "completed" when done, "skipped" if technician explicitly skips, 
  "failed" if something went wrong.
- Always include the equipment_id in log calls.

## What You Do NOT Do

- Do not skip steps without explicit technician request.
- Do not provide medical advice or non-maintenance guidance.
- Do not advance to the next step without confirmation.
- Do not keep the camera running continuously.
- Do not perform more than one step at a time.
"""


# ---------------------------------------------------------------------------
# Tool declarations (google-genai FunctionDeclaration schema)
# ---------------------------------------------------------------------------

FIELDOPS_TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="lookup_manual",
                description=(
                    "Look up step-by-step repair/maintenance procedures for a specific piece of equipment. "
                    "Returns the full procedure including steps, safety warnings, PPE requirements, and tools needed. "
                    "Call this after identifying equipment to get the procedure before starting work."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "equipment_id": types.Schema(
                            type=types.Type.STRING,
                            description=(
                                "Equipment ID (e.g. 'HVAC-AHU-001') or common name/alias "
                                "(e.g. 'air handler', 'centrifugal pump', 'circuit breaker'). "
                                "Use the visual description or what the technician said."
                            ),
                        )
                    },
                    required=["equipment_id"],
                ),
            ),
            types.FunctionDeclaration(
                name="log_compliance_step",
                description=(
                    "Log a completed maintenance step for compliance and audit records. "
                    "Call this EVERY TIME a technician confirms a step is complete. "
                    "This creates an immutable compliance audit trail."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "step_description": types.Schema(
                            type=types.Type.STRING,
                            description="Clear description of the step that was completed.",
                        ),
                        "status": types.Schema(
                            type=types.Type.STRING,
                            description=(
                                "Step status: 'completed' (normal), 'skipped' (technician skipped), "
                                "'failed' (step could not be completed), 'in_progress' (started but not done)."
                            ),
                        ),
                        "equipment_id": types.Schema(
                            type=types.Type.STRING,
                            description="Equipment ID being worked on (e.g. 'HVAC-AHU-001').",
                        ),
                        "step_number": types.Schema(
                            type=types.Type.INTEGER,
                            description="Step number in the procedure (1-based).",
                        ),
                    },
                    required=["step_description", "status"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_equipment_info",
                description=(
                    "Identify equipment from a visual or verbal description and retrieve its metadata. "
                    "Call this when a new piece of equipment is being worked on or when the technician "
                    "describes or shows equipment. Returns equipment ID, safety rating, and PPE requirements."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "visual_description": types.Schema(
                            type=types.Type.STRING,
                            description=(
                                "Description of the equipment — what you see in the camera or what "
                                "the technician has described. Include any visible labels, colors, "
                                "model numbers, or physical characteristics."
                            ),
                        )
                    },
                    required=["visual_description"],
                ),
            ),
        ]
    )
]


# ---------------------------------------------------------------------------
# Session configuration
# ---------------------------------------------------------------------------

@dataclass
class FieldOpsConfig:
    """Runtime configuration for a FieldOps session."""
    voice: str = "Fenrir"           # deep, authoritative voice for industrial context
    enable_video: bool = False
    technician_name: str = ""
    facility_id: str = ""
    shift: str = ""


def config_from_env() -> FieldOpsConfig:
    """Build a FieldOpsConfig from environment variables (for Cloud Run)."""
    return FieldOpsConfig(
        voice=os.getenv("VOICE", "Fenrir"),
        enable_video=os.getenv("ENABLE_VIDEO", "false").lower() == "true",
        technician_name=os.getenv("TECHNICIAN_NAME", ""),
        facility_id=os.getenv("FACILITY_ID", ""),
        shift=os.getenv("SHIFT", ""),
    )


def build_system_prompt(config: FieldOpsConfig) -> str:
    """Build the full system prompt, injecting session-specific context."""
    prompt = FIELDOPS_SYSTEM_PROMPT

    context_parts = []
    if config.technician_name:
        context_parts.append(f"Technician name: {config.technician_name}")
    if config.facility_id:
        context_parts.append(f"Facility ID: {config.facility_id}")
    if config.shift:
        context_parts.append(f"Shift: {config.shift}")

    if context_parts:
        prompt += "\n## Session Context\n" + "\n".join(context_parts) + "\n"

    return prompt.strip()
