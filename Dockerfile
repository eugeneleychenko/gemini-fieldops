# ── Base: Python 3.12 slim ────────────────────────────────────────────────────
FROM python:3.12-slim AS base

# System deps (Pillow needs libjpeg)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libjpeg-turbo-progs libpng-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first (layer cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY src/ ./src/
COPY frontend/ ./frontend/
COPY data/ ./data/

# Create logs directory (will be writable at runtime)
RUN mkdir -p /app/logs

# ── Runtime ───────────────────────────────────────────────────────────────────
FROM base AS runtime

ENV PYTHONUNBUFFERED=1
ENV PORT=8080

# GEMINI_API_KEY must be supplied at runtime via env or Secret Manager:
#   docker run -e GEMINI_API_KEY=... fieldops
# Optional:
#   VOICE=Fenrir
#   ENABLE_VIDEO=false
#   TECHNICIAN_NAME=
#   FACILITY_ID=
#   SHIFT=

EXPOSE 8080

# Run from src directory so local imports work
WORKDIR /app/src

CMD ["python", "server.py"]
