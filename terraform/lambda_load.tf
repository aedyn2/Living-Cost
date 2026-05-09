###############################################################################
# Loader Lambda — triggered by S3 ObjectCreated on processed/*
#
# Reads each new processed/*.csv.gz, upserts into Supabase Postgres.
# The actual S3 → Lambda subscription lives in s3.tf (single notification
# resource, multiple subscribers).
###############################################################################

# ---------------------------------------------------------------------------
# 1. Build step
# ---------------------------------------------------------------------------
resource "null_resource" "build_load" {
  triggers = {
    requirements_hash = filemd5("${path.module}/../requirements-load.txt")
    source_hash = sha256(join("", [
      for f in fileset("${path.module}/../loading", "**/*.py")
      : filemd5("${path.module}/../loading/${f}")
    ]))
    build_script_hash = filemd5("${path.module}/build_lambda.py")
  }

  provisioner "local-exec" {
    command = "python ${path.module}/build_lambda.py load"
  }
}

data "archive_file" "load_zip" {
  type        = "zip"
  source_dir  = "${path.module}/build/load"
  output_path = "${path.module}/build/load.zip"
  depends_on  = [null_resource.build_load]
}

# ---------------------------------------------------------------------------
# 2. SSM parameter lookup
#
# We don't manage the parameter itself in Terraform — its value (the Supabase
# URL with the password) would land in tfstate. Instead the user creates it
# manually with `aws ssm put-parameter`; Terraform just resolves its ARN here
# so we can scope the IAM policy to the exact resource.
# ---------------------------------------------------------------------------
data "aws_ssm_parameter" "supabase_db_url" {
  name            = var.supabase_db_url_param
  with_decryption = false  # we only need the ARN; the Lambda decrypts at runtime
}

# ---------------------------------------------------------------------------
# 3. The Lambda
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "load" {
  function_name = "${var.project_name}-load-${var.environment}"
  description   = "Upserts processed CSV.gz files into Supabase Postgres."

  filename         = data.archive_file.load_zip.output_path
  source_code_hash = data.archive_file.load_zip.output_base64sha256

  role    = aws_iam_role.load.arn
  handler = "lambda_load.handler"
  runtime = "python3.12"

  timeout     = var.load_lambda_timeout_seconds
  memory_size = var.load_lambda_memory_mb

  environment {
    variables = {
      DB_URL_PARAM      = var.supabase_db_url_param
      INSERT_BATCH_SIZE = "500"
    }
  }

  depends_on = [aws_cloudwatch_log_group.load]
}

# ---------------------------------------------------------------------------
# 4. Log group
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "load" {
  name              = "/aws/lambda/${var.project_name}-load-${var.environment}"
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------------------
# 5. IAM
#
# Permissions:
#   - GetObject on processed/* (read the file we were told about)
#   - GetParameter on the Supabase URL parameter (read at cold start)
#   - kms:Decrypt on the AWS-managed SSM key (SecureString needs this)
#   - Logs writes (scoped to this Lambda's log group only)
# ---------------------------------------------------------------------------
resource "aws_iam_role" "load" {
  name               = "${var.project_name}-load-role-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "load_permissions" {
  statement {
    sid       = "ReadProcessedData"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.raw.arn}/processed/*"]
  }

  # Scoped to the EXACT parameter ARN — no wildcard, no /*
  statement {
    sid       = "ReadDBUrl"
    actions   = ["ssm:GetParameter"]
    resources = [data.aws_ssm_parameter.supabase_db_url.arn]
  }

  # SecureString parameters are encrypted with the AWS-managed alias/aws/ssm
  # KMS key by default. Decryption requires kms:Decrypt; we scope it via a
  # condition to the SSM service in our own region — broader than ideal but
  # the AWS-managed key's resource policy already restricts who can use it.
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
    resources = ["${aws_cloudwatch_log_group.load.arn}:*"]
  }
}

resource "aws_iam_role_policy" "load" {
  name   = "${var.project_name}-load-policy-${var.environment}"
  role   = aws_iam_role.load.id
  policy = data.aws_iam_policy_document.load_permissions.json
}

# ---------------------------------------------------------------------------
# 6. S3 invoke permission (the matching subscription is in s3.tf)
# ---------------------------------------------------------------------------
resource "aws_lambda_permission" "allow_s3_invoke_load" {
  statement_id   = "AllowExecutionFromS3"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.load.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.raw.arn
  source_account = data.aws_caller_identity.current.account_id
}
