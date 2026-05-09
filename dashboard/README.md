# Living Cost Dashboard

Streamlit app that reads from Supabase (anon, RLS-protected) and renders
inflation, housing, wages, and ARIMA forecasts. Deployed to Render's free
tier; the source-of-truth deployment config is [`render.yaml`](../render.yaml).

## Local development

```bash
# 1. Install dashboard deps in a fresh venv.
python -m venv .venv
. .venv/Scripts/activate         # Windows; use `source .venv/bin/activate` on macOS/Linux
pip install -r requirements-dashboard.txt

# 2. Point at your Supabase project. Both values come from
#    Supabase Dashboard → Project Settings → API.
#    The anon key is publishable — RLS in schema.sql is what protects writes.
export SUPABASE_URL="https://<project-ref>.supabase.co"
export SUPABASE_ANON_KEY="eyJ..."     # `anon` / `public`, NOT service_role

# 3. Run.
streamlit run dashboard/app.py
```

Streamlit opens at `http://localhost:8501`. The first load fetches every
table (a few hundred KB) and caches for an hour — see `db.CACHE_TTL_SECONDS`.

## Deploying to Render

One-time setup:

1. Push this repo to GitHub.
2. In Render: **New** → **Blueprint** → connect the repo. Render reads
   `render.yaml` and prompts for the two secret env vars.
3. Paste `SUPABASE_URL` and `SUPABASE_ANON_KEY` (same values as local).
4. Click **Apply**. First deploy takes ~3 min (pip install + cold start).

Subsequent deploys are automatic — every push to `main` triggers a rebuild.

### Free-tier behaviour to expect

- The dyno **sleeps after 15 minutes idle**. The next visitor pays a ~30 s
  cold start. That's fine for a portfolio dashboard but jarring if it's the
  user's first impression — pin the URL above the fold in the README.
- 750 hours/month is well above one always-warm dyno; the sleep behaviour is
  there to ration compute, not to enforce a ceiling.
- Logs are visible in Render's dashboard under the service → **Logs**.

## Architecture notes

```
ONS websites                          Render free-tier
     │                                       │
     ▼                                       ▼
S3 (raw)  ──►  Lambda transform  ──►  S3 (processed)
                                              │
                                              ▼
                                       Lambda load  ──►  Supabase Postgres
                                                              │  ▲
                                       Lambda forecast  ──────┘  │
                                                                 │
                                       Streamlit dashboard ──────┘
                                       (anon key, RLS public read)
```

The dashboard is the only consumer that doesn't run on AWS. We keep it on
Render because:

- AWS Amplify / App Runner would charge once we exceed their narrow free
  windows; Render's free Web Service is genuinely free (just sleepy).
- Lambda + API Gateway + S3 hosting could serve a static frontend for free,
  but Streamlit is server-rendered — that route would mean rewriting in
  React or Next.js for no real gain.

## Adding a new chart

1. Add a query helper to `db.py` if the table or filter is new.
2. Add a chart helper to `charts.py` only if the existing three shapes
   (single line, multi-series, forecast overlay) don't fit.
3. Add a tab or section to `app.py`.

Avoid putting fetch calls inside chart helpers — Streamlit's `@st.cache_data`
keys on argument hashes, so the helpers stay pure DataFrame → Figure.
