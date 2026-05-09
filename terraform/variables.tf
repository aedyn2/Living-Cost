###############################################################################
# Input variables
#
# Override these by either:
#   1. Creating a terraform.tfvars file (gitignored — see .gitignore)
#   2. Passing -var on the CLI: `terraform apply -var="aws_region=eu-west-1"`
#   3. Setting TF_VAR_<name> environment variables (used by GitHub Actions)
###############################################################################

variable "aws_region" {
  description = "AWS region to deploy into. London is closest to ONS data origin."
  type        = string
  default     = "eu-west-2"
}

variable "environment" {
  description = "Deployment environment — used in resource names and tags."
  type        = string
  default     = "prod"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "project_name" {
  description = "Short project slug used as a name prefix for AWS resources."
  type        = string
  default     = "living-cost"
}

variable "ingest_schedule_cron" {
  description = <<-EOT
    EventBridge cron expression for the monthly ingestion run.

    Default: 06:00 UTC on the 25th of every month. ONS publishes the headline
    CPI release around the 17th-20th of each month and the UK House Price Index
    around the 3rd Wednesday — running on the 25th gives every dataset time
    to settle before we pull it.

    Format reference (note: AWS cron has 6 fields and uses ? not * for either
    day-of-month or day-of-week): cron(Minutes Hours Day-of-month Month Day-of-week Year)
  EOT
  type        = string
  default     = "cron(0 6 25 * ? *)"
}

variable "lambda_timeout_seconds" {
  description = "Lambda timeout. ONS files are small; 5 minutes is generous for retries."
  type        = number
  default     = 300
}

variable "lambda_memory_mb" {
  description = <<-EOT
    Ingest Lambda memory in MB. Free tier covers 400,000 GB-seconds/month — at
    256 MB and ~30s runtime, one monthly run uses ~7.5 GB-seconds. Effectively zero cost.
  EOT
  type        = number
  default     = 256
}

variable "transform_lambda_memory_mb" {
  description = <<-EOT
    Transform Lambda memory in MB. Pandas + numpy benefit from headroom —
    1 GB keeps mm23 parsing comfortable. At ~10s runtime and 4 invocations/month
    that's 40 GB-seconds, still 0.01% of the free tier.
  EOT
  type        = number
  default     = 1024
}

variable "transform_lambda_timeout_seconds" {
  description = "Transform Lambda timeout. Even mm23 parses in <30s; 2 minutes is generous."
  type        = number
  default     = 120
}

variable "supabase_db_url_param" {
  description = <<-EOT
    SSM Parameter Store name holding the Supabase connection URL (SecureString).
    The parameter must exist BEFORE `terraform apply` — Terraform only references
    it, never creates it. See loading/README.md for the one-time setup command.
  EOT
  type        = string
  default     = "/living-cost/supabase/db-url"
}

variable "load_lambda_memory_mb" {
  description = "Loader Lambda memory. Tiny workload (CSV → upsert), 256 MB is plenty."
  type        = number
  default     = 256
}

variable "load_lambda_timeout_seconds" {
  description = "Loader Lambda timeout. Even 10 k-row upserts complete well under a minute."
  type        = number
  default     = 120
}

variable "forecast_lambda_memory_mb" {
  description = <<-EOT
    Forecast Lambda memory in MB. Statsmodels ARIMA fitting is CPU-bound and
    Lambda allocates CPU proportional to memory — 1 GB roughly halves cold-start
    fit time vs 512 MB. We forecast a handful of series once a month so the
    extra GB-seconds are inconsequential against the free tier.
  EOT
  type        = number
  default     = 1024
}

variable "forecast_lambda_timeout_seconds" {
  description = "Forecast Lambda timeout. AIC grid search across 3 series typically finishes in ~30s; 5 minutes leaves headroom."
  type        = number
  default     = 300
}

variable "forecast_schedule_cron" {
  description = <<-EOT
    EventBridge cron for the monthly forecast run. Default: 06:00 UTC on the 26th
    — one day after ingest_schedule_cron, ensuring the loader has finished writing
    the latest month before we fit a model on it.
  EOT
  type        = string
  default     = "cron(0 6 26 * ? *)"
}

variable "forecast_horizon_months" {
  description = "How many months ahead the ARIMA model forecasts each series."
  type        = number
  default     = 6
}

variable "log_retention_days" {
  description = <<-EOT
    CloudWatch Logs retention. Without an explicit value, AWS defaults to
    "Never expire" — over time this WILL exceed the 5 GB free tier and you'll
    start paying for log storage. Always set this.
  EOT
  type        = number
  default     = 14
}
