###############################################################################
# Ingestion Lambda function + supporting resources
#
# Resources in this file:
#   1. null_resource that runs build_lambda.py to install deps + stage source
#   2. archive_file that zips the staged build directory
#   3. aws_lambda_function — the function itself
#   4. CloudWatch Log Group with explicit retention (don't skip this!)
#   5. IAM role + policy with least privilege (S3 PutObject + Logs only)
###############################################################################

# ---------------------------------------------------------------------------
# 1. Build step: install runtime deps and stage source files.
#
# The `triggers` block re-runs the build whenever source code or the deps
# manifest changes. We hash source file *contents*, not just file lists, so
# a one-byte change in lambda_ingest.py invalidates the cache.
# ---------------------------------------------------------------------------
resource "null_resource" "build_ingest" {
  triggers = {
    requirements_hash = filemd5("${path.module}/../requirements-ingest.txt")
    source_hash = sha256(join("", [
      for f in fileset("${path.module}/../ingestion", "*.py")
      : filemd5("${path.module}/../ingestion/${f}")
    ]))
    build_script_hash = filemd5("${path.module}/build_lambda.py")
  }

  provisioner "local-exec" {
    # `python` should resolve on PATH on Windows / Linux / macOS. The build
    # script takes a function name to know which requirements file to use
    # and which source directory to copy.
    command = "python ${path.module}/build_lambda.py ingest"
  }
}

# ---------------------------------------------------------------------------
# 2. Zip the staged build directory.
#
# `archive_file` is a data source, not a resource — it re-evaluates on every
# `terraform plan`. The depends_on ensures null_resource.build_ingest has run
# before we try to zip the directory it produces.
# ---------------------------------------------------------------------------
data "archive_file" "ingest_zip" {
  type        = "zip"
  source_dir  = "${path.module}/build/ingest"
  output_path = "${path.module}/build/ingest.zip"

  depends_on = [null_resource.build_ingest]
}

# ---------------------------------------------------------------------------
# 3. The Lambda function.
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "ingest" {
  function_name = "${var.project_name}-ingest-${var.environment}"
  description   = "Monthly ONS data ingestion → raw S3 bucket."

  filename         = data.archive_file.ingest_zip.output_path
  source_code_hash = data.archive_file.ingest_zip.output_base64sha256

  role    = aws_iam_role.ingest.arn
  handler = "lambda_ingest.handler" # <module>.<function>
  runtime = "python3.12"

  timeout     = var.lambda_timeout_seconds
  memory_size = var.lambda_memory_mb

  environment {
    variables = {
      RAW_BUCKET   = aws_s3_bucket.raw.id
      HTTP_TIMEOUT = "60"
    }
  }

  # Ensure the log group exists before the Lambda runs — otherwise Lambda
  # auto-creates one with infinite retention, defeating our retention setting.
  depends_on = [aws_cloudwatch_log_group.ingest]
}

# ---------------------------------------------------------------------------
# 4. CloudWatch log group.
#
# Lambda writes to /aws/lambda/<function-name> by convention. Pre-creating
# the group lets us own its retention policy. Without this, the auto-created
# group has retention "Never expire" and slowly leaks over the 5 GB free tier.
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/aws/lambda/${var.project_name}-ingest-${var.environment}"
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------------------
# 5. IAM — Lambda execution role with the *minimum* permissions needed.
#
# Two policies attached:
#   a. AssumeRole trust policy: only Lambda service can use this role.
#   b. Inline policy: PutObject on raw/* (NOT the whole bucket) + log writes.
#
# Avoid attaching managed policies like AWSLambdaBasicExecutionRole — those
# grant logs:* on all log groups in the account. Inline policies scoped to
# specific ARNs are the right pattern for portfolio-grade IAM.
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ingest" {
  name               = "${var.project_name}-ingest-role-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "ingest_permissions" {
  # Allow writing raw files + their .meta.json sidecars under raw/ prefix only.
  statement {
    sid     = "WriteRawData"
    actions = ["s3:PutObject"]
    resources = [
      "${aws_s3_bucket.raw.arn}/raw/*",
    ]
  }

  # Allow the Lambda to create log streams in its own log group + write events.
  # Scoped to this Lambda's specific log group — not logs:* like the AWS
  # managed policy would grant.
  statement {
    sid = "WriteLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.ingest.arn}:*"]
  }
}

resource "aws_iam_role_policy" "ingest" {
  name   = "${var.project_name}-ingest-policy-${var.environment}"
  role   = aws_iam_role.ingest.id
  policy = data.aws_iam_policy_document.ingest_permissions.json
}
