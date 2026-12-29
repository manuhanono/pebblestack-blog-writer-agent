# Cloud Run v2 service hosting the ADK API server.
# Intentionally omits any allUsers IAM binding so callers must authenticate via IAM.
resource "google_cloud_run_v2_service" "agent" {
  name                = var.service_name
  location            = var.region
  ingress             = var.ingress
  deletion_protection = var.environment == "production"
  labels              = local.common_labels

  template {
    service_account = google_service_account.agent_runtime.email
    timeout         = "300s"

    scaling {
      min_instance_count = var.min_instance_count
      max_instance_count = var.max_instance_count
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      env {
        name  = "ENVIRONMENT"
        value = var.environment == "dev" ? "development" : var.environment
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.region
      }
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = tostring(var.use_vertexai)
      }
      env {
        name  = "SECRET_BACKEND"
        value = "gcp_secret_manager"
      }
      env {
        name  = "GOOGLE_API_KEY_SECRET_NAME"
        value = google_secret_manager_secret.google_api_key.secret_id
      }
      env {
        name  = "FAST_MODEL"
        value = var.fast_model
      }
      env {
        name  = "PRO_MODEL"
        value = var.pro_model
      }
      env {
        name  = "PII_BACKEND"
        value = var.enable_cloud_dlp ? "cloud_dlp" : "regex"
      }
      env {
        name  = "ENABLE_CLOUD_TRACE"
        value = tostring(var.enable_cloud_trace)
      }
      env {
        name  = "ENABLE_SQLITE_TRACE_EXPORTER"
        value = "false"
      }
      env {
        name  = "KNOWLEDGE_BASE_BACKEND"
        value = var.enable_vertex_ai_search ? "vertex_ai_search" : "local"
      }
      env {
        name  = "VERTEX_SEARCH_DATA_STORE_ID"
        value = var.enable_vertex_ai_search ? google_discovery_engine_data_store.editorial_kb[0].data_store_id : ""
      }
      env {
        name  = "SESSION_BACKEND"
        value = var.vertex_agent_engine_id != "" ? "vertex_ai" : "sqlite"
      }
      env {
        name  = "MEMORY_BACKEND"
        value = var.vertex_agent_engine_id != "" ? "vertex_ai" : "sqlite"
      }
      env {
        name  = "VERTEX_AGENT_ENGINE_ID"
        value = var.vertex_agent_engine_id
      }

      # Inject the Secret Manager version directly when running with an API key.
      # Populate a secret version before setting use_vertexai = false.
      dynamic "env" {
        for_each = var.use_vertexai ? [] : [1]
        content {
          name = "GOOGLE_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.google_api_key.secret_id
              version = "latest"
            }
          }
        }
      }

      startup_probe {
        tcp_socket {
          port = 8080
        }
        initial_delay_seconds = 5
        period_seconds        = 10
        failure_threshold     = 6
      }
    }
  }

  depends_on = [
    google_project_service.enabled,
    google_project_iam_member.agent_runtime_roles,
    google_secret_manager_secret_iam_member.agent_api_key_accessor,
  ]
}
