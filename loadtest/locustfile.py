"""Load profile for the fraud rule engine.

Simulates a realistic mix of traffic against the gateway:

* PaymentProducer   - the bulk: card payments from a large account population (single + batch),
                      including at-least-once redelivery (duplicates), id conflicts and malformed
                      events, with client retry/backoff on 503 like a real upstream producer.
* CardTestingAttack - bursts on a handful of hot accounts across countries: drives the velocity
                      and geo-velocity rules and per-account lock contention.
* FraudAnalyst      - reads: point lookups and cursor-paginated searches of flagged transactions.

Every response status other than the expected one is recorded as a failure in the report.
"""

import os
import random
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from typing import Any

from locust import FastHttpUser, between, constant, events, task

ACCOUNTS = int(os.getenv("LOAD_ACCOUNTS", "20000"))
HOME_COUNTRIES = ["ZA"] * 85 + ["GB"] * 5 + ["US"] * 4 + ["NG"] * 3 + ["KE"] * 3
TRAVEL_COUNTRIES = ["GB", "US", "DE", "FR", "AE", "MU", "BW", "NA"]
HIGH_RISK_COUNTRIES = ["KP", "IR"]
CATEGORIES = {
    "groceries": 30,
    "retail": 15,
    "fuel": 12,
    "restaurants": 12,
    "utilities": 6,
    "entertainment": 5,
    "travel": 5,
    "electronics": 5,
    "money_transfer": 3,
    "gambling": 3,
    "crypto": 2,
    "gift_cards": 2,
}
MERCHANTS = {
    "groceries": ["Checkers", "Woolworths", "Pick n Pay", "Spar"],
    "retail": ["Mr Price", "Edgars", "Takealot"],
    "fuel": ["Engen", "Shell", "Sasol"],
    "restaurants": ["Nando's", "Spur", "Ocean Basket"],
    "utilities": ["City Power", "Vodacom", "MTN"],
    "entertainment": ["Ster-Kinekor", "Netflix", "Showmax"],
    "travel": ["FlySafair", "Airbnb", "Uber"],
    "electronics": ["Incredible Connection", "iStore"],
    "money_transfer": ["Mukuru", "WorldRemit"],
    "gambling": ["Hollywoodbets", "Betway"],
    "crypto": ["Luno", "VALR"],
    "gift_cards": ["Google Play", "Steam"],
}
CHANNELS = ["pos"] * 6 + ["online"] * 3 + ["atm"]

_recent: deque[dict[str, Any]] = deque(maxlen=5000)
_recent_lock = threading.Lock()


def _home_country(account: int) -> str:
    return HOME_COUNTRIES[account % len(HOME_COUNTRIES)]


def _amount(category: str) -> str:
    if random.random() < 0.01:
        value = random.uniform(10_000, 80_000)
    else:
        scale = 900 if category in {"travel", "electronics", "money_transfer"} else 250
        value = min(random.lognormvariate(0, 0.9) * scale, 9_999)
    return f"{max(value, 1):.2f}"


def make_event(account: int | None = None, country: str | None = None) -> dict[str, Any]:
    account = random.randrange(ACCOUNTS) if account is None else account
    category = random.choices(list(CATEGORIES), weights=list(CATEGORIES.values()))[0]
    if country is None:
        roll = random.random()
        if roll < 0.003:
            country = random.choice(HIGH_RISK_COUNTRIES)
        elif roll < 0.02:
            country = random.choice(TRAVEL_COUNTRIES)
        else:
            country = _home_country(account)
    return {
        "transaction_id": uuid.uuid4().hex,
        "account_id": f"acc_{account:06d}",
        "amount": _amount(category),
        "currency": "ZAR",
        "merchant_name": random.choice(MERCHANTS[category]),
        "merchant_category": category,
        "channel": random.choice(CHANNELS),
        "country": country,
        "occurred_at": datetime.now(UTC).isoformat(),
    }


def _remember(event: dict[str, Any]) -> None:
    with _recent_lock:
        _recent.append(event)


def _recent_event() -> dict[str, Any] | None:
    with _recent_lock:
        return random.choice(_recent) if _recent else None


