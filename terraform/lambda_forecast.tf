###############################################################################
# Forecast Lambda — fits ARIMA models monthly, writes predictions to Supabase.
#
# Triggered by EventBridge (NOT by S3 events) — see eventbridge.tf for the
# loader's S3 trigger. The forecast runs the day after ingest+load so the
# model fits on the just-arrived month.
#
# This is the heaviest Lambda in the project: numpy + pandas + scipy +
# statsmodels totals ~250 MB unpruned. build_lambda.py's _prune_for_ml() trims
# tests/docs/dist-info to fit under the 250 MB unzipped Lambda limit. If we
# ever blow the limit, the migration path is a Lambda container image — see
# forecasting/README.md.
###############################################################################

# ---------------------------------------------------------------------------
# 1. Build step
# ---------------------------------------------------------------------------
resource "null_resource" "build_forecast" {
  triggers = {
    requirements_hash = filemd5("${path.module}/../requirements-forecast.txt")
    source_hash = sha256(join("", [
      for f in fileset("${path.module}/../forecasting", "**/*.py")
      : filemd5("${path.module}/../forecasting/${f}")
    ]))
    build_script_hash = filemd5("${path.module}/build_lambda.py")
  }

  provisioner "local-exec" {
    command = "python ${path.module}/build_lambda.py forecast"
  }
}

data "archive_file" "forecast_zip" {
  type        = "zip"
  source_dir  = "${path.module}/build/forecast"
  output_path = "${path.module}/build/forecast.zip"
  depends_on  = [null_resource.build_forecast]
}

# ---------------------------------------------------------------------------
# 1b. Upload zip to S3
#
# The forecast zip is ~67 MB — above the 50 MB direct-upload limit for
# Lambda's CreateFunction API. Uploading via S3 has no such limit (the
# unzipped 250 MB cap still applies, which _prune_for_ml() handles).
# ---------------------------------------------------------------------------
resource "aws_s3_object" "forecast_zip" {
  bucket = aws_s3_bucket.raw.id
  key    = "lambda-zips/forecast.zip"
  source = data.archive_file.forecast_zip.output_path
  etag   = data.archive_file.forecast_zip.output_md5

  # Lambda zips are internal build artefacts — no need for versioning or
  # public-access checks (the bucket already blocks all public access).
}

# ---------------------------------------------------------------------------
# 2. The Lambda
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "forecast" {
  function_name = "${var.project_name}-forecast-${var.environment}"
  description   = "Fits ARIMA models on Supabase observations and writes forecasts back."

  # S3-sourced deployment — required because the zip exceeds the 50 MB
  # direct-upload limit. source_code_hash still triggers an update whenever
  # the zip contents change, just as filename/source_code_hash would.
  s3_bucket        = aws_s3_bucket.raw.id
  s3_key           = aws_s3_object.forecast_zip.key
  source_code_hash = data.archive_file.forecast_zip.output_base64sha256

  role    = aws_iam_role.forecast.arn
  handler = "lambda_forecast.handler"
  runtime = "python3.12"

  timeout     = var.forecast_lambda_timeout_seconds
  memory_size = var.forecast_lambda_memory_mb

  environment {
    variables = {
      DB_URL_PARAM   = var.supabase_db_url_param
      HORIZON_MONTHS = tostring(var.forecast_horizon_months)
    }
  }

  depends_on = [aws_cloudwatch_log_group.forecast]
}

# ---------------------------------------------------------------------------
# 3. Log group
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "forecast" {
  name              = "/aws/lambda/${var.project_name}-forecast-${var.environment}"
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------------------
# 4. IAM
#
# No S3 needed — this Lambda only talks to Supabase. Permissions:
#   - GetParameter on the Supabase URL parameter (cold start)
#   - kms:Decrypt on the AWS-managed SSM key (SecureString needs this)
#   - Logs writes (scoped to this Lambda's log group)
# ---------------------------------------------------------------------------
resource "aws_iam_role" "forecast" {
  name               = "${var.project_name}-forecast-role-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "forecast_permissions" {
  statement {
    sid       = "ReadDBUrl"
    actions   = ["ssm:GetParameter"]
    resources = [data.aws_ssm_parameter.supabase_db_url.arn]
  }

  statement {
    sid       = "DecryptDBUrl"
    actions   = ["kms:Decrypt"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${var.aws_region}.amazonaws.com"]
    }
  }

  statement {
    sid = "WriteLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.forecast.arn}:*"]
  }
}

resource "aws_iam_role_policy" "forecast" {
  name   = "${var.project_name}-forecast-policy-${var.environment}"
  role   = aws_iam_role.forecast.id
  policy = data.aws_iam_policy_document.forecast_permissions.json
}

# ---------------------------------------------------------------------------
# 5. EventBridge schedule
#
# Default cron: 06:00 UTC on the 26th — one day after ingest_schedule_cron.
# We deliberately keep this on a separate rule (rather than chaining off the
# loader's S3 events) so refits happen exactly once per month, regardless of
# how many CSVs landed that day.
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_event_rule" "monthly_forecast" {
  name                = "${var.project_name}-forecast-monthly-${var.environment}"
  description         = "Triggers the forecast Lambda once per month, after ingest+load."
  schedule_expression = var.forecast_schedule_cron
  state               = "ENABLED"
}

resource "aws_cloudwatch_event_target" "monthly_forecast" {
  rule      = aws_cloudwatch_event_rule.monthly_forecast.name
  target_id = "forecast-lambda"
  arn       = aws_lambda_function.forecast.arn
  input     = "{}"
}

resource "aws_lambda_permission" "allow_eventbridge_forecast" {
  statement_id  = "AllowExecutionFromEventBridgeForecast"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.forecast.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.monthly_forecast.arn
}
