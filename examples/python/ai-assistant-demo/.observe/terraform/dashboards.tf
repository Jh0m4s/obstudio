resource "signalfx_dashboard_group" "service_overview" {
  name        = "${var.service_name} Overview"
  description = "RED, streaming, and feedback-pipeline dashboards for ${var.service_name}"
}

resource "signalfx_dashboard_group" "service_genai" {
  name        = "${var.service_name} GenAI"
  description = "GenAI inference, token usage, context pressure, and tool reliability dashboards for ${var.service_name}"
}

# --- Overview RED & Operations Charts ---

resource "signalfx_single_value_chart" "kpi_http_p99_latency" {
  name                = "HTTP P99 Latency (s)"
  color_by            = "Scale"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('http.server.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='HTTP P99 Latency')
  EOF
}

resource "signalfx_single_value_chart" "kpi_active_streams" {
  name                = "Active SSE Streams"
  color_by            = "Dimension"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('ai_assistant.streams.active', filter=filter('service.name', '${var.service_name}')).mean().publish(label='Active Streams')
  EOF
}

resource "signalfx_single_value_chart" "kpi_feedback_queue_depth" {
  name                = "Feedback Queue Depth"
  color_by            = "Dimension"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('ai_assistant.feedback.queue_depth', filter=filter('service.name', '${var.service_name}')).mean().publish(label='Feedback Queue Depth')
  EOF
}

resource "signalfx_single_value_chart" "kpi_context_limit_errors" {
  name                = "Context Limit Errors (413)"
  color_by            = "Dimension"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('ai_assistant.context.limit_errors', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Context Limit Errors')
  EOF
}

resource "signalfx_time_chart" "http_server_latency" {
  name      = "HTTP Server P99 Latency"
  plot_type = "LineChart"

  program_text = <<-EOF
    A = data('http.server.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='HTTP P99 Latency')
  EOF

  axis_left {
    label = "seconds"
  }
}

resource "signalfx_time_chart" "stream_outcomes" {
  name      = "SSE Stream Outcomes"
  plot_type = "ColumnChart"

  program_text = <<-EOF
    A = data('ai_assistant.stream.outcomes', filter=filter('service.name', '${var.service_name}')).sum(by=['outcome']).publish(label='Stream Outcomes')
  EOF

  axis_left {
    label = "streams"
  }
}

resource "signalfx_time_chart" "feedback_queue_depth" {
  name      = "Feedback Queue Depth & Oldest Stream Age"
  plot_type = "LineChart"

  program_text = <<-EOF
    A = data('ai_assistant.feedback.queue_depth', filter=filter('service.name', '${var.service_name}')).mean().publish(label='Feedback Queue Depth')
    B = data('ai_assistant.streams.oldest_age', filter=filter('service.name', '${var.service_name}')).mean().publish(label='Oldest Stream Age (s)')
  EOF

  axis_left {
    label = "count / seconds"
  }
}

resource "signalfx_time_chart" "feedback_export_outcomes" {
  name      = "Feedback Export Outcomes"
  plot_type = "ColumnChart"

  program_text = <<-EOF
    A = data('ai_assistant.feedback.export.outcomes', filter=filter('service.name', '${var.service_name}')).sum(by=['outcome']).publish(label='Feedback Export Outcomes')
  EOF

  axis_left {
    label = "exports"
  }
}

resource "signalfx_dashboard" "red" {
  name            = "${var.service_name} RED & Operations"
  description     = "HTTP latency, SSE streaming health, and feedback export pipeline for ${var.service_name}"
  dashboard_group = signalfx_dashboard_group.service_overview.id

  chart {
    chart_id = signalfx_single_value_chart.kpi_http_p99_latency.id
    column   = 0
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_single_value_chart.kpi_active_streams.id
    column   = 3
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_single_value_chart.kpi_feedback_queue_depth.id
    column   = 6
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_single_value_chart.kpi_context_limit_errors.id
    column   = 9
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_time_chart.http_server_latency.id
    column   = 0
    row      = 2
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.stream_outcomes.id
    column   = 6
    row      = 2
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.feedback_queue_depth.id
    column   = 0
    row      = 5
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.feedback_export_outcomes.id
    column   = 6
    row      = 5
    width    = 6
    height   = 3
  }
}

# --- GenAI Overview Charts ---

resource "signalfx_single_value_chart" "kpi_genai_inference_p99" {
  name                = "GenAI Inference P99 (s)"
  color_by            = "Scale"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('gen_ai.client.inference.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='GenAI Inference P99')
  EOF
}

resource "signalfx_single_value_chart" "kpi_genai_ttft_p99" {
  name                = "GenAI TTFT P99 (s)"
  color_by            = "Scale"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('gen_ai.client.inference.time_to_first_token', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='GenAI TTFT P99')
  EOF
}

resource "signalfx_single_value_chart" "kpi_genai_input_tokens" {
  name                = "GenAI Input Tokens"
  color_by            = "Dimension"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('gen_ai.client.inference.usage.input_tokens', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Input Tokens')
  EOF
}

resource "signalfx_single_value_chart" "kpi_genai_output_tokens" {
  name                = "GenAI Output Tokens"
  color_by            = "Dimension"
  is_timestamp_hidden = true

  program_text = <<-EOF
    A = data('gen_ai.client.inference.usage.output_tokens', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Output Tokens')
  EOF
}

resource "signalfx_time_chart" "genai_inference_latency" {
  name      = "GenAI Inference & Turn Latency (P99)"
  plot_type = "LineChart"

  program_text = <<-EOF
    A = data('gen_ai.client.inference.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='Inference P99')
    B = data('ai_assistant.turn.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='Turn P99')
  EOF

  axis_left {
    label = "seconds"
  }
}

resource "signalfx_time_chart" "genai_ttft_latency" {
  name      = "GenAI Streaming Time to First Token (P99)"
  plot_type = "LineChart"

  program_text = <<-EOF
    A = data('gen_ai.client.inference.time_to_first_token', filter=filter('service.name', '${var.service_name}')).percentile(pct=99).publish(label='TTFT P99')
  EOF

  axis_left {
    label = "seconds"
  }
}

resource "signalfx_time_chart" "genai_token_usage" {
  name      = "GenAI Token Usage (Input vs Output)"
  plot_type = "AreaChart"

  program_text = <<-EOF
    A = data('gen_ai.client.inference.usage.input_tokens', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Input Tokens')
    B = data('gen_ai.client.inference.usage.output_tokens', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Output Tokens')
  EOF

  axis_left {
    label = "tokens"
  }
}

resource "signalfx_time_chart" "genai_context_pressure" {
  name      = "Context Budget Ratio (P95) & Truncations"
  plot_type = "LineChart"

  program_text = <<-EOF
    A = data('ai_assistant.context.budget_ratio', filter=filter('service.name', '${var.service_name}')).percentile(pct=95).publish(label='Context Budget Ratio P95')
    B = data('ai_assistant.context.truncated', filter=filter('service.name', '${var.service_name}')).sum().publish(label='Truncated Turns')
  EOF

  axis_left {
    label = "ratio / count"
  }
}

resource "signalfx_time_chart" "genai_tool_calls" {
  name      = "GenAI Tool Calls by Outcome"
  plot_type = "ColumnChart"

  program_text = <<-EOF
    A = data('ai_assistant.tool.calls', filter=filter('service.name', '${var.service_name}')).sum(by=['gen_ai.tool.name', 'outcome']).publish(label='Tool Calls')
  EOF

  axis_left {
    label = "calls"
  }
}

resource "signalfx_time_chart" "genai_tool_latency" {
  name      = "GenAI Tool Latency (P99)"
  plot_type = "LineChart"

  program_text = <<-EOF
    A = data('ai_assistant.tool.duration', filter=filter('service.name', '${var.service_name}')).percentile(pct=99, by=['gen_ai.tool.name']).publish(label='Tool P99 Latency')
  EOF

  axis_left {
    label = "seconds"
  }
}

resource "signalfx_dashboard" "genai" {
  name            = "${var.service_name} GenAI Overview"
  description     = "LLM inference, TTFT, token usage, context saturation, and tool reliability for ${var.service_name}"
  dashboard_group = signalfx_dashboard_group.service_genai.id

  chart {
    chart_id = signalfx_single_value_chart.kpi_genai_inference_p99.id
    column   = 0
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_single_value_chart.kpi_genai_ttft_p99.id
    column   = 3
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_single_value_chart.kpi_genai_input_tokens.id
    column   = 6
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_single_value_chart.kpi_genai_output_tokens.id
    column   = 9
    row      = 0
    width    = 3
    height   = 2
  }

  chart {
    chart_id = signalfx_time_chart.genai_inference_latency.id
    column   = 0
    row      = 2
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.genai_ttft_latency.id
    column   = 6
    row      = 2
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.genai_token_usage.id
    column   = 0
    row      = 5
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.genai_context_pressure.id
    column   = 6
    row      = 5
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.genai_tool_calls.id
    column   = 0
    row      = 8
    width    = 6
    height   = 3
  }

  chart {
    chart_id = signalfx_time_chart.genai_tool_latency.id
    column   = 6
    row      = 8
    width    = 6
    height   = 3
  }
}