class ApiUser(FastHttpUser):
    abstract = True
    max_retries = 3

    def post_with_retry(
        self, path: str, payload: dict[str, Any], name: str, expected: tuple[int, ...]
    ) -> Any:
        """Retries 503/429 with exponential backoff + jitter, honouring Retry-After."""
        for attempt in range(self.max_retries + 1):
            with self.client.post(path, json=payload, name=name, catch_response=True) as response:
                if response.status_code in expected:
                    response.success()
                    return response
                if response.status_code in (429, 503) and attempt < self.max_retries:
                    response.failure(f"{response.status_code} (will retry)")
                    retry_after = float(response.headers.get("retry-after") or 0.2)
                    time.sleep(retry_after * (2**attempt) * random.uniform(0.5, 1.5))
                    continue
                response.failure(f"unexpected {response.status_code}: {response.text[:200]}")
                return response
        return None


class PaymentProducer(ApiUser):
    weight = 10
    wait_time = between(0.05, 0.25)

    @task(60)
    def ingest(self) -> None:
        event = make_event()
        response = self.post_with_retry(
            "/api/v1/transactions", event, "POST /transactions", expected=(201,)
        )
        if response is not None and response.status_code == 201:
            _remember(event)

    @task(4)
    def ingest_batch(self) -> None:
        batch = [make_event() for _ in range(25)]
        response = self.post_with_retry(
            "/api/v1/transactions/batch",
            {"transactions": batch},
            "POST /transactions/batch",
            expected=(200,),
        )
        if response is not None and response.status_code == 200:
            for event in batch:
                _remember(event)

    @task(5)
    def redeliver_duplicate(self) -> None:
        event = _recent_event()
        if event is not None:
            self.post_with_retry(
                "/api/v1/transactions", event, "POST /transactions [duplicate]", expected=(200,)
            )

    @task(1)
    def reuse_id_for_different_event(self) -> None:
        event = _recent_event()
        if event is not None:
            conflicting = {**event, "amount": "1.23"}
            self.post_with_retry(
                "/api/v1/transactions",
                conflicting,
                "POST /transactions [conflict]",
                expected=(409,),
            )

    @task(2)
    def malformed_event(self) -> None:
        event = {**make_event(), "amount": "-10", "currency": "RANDS"}
        self.post_with_retry(
            "/api/v1/transactions", event, "POST /transactions [invalid]", expected=(422,)
        )


class CardTestingAttack(ApiUser):
    """Rapid small charges on a few compromised accounts, hopping countries."""

    weight = 1
    wait_time = constant(1)
    hot_accounts = (ACCOUNTS + 1, ACCOUNTS + 2, ACCOUNTS + 3)

    @task
    def burst(self) -> None:
        account = random.choice(self.hot_accounts)
        for _ in range(8):
            event = make_event(account=account, country=random.choice(TRAVEL_COUNTRIES))
            event["amount"] = f"{random.uniform(1, 20):.2f}"
            self.post_with_retry(
                "/api/v1/transactions", event, "POST /transactions [attack]", expected=(201,)
            )


class FraudAnalyst(ApiUser):
    weight = 2
    wait_time = between(0.5, 2)

    @task(5)
    def lookup(self) -> None:
        event = _recent_event()
        if event is None:
            return
        with self.client.get(
            f"/api/v1/transactions/{event['transaction_id']}",
            name="GET /transactions/{id}",
            catch_response=True,
        ) as response:
            # Analysts may look up an event a batch producer is still retrying.
            if response.status_code in (200, 404):
                response.success()

    @task(3)
    def browse_flagged(self) -> None:
        cursor = None
        for _ in range(3):
            params = {"is_flagged": "true", "limit": "50"}
            if cursor:
                params["cursor"] = cursor
            response = self.client.get(
                "/api/v1/transactions", params=params, name="GET /transactions?is_flagged"
            )
            if response.status_code != 200:
                return
            cursor = response.json().get("next_cursor")
            if not cursor:
                return

    @task(2)
    def account_history(self) -> None:
        self.client.get(
            "/api/v1/transactions",
            params={"account_id": f"acc_{random.randrange(ACCOUNTS):06d}", "limit": "20"},
            name="GET /transactions?account_id",
        )


@events.quitting.add_listener
def _fail_ci_on_slo_breach(environment: Any, **_: Any) -> None:
    """Non-zero exit when the run breaches the SLO, so this can gate a pipeline."""
    stats = environment.stats.total
    if stats.num_requests == 0:
        return
    if stats.fail_ratio > float(
        os.getenv("SLO_MAX_FAIL_RATIO", "0.05")
    ) or stats.get_response_time_percentile(0.99) > float(os.getenv("SLO_P99_MS", "1000")):
        environment.process_exit_code = 1
