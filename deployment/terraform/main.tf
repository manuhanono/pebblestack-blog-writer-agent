provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  common_labels = {
    app         = "blog-writer-agent"
    environment = var.environment
    managed_by  = "terraform"
  }

  required_apis = compact([
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudtrace.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
    var.enable_cloud_dlp ? "dlp.googleapis.com" : "",
    var.enable_vertex_ai_search ? "discoveryengine.googleapis.com" : "",
  ])

  runtime_roles = compact([
    "roles/aiplatform.user",
    "roles/cloudtrace.agent",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    var.enable_cloud_dlp ? "roles/dlp.user" : "",
    var.enable_vertex_ai_search ? "roles/discoveryengine.viewer" : "",
  ])
}
