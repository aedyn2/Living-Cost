# Loader — S3 → Supabase Postgres

This Lambda reads each new `processed/<dataset>/<yyyy>/<mm>/data.csv.gz` file
in the raw bucket and upserts it into the matching Supabase table.

## One-time setup

### 1. Create the Supabase project (free tier)

1. Go to <https://supabase.com> → New project → pick the EU region (closest to AWS `eu-west-2`).
2. Save the database password somewhere secure when the wizard prompts you.
3. Open the SQL Editor and run `schema.sql` (this file's neighbour) once.
   It's idempotent, so re-running on a re-deploy is safe.

### 2. Build the connection URL

Two URLs Supabase exposes:

| URL | When to use |
|-----|-------------|
| **Transaction pooler** (port `6543`) | Lambda — short-lived connections |
| Direct (port `5432`) | Long-running services, migrations |

Get the transaction-pooler URL from Supabase Dashboard → Project Settings →
Database → "Connection pooling" → mode = **Transaction**. It looks like:

```
postgresql://postgres.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:6543/postgres
```

> URL-encode the password if it contains `@`, `:`, `/`, `#`, `?`, `&`, `=`, or `%`.

### 3. Store the URL in AWS SSM Parameter Store

We use SSM Parameter Store SecureString instead of AWS Secrets Manager because
**Parameter Store is free** (10,000 standard parameters at no charge); Secrets
Manager bills $0.40/secret/month and would break the zero-cost constraint.

```bash
aws ssm put-parameter \
  --name "/living-cost/supabase/db-url" \
  --type SecureString \
  --value "postgresql://postgres.PROJECT:PASSWORD@aws-0-REGION.pooler.supabase.com:6543/postgres" \
  --description "Supabase transaction-pooler connection URL for the loader Lambda" \
  --region eu-west-2
```

Verify it's there (the value is decrypted only with `--with-decryption`):

```bash
aws ssm get-parameter --name "/living-cost/supabase/db-url" --region eu-west-2
```

The Lambda's IAM role (created by Terraform) is granted `ssm:GetParameter`
*only* for this exact parameter ARN — no wildcard access.

### 4. Deploy

```bash
cd ../terraform
terraform apply
```

The first deploy creates the loader Lambda and wires its S3 trigger to fire
on every `processed/*` upload.

## Verification

After ingest + transform have run at least once:

```bash
aws lambda invoke \
  --function-name $(cd ../terraform && terraform output -raw load_lambda_name) \
  --cli-binary-format raw-in-base64-out \
  --payload "$(cat <<'JSON'
{ "bucket": "REPLACE_WITH_BUCKET_NAME", "key": "processed/cpi/2024/03/data.csv.gz" }
JSON
)" \
  response.json && cat response.json
```

Then confirm rows landed in Supabase:

```sql
SELECT count(*) FROM cpi_observations;
SELECT * FROM cpi_observations ORDER BY date DESC LIMIT 10;
```

## Idempotency

Re-running the loader on the same processed file is a no-op for unchanged rows
and an in-place revision for changed ones (ON CONFLICT DO UPDATE). ONS does
sometimes republish months with corrections — the upsert pattern handles that
cleanly without manual intervention.

## Schema changes

Adding a column to a transformer's output:
1. Add the column to `schema.sql`.
2. Run the new `CREATE/ALTER` in the Supabase SQL Editor.
3. Redeploy — the Lambda builds INSERT statements dynamically from the CSV header,
   so the new column is picked up automatically. No loader code change needed.
