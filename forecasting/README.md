# Forecast Lambda

Monthly ARIMA forecaster for the Living Cost pipeline. Reads observations
from Supabase, fits a model per series, writes predictions back into the
`forecasts` table that the dashboard reads from.

## What it does

On a monthly EventBridge schedule (06:00 UTC on the 26th, one day after
ingest+load), the Lambda:

1. Reads the Supabase connection URL from SSM Parameter Store.
2. For each entry in `SERIES_TO_FORECAST` (in `lambda_forecast.py`):
   - Pulls the full history from the relevant `*_observations` table.
   - Fits an ARIMA(p,d,q) by AIC grid search (see `models/arima_model.py`).
   - Generates a 6-month-ahead forecast with 95% confidence bounds.
   - UPSERTs each step into `forecasts` (PK keeps re-runs idempotent).
3. Returns a JSON summary (succeeded / skipped / errored counts).

A failure on one series is logged and skipped — the rest still run.

## Why ARIMA, why grid search

ARIMA covers the dominant dynamics in the series we care about — trended
levels (HPI, wages) and roughly-stationary rates (CPI 12-month change) —
without requiring exogenous regressors or external libraries. AIC grid
search picks (p, d, q) per series, so the trend-vs-stationary mismatch
fixes itself.

We considered:

- **Prophet** — adds a 250 MB+ dependency (cmdstanpy + Stan binary) that
  blows the Lambda zip cap on its own. Useful if we add holiday effects
  or external regressors, not before.
- **pmdarima (`auto_arima`)** — does the same grid search we do, plus
  ~20 MB and a brittle Cython runtime. Re-evaluate when we want SARIMA.
- **scikit-learn timeseries** — sklearn doesn't ship a real ARIMA;
  using it would mean writing our own, badly.

## Lambda size constraint

The full `numpy + pandas + scipy + statsmodels` stack is right at the
**250 MB unzipped limit** for Lambda zip packages. `terraform/build_lambda.py`
prunes test trees, type stubs, docs, and `.dist-info` directories during
the build; the warning at 240 MB in that script is the canary for when
we need to migrate.

If we exceed the limit (likely candidates: adding scikit-learn, prophet,
or pmdarima), the migration is **Lambda container images**:

- 10 GB image limit instead of 250 MB zip.
- Same Python handler, same IAM, same EventBridge trigger.
- Replace `aws_lambda_function.filename` with `image_uri` and add an
  ECR repo + Dockerfile. Estimate: ~1 hour of Terraform work.

## Local testing

```bash
# Run the unit tests (no DB / AWS required — everything mocked):
pytest tests/test_arima_model.py -v

# Smoke-test the model on a synthetic series:
python -c "
import numpy as np, pandas as pd
from forecasting.models.arima_model import forecast_series
idx = pd.date_range('2018-01-01', periods=72, freq='MS')
y = pd.Series(np.cumsum(np.random.normal(0.1, 0.5, 72)), index=idx)
print(forecast_series(y, horizon_months=6).forecast)
"
```

## Deployment

Owned by Terraform — `terraform/lambda_forecast.tf` builds the zip,
creates the Lambda, IAM role, log group, and EventBridge rule.

```bash
cd terraform
terraform apply -target=aws_lambda_function.forecast
```

Manual invoke (useful right after deployment to populate the table):

```bash
aws lambda invoke \
  --function-name living-cost-forecast-prod \
  --payload '{"horizon_months": 12}' \
  --cli-binary-format raw-in-base64-out \
  /tmp/out.json && cat /tmp/out.json
```
