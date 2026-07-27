###############################################################################
# Provider & backend configuration
#
# This file is the entry point for `terraform init` / `terraform apply`.
# It pins the provider versions and declares which AWS region we deploy into.
###############################################################################

terraform {
  # Pinning the Terraform CLI version protects against breaking changes between
  # releases — keeps `terraform plan` output stable across machines.
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.56" # any 5.50.x – 5.99.x; bumps to 6.x require an explicit upgrade
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.2"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # NOTE: state is stored locally for now (terraform.tfstate, gitignored).
  # When the project is more mature, migrate to an S3 backend with DynamoDB
  # locking — but that means a second bucket and a paid DynamoDB table, so
  # we stay local while iterating to keep the project free.
}

# Account-id lookup — used to pin S3-trigger permissions to our own account
# (see "confused deputy" comments in lambda_transform.tf and lambda_load.tf).
data "aws_caller_identity" "current" {}

provider "aws" {
  region = var.aws_region

  # Tags applied to every taggable resource. Hugely useful for cost tracking
  # in the AWS Billing console: filter by Project=living-cost to see exactly
  # what this project costs (should be £0 within free tier).
  default_tags {
    tags = {
      Project     = "living-cost"
      Environment = var.environment
      ManagedBy   = "terraform"
      Repo        = "Living-Cost"
    }
  }
}

###############################################################################
# Outputs — printed after `terraform apply`. Useful for wiring CI/CD and
# debugging from the command line.
###############################################################################

output "raw_bucket_name" {
  description = "S3 bucket holding raw ONS files."
  value       = aws_s3_bucket.raw.id
}

output "ingest_lambda_name" {
  description = "Name of the ingestion Lambda function."
  value       = aws_lambda_function.ingest.function_name
}

output "ingest_lambda_arn" {
  description = "ARN of the ingestion Lambda — handy for invoking from the CLI."
  value       = aws_lambda_function.ingest.arn
}

output "ingest_schedule" {
  description = "EventBridge cron expression that triggers the ingestion Lambda."
  value       = aws_cloudwatch_event_rule.monthly_ingest.schedule_expression
}

output "transform_lambda_name" {
  description = "Name of the transform Lambda function."
  value       = aws_lambda_function.transform.function_name
}

output "transform_lambda_arn" {
  description = "ARN of the transform Lambda."
  value       = aws_lambda_function.transform.arn
}

output "load_lambda_name" {
  description = "Name of the Supabase loader Lambda."
  value       = aws_lambda_function.load.function_name
}

output "load_lambda_arn" {
  description = "ARN of the Supabase loader Lambda."
  value       = aws_lambda_function.load.arn
}
