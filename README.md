# Analytics API Platform

Config-driven analytics API over BigQuery for internal Mediahuis teams. An
admin points an "endpoint" at a BigQuery table/view and declares dimensions,
metrics, the date column, and filterable columns; consumers then call a generic
query API with an API key and get grouped/aggregated results — no
endpoint-specific code.

**Status: Phases 1–5 of the project brief are implemented** (foundations,
faceless API query pipeline, auth/keys/quotas, admin portal, user portal with
generated docs and a try-it playground). Hardening (Phase 6) is not built yet.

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
| `app/source_checks.py` | Pruning check (§3.3), freshness probe (§3.4), schema drift (§3.5) |
| `app/admin/` | Admin portal (Phase 4): JSON API, server-rendered UI, scheduled jobs |
| `app/portal/` | User portal (Phase 5): endpoint catalogue, generated docs, self-service keys, try-it playground |
| `app/webauth.py` | Browser auth shared by both portals: pluggable identity provider, signed sessions, CSRF |
| `app/templating.py` | Jinja setup, filters and flash/redirect helpers shared by both portals |
| `app/auth/` | Key format `mh_live_<key id><secret>`, SHA-256 storage, grants (§2.3) |
| `app/deps.py` | Shared dependencies (the process-wide BigQuery client) |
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
uvicorn app.main:app --reload    # /admin for operators, /portal for consumers
```

```bash
curl -s localhost:8000/api/v1/query/web-analytics \
  -H "Authorization: Bearer mh_live_..." -H "Content-Type: application/json" \
  -d '{"dimensions":["country"],"metrics":["sessions","pages_per_session"],
       "filters":[{"column":"country","operator":"in","value":["NL","BE"]}],
       "date_range":{"start":"2026-06-01","end":"2026-06-30"},
       "order_by":[{"column":"sessions","direction":"desc"}],"limit":1000}'
```

Run tests: `pytest` (137 tests; BigQuery is faked, DB is SQLite — production is
Postgres via the Cloud SQL Python Connector with IAM auth).

## Admin portal

`/admin` is the operator surface for everything that used to be CLI-only:
endpoint config with save-time validation, publishing (which re-runs the
pruning check first), API keys and their one-time secrets, endpoint grants with
mandatory filters, per-key quota overrides, usage and the audit log. The CLI
still works and writes the same audit entries.

Two surfaces over one set of service functions:

| Surface | Path | Notes |
|---|---|---|
| JSON API | `/admin/api/...` | The whole contract; a React frontend would consume exactly this |
| HTML UI | `/admin/...` | Jinja2 + a little vanilla JS, no build step |
| Scheduled jobs | `POST /admin/tasks/daily`, `/admin/tasks/weekly` | Cloud Scheduler targets |

**Operator auth** is pluggable (`app/admin/auth.py`) because the SSO decision
(§11.1) is still open. `APP_ADMIN_AUTH_PROVIDER` selects:

- `dev` — a local sign-in form; refuses to load unless `APP_ENVIRONMENT=dev`.
- `header` — trusts a proxy-verified email header. This is the Cloud Run + IAP
  shape (`X-Goog-Authenticated-User-Email`), and is only sound because the
  service is unreachable except through the load balancer.
- `oidc` — placeholder that raises; the code flow lands once the IdP is chosen.

Everything downstream only sees an `AdminPrincipal`, so swapping the provider is
a one-file change. Sessions are signed cookies (HMAC-SHA256, no session table);
`APP_ADMIN_SESSION_SECRET` is required outside dev. Mutating form posts carry a
per-session CSRF token, and the admin role is re-checked on every request rather
than baked into the cookie.

**The three source checks are now scheduled** (§3.3–3.5), which was the last
Phase 4 gap. Point Cloud Scheduler at:

```
daily   0 4 * * *  POST /admin/tasks/daily    # schema drift + freshness + counter cleanup
weekly  0 5 * * 1  POST /admin/tasks/weekly   # pruning re-check
```

Production shape is Cloud Scheduler with an OIDC token and the service
restricted to that service account; `APP_SCHEDULER_TOKEN` is the shared-secret
fallback (a signed-in admin can also trigger either job by hand). Each sweep is
defensive per endpoint — one unreachable source is collected as a failure and
does not stop the rest.

## User portal

`/portal` is the consumer-facing half: sign in, see the endpoints your keys can
reach, read the documentation, try a query, manage your own keys. Same shape as
the admin portal — server-rendered HTML plus the identical contract as JSON at
`/portal/api`.

**Docs are generated from endpoint config, never written by hand**
(`app/portal/docs.py`). The dimension/metric/filter tables, the allowed
operators, the date rules, the limits and the worked example all come from the
same `endpoint_columns` rows the query pipeline validates against, so an
endpoint cannot drift from its documentation. Calculated metrics show their
expression rather than an opaque name. A test asserts the generated example
request is one the API actually accepts.

Docs are rendered *for a specific grant*, so a reader sees the mandatory filters
attached to their key (which is what explains narrower-than-expected results)
and their own scan ceiling and row cap.

**The try-it playground** (`/portal/try/{slug}`) calls the ordinary `run_query`
pipeline with one of the caller's own keys — not a reimplementation. Grants,
default and mandatory filters, quotas, the dry-run ceiling and the sandbox caps
all apply; the call is logged and charged like any other. The key's secret is
never involved: the portal already knows who is signed in, and the key row is
what the pipeline needs. A sandbox key is preferred when the user has one, so
exploring cannot burn a production key's daily quota.

**Self-service keys**: a user can issue and revoke their own keys (up to 10
active) and the plaintext is shown exactly once. Issuing a key cannot widen
access — a new key carries no grants, and only an admin can add them. Every
portal read is scoped by user id in the query itself, and an endpoint the caller
has no grant on returns the same 404 as one that does not exist, so the portal
never confirms what it will not show.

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

1. **SSO** (Mediahuis IdP vs Google Identity Platform) — both portals ship behind
   one provider interface (`app/webauth.py`) so this is no longer blocking;
   answering it means implementing `OidcProvider` (or standardising on IAP) and
   deleting `dev`.
2. **Frontend framework** for the portals — both took the reversible option
   (server-rendered, no build step) with the full contract behind `/admin/api`
   and `/portal/api`, so a React answer replaces the two `views.py` modules and
   their templates, and nothing else.
3. **BigQuery dataset region** — set `APP_REGION` to match before deploying (default `europe-west4`).
4. Expected call volume (Cloud Run max-instances / Cloud SQL sizing).
5. Personal data masking requirements in source views.
6. GitHub org for CI/CD (no workflow committed yet for this reason).
7. The §11.7 defaults are encoded in `app/config.py` — change there/via env if the proposals don't stick.
