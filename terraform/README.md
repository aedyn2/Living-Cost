# Terraform — Living Cost infrastructure

All AWS resources for the ingestion pipeline are defined here. The dashboard
runs on Render (separate config) and Supabase Postgres is provisioned
through the Supabase dashboard, not Terraform.

## What gets created

| Resource | Purpose | Free tier? |
|---|---|---|
| S3 bucket (`living-cost-raw-…`) | Stores raw ONS files + metadata sidecars | 5 GB free, we use ~MB |
| Lambda function (`living-cost-ingest-…`) | Monthly ONS download → S3 | 1M req/mo free, we use ~12 |
| EventBridge rule | Triggers the Lambda monthly | 14M events/mo free, we use 1 |
| CloudWatch Log Group | Lambda execution logs (14-day retention) | 5 GB ingest free |
| IAM role + policy | Least-privilege permissions for the Lambda | Free |

**Estimated monthly cost: £0.00** (well within free tier).

## Prerequisites

1. **Terraform CLI** ≥ 1.6.0 — `terraform -version`
2. **AWS CLI** configured with credentials — `aws sts get-caller-identity` should succeed
3. **Python 3.12+** on PATH — used by `build_lambda.py` to package the Lambda zip

## First-time deploy

```bash
cd terraform
terraform init        # downloads providers, sets up state
terraform plan        # preview what will be created
terraform apply       # type 'yes' to confirm
```

After apply, the outputs print the bucket name and Lambda ARN. Save these —
the dashboard and CI/CD reference them.

## Verifying the deploy

Trigger the Lambda manually instead of waiting for the monthly schedule:

```bash
aws lambda invoke \
  --function-name $(terraform output -raw ingest_lambda_name) \
  --cli-binary-format raw-in-base64-out \
  --payload '{}' \
  response.json

cat response.json
```

Then check S3:

```bash
aws s3 ls s3://$(terraform output -raw raw_bucket_name)/raw/ --recursive
```

You should see one file per dataset under `raw/<id>/<year>/<month>/`.

## Updating the Lambda

Any change under `ingestion/*.py` or `requirements-lambda.txt` invalidates the
build hash → next `terraform apply` re-runs `build_lambda.py`, re-zips, and
deploys the new code. No manual zip uploads needed.

## Tearing down

```bash
terraform destroy
```

Note: the S3 bucket has `force_destroy = false`, so destroy will fail if the
bucket contains objects. This is intentional — it prevents accidental loss
of the historical raw data archive. To destroy anyway:

```bash
aws s3 rm s3://$(terraform output -raw raw_bucket_name) --recursive
terraform destroy
```

## State management

State is stored locally in `terraform.tfstate` (gitignored). For a portfolio
project this is fine. If you collaborate or run from CI later, migrate to an
S3 backend with DynamoDB locking — but the locking table is paid (small
monthly cost), so we keep state local for now.

## Cost monitoring

Add a billing alarm to be safe:

```bash
aws cloudwatch put-metric-alarm \
  --alarm-name living-cost-billing-alarm \
  --metric-name EstimatedCharges \
  --namespace AWS/Billing \
  --statistic Maximum \
  --period 21600 \
  --threshold 1.00 \
  --comparison-operator GreaterThanThreshold \
  --dimensions Name=Currency,Value=USD \
  --evaluation-periods 1
```

This pages you the moment estimated charges exceed $1.00 — a tripwire, not a budget.
