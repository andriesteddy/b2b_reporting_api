# Analytics API Platform

Config-driven analytics API over BigQuery for internal Mediahuis teams. An
admin points an "endpoint" at a BigQuery table/view and declares dimensions,
metrics, the date column, and filterable columns; consumers then call a generic
query API with an API key and get grouped/aggregated results — no
endpoint-specific code.

**Status: Phases 1–3 of the project brief are implemented** (foundations,
faceless API query pipeline, auth/keys/quotas). The admin portal (Phase 4),
user portal + generated docs (Phase 5), and hardening (Phase 6) are not built
yet. Endpoint/user/key management currently happens through the CLI.

## Layout

| Path | What it is |
|---|---|
| `app/main.py` | FastAPI app: `POST /api/v1/query/{slug}`, `/healthz`, error envelope, correlation ids |
| `app/query/pipeline.py` | The 13-step request pipeline from brief §6 |
| `app/query/builder.py` | Safe-by-construction SQL: parameterized values, config-only identifiers |
| `app/query/expressions.py` | Controlled expression language for calculated metrics (§2.2); `/` always emits `SAFE_DIVIDE` |
| `app/query/dates.py` | Date-range rules (§2.4/§3.2); bare-column predicates so pruning pushes through views |
| `app/query/validation.py` | Column/operator allowlisting, default+mandatory filter merging (§2.8/§2.9) |
| `app/query/executor.py` | BigQuery behind a small interface (fake-able in tests); 60s timeout + job cancel |
| `app/quotas.py` | Daily quotas + per-minute burst limit via Postgres upserts (§6a, no Redis) |
| `app/endpoints_admin.py` | Endpoint config CRUD with save-time validation + audit diffs (§2.5) |
| `app/source_checks.py` | Pruning check (§3.3), freshness probe (§3.4), schema drift (§3.5) — callable now, scheduled in Phase 4 |
| `app/auth/` | Key format `mh_live_<key id><secret>`, SHA-256 storage, grants (§2.3) |
| `app/cli.py` | Bootstrap/ops: `create-admin`, `create-key`, `grant`, `create-endpoint`, `publish`, `pruning-check` |
| `alembic/` | Schema migrations (brief §4 data model, incl. `quota_counters`/`rate_counters`) |

## Quick start (local)

```bash
pip install -e '.[dev]'
python -m alembic upgrade head                # uses APP_DATABASE_URL, default sqlite:///./local.db
python -m app.cli create-admin you@mediahuis.be
python -m app.cli create-endpoint --file examples/endpoint.example.json
python -m app.cli publish web-analytics       # runs the pruning check against BigQuery
python -m app.cli create-key you@mediahuis.be --label my-key   # full key printed ONCE
python -m app.cli grant <key_id> web-analytics
uvicorn app.main:app --reload
```

```bash
curl -s localhost:8000/api/v1/query/web-analytics \
  -H "Authorization: Bearer mh_live_..." -H "Content-Type: application/json" \
  -d '{"dimensions":["country"],"metrics":["sessions","pages_per_session"],
       "filters":[{"column":"country","operator":"in","value":["NL","BE"]}],
       "date_range":{"start":"2026-06-01","end":"2026-06-30"},
       "order_by":[{"column":"sessions","direction":"desc"}],"limit":1000}'
```

Run tests: `pytest` (69 tests; BigQuery is faked, DB is SQLite — production is
Postgres via the Cloud SQL Python Connector with IAM auth).

## Configuration

Settings come from env vars with prefix `APP_` (see `app/config.py`). The
brief's proposed defaults (§11.7) are encoded there:

- 200 GB dry-run bytes ceiling per request (25% of that for `no_date_column`
  endpoints and for everything on staging), overridable per endpoint and per grant
  (precedence per §6 step 10: endpoint override → grant override → platform default)
- 2,000 calls/day and 2 TB scanned/day per key; 60 calls/min burst
- default lookback 30 days, max span 366 days, default limit 1,000, max 10,000
- timezone `Europe/Amsterdam`, region `europe-west4`, BigQuery timeout 60s

For Cloud Run, set `APP_CLOUD_SQL_INSTANCE`, `APP_CLOUD_SQL_IAM_USER`,
`APP_CLOUD_SQL_DATABASE` instead of `APP_DATABASE_URL`. Pool is 5+2 per
instance — keep `max_instances × 7` under Postgres `max_connections`.

## Key design points (from the brief, all implemented)

- **Safety by construction (§2.2):** filter values are always BigQuery query
  parameters; identifiers only ever come from stored config and are
  regex-checked again at build time. Calculated metrics are parsed by a real
  tokenizer/parser (`+ - * /`, parens, `SAFE_DIVIDE`, `COALESCE`, `NULLIF`,
  `CASE WHEN`, comparisons) — validated at save time *and* re-validated at
  query build.
- **Views are the norm (§3):** the dry run is the single source of truth for
  cost; date predicates are bare-column comparisons; the publish-time pruning
  check dry-runs with/without a 7-day filter and stores a warning if bytes
  don't drop ≥10%; freshness comes from a probe, not view metadata; daily
  schema-drift check flips endpoints to `degraded` (consumers get a clean
  `endpoint_degraded` 409, never a raw BigQuery error).
- **Filters (§2.8/§2.9):** grant-level mandatory filters are always ANDed and
  never dropped; endpoint default filters apply only when the caller doesn't
  filter that column, and applied defaults are reported in `meta.applied_default_filters`.
- **Quotas without Redis (§6a):** atomic `ON CONFLICT` upserts on
  `(api_key_id, day)` and per-minute windows; rejected calls still count; the
  counter interface is isolated so Phase 6 can move it to Memorystore.
- **Error envelope (§6):** every error is
  `{"error":{"code","message","details"}}` with a correlation id echoed in
  `details` and in the `X-Correlation-Id` header; all required codes implemented.
- **Audit (§2.5):** every config change (endpoints, keys, grants, status) is
  recorded in `audit_logs` with a before/after diff.

## Open questions still pending (brief §11)

1. **SSO** (Mediahuis IdP vs Google Identity Platform) — blocks Phase 4/5 portals only.
2. **Frontend framework** for the portals (React vs server-rendered + HTMX/Alpine).
3. **BigQuery dataset region** — set `APP_REGION` to match before deploying (default `europe-west4`).
4. Expected call volume (Cloud Run max-instances / Cloud SQL sizing).
5. Personal data masking requirements in source views.
6. GitHub org for CI/CD (no workflow committed yet for this reason).
7. The §11.7 defaults are encoded in `app/config.py` — change there/via env if the proposals don't stick.
