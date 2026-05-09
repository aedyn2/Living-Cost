# Living Cost

[![CI](https://github.com/aedyn2/Living-Cost/actions/workflows/ci.yml/badge.svg)](https://github.com/aedyn2/Living-Cost/actions/workflows/ci.yml)
[![Terraform](https://github.com/aedyn2/Living-Cost/actions/workflows/terraform.yml/badge.svg)](https://github.com/aedyn2/Living-Cost/actions/workflows/terraform.yml)

End-to-end UK Cost of Living data pipeline and dashboard. Pulls monthly
ONS data into S3, transforms it into clean Postgres rows on Supabase,
fits ARIMA forecasts, and renders everything in a Streamlit dashboard
on Render. Runs entirely within free tiers.

## Architecture

```
ONS websites
     │  (monthly, EventBridge cron)
     ▼
ingest Lambda  ──►  S3 raw/<id>/<yyyy>/<mm>/...
                         │  (S3 event)
                         ▼
                  transform Lambda  ──►  S3 processed/<id>/<yyyy>/<mm>/data.csv.gz
                                              │  (S3 event)
                                              ▼
                                       loader Lambda  ──►  Supabase Postgres
                                                                │
                                       forecast Lambda  ────────┤  (monthly cron)
                                       (ARIMA, statsmodels)     │
                                                                ▼
                                                        Streamlit dashboard
                                                        (Render free tier)
```

Every component is owned by code: AWS infra by Terraform (`terraform/`),
Render by `render.yaml`, Supabase schema by `loading/schema.sql`.

## Repo layout

| Path | What lives there |
| --- | --- |
| `ingestion/` | Lambda that downloads ONS files into S3. |
| `transformation/` | Lambda + per-dataset transformers (CPI, HPI, wages). |
| `loading/` | Lambda that upserts processed CSVs into Supabase + the schema. |
| `forecasting/` | ARIMA forecaster + Lambda that writes predictions back to Supabase. |
| `dashboard/` | Streamlit app deployed to Render. |
| `terraform/` | All AWS infra (S3, Lambda, IAM, EventBridge, log groups). |
| `tests/` | pytest suite — 85 tests covering every Lambda + the dashboard. |
| `.github/workflows/` | CI: lint, tests, Terraform validate. |

Per-component READMEs live in each directory. Start with
[`terraform/README.md`](terraform/README.md) for deployment.

## Local development

```bash
# 1. Clone + create a venv (Python 3.12 to match Lambda + Render).
python -m venv .venv
. .venv/Scripts/activate    # Windows; `source .venv/bin/activate` on macOS/Linux

# 2. Install everything (each Lambda has its own requirements file; for
#    development we install the union).
pip install ruff pytest pytest-mock moto[s3] boto3
pip install -r requirements-ingest.txt
pip install -r requirements-transform.txt
pip install -r requirements-load.txt
pip install -r requirements-forecast.txt
pip install -r requirements-dashboard.txt

# 3. Lint + run the full test suite.
ruff check .
pytest -v
```

The full suite runs in ~40 s. Nothing in tests hits real AWS or Supabase —
moto mocks S3, MagicMock stands in for pg8000 and PostgREST.

## CI/CD

Two workflows gate every PR:

- **CI** ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) —
  ruff + pytest on every PR and push to `main`. Skipped for doc-only or
  Terraform-only changes.
- **Terraform** ([`.github/workflows/terraform.yml`](.github/workflows/terraform.yml)) —
  `terraform fmt -check` + `validate` on Terraform changes. Does NOT plan
  or apply: AWS auth from CI is left as a future task once the project
  has a second contributor (see [`terraform/README.md`](terraform/README.md)).

Dependabot ([`.github/dependabot.yml`](.github/dependabot.yml)) opens
weekly PRs for pip / Terraform providers / GitHub Actions versions.

`terraform apply` is run **manually from the maintainer's machine** —
deliberate for a single-dev portfolio project. Render auto-deploys the
dashboard on every push to `main`.

## Status

All seven build phases done:

1. Ingestion Lambda + S3 partitioning ✅
2. Terraform (S3, IAM, Lambda, EventBridge, log retention) ✅
3. Per-dataset transformers (CPI / HPI / wages) ✅
4. Supabase schema + loader Lambda with idempotent upserts ✅
5. ARIMA forecaster + monthly forecast Lambda ✅
6. Streamlit dashboard on Render ✅
7. CI/CD (ruff, pytest, Terraform validate, Dependabot) ✅
