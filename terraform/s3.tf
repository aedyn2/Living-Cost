###############################################################################
# Raw data bucket
#
# Stores ONS files exactly as downloaded — the immutable source of truth for
# the rest of the pipeline. Transformers read from here; if a transformer bug
# corrupts processed data, we can re-run from the raw bytes here.
###############################################################################

# Bucket names are globally unique across all of AWS, so a random suffix
# avoids "BucketAlreadyExists" errors when other people fork this project.
resource "random_id" "bucket_suffix" {
  byte_length = 4
}

resource "aws_s3_bucket" "raw" {
  bucket = "${var.project_name}-raw-${var.environment}-${random_id.bucket_suffix.hex}"

  # `force_destroy = false` (the default) means `terraform destroy` will REFUSE
  # to delete the bucket if it contains objects. That's a feature: it stops
  # us from losing historical raw data with a fat-fingered destroy.
  force_destroy = false
}

# ---------------------------------------------------------------------------
# Block all public access — defense in depth.
# Even if a future bucket policy or ACL accidentally grants public read,
# this account-level block overrides it. Always set on data buckets.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket_public_access_block" "raw" {
  bucket                  = aws_s3_bucket.raw.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# ---------------------------------------------------------------------------
# Server-side encryption with S3-managed keys (SSE-S3).
# Free, no key management overhead. Upgrade to SSE-KMS only if compliance
# requires customer-managed keys.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket_server_side_encryption_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# ---------------------------------------------------------------------------
# Versioning: cheap insurance.
# If the ingestion Lambda ever overwrites a raw file (e.g. a hotfix re-run on
# the same month), versioning lets us recover the original. S3 charges only
# for the storage of old versions — at our scale (a few MB per month) this
# adds maybe £0.001/month and never approaches the 5 GB free tier.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket_versioning" "raw" {
  bucket = aws_s3_bucket.raw.id

  versioning_configuration {
    status = "Enabled"
  }
}

# ---------------------------------------------------------------------------
# Lifecycle: clean up old non-current versions after 90 days.
# Without this, every overwrite accumulates indefinitely. 90 days gives plenty
# of time to detect and recover from a bad ingestion run.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket_lifecycle_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"

    # filter {} with no children = applies to every object in the bucket.
    # Required syntax in aws provider 5.x — older versions allowed an
    # implicit empty filter.
    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 90
    }

    # Abort multipart uploads that get stuck — these accrue charges silently
    # if left unattended. Lambda PUTs are single-part so this rarely fires,
    # but it's a free safety net.
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # The lifecycle rule references versioning, so wait for it to be applied.
  depends_on = [aws_s3_bucket_versioning.raw]
}

# ---------------------------------------------------------------------------
# Bucket → Lambda notifications
#
# AWS only allows ONE aws_s3_bucket_notification per bucket — adding a second
# resource silently replaces the first. So both Lambdas (transform on raw/,
# load on processed/) live in this single resource as separate filter blocks.
#
# We do not filter out .meta.json sidecars at this layer — each Lambda skips
# them in code. The trade-off is ~8 extra no-op invocations per month, which
# is invisible against the 1 M/mo Lambda free tier.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket_notification" "raw" {
  bucket = aws_s3_bucket.raw.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.transform.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "raw/"
  }

  lambda_function {
    lambda_function_arn = aws_lambda_function.load.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "processed/"
  }

  # The bucket cannot deliver to a Lambda that hasn't granted it permission yet.
  # Both permissions are defined in their respective lambda_*.tf files.
  depends_on = [
    aws_lambda_permission.allow_s3_invoke_transform,
    aws_lambda_permission.allow_s3_invoke_load,
  ]
}
