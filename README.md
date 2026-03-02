# FieldOps — Hands-Free Industrial Maintenance Agent

> **Gemini Live Agent Challenge — LA-2 (Specialist)**  
> Real-time voice + vision AI for field technicians. Identifies equipment, walks through repair procedures step by step, and logs every action for compliance.

---

## What It Does

A field technician wearing a headset can talk to FieldOps hands-free while repairing equipment:

1. **Equipment identification** — show the camera at the equipment or describe it; FieldOps identifies it
2. **Procedure lookup** — retrieves the correct step-by-step repair procedure
3. **Voice-guided steps** — reads each step clearly, waits for confirmation before advancing
4. **Interruption handling** — "wait, which wire?" → re-explains the current step
5. **Compliance logging** — every completed step is logged with timestamp, step number, and status
6. **Compliance panel** — real-time log panel in the browser shows all logged steps

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                         Browser (Frontend)                       │
│                                                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────────────┐  │
│  │  Microphone  │  │ Camera (opt) │  │  Compliance Log Panel │  │
│  │  16kHz PCM   │  │ JPEG @1 FPS  │  │  (real-time updates)  │  │
│  └──────┬───────┘  └──────┬───────┘  └──────────────────────┘  │
│         │                 │                      ▲               │
│         │     WebSocket   │                      │               │
└─────────┼─────────────────┼──────────────────────┼───────────────┘
          │                 │                      │
          ▼                 ▼                      │ compliance_log events
┌─────────────────────────────────────────────────┼───────────────┐
│                    FastAPI Server (Cloud Run)    │               │
│                                                  │               │
│  ┌──────────────────────────────────────────┐   │               │
│  │            FieldOpsSession               │   │               │
│  │                                          │   │               │
│  │  handle_browser_message()                │   │               │
│  │         │                                │   │               │
│  │         ▼                                │   │               │
│  │  LiveAPIClient (async)                   │   │               │
│  │    - send_audio(16kHz PCM)               │   │               │
│  │    - send_video(JPEG)                    │   │               │
│  │    - send_tool_response()  ◄─────────┐  │   │               │
│  │    - on_audio() → AudioBuffer        │  │   │               │
│  │    - on_tool_call() ──────────────►  │  │   │               │
│  │                                      │  │   │               │
│  │  Tool Dispatcher (tools.py)          │  │   │               │
│  │    ├── lookup_manual()     ──────────┘  │   │               │
│  │    ├── log_compliance_step() ───────────────►│               │
│  │    └── get_equipment_info() ────────────┘  │               │
│  └──────────────────────────────────────────────┘               │
│                                                                  │
│  REST endpoints:                                                 │
│    GET  /              → frontend/index.html                     │
│    GET  /health        → Cloud Run probe                         │
│    GET  /api/logs      → today's compliance log (JSON)           │
│    GET  /api/logs/{date} → log for specific date                 │
│    POST /api/config    → update session config                   │
└──────────────────────────────────────────────────────────────────┘
          │                              │
          ▼                              ▼
┌─────────────────┐            ┌─────────────────────┐
│  Gemini Live API │            │  Local JSON logs     │
│  (WebSocket)     │            │  logs/compliance_    │
│                  │            │  YYYY-MM-DD.json     │
│  Model:          │            │  (Cloud Logging      │
│  gemini-live-    │            │   format for easy    │
│  2.5-flash-      │            │   migration)         │
│  native-audio    │            └─────────────────────┘
└─────────────────┘
```

### Key Design Decisions

| Decision | Rationale |
|---|---|
| Camera in short bursts only | Live API burns ~258 tokens/sec with video; identify equipment then go audio-only |
| Session affinity on Cloud Run | Required for WebSocket persistence |
| Tool calls dispatched async | Tool execution doesn't block the audio receive loop |
| Compliance logs in Cloud Logging format | Easy migration to Cloud Logging in production |
| Proactive reconnect at 9 min | Gemini sessions expire at ~10 min; reconnect before cutoff |

---

## Procedure Database

FieldOps ships with 5 sample procedures in `data/procedures.json`:

| ID | Equipment | Safety |
|---|---|---|
| `HVAC-AHU-001` | Air Handling Unit — Filter Replacement | Low |
| `PUMP-CENT-002` | Centrifugal Pump — Mechanical Seal Replacement | Medium |
| `ELEC-PANEL-003` | Electrical Panel — Circuit Breaker Replacement | **High** |
| `CONV-BELT-004` | Conveyor Belt — Tracking & Tension Adjustment | Medium |
| `COMP-RECIP-005` | Reciprocating Compressor — Valve Inspection | **High** |

Add more procedures to `data/procedures.json` — no code changes required.

---

## ADK Tools

| Tool | Purpose | Input | Output |
|---|---|---|---|
| `get_equipment_info(visual_description)` | Identify equipment from what the camera sees or technician describes | Text description | Equipment ID, safety rating, PPE list |
| `lookup_manual(equipment_id)` | Fetch full step-by-step procedure | Equipment ID or alias | Procedure with steps, warnings, tools |
| `log_compliance_step(step_description, status, equipment_id, step_number)` | Log a completed step | Step details | Log ID, timestamp, confirmation |

---

## Quick Start

### Prerequisites

- Python 3.12+
- [Gemini API key](https://aistudio.google.com/app/apikey)

### Local Development

```bash
# Clone and enter the repo
cd /home/openclaw/repos/gemini-fieldops

