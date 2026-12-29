variable "project_id" {
  description = "Target Google Cloud project ID."
  type        = string
}

variable "region" {
  description = "Primary Google Cloud region for Cloud Run, Artifact Registry, and Vertex AI."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment label (dev, staging, or production)."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "production"], var.environment)
    error_message = "environment must be one of: dev, staging, production."
  }
}

variable "service_name" {
  description = "Cloud Run service name for the blog writer agent."
  type        = string
  default     = "pebblestack-blog-writer"
}

variable "container_image" {
  description = "Full Artifact Registry container image URI to deploy to Cloud Run."
  type        = string
}

variable "fast_model" {
  description = "Fast Gemini model used for routing, research, and publishing dispatch."
  type        = string
  default     = "gemini-2.5-flash"
}

variable "pro_model" {
  description = "Higher-reasoning Gemini model used for drafting, review, and complex escalation."
  type        = string
  default     = "gemini-2.5-pro"
}

variable "use_vertexai" {
  description = "Authenticate to Gemini via Vertex AI ADC/Workload Identity (recommended; no static API key)."
  type        = bool
  default     = true
}

variable "api_key_secret_name" {
  description = "Secret Manager secret ID holding an optional Gemini API key when use_vertexai is false."
  type        = string
  default     = "google-api-key"
}

variable "enable_vertex_ai_search" {
  description = "Provision a Vertex AI Search (Discovery Engine) data store for editorial grounding."
  type        = bool
  default     = false
}

variable "enable_cloud_dlp" {
  description = "Enable Google Cloud Sensitive Data Protection (DLP) API and IAM role for PII scrubbing."
  type        = bool
  default     = true
}

variable "enable_cloud_trace" {
  description = "Export OpenTelemetry spans directly to Google Cloud Trace."
  type        = bool
  default     = true
}

variable "vertex_agent_engine_id" {
  description = "Optional Vertex AI Agent Engine ID for managed sessions and Memory Bank."
  type        = string
  default     = ""
}

variable "min_instance_count" {
  description = "Minimum Cloud Run instances (0 scales to zero for toy/dev deployments)."
  type        = number
  default     = 0
}

variable "max_instance_count" {
  description = "Maximum Cloud Run instances to bound spend."
  type        = number
  default     = 3
}

variable "ingress" {
  description = "Cloud Run ingress setting."
  type        = string
  default     = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"

  validation {
    condition = contains([
      "INGRESS_TRAFFIC_ALL",
      "INGRESS_TRAFFIC_INTERNAL_ONLY",
      "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
    ], var.ingress)
    error_message = "ingress must be a valid Cloud Run v2 ingress mode."
  }
}
