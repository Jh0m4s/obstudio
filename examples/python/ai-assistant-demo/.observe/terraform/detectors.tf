terraform {
  required_providers {
    signalfx = {
      source  = "splunk-terraform/signalfx"
      version = "~> 9.0"
    }
  }
}

provider "signalfx" {
  auth_token = var.api_token
  api_url    = "https://api.${var.realm}.signalfx.com"
}

resource "signalfx_detector" "latency_http_server_duration" {
  name        = "${var.service_name} Latency - http.server.duration"
  description = "Detects high p99 HTTP server latency for ${var.service_name}"

  program_text = <<-EOF
    A = data('http.server.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='HTTP P99 Latency')
    detect(when(A > threshold(${var.latency_http_server_threshold}))).publish('HTTP P99 Latency Too High')
  EOF

  rule {
    description   = "HTTP p99 latency exceeds threshold"
    severity      = "Warning"
    detect_label  = "HTTP P99 Latency Too High"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "genai_latency_inference_duration" {
  name        = "${var.service_name} GenAI Latency - gen_ai.client.inference.duration"
  description = "Detects high p99 LLM provider inference latency for ${var.service_name}"

  program_text = <<-EOF
    A = data('gen_ai.client.inference.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='GenAI Inference P99')
    detect(when(A > threshold(${var.genai_latency_inference_threshold}))).publish('GenAI Inference Latency Too High')
  EOF

  rule {
    description   = "GenAI inference p99 latency exceeds threshold"
    severity      = "Major"
    detect_label  = "GenAI Inference Latency Too High"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "genai_latency_ttft" {
  name        = "${var.service_name} GenAI Latency - gen_ai.client.inference.time_to_first_token"
  description = "Detects slow SSE streaming time-to-first-token for ${var.service_name}"

  program_text = <<-EOF
    A = data('gen_ai.client.inference.time_to_first_token', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='GenAI TTFT P99')
    detect(when(A > threshold(${var.genai_latency_ttft_threshold}))).publish('GenAI TTFT Too High')
  EOF

  rule {
    description   = "GenAI streaming TTFT p99 exceeds threshold"
    severity      = "Major"
    detect_label  = "GenAI TTFT Too High"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "genai_token_pressure_context_ratio" {
  name        = "${var.service_name} GenAI Token Pressure - ai_assistant.context.budget_ratio"
  description = "Detects high context window saturation approaching truncation or 413 limits"

  program_text = <<-EOF
    A = data('ai_assistant.context.budget_ratio', filter=filter('service.name', '${var.service_name}')).percentile(pct=95).publish(label='Context Budget Ratio P95')
    detect(when(A > threshold(${var.genai_context_budget_ratio_threshold}))).publish('Context Budget Pressure High')
  EOF

  rule {
    description   = "Context budget ratio p95 exceeds saturation threshold"
    severity      = "Major"
    detect_label  = "Context Budget Pressure High"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "genai_provider_context_limit_errors" {
  name        = "${var.service_name} GenAI Provider - ai_assistant.context.limit_errors"
  description = "Detects HTTP 413 context-limit rejections from the LLM provider"

  program_text = <<-EOF
    A = data('ai_assistant.context.limit_errors', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Context Limit Errors')
    detect(when(A >= threshold(${var.genai_context_limit_errors_threshold}))).publish('GenAI Context Limit Exceeded')
  EOF

  rule {
    description   = "Provider rejected requests due to context token limit"
    severity      = "Critical"
    detect_label  = "GenAI Context Limit Exceeded"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "genai_tool_errors" {
  name        = "${var.service_name} GenAI Tool - ai_assistant.tool.calls errors"
  description = "Detects failing GenAI tool executions by tool name"

  program_text = <<-EOF
    A = data('ai_assistant.tool.calls', filter=filter('service.name', '${var.service_name}') and filter('outcome', 'error')).sum(by=['gen_ai.tool.name']).publish(label='GenAI Tool Errors')
    detect(when(A >= threshold(${var.genai_tool_errors_threshold}))).publish('GenAI Tool Execution Errors')
  EOF

  rule {
    description   = "GenAI tool calls are failing"
    severity      = "Major"
    detect_label  = "GenAI Tool Execution Errors"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "backpressure_feedback_queue_depth" {
  name        = "${var.service_name} Backpressure - ai_assistant.feedback.queue_depth"
  description = "Detects growing unexported feedback queue depth"

  program_text = <<-EOF
    A = data('ai_assistant.feedback.queue_depth', filter=filter('service.name', '${var.service_name}')).mean().publish(label='Feedback Queue Depth')
    detect(when(A > threshold(${var.backpressure_feedback_queue_depth_threshold}))).publish('Feedback Queue Backlog High')
  EOF

  rule {
    description   = "Feedback export queue depth exceeds threshold"
    severity      = "Major"
    detect_label  = "Feedback Queue Backlog High"
    notifications = [var.notification_channel]
  }
}

resource "signalfx_detector" "error_feedback_export_outcomes" {
  name        = "${var.service_name} Error - ai_assistant.feedback.export.outcomes"
  description = "Detects failed feedback exports to the warehouse destination"

  program_text = <<-EOF
    A = data('ai_assistant.feedback.export.outcomes', filter=filter('service.name', '${var.service_name}') and filter('outcome', 'error')).sum().publish(label='Feedback Export Errors')
    detect(when(A >= threshold(${var.error_feedback_export_threshold}))).publish('Feedback Export Failing')
  EOF

  rule {
    description   = "Feedback export to downstream warehouse is failing"
    severity      = "Critical"
    detect_label  = "Feedback Export Failing"
    notifications = [var.notification_channel]
  }
}