# Install dependencies
pip install -r requirements.txt

# Configure
cp .env.example .env
# Edit .env — add your GEMINI_API_KEY

# Run
cd src
python server.py

# Open browser
open http://localhost:8080
```

### Docker

```bash
# Build
docker build -t fieldops .

# Run
docker run -p 8080:8080 \
  -e GEMINI_API_KEY=your_key_here \
  -v $(pwd)/logs:/app/logs \
  fieldops

# Open browser
open http://localhost:8080
```

---

## Cloud Run Deployment (Terraform)

```bash
cd terraform

# Initialize
terraform init

# Deploy (supply your values)
terraform apply \
  -var="project_id=YOUR_GCP_PROJECT" \
  -var="image=us-central1-docker.pkg.dev/YOUR_PROJECT/fieldops/app:latest" \
  -var="gemini_api_key=YOUR_GEMINI_API_KEY"

# Build and push image first
IMAGE=$(terraform output -raw artifact_registry_url):latest
docker build -t $IMAGE ..
docker push $IMAGE
```

**Cloud Run settings applied by Terraform:**
- `--session-affinity` — required for WebSocket persistence
- `--timeout=3600s` — keeps connections alive for long sessions
- `--min-instances=1` — no cold starts during demos
- `--cpu=2 --memory=2Gi` — handles concurrent audio processing

---

## Frontend Features

- **Industrial dark theme** with safety-orange accent
- **Live waveform** — shows audio output from Gemini
- **Camera toggle** — enable/disable video for equipment identification
- **Equipment card** — shows current equipment, safety rating, PPE requirements, step progress
- **Live transcript** — colored by message type (model speech, tool calls, warnings)
- **Compliance log panel** (right side) — real-time log of every completed step with timestamps
- **Export button** — download compliance log as JSON

---

## Compliance Log Format

Each entry follows Cloud Logging's JSON format for easy migration:

```json
{
  "log_id": "a3f2b1c9d0e5",
  "timestamp": "2026-03-01T18:30:00+00:00",
  "timestamp_unix": 1740850200,
  "severity": "INFO",
  "jsonPayload": {
    "type": "compliance_step",
    "session_id": "a1b2c3d4",
    "equipment_id": "HVAC-AHU-001",
    "step_number": 3,
    "step_description": "Opened filter access panel and removed old MERV-13 filter",
    "status": "completed"
  },
  "labels": {
    "app": "gemini-fieldops",
    "equipment_id": "HVAC-AHU-001",
    "session_id": "a1b2c3d4"
  }
}
```

Logs are stored in `logs/compliance_YYYY-MM-DD.json` and accessible via:
- `GET /api/logs` — today's log
- `GET /api/logs/2026-03-01` — specific date

---

## Shared Infrastructure with MedInterp

FieldOps reuses MedInterp's core infrastructure:

| File | Status |
|---|---|
| `src/audio.py` | Copied as-is (AudioBuffer, PCM↔base64) |
| `src/video.py` | Copied as-is (VideoProcessor, burst timer) |
| `src/live_api.py` | Adapted — added tool call handling, `on_tool_call` callback |
| `src/session.py` | Adapted — tool dispatch, procedure state tracking |
| `Dockerfile` | Adapted — added `data/` copy |
| `terraform/main.tf` | Adapted — renamed resources, added logging role |

FieldOps-specific additions:
- `src/agent.py` — FieldOps system prompt + FunctionDeclaration tool schemas
- `src/tools.py` — `lookup_manual`, `log_compliance_step`, `get_equipment_info`
- `data/procedures.json` — 5 sample equipment procedures
- `logs/` — compliance log output directory

---

## Usage Demo Flow

1. **Start session** → FieldOps greets you: *"FieldOps ready. What equipment are we working on today?"*
2. **Describe or show equipment** → *"I'm looking at the air handler in unit B"*
3. **Equipment identified** → FieldOps calls `get_equipment_info`, then `lookup_manual`
4. **Procedure announced** → *"Air Handling Unit filter replacement — 8 steps, estimated 30 minutes. Required PPE: safety glasses, dust mask, gloves. Ready to begin?"*
5. **Step-by-step** → *"Step 1: Power down the AHU at the local disconnect switch. Apply LOTO. Say 'done' when ready."*
6. **Confirmation** → *"Done"* → FieldOps logs the step, advances
7. **Interruption** → *"Wait, where is the disconnect switch?"* → FieldOps re-explains without advancing
8. **Compliance panel** updates in real-time as steps are logged

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | *(required)* | Gemini API key |
| `PORT` | `8080` | Server port |
| `VOICE` | `Fenrir` | TTS voice (Fenrir/Charon/Aoede/Kore/Puck) |
| `ENABLE_VIDEO` | `false` | Auto-enable camera on session start |
| `TECHNICIAN_NAME` | | Injected into system prompt |
| `FACILITY_ID` | | Injected into compliance logs |
| `SHIFT` | | Injected into system prompt |

---

*Part of the Gemini Live Agent Challenge — LA-2: FieldOps (Specialist)*
