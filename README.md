# Fraud Rule Engine

A service that ingests **categorized transaction events**, evaluates each one against a set of
configurable **fraud rules**, stores the transaction together with every rule that fired, and
exposes the results through a REST API.

Built with **Python 3.12, FastAPI, SQLAlchemy 2, Alembic and PostgreSQL**, and shipped with the
operational pieces a real deployment needs: a load-balancing gateway, horizontal scaling,
Prometheus metrics and alerts, Grafana dashboards, OpenTelemetry tracing into Jaeger, a load
test, and a chaos script that injects production failures.

---

## Contents

- [Quick start](#quick-start)
- [API](#api)
- [Fraud rules](#fraud-rules)
- [Observability: logs, metrics, traces, alerts](#observability-logs-metrics-traces-alerts)
- [Tracing a failed call](#tracing-a-failed-call)
- [Failure handling](#failure-handling)
- [Load and chaos testing](#load-and-chaos-testing)
- [Capacity and scaling](#capacity-and-scaling)
- [Configuration](#configuration)
- [Local development and tests](#local-development-and-tests)
- [Architecture](#architecture)
- [Limitations](#limitations)

---

## Quick start

Requirements: Docker with Compose v2, about 6 CPUs and 6 GB of RAM for the full stack.

```bash
docker compose up --build -d     # or: make up
```

This starts the stack below. Each API container applies database migrations on start-up
(serialised by a Postgres advisory lock, so replicas can start together).

| URL | What |
| --- | --- |
| <http://localhost:8000/docs> | API (through the nginx gateway) and Swagger UI |
| <http://localhost:3000> | Grafana: the "Fraud Rule Engine" dashboard (anonymous viewer; admin / `admin`) |
| <http://localhost:16686> | Jaeger: distributed traces |
| <http://localhost:9090> | Prometheus: metrics, alert rules and their state |

If a port is taken, override it, e.g. `API_PORT=8080 POSTGRES_PORT=55432 docker compose up -d`.
Keep the same overrides on every later `docker compose` command, otherwise Compose sees a
changed configuration and recreates the database container.

Stop with `docker compose down` (add `-v` to also delete the data volumes).

### Running the image on its own

The `Dockerfile` builds a standalone, non-root runtime image (Gunicorn managing Uvicorn workers):

```bash
docker build -t fraud-rule-engine .
docker run --rm -p 8000:8000 \
  -e DATABASE_URL=postgresql+psycopg://user:password@db-host:5432/fraud \
  fraud-rule-engine
```

Set `RUN_MIGRATIONS=false` if migrations run as a separate deployment step, and
`WEB_CONCURRENCY=<n>` for the number of worker processes.

### Try it

```bash
# A normal transaction
curl -s -X POST localhost:8000/api/v1/transactions \
  -H 'Content-Type: application/json' \
  -d '{
        "transaction_id": "txn_1001",
        "account_id": "acc_42",
        "amount": "120.50",
        "currency": "ZAR",
        "merchant_name": "Checkers",
        "merchant_category": "groceries",
        "channel": "pos",
        "country": "ZA",
        "occurred_at": "2026-11-30T20:00:00+02:00"
      }'

# 20 minutes later, same account, large crypto purchase from another country
curl -s -X POST localhost:8000/api/v1/transactions \
  -H 'Content-Type: application/json' \
  -d '{
        "transaction_id": "txn_1002",
        "account_id": "acc_42",
        "amount": "15000",
        "currency": "ZAR",
        "merchant_name": "BitXchange",
        "merchant_category": "crypto",
        "channel": "online",
        "country": "GB",
        "occurred_at": "2026-11-30T18:20:00Z"
      }'
```

The second call returns `201 Created` with `risk_score: 100`, `risk_level: "high"` and three
flags (`geo_velocity`, `high_amount`, `high_risk_category`), each with a human-readable reason.

```bash
curl -s 'localhost:8000/api/v1/transactions?is_flagged=true&account_id=acc_42'
curl -s  localhost:8000/api/v1/transactions/txn_1002
curl -s  localhost:8000/api/v1/rules
```

---

## API

All endpoints are documented with request and response schemas at `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/transactions` | Ingest one event, evaluate it, store the result |
| `POST` | `/api/v1/transactions/batch` | Ingest up to 100 events; per-item outcome |
| `GET` | `/api/v1/transactions` | Search stored transactions (filters, cursor pagination) |
| `GET` | `/api/v1/transactions/{transaction_id}` | One transaction and its fraud flags |
| `GET` | `/api/v1/rules` | The active rules and their parameters |
| `GET` | `/health/live` | Liveness: the process is serving |
| `GET` | `/health/ready` | Readiness: the database is reachable (`503` otherwise) |
| `GET` | `/metrics` | Prometheus metrics (all worker processes aggregated) |

### Ingesting a transaction

| Field | Type | Notes |
| --- | --- | --- |
| `transaction_id` | string (1–64) | Upstream id; the idempotency key |
| `account_id` | string (1–64) | |
| `amount` | decimal > 0, max 2 dp | Send as a string to avoid float rounding |
| `currency` | ISO 4217 code | Upper-cased |
| `merchant_name` | string (1–255) | |
| `merchant_category` | string | Normalised to snake_case: `"Gift Cards"` becomes `gift_cards` |
| `channel` | `pos` \| `online` \| `atm` \| `transfer` | |
| `country` | ISO 3166-1 alpha-2 | Upper-cased |
| `occurred_at` | ISO 8601 datetime **with offset** | Stored in UTC; at most 5 minutes in the future |

Text fields reject control characters (for example NUL bytes) with a `422`.

| Status | Meaning | Client action |
| --- | --- | --- |
| `201` | Evaluated and stored | |
| `200` | Identical event already processed; the stored result is returned | None: safe replay |
| `409` | `transaction_id` already used for a *different* event | Fix the producer |
| `422` | Validation failed; the body lists each invalid field | Fix the payload |
| `413` | Body larger than `MAX_REQUEST_BODY_BYTES` (1 MiB) | |
| `503` | Temporary: database unavailable, timed out, or the account is locked by a burst. Has `Retry-After` | Retry with backoff; nothing was stored |

Because ingestion is idempotent, **retrying any request is always safe**: a retry of a request
that did succeed returns `200` with the stored result.

The batch endpoint returns `200` with one `{transaction_id, outcome, transaction, detail}` per
item (`outcome` is `created`, `duplicate` or `conflict`). Items are committed one by one, so a
`503` part-way through leaves the earlier items stored; retrying the whole batch is safe.

### Searching transactions

Optional filters, combined with AND: `account_id`, `is_flagged`, `risk_level`,
`merchant_category`, `rule_name` (transactions flagged by that rule), `occurred_from` /
`occurred_to` (inclusive ISO 8601). `limit` is 1–200 (default 50).

Results are newest first and use **keyset (cursor) pagination**: the response is
`{"items": [...], "next_cursor": "..."}`; pass `cursor=<next_cursor>` to get the next page.
`next_cursor` is `null` on the last page. Unlike offset pagination, page cost stays constant
however deep you page, and rows inserted meanwhile don't shift pages.

---

## Fraud rules

Each rule looks at one signal and, when triggered, contributes a fixed score. A transaction's
`risk_score` is the sum of the triggered rules' scores, capped at 100. Any triggered rule marks
the transaction as `is_flagged`.

| Rule | Triggers when | Severity | Score |
| --- | --- | --- | --- |
| `high_amount` | `amount` ≥ the threshold for its currency (`HIGH_AMOUNT_CURRENCY_THRESHOLDS`, else `HIGH_AMOUNT_THRESHOLD` = 10 000) | high | 40 |
| `high_risk_category` | `merchant_category` is in `HIGH_RISK_CATEGORIES` | medium | 25 |
| `high_risk_country` | `country` is in `HIGH_RISK_COUNTRIES` | high | 35 |
| `velocity` | More than `VELOCITY_MAX_TRANSACTIONS` (5) on the account within `VELOCITY_WINDOW_MINUTES` (10), including this one | medium | 30 |
| `geo_velocity` | The account's previous transaction was in a different country less than `GEO_VELOCITY_WINDOW_MINUTES` (60) earlier ("impossible travel") | high | 40 |
| `amount_deviation` | `amount` is more than `AMOUNT_DEVIATION_MULTIPLIER` (5×) the account's average for the same category and currency over `AMOUNT_DEVIATION_LOOKBACK_DAYS` (30), given at least `AMOUNT_DEVIATION_MIN_HISTORY` (5) prior transactions | medium | 25 |

Risk levels: `none` (0), `low` (1–29), `medium` (30–59), `high` (60+), set by
`RISK_MEDIUM_THRESHOLD` and `RISK_HIGH_THRESHOLD`.

The stateful rules measure their windows from the event's own `occurred_at`, so a late event is
judged against the history around when it happened. Events for the same account are evaluated
**one at a time** (a per-account Postgres advisory lock), so a burst of concurrent card-testing
attempts cannot slip under the velocity limit by being evaluated in parallel.

**Rule failures.** If a rule has a bug and raises, it is logged, counted
(`fraud_rule_errors_total`), recorded on the trace, alerted on (`FraudRuleFailing`), and skipped:
the transaction is still scored by the other rules (fail-open for rule logic). Database errors
are different: they abort the request with a retryable `503` and nothing is stored, because an
evaluation built on a failed history query would be silently wrong.

### Adding a rule

1. Subclass `FraudRule` in `app/rules/builtin.py`: set `name`, `description`, `severity` and
   `score`, implement `evaluate(event, history)`, and expose tunables via `parameters`.
2. Register it in `build_rule_engine` (`app/rules/engine.py`) and add settings to
   `app/core/config.py`.
3. Add unit tests in `tests/unit/test_rules.py`. Rules depend only on the `TransactionHistory`
   protocol, so they are tested with the in-memory `FakeHistory`.

---

## Observability: logs, metrics, traces, alerts

**Logs.** Every line is JSON on stdout with `request_id`, `trace_id` and `span_id`. Successful
requests are not access-logged by default (`ACCESS_LOG_ENABLED`) to keep volume manageable at
high throughput; every `4xx` is logged at WARNING and every `5xx` at ERROR with the exception.
SQL parameters (account ids, amounts) are never written to logs or spans. The gateway writes its
own JSON access log with the same request id and the upstream replica and timing.

**Correlation.** The gateway assigns an `X-Request-ID` (or forwards a well-formed one from the
client). Every response carries `X-Request-ID` and `X-Trace-ID`, and every `5xx` body includes
`request_id` and `trace_id`, so one id from a client's error report finds the gateway log line,
the API log lines and the full trace.

**Metrics** (`/metrics`, scraped from every replica through Docker DNS service discovery):

| Metric | What it shows |
| --- | --- |
| `http_requests_total`, `http_request_duration_seconds`, `http_requests_in_progress` | Traffic, errors and latency per route template |
| `fraud_transactions_processed_total{outcome,risk_level}` | Ingest outcomes and the risk mix |
| `fraud_transaction_processing_seconds` | End-to-end ingest cost |
| `fraud_account_lock_wait_seconds` | Contention on hot accounts |
| `fraud_rule_triggered_total`, `fraud_rule_errors_total`, `fraud_rule_duration_seconds` | Per-rule hit rate, failures and cost |
| `db_errors_total{kind}` | `pool_timeout`, `statement_timeout`, `lock_timeout`, `contention`, `unavailable` |
| `db_pool_connections_checked_out` / `_capacity` | Connection-pool saturation |

Postgres itself is scraped through `postgres-exporter`. The Grafana dashboard puts all of this on
one screen: request rate by status, latency percentiles, ingest throughput, flag rate, rule
hits and failures, lock waits, pool saturation, DB errors by kind, and Postgres connections.

**Traces.** The app uses FastAPI's native OpenTelemetry support plus spans for the service
(`transaction.process`), the rule engine (`fraud_rules.evaluate`, with the score, risk level and
any failed rules as attributes) and every SQL statement. Spans go to an OpenTelemetry Collector
that **tail-samples**: it keeps every trace with an error, a `4xx`/`5xx`, a duration over
500 ms or a high-risk verdict, and 10% of the rest. Jaeger stores them, bounded to 20 000 traces
in memory.

**Alerts** (`docker/prometheus/alerts.yml`, visible at <http://localhost:9090/alerts>):

| Alert | Severity | Fires when |
| --- | --- | --- |
| `ApiInstanceDown` | critical | A replica fails scraping for 30s |
| `High5xxRate` | critical | More than 1% of requests are `5xx` for 1m |
| `DatabaseErrors` | critical | DB errors above 0.1/s for 1m |
| `PostgresDown` | critical | postgres-exporter can't reach Postgres for 15s |
| `FraudRuleFailing` | critical | Any rule raising for 1m (fraud coverage is degraded) |
| `IngestLatencyHigh` | warning | Single-event ingest p99 over 500 ms for 2m |
| `DatabasePoolSaturated` | warning | Pools over 90% checked out for 1m |
| `HotAccountLockContention` | warning | Lock-wait p99 over 100 ms for 2m (likely an attack on an account) |
| `FlaggedRateAnomaly` | warning | Over 50% of new transactions flagged for 5m (an attack, or a bad rule change) |
| `PostgresConnectionsNearLimit` | warning | Over 80% of `max_connections` for 2m |

There is no Alertmanager in the Compose stack; in production, route these to your pager.

---

## Tracing a failed call

Every error response tells you where to look:

```json
{"detail": "Service temporarily unavailable, retry later",
 "request_id": "64eb92e3...", "trace_id": "feb5a0d6..."}
```

1. **Logs:** `docker compose logs api gateway | grep 64eb92e3` shows the gateway line (which
   replica, how long) and the API's ERROR line with the exception and `db_error_kind`.
2. **Trace:** open `http://localhost:16686/trace/feb5a0d6...`. The span tree shows exactly which
   step failed: for example the `fraud_rules.evaluate` span, then the `amount_deviation` history
   query span carrying the database exception, then the 503.
3. **Trend:** Grafana shows whether it is one request or a pattern (DB errors by kind, `5xx`
   rate, which replica).

A real example from this project's load testing: a batch request returned `500`. Its trace showed
a Postgres restart killing a history query *inside a rule*; the rule engine had treated that as a
rule bug and carried on, so the following insert failed. That is how the "database errors are
not rule errors" behaviour above came about. The same request now gets a retryable `503`.

---

## Failure handling

| Failure | Behaviour |
| --- | --- |
| Postgres down or restarting | Fast `503` + `Retry-After: 1` (connect timeout 5s, pool checkout timeout 5s); pooled connections are pre-pinged and replaced; recovers automatically within seconds |
| Slow or stalled Postgres | `statement_timeout` (5s) and `lock_timeout` (1s) bound every query; the gateway's 15s read timeout bounds the rest |
| Hot account (card-testing burst) | Events for that account queue on its lock; past 1s they get `503` instead of holding a connection, so one account can't starve the pool for everyone else |
| API replica dies | The gateway fails over on connection errors (including `POST`, which is safe because writes are idempotent) and drops the replica from DNS within 5s |
| Worker process crashes | Gunicorn respawns it; the other workers keep serving |
| Overload | Each worker sheds load with `503` beyond `LIMIT_CONCURRENCY` in-flight requests, rather than queueing without limit and timing everything out |
| Bug in one rule | Rule skipped, transaction still scored, alert fires (see [Fraud rules](#fraud-rules)) |
| Duplicate or replayed events | `200` with the stored result; same id, different payload: `409` |
| Concurrent duplicates | Serialised by the account lock; the unique constraint is the final guard |
| Oversized or malformed input | `413` / `422`, never a `500` |
| Deploy / scale-down | Graceful shutdown: in-flight requests complete (25s) before the worker exits |

---

## Load and chaos testing

The Locust load test (`loadtest/locustfile.py`) runs inside Compose against the gateway and
mixes realistic traffic:

- **Payment producers** (most users): single events, batches of 25, deliberate duplicates and
  conflicting replays, and invalid payloads.
- **Card-testing attackers:** bursts on a few hot accounts, hopping countries, which drive the
  velocity and geo-velocity rules and the per-account lock.
- **Fraud analysts:** lookups, flagged-transaction browsing with cursors, and account history.

Clients retry `503` with backoff, honouring `Retry-After`, as a real producer should.

```bash
make up
make load                                          # 200 users for 3 minutes (defaults)
LOAD_USERS=400 LOAD_DURATION=10m make load         # heavier, longer
```

Reports (HTML and CSV) are written to `loadtest/reports/`. The run exits non-zero if the failure
ratio exceeds `SLO_MAX_FAIL_RATIO` or p99 exceeds `SLO_P99_MS`, so it can gate a pipeline.

**Chaos.** `scripts/chaos.sh` injects failures into the running stack. Run it while load is
applied and watch Grafana, Jaeger and the alerts:

```bash
scripts/chaos.sh db-freeze 15     # Postgres stalls: connections hang rather than fail
scripts/chaos.sh db-outage 20     # Postgres down: connections refused
scripts/chaos.sh db-restart       # crash-restart / failover
scripts/chaos.sh kill-worker      # SIGKILL one worker process
scripts/chaos.sh kill-replica     # SIGKILL one API container (node loss), then reschedule it
make chaos                        # all of the above in sequence, about 4 minutes
```

### Results

Measured on one machine (Docker Desktop on a laptop, 3 API replicas × 2 workers × 1.5 CPUs,
200 concurrent users), 5 minutes of load with the full chaos scenario running:

| Event | What happened |
| --- | --- |
| Steady state | About 320 req/s averaged over the run including the outages (single and batch, roughly 650 events/s); p50 180 ms; no errors other than hot-account `503`s (a handful per 10s) |
| DB frozen for 15s | 164 requests caught in the freeze timed out at the gateway (`504`); everything else continued; normal again immediately after |
| Worker killed | No client-visible errors |
| Replica killed | 53 `502`s in the first seconds (requests already in flight on the dead node); about 400 connection failures transparently retried on the other replicas |
| DB down for 20s | About 2 550 fast `503`s with `Retry-After`; recovered within 5s of Postgres returning |
| DB restarted | About 320 `503`s over a few seconds, then recovered |
| Overall | 95 382 requests, 3.3% failed, **zero `500`s**, nothing stored twice or half-stored |

Alerts that fired during the run: `DatabaseErrors`, `IngestLatencyHigh`,
`HotAccountLockContention`, and `FlaggedRateAnomaly` (the attack traffic makes the load test's
flag rate abnormal on purpose). `ApiInstanceDown` and `PostgresDown` did not fire because each
outage was shorter than the alert's `for` window, which is the intended trade-off against noise.

The chaos testing found and fixed three real defects: the DB-error-in-rule `500`; nginx
reusing keep-alive connections the app had just closed (sporadic `502`s); and nginx counting
read timeouts during a DB stall as replica failures, which ejected every healthy replica and
turned a 15-second database stall into 6 500 `502`s.

---

## Capacity and scaling

The API tier is **CPU-bound** (JSON, validation and rule evaluation in Python). Postgres was at
about 1.2 CPUs at peak, with fewer than 10 active backends.

| Replicas (× 2 workers × 1.5 CPU) | Requests/s | Events/s | Single-event p50 | p99 |
| --- | --- | --- | --- | --- |
| 2 | 236 | ~450 | 470 ms | 1.2 s |
| 3 | 395 | ~800 | 160 ms | ~0.8 s |

Same 200-user load. Throughput scales with API replicas until the database becomes the limit.

**To scale:**

- Add replicas: `API_REPLICAS=6 docker compose up -d`. The gateway discovers them through DNS,
  and so does Prometheus.
- Prefer the batch endpoint for high-volume producers: one call of 25 events saves 24 HTTP
  round trips, which matters for producers far from the service. Server-side cost per event is
  about the same, since each event is still evaluated and committed on its own.
- **Connection budget:** replicas × `WEB_CONCURRENCY` × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) must
  stay below Postgres `max_connections` (300 here). The default 3 × 2 × 20 = 120 fits; 4 × 4 × 20
  = 320 does not. Beyond that, put PgBouncer in session mode in front of Postgres, or shrink the
  pools.
- **Database limits** come next: one primary takes every write. Then the options are read
  replicas for the analyst queries, partitioning `transactions` by month, and moving velocity
  counters to Redis.

---

## Configuration

All settings are environment variables (or `.env` for local runs; see `.env.example`).
Collection values are JSON, e.g. `HIGH_RISK_CATEGORIES='["gambling","crypto"]'`. Configuration
is validated at start-up: an inverted threshold pair, an unknown rule in `DISABLED_RULES`, or a
lock timeout not below the statement timeout stops the service from starting.

| Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://fraud:fraud@localhost:5432/fraud` | SQLAlchemy URL |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `10` / `10` | Per worker process |
| `DB_POOL_TIMEOUT_SECONDS` | `5` | Waiting for a pooled connection, then `503` |
| `DB_CONNECT_TIMEOUT_SECONDS` | `5` | |
| `DB_STATEMENT_TIMEOUT_MS` / `DB_LOCK_TIMEOUT_MS` | `5000` / `1000` | Server-side bounds on every query and lock wait |
| `WEB_CONCURRENCY` | min(CPUs, 4) | Worker processes per container |
| `LIMIT_CONCURRENCY` | `256` | Per-worker in-flight limit before shedding with `503` |
| `MAX_REQUEST_BODY_BYTES` | `1048576` | |
| `LOG_LEVEL` / `ACCESS_LOG_ENABLED` | `INFO` / `true` (`false` in Compose) | |
| `OTEL_ENABLED` / `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SAMPLE_RATIO` | `false` / `http://localhost:4318` / `1.0` | Tracing (enabled in Compose) |
| `RUN_MIGRATIONS` | `true` | Container only |
| `DISABLED_RULES` | `[]` | Rule names to switch off |
| `HIGH_AMOUNT_THRESHOLD` / `HIGH_AMOUNT_CURRENCY_THRESHOLDS` | `10000` / `{}` | e.g. `{"USD":"1000","JPY":"150000"}` |
| `HIGH_RISK_CATEGORIES` | `["gambling","crypto","gift_cards","money_transfer"]` | |
| `HIGH_RISK_COUNTRIES` | `["KP","IR","SY","CU"]` | |
| `VELOCITY_MAX_TRANSACTIONS` / `VELOCITY_WINDOW_MINUTES` | `5` / `10` | |
| `GEO_VELOCITY_WINDOW_MINUTES` | `60` | |
| `AMOUNT_DEVIATION_MULTIPLIER` / `_LOOKBACK_DAYS` / `_MIN_HISTORY` | `5` / `30` / `5` | |
| `RISK_MEDIUM_THRESHOLD` / `RISK_HIGH_THRESHOLD` | `30` / `60` | |

Compose-level knobs: `API_REPLICAS` (3), `API_WORKERS` (2), `API_CPUS` (1.5), and the
`*_PORT` variables.

---

## Local development and tests

Requirements: Python 3.12+.

```bash
make install                      # .venv with runtime + dev dependencies
docker compose up -d db           # PostgreSQL on localhost:5432
cp .env.example .env
make migrate
make run                          # uvicorn with auto-reload on http://localhost:8000
make check                        # ruff, mypy (strict) and the tests
```

The suite has 100 tests:

- **Unit:** each rule's boundaries, score aggregation, fail-open versus DB-error propagation,
  validation and normalisation, settings validation.
- **Integration (HTTP end to end):** ingestion, batch, idempotency and conflicts, stateful rules,
  filters and cursor pagination, health and metrics, `503` mapping for every DB failure kind,
  traceable `500`s, `413`, and trace structure (span names and parents, `trace_id` in logs).
- **PostgreSQL only:** concurrency (a 12-thread burst on one account flags exactly the right
  events; 8 racing duplicates create exactly one row), real `lock_timeout` and
  `statement_timeout` behaviour, and a check that migrations match the ORM models exactly.

```bash
make test                         # in-memory SQLite, no services needed
make test-docker                  # against PostgreSQL in Docker, with real migrations
```

The test database is wiped by the suite: never point `TEST_DATABASE_URL` at data you care about.
Warnings are treated as errors.

---

## Architecture

```
client ─▶ nginx gateway ─▶ api × N (Gunicorn ─▶ Uvicorn workers ─▶ FastAPI) ─▶ PostgreSQL
              │ least_conn, DNS discovery,         │ JSON logs → stdout
              │ failover, request ids              │ /metrics ◀── Prometheus ─▶ Grafana
              │                                    └ OTLP ─▶ OTel Collector (tail sampling) ─▶ Jaeger
```

```
app/
├── main.py              # App factory: settings, logging, tracing, DB engine, routers
├── workers.py           # Uvicorn worker config for Gunicorn (load shedding, graceful shutdown)
├── api/                 # HTTP layer: v1 routes, health/metrics, DB-error → 503 mapping, DI
├── services.py          # TransactionService: lock account → dedupe → evaluate → persist
├── rules/               # Domain types, the rules, and the RuleEngine
├── repositories.py      # SQLAlchemy queries; implements TransactionHistory for the rules
├── models.py, schemas.py
├── db/                  # Engine (timeouts, pool metrics, no SQL params in errors), sessions
└── core/                # Settings, JSON logging, metrics, tracing, request middleware
alembic/                 # Migrations (indexes created CONCURRENTLY; runs under an advisory lock)
docker/                  # gateway, Prometheus + alerts, Grafana, OTel Collector, Jaeger configs
loadtest/                # Locust scenarios
scripts/chaos.sh         # Failure injection
```

Ingest flow:

1. Pydantic validates and normalises the payload.
2. A cheap lookup by `transaction_id` answers retries immediately, without queueing on the
   account lock.
3. The account's advisory lock is taken, and the duplicate check is repeated (a concurrent
   request may have committed meanwhile).
4. The rules run; stateful rules use indexed history queries.
5. The transaction and its `fraud_flags` rows commit in one database transaction, which also
   releases the lock.

---

## Limitations

These are the things an operator should know before relying on this in production:

- **No authentication, authorisation or per-client rate limiting.** This is the one hard blocker
  for a real deployment: put it behind an API gateway with mTLS or OAuth2, and rate limits per
  producer.
- **HTTP ingestion only.** Banks usually feed fraud scoring from a durable stream (Kafka, SQS).
  A consumer would call the same `TransactionService`, adding buffering and replay during
  database outages. Over HTTP, availability during an outage depends on producers retrying.
- **Single Postgres primary,** with no replica, failover or backups in this stack. Writes, and the
  per-account lock, scale only as far as one primary does.
- **A stalled (not down) database** holds requests for up to the gateway's 15s timeout, because
  Postgres can't enforce its own statement timeout while frozen. They fail cleanly (`504`), but
  the worker threads are tied up meanwhile.
- **Hot accounts are serialised.** Under a burst on one account, events past the 1s lock timeout
  get `503`. That is correct for card-testing, and clients retry, but legitimately high-volume
  accounts (merchant settlement accounts) would need a different strategy.
- **A rule that fails is not recorded on the stored transaction.** It is logged, metered,
  traced and alerted on, but an analyst looking at the transaction can't see that its score is
  incomplete. Fixing that needs a schema change and a product decision on fail-open versus
  fail-closed per rule.
- **No re-evaluation.** Late events don't re-score events processed before them, and changing a
  rule doesn't re-score history. Rules live in code and environment, without versioning or audit.
- **Currency.** No FX conversion: per-currency thresholds are configured by hand. Amounts are
  limited to 2 decimal places, so 3-decimal currencies (BHD, KWD) are rejected.
- **Load-shed `503`s are invisible to the app's metrics** (Uvicorn answers before the app), and
  appear only in the gateway logs; there is no alert on them yet. Idle gateway keep-alive
  connections count toward the in-flight limit (budgeted in `nginx.conf`).
- **Tracing at scale:** spans can be dropped silently if the export queue fills, and tail sampling
  needs a single collector (or trace-aware load balancing) to see whole traces. Jaeger here is
  in-memory; production needs a persistent backend.
- **Capacity numbers are from one laptop.** Use them for orders of magnitude and rerun
  `make load` on production-like hardware.
- **PgBouncer in transaction mode** would drop the connection-level `statement_timeout` and
  `lock_timeout` settings. Use session mode, or set them per transaction.
- **Migrations run at start-up,** so the app's database user needs DDL rights. Use
  `RUN_MIGRATIONS=false` with a separate migration job to separate the two.
