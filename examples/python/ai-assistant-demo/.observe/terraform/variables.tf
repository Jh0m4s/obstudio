variable "realm" {
  description = "Splunk Observability Cloud realm (e.g. us1, eu0)"
  type        = string
}

variable "api_token" {
  description = "Splunk Observability Cloud API token"
  type        = string
  sensitive   = true
}

variable "service_name" {
  description = "Service name for detector/dashboard naming and SignalFlow filters"
  type        = string
  default     = "ai-assistant-demo"
}

variable "notification_channel" {
  description = "Notification channel for detector alerts (e.g. Email,team@example.com)"
  type        = string
}

variable "latency_http_server_threshold" {
  description = "P99 HTTP server latency threshold in seconds"
  type        = number
  default     = 2.0
}

variable "genai_latency_inference_threshold" {
  description = "P99 GenAI inference duration threshold in seconds"
  type        = number
  default     = 1.5
}

variable "genai_latency_ttft_threshold" {
  description = "P99 GenAI streaming time-to-first-token threshold in seconds"
  type        = number
  default     = 1.0
}

variable "genai_context_budget_ratio_threshold" {
  description = "GenAI context budget ratio saturation threshold (0-1)"
  type        = number
  default     = 0.85
}

variable "genai_context_limit_errors_threshold" {
  description = "Count of HTTP 413 context-limit errors per interval before alerting"
  type        = number
  default     = 1
}

variable "genai_tool_errors_threshold" {
  description = "Count of failed GenAI tool calls per interval before alerting"
  type        = number
  default     = 1
}

variable "backpressure_feedback_queue_depth_threshold" {
  description = "Feedback queue depth threshold before alerting on backpressure"
  type        = number
  default     = 20
}

variable "error_feedback_export_threshold" {
  description = "Count of failed feedback export attempts per interval before alerting"
  type        = number
  default     = 1
}
