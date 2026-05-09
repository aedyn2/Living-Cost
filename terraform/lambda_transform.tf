###############################################################################
# Transform Lambda — triggered by S3 ObjectCreated events on the raw bucket.
#
# Mirrors the structure of lambda.tf (build → zip → function → IAM → log group)
# with three differences:
#   1. Source comes from transformation/, including the transformers/ subpackage.
#   2. More memory (pandas) and a longer timeout.
#   3. Trigger is an S3 event notification, not EventBridge.
###############################################################################

# ---------------------------------------------------------------------------
# 1. Build step
# ---------------------------------------------------------------------------
resource "null_resource" "build_transform" {
  triggers = {
    requirements_hash = filemd5("${path.module}/../requirements-transform.txt")

    # Hash all .py files under transformation/, including the transformers/
    # subdirectory. Using "**/*.py" ensures a change in cpi.py invalidates
    # the build even though it's nested.
    source_hash = sha256(join("", [
      for f in fileset("${path.module}/../transformation", "**/*.py")
      : filemd5("${path.module}/../transformation/${f}")
    ]))

    build_script_hash = filemd5("${path.module}/build_lambda.py")
  }

  provisioner "local-exec" {
    command = "python ${path.module}/build_lambda.py transform"
  }
}

# ---------------------------------------------------------------------------
# 2. Zip the build directory
# ---------------------------------------------------------------------------
data "archive_file" "transform_zip" {
  type        = "zip"
  source_dir  = "${path.module}/build/transform"
  output_path = "${path.module}/build/transform.zip"
  depends_on  = [null_resource.build_transform]
}

# ---------------------------------------------------------------------------
# 3. The Lambda function
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "transform" {
  function_name = "${var.project_name}-transform-${var.environment}"
  description   = "Reads raw ONS files from S3, transforms to tidy CSV.gz, writes to processed/."

  filename         = data.archive_file.transform_zip.output_path
  source_code_hash = data.archive_file.transform_zip.output_base64sha256

  role    = aws_iam_role.transform.arn
  handler = "lambda_transform.handler"
  runtime = "python3.12"

  timeout     = var.transform_lambda_timeout_seconds
  memory_size = var.transform_lambda_memory_mb

  environment {
    variables = {
      # Stash the bucket name even though we read it from the event payload —
      # convenient for local replay/testing where you might pass just the key.
      RAW_BUCKET = aws_s3_bucket.raw.id
    }
  }

  depends_on = [aws_cloudwatch_log_group.transform]
}

# ---------------------------------------------------------------------------
# 4. CloudWatch log group with explicit retention (same reason as ingest)
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "transform" {
  name              = "/aws/lambda/${var.project_name}-transform-${var.environment}"
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------------------
# 5. IAM
#
# Permissions:
#   - GetObject on raw/* (read the file we were told about)
#   - PutObject on processed/* (write the tidy output + sidecar)
#   - logs:CreateLogStream + PutLogEvents on the transform log group
#
# Notably NOT granted:
#   - PutObject on raw/*  → transformers must never write back to raw
#   - GetObject on processed/* → transformers don't read their own outputs
# ---------------------------------------------------------------------------
resource "aws_iam_role" "transform" {
  name               = "${var.project_name}-transform-role-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "transform_permissions" {
  statement {
    sid       = "ReadRawData"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.raw.arn}/raw/*"]
  }

  statement {
    sid       = "WriteProcessedData"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.raw.arn}/processed/*"]
  }

  statement {
    sid = "WriteLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.transform.arn}:*"]
  }
}

resource "aws_iam_role_policy" "transform" {
  name   = "${var.project_name}-transform-policy-${var.environment}"
  role   = aws_iam_role.transform.id
  policy = data.aws_iam_policy_document.transform_permissions.json
}

# ---------------------------------------------------------------------------
# 6. S3 → Lambda trigger permission
#
# The aws_s3_bucket_notification resource itself lives in s3.tf because that
# resource is shared between the transform and load Lambdas — only one
# notification config per bucket is allowed. This permission is per-Lambda
# and stays here next to the function definition.
# ---------------------------------------------------------------------------
resource "aws_lambda_permission" "allow_s3_invoke_transform" {
  statement_id  = "AllowExecutionFromS3"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.transform.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.raw.arn

  # source_account guards against the "confused deputy" problem — only buckets
  # in our own AWS account can invoke this Lambda via S3.
  source_account = data.aws_caller_identity.current.account_id
}
