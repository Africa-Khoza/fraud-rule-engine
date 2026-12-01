# Fraud Rule Engine

A service that ingests **categorized transaction events**, evaluates each one against a set of
configurable **fraud rules**, stores the transaction together with every rule that fired, and
exposes the results through a REST API.

Built with **Python 3.12, FastAPI, SQLAlchemy 2, Alembic and PostgreSQL**.

---

## Contents

- [Quick start (Docker)](#quick-start-docker)
- [API](#api)
- [Fraud rules](#fraud-rules)
- [Configuration](#configuration)
- [Local development](#local-development)
- [Testing](#testing)
- [Architecture](#architecture)
- [Design decisions and trade-offs](#design-decisions-and-trade-offs)

---

## Quick start (Docker)

Requirements: Docker with Compose v2.

```bash
docker compose up --build -d     # or: make up
```

This starts PostgreSQL and the API. On start-up the container applies database migrations
(`alembic upgrade head`) and then serves on <http://localhost:8000>.

- Interactive API docs (Swagger UI): <http://localhost:8000/docs>
- OpenAPI schema: <http://localhost:8000/openapi.json>
- Health: <http://localhost:8000/health/live>, <http://localhost:8000/health/ready>

If ports 8000 or 5432 are taken, override them: `API_PORT=8080 POSTGRES_PORT=55432 docker compose up -d`.

Stop with `docker compose down` (add `-v` to also delete the database volume).

### Running the image on its own

The `Dockerfile` builds a standalone, non-root runtime image. Point it at any PostgreSQL:

```bash
docker build -t fraud-rule-engine .
docker run --rm -p 8000:8000 \
  -e DATABASE_URL=postgresql+psycopg://user:password@db-host:5432/fraud \
  fraud-rule-engine
```

Set `RUN_MIGRATIONS=false` if migrations are run as a separate deployment step, and
`WEB_CONCURRENCY=<n>` to run multiple Uvicorn worker processes.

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

All endpoints are documented with request/response schemas at `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/transactions` | Ingest one transaction event, evaluate it and store the result |
| `GET` | `/api/v1/transactions` | Search stored transactions (filters + pagination) |
| `GET` | `/api/v1/transactions/{transaction_id}` | Get one transaction and its fraud flags |
| `GET` | `/api/v1/rules` | List the active rules and their parameters |
| `GET` | `/health/live` | Liveness: the process is up |
| `GET` | `/health/ready` | Readiness: the database is reachable (`503` otherwise) |

### Ingesting a transaction

Request body:

| Field | Type | Notes |
| --- | --- | --- |
| `transaction_id` | string (1–64) | Upstream id; used as the idempotency key |
| `account_id` | string (1–64) | |
| `amount` | decimal > 0, max 2 dp | Send as a string to avoid float rounding |
| `currency` | ISO 4217 code | Upper-cased |
| `merchant_name` | string (1–255) | |
| `merchant_category` | string | Normalised to snake_case, e.g. `"Gift Cards"` becomes `gift_cards` |
| `channel` | `pos` \| `online` \| `atm` \| `transfer` | |
| `country` | ISO 3166-1 alpha-2 | Upper-cased |
| `occurred_at` | ISO 8601 datetime **with offset** | Stored and returned in UTC |

Responses:

- `201 Created`: the event was evaluated and stored.
- `200 OK`: an identical event with this `transaction_id` was already processed; the stored
  result is returned unchanged (safe retries / at-least-once delivery).
- `409 Conflict`: the `transaction_id` was already used for a *different* event.
- `422 Unprocessable Content`: validation failed; the body lists each invalid field.

The response contains the stored transaction plus `risk_score` (0–100), `risk_level`
(`none` / `low` / `medium` / `high`), `is_flagged`, and `flags[]` (`rule_name`, `severity`,
`score`, `reason`), ordered by descending score. Amounts are serialised as strings to preserve
precision.

### Searching transactions

`GET /api/v1/transactions` supports these optional query parameters, combined with AND:

`account_id`, `is_flagged`, `risk_level`, `merchant_category`, `rule_name` (transactions flagged
by that rule), `occurred_from` / `occurred_to` (inclusive ISO 8601), `limit` (1–200, default 50)
and `offset`.

Results are ordered newest first by `occurred_at` and returned as
`{"items": [...], "total": n, "limit": l, "offset": o}`.

### Request tracing

Every response carries an `X-Request-ID` header. A well-formed inbound `X-Request-ID` is reused,
otherwise one is generated. Logs are emitted as JSON lines and include the request id.

---

## Fraud rules

Each rule looks at one signal and, when triggered, contributes a fixed score. A transaction's
`risk_score` is the sum of the triggered rules' scores, capped at 100. Any triggered rule marks
the transaction as `is_flagged`.

| Rule | Triggers when | Severity | Score |
| --- | --- | --- | --- |
| `high_amount` | `amount` ≥ `HIGH_AMOUNT_THRESHOLD` (10 000) | high | 40 |
| `high_risk_category` | `merchant_category` is in `HIGH_RISK_CATEGORIES` | medium | 25 |
| `high_risk_country` | `country` is in `HIGH_RISK_COUNTRIES` | high | 35 |
| `velocity` | More than `VELOCITY_MAX_TRANSACTIONS` (5) on the account within `VELOCITY_WINDOW_MINUTES` (10), including this one | medium | 30 |
| `geo_velocity` | The account's previous transaction was in a different country less than `GEO_VELOCITY_WINDOW_MINUTES` (60) earlier ("impossible travel") | high | 40 |
| `amount_deviation` | `amount` is more than `AMOUNT_DEVIATION_MULTIPLIER` (5×) the account's average in the same category over `AMOUNT_DEVIATION_LOOKBACK_DAYS` (30), given at least `AMOUNT_DEVIATION_MIN_HISTORY` (5) prior transactions | medium | 25 |

Risk levels: `none` (0), `low` (1 to 29), `medium` (30 to 59), `high` (60 and above). The
boundaries are set by `RISK_MEDIUM_THRESHOLD` and `RISK_HIGH_THRESHOLD`.

The stateful rules (`velocity`, `geo_velocity`, `amount_deviation`) measure their windows from
the event's own `occurred_at`, not the time it was received. A late-arriving event is therefore
judged against the history around when it actually happened.

### Adding a rule

1. Subclass `FraudRule` in `app/rules/builtin.py`. Set `name`, `description`, `severity` and
   `score`, implement `evaluate(event, history)`, and expose tunables via `parameters`.
2. Register it in `build_rule_engine` (`app/rules/engine.py`), adding any settings to
   `app/core/config.py`.
3. Add unit tests in `tests/unit/test_rules.py`. Rules only depend on the `TransactionHistory`
   protocol, so they can be tested with the in-memory `FakeHistory`.

---

## Configuration

All settings are environment variables (or a `.env` file for local runs; see `.env.example`).
Collection values are JSON, e.g. `HIGH_RISK_CATEGORIES='["gambling","crypto"]'`.

| Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://fraud:fraud@localhost:5432/fraud` | SQLAlchemy URL |
| `LOG_LEVEL` | `INFO` | |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT_SECONDS` | `5` / `10` / `30` | Connection pool, per worker process |
| `RUN_MIGRATIONS` | `true` | Container only: run `alembic upgrade head` before starting |
| `DISABLED_RULES` | `[]` | Rule names to switch off; unknown names fail start-up |
| `HIGH_AMOUNT_THRESHOLD` | `10000` | |
| `HIGH_RISK_CATEGORIES` | `["gambling","crypto","gift_cards","money_transfer"]` | |
| `HIGH_RISK_COUNTRIES` | `["KP","IR","SY","CU"]` | |
| `VELOCITY_MAX_TRANSACTIONS` / `VELOCITY_WINDOW_MINUTES` | `5` / `10` | |
| `GEO_VELOCITY_WINDOW_MINUTES` | `60` | |
| `AMOUNT_DEVIATION_MULTIPLIER` / `_LOOKBACK_DAYS` / `_MIN_HISTORY` | `5` / `30` / `5` | |
| `RISK_MEDIUM_THRESHOLD` / `RISK_HIGH_THRESHOLD` | `30` / `60` | |

Configuration is validated at start-up. For example, an inverted risk threshold pair or an
unknown name in `DISABLED_RULES` stops the service from starting, instead of letting it run
misconfigured.

---

## Local development

Requirements: Python 3.12+ and a PostgreSQL database (the Compose `db` service works).

```bash
make install                      # creates .venv and installs runtime + dev dependencies
docker compose up -d db           # PostgreSQL on localhost:5432
cp .env.example .env
make migrate                      # alembic upgrade head
make run                          # uvicorn with auto-reload on http://localhost:8000
```

Other targets: `make lint`, `make format`, `make typecheck`, `make check` (lint, types and tests),
`make help`.

Creating a new migration after changing `app/models.py`:

```bash
.venv/bin/alembic revision --autogenerate -m "describe the change"
```

---

## Testing

The suite has 67 tests:

- **Unit tests** (`tests/unit`) cover each rule's boundaries, score aggregation and risk levels,
  fault isolation, input validation and normalisation, and settings validation.
- **Integration tests** (`tests/integration`) drive the HTTP API end to end: ingestion,
  idempotency and conflicts, stateful rules, filtering, pagination, 404/422 handling, health
  checks and request ids. They also cover the repository's history queries and, on PostgreSQL,
  check that the Alembic migrations exactly match the ORM models.

```bash
# Fast: in-memory SQLite, no external services
make test

# Against PostgreSQL in Docker (runs the real migrations); recommended before merging
make test-docker                  # docker compose --profile test run --rm --build tests

# Against any PostgreSQL you already have
TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/fraud_test .venv/bin/pytest
```

The test database is wiped and recreated by the suite, so never point `TEST_DATABASE_URL` at a
database with data you care about. Warnings are treated as errors.

---

## Architecture

```
app/
├── main.py              # App factory: wires settings, DB engine, rule engine, middleware, routers
├── api/
│   ├── v1/transactions.py, v1/rules.py   # HTTP layer only: validation, status codes, mapping
│   ├── health.py        # Liveness / readiness
│   ├── deps.py          # Dependency injection (session per request, services)
│   └── errors.py        # Domain exception → HTTP response mapping
├── services.py          # TransactionService: idempotent ingest → evaluate → persist
├── rules/
│   ├── base.py          # Domain types: TransactionEvent, RuleResult, FraudRule, TransactionHistory
│   ├── builtin.py       # The rule implementations
│   └── engine.py        # RuleEngine: runs rules, aggregates the score; build_rule_engine(settings)
├── repositories.py      # SQLAlchemy queries; also implements TransactionHistory for rules
├── models.py            # ORM: transactions, fraud_flags
├── schemas.py           # Pydantic request/response models
├── db/                  # Declarative base (with constraint naming convention), engine/session
└── core/                # Settings, JSON logging, request-id middleware, time helpers
alembic/                 # Migrations
tests/                   # unit/ and integration/
```

Request flow for `POST /api/v1/transactions`:

1. Pydantic validates and normalises the payload (codes upper-cased, category snake_cased,
   timestamp converted to UTC, amount quantised to cents).
2. `TransactionService` checks for an existing `transaction_id`. If it is an identical replay
   it returns `200`; if the details differ it returns `409`.
3. `RuleEngine` runs every enabled rule. Stateful rules query history through the
   `TransactionHistory` protocol, which the repository implements with indexed queries.
4. The transaction and its `fraud_flags` rows are committed in a single database transaction.

Data model:

- `transactions` has a unique `transaction_id` and indexes on `(account_id, occurred_at)` and
  `(account_id, merchant_category, occurred_at)` for the rule history queries, plus indexes for
  the common API filters.
- `fraud_flags` holds one row per triggered rule. It has a foreign key to `transactions` with
  `ON DELETE CASCADE`, a unique `(transaction_pk, rule_name)` pair, and an index on `rule_name`.

---

## Design decisions and trade-offs

- **The rules are decoupled from storage.** Rules receive an immutable `TransactionEvent` and a
  `TransactionHistory` protocol, so they are pure and fast to unit-test, and the storage layer
  can be swapped (for example, a Redis-backed velocity counter) without changing them.
- **Explainable scoring.** Every flag stores its rule, severity, score and a human-readable
  reason, so analysts can see *why* a transaction was flagged. Additive, capped scores are
  simple to reason about and to tune per rule.
- **Idempotent ingestion.** Retries from an at-least-once producer are safe. Concurrent
  duplicates are resolved by the database's unique constraint rather than by
  check-then-insert alone.
- **Fault isolation.** A rule that raises is logged with context and skipped, so one faulty
  rule cannot block ingestion. The trade-off is that this fails open for that one rule.
- **Sync SQLAlchemy.** FastAPI runs sync endpoints in a thread pool. For this I/O profile that
  keeps the code simple and well-understood; moving to async SQLAlchemy is a mechanical change
  if needed.
- **Schema managed by Alembic, not `create_all`.** A test checks that the migrations exactly
  match the models on PostgreSQL.
- **Container hardening.** Multi-stage build, non-root user, `HEALTHCHECK`, migrations gated by
  `RUN_MIGRATIONS`, and pinned dependencies.

### Known limitations and next steps

- **Velocity under concurrency.** Two events for the same account processed at the same instant
  do not see each other, so a burst can slightly undercount. Fixes would be a per-account
  advisory lock, or moving counters to Redis.
- **Currency.** `HIGH_AMOUNT_THRESHOLD` is currency-agnostic. Production use would need
  per-currency thresholds or conversion to a base currency.
- **Ingestion transport.** Events arrive over HTTP. In production a queue consumer
  (Kafka/SQS) would call the same `TransactionService`, and a bulk endpoint would reduce
  per-event overhead.
- **Not included:** authentication/authorisation (normally handled by an API gateway or OAuth2),
  rate limiting, metrics (a Prometheus `/metrics` endpoint), tracing (OpenTelemetry), rule
  configuration stored in the database with audit history, and data retention policies.
