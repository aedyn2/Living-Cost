###############################################################################
# EventBridge schedule → invokes the ingestion Lambda monthly
#
# We use the classic EventBridge "rule + target" pattern (aws_cloudwatch_event_*)
# rather than the newer EventBridge Scheduler (aws_scheduler_schedule). Reasons:
#
#   - Both are free at our scale (we use 12 events/year vs 14M/month free tier).
#   - The classic API has been stable for years and is what most AWS docs and
#     tutorials use — easier to debug from the AWS console.
#   - Scheduler has some nice features (timezone support, one-off schedules)
#     but we don't need them here.
###############################################################################

resource "aws_cloudwatch_event_rule" "monthly_ingest" {
  name                = "${var.project_name}-ingest-monthly-${var.environment}"
  description         = "Triggers the ONS ingestion Lambda once per month."
  schedule_expression = var.ingest_schedule_cron

  # `state = "ENABLED"` is the default but we set it explicitly so disabling
  # the rule (e.g. during incident response) is a one-line tfvars change.
  state = "ENABLED"
}

# The "target" is what the rule invokes when it fires. One rule can have
# multiple targets, but here we only need the ingestion Lambda.
resource "aws_cloudwatch_event_target" "monthly_ingest" {
  rule      = aws_cloudwatch_event_rule.monthly_ingest.name
  target_id = "ingest-lambda"
  arn       = aws_lambda_function.ingest.arn

  # input = "{}" sends an empty JSON event to the Lambda. Our handler ignores
  # the event payload anyway — it always processes every dataset in SOURCES.
  input = "{}"
}

# ---------------------------------------------------------------------------
# Permission for EventBridge to invoke the Lambda.
#
# This is a Lambda resource policy — it lives ON the Lambda, granting other
# AWS services permission to call it. Without this, the EventBridge target
# above will fire but the Lambda will reject the invocation.
# ---------------------------------------------------------------------------
resource "aws_lambda_permission" "allow_eventbridge" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.ingest.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.monthly_ingest.arn
}
