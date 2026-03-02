###############################################################################
# FieldOps — Cloud Run Terraform Config
#
# Deploys the FieldOps WebSocket proxy server to Cloud Run with:
#   - Session affinity (required for WebSocket persistence)
#   - 3600s timeout (WebSocket connections stay alive)
#   - Min 1 instance (no cold starts during demos)
#   - GEMINI_API_KEY from Secret Manager
#   - Persistent /app/logs volume for compliance log storage
###############################################################################

terraform {
  required_version = ">= 1.5"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
  }
}

# ── Variables ─────────────────────────────────────────────────────────────────

variable "project_id" {
  description = "GCP project ID"
  type        = string
}

variable "region" {
  description = "Cloud Run region"
  type        = string
  default     = "us-central1"
}

variable "image" {
  description = "Docker image URL (e.g. us-central1-docker.pkg.dev/PROJECT/fieldops/app:latest)"
  type        = string
}

variable "gemini_api_key" {
  description = "Gemini API key (stored in Secret Manager)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "voice" {
  description = "Default Gemini TTS voice"
  type        = string
  default     = "Fenrir"
}

variable "facility_id" {
  description = "Facility identifier for compliance logs"
  type        = string
  default     = ""
}

# ── Provider ──────────────────────────────────────────────────────────────────

provider "google" {
  project = var.project_id
  region  = var.region
}

# ── Enable APIs ───────────────────────────────────────────────────────────────

resource "google_project_service" "run" {
  service            = "run.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_service" "secretmanager" {
  service            = "secretmanager.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_service" "artifactregistry" {
  service            = "artifactregistry.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_service" "logging" {
  service            = "logging.googleapis.com"
  disable_on_destroy = false
}

# ── Artifact Registry (Docker repo) ──────────────────────────────────────────

resource "google_artifact_registry_repository" "fieldops" {
  location      = var.region
  repository_id = "fieldops"
  format        = "DOCKER"
  description   = "FieldOps container images"

  depends_on = [google_project_service.artifactregistry]
}

# ── Secret: Gemini API Key ────────────────────────────────────────────────────

resource "google_secret_manager_secret" "gemini_api_key" {
  secret_id = "fieldops-gemini-api-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.secretmanager]
}

resource "google_secret_manager_secret_version" "gemini_api_key" {
  secret      = google_secret_manager_secret.gemini_api_key.id
  secret_data = var.gemini_api_key
}

# ── Service Account ───────────────────────────────────────────────────────────

resource "google_service_account" "fieldops" {
  account_id   = "fieldops-runner"
  display_name = "FieldOps Cloud Run SA"
}

resource "google_secret_manager_secret_iam_member" "fieldops_secret" {
  secret_id = google_secret_manager_secret.gemini_api_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.fieldops.email}"
}

# Cloud Logging writer (for structured compliance logs in production)
resource "google_project_iam_member" "fieldops_logging" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.fieldops.email}"
}

# ── Cloud Run Service ─────────────────────────────────────────────────────────

resource "google_cloud_run_v2_service" "fieldops" {
  name     = "fieldops"
  location = var.region

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  template {
    service_account = google_service_account.fieldops.email

    labels = {
      app = "fieldops"
    }

    annotations = {
      # Session affinity is REQUIRED for WebSocket connections
      "run.googleapis.com/sessionAffinity" = "true"
    }

    scaling {
      min_instance_count = 1    # no cold starts in demo
      max_instance_count = 10
    }

    timeout = "3600s"  # 1 hour — keep WebSocket alive

    containers {
      image = var.image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
        startup_cpu_boost = true
      }

      # App config via env
      env {
        name  = "VOICE"
        value = var.voice
      }
      env {
        name  = "ENABLE_VIDEO"
        value = "false"
      }
      env {
        name  = "FACILITY_ID"
        value = var.facility_id
      }

      # API key from Secret Manager
      env {
        name = "GEMINI_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gemini_api_key.secret_id
            version = "latest"
          }
        }
      }
    }
  }

  depends_on = [
    google_project_service.run,
    google_secret_manager_secret_iam_member.fieldops_secret,
  ]
}

# ── Public access (unauthenticated for demo) ──────────────────────────────────

resource "google_cloud_run_v2_service_iam_member" "public" {
  name     = google_cloud_run_v2_service.fieldops.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ── Outputs ───────────────────────────────────────────────────────────────────

output "service_url" {
  description = "FieldOps public URL"
  value       = google_cloud_run_v2_service.fieldops.uri
}

output "artifact_registry_url" {
  description = "Docker repo URL for pushing images"
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/fieldops/app"
}
