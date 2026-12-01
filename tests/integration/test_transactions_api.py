from typing import Any

from fastapi.testclient import TestClient

from tests.factories import BASE_TIME, make_payload, minutes

URL = "/api/v1/transactions"


def _ingest(client: TestClient, **overrides: Any) -> dict[str, Any]:
    response = client.post(URL, json=make_payload(**overrides))
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


class TestIngest:
    def test_clean_transaction_is_stored_without_flags(self, client: TestClient) -> None:
        body = _ingest(client, transaction_id="txn_clean")

        assert body["transaction_id"] == "txn_clean"
        assert body["amount"] == "100.00"
        assert body["is_flagged"] is False
        assert body["risk_score"] == 0
        assert body["risk_level"] == "none"
        assert body["flags"] == []
        assert body["occurred_at"] == "2026-11-30T12:00:00Z"

    def test_suspicious_transaction_is_flagged_with_reasons(self, client: TestClient) -> None:
        body = _ingest(client, amount="25000", merchant_category="gambling", country="KP")

        assert body["is_flagged"] is True
        assert body["risk_score"] == 100
        assert body["risk_level"] == "high"
        assert [flag["rule_name"] for flag in body["flags"]] == [
            "high_amount",
            "high_risk_country",
            "high_risk_category",
        ]
        assert all(flag["reason"] for flag in body["flags"])

    def test_stateful_rules_use_stored_history(self, client: TestClient) -> None:
        _ingest(client, country="ZA", occurred_at=(BASE_TIME - minutes(15)).isoformat())

        body = _ingest(client, country="GB")

        assert [flag["rule_name"] for flag in body["flags"]] == ["geo_velocity"]

    def test_velocity_rule_triggers_on_burst(self, client: TestClient) -> None:
        for i in range(5):
            _ingest(client, occurred_at=(BASE_TIME - minutes(5 - i)).isoformat())

        body = _ingest(client)

        assert "velocity" in {flag["rule_name"] for flag in body["flags"]}

    def test_replaying_identical_event_is_idempotent(self, client: TestClient) -> None:
        payload = make_payload(amount="25000")
        first = client.post(URL, json=payload)
        second = client.post(URL, json=payload)

        assert first.status_code == 201
        assert second.status_code == 200
        assert second.json() == first.json()

    def test_reusing_transaction_id_for_different_event_conflicts(self, client: TestClient) -> None:
        payload = make_payload()
        client.post(URL, json=payload)

        response = client.post(URL, json={**payload, "amount": "999.00"})

        assert response.status_code == 409
        assert "already exists" in response.json()["detail"]

    def test_invalid_payload_is_rejected(self, client: TestClient) -> None:
        response = client.post(URL, json=make_payload(amount="-1", currency="nope"))

        assert response.status_code == 422
        locations = {tuple(error["loc"]) for error in response.json()["detail"]}
        assert locations == {("body", "amount"), ("body", "currency")}


class TestRetrieve:
    def test_get_by_transaction_id(self, client: TestClient) -> None:
        created = _ingest(client, merchant_category="crypto")

        response = client.get(f"{URL}/{created['transaction_id']}")

        assert response.status_code == 200
        assert response.json() == created

    def test_get_unknown_transaction_returns_404(self, client: TestClient) -> None:
        response = client.get(f"{URL}/does_not_exist")

        assert response.status_code == 404

    def test_list_filters(self, client: TestClient) -> None:
        _ingest(client, account_id="acc_a", merchant_category="crypto")
        _ingest(client, account_id="acc_a", occurred_at=(BASE_TIME - minutes(120)).isoformat())
        _ingest(client, account_id="acc_b", amount="50000")

        flagged = client.get(URL, params={"is_flagged": True}).json()
        assert len(flagged["items"]) == 2
        assert flagged["next_cursor"] is None

        by_account = client.get(URL, params={"account_id": "acc_a"}).json()
        assert len(by_account["items"]) == 2
        assert by_account["items"][0]["occurred_at"] > by_account["items"][1]["occurred_at"]

        by_rule = client.get(URL, params={"rule_name": "high_amount"}).json()
        assert [item["account_id"] for item in by_rule["items"]] == ["acc_b"]

        by_level = client.get(URL, params={"risk_level": "low"}).json()
        assert [item["merchant_category"] for item in by_level["items"]] == ["crypto"]

        windowed = client.get(
            URL,
            params={
                "occurred_from": (BASE_TIME - minutes(150)).isoformat(),
                "occurred_to": (BASE_TIME - minutes(60)).isoformat(),
            },
        ).json()
        assert len(windowed["items"]) == 1

    def test_cursor_pagination_walks_every_item_once(self, client: TestClient) -> None:
        # Two items share a timestamp to exercise the id tie-breaker.
        offsets = [0, 0, 1, 2, 3, 4, 5]
        expected = [
            _ingest(
                client, account_id=f"acc_{i}", occurred_at=(BASE_TIME - minutes(m)).isoformat()
            )["transaction_id"]
            for i, m in enumerate(offsets)
        ]

        seen: list[str] = []
        cursor = None
        pages = 0
        while True:
            params: dict[str, Any] = {"limit": 3}
            if cursor:
                params["cursor"] = cursor
            page = client.get(URL, params=params).json()
            seen += [item["transaction_id"] for item in page["items"]]
            pages += 1
            cursor = page["next_cursor"]
            if cursor is None:
                break

        assert pages == 3
        assert sorted(seen) == sorted(expected)
        assert len(seen) == len(set(seen))

    def test_list_rejects_invalid_cursor(self, client: TestClient) -> None:
        response = client.get(URL, params={"cursor": "not-a-cursor"})

        assert response.status_code == 422

    def test_list_rejects_inverted_time_range(self, client: TestClient) -> None:
        response = client.get(
            URL,
            params={"occurred_from": BASE_TIME.isoformat(), "occurred_to": "2020-01-01T00:00:00Z"},
        )

        assert response.status_code == 422

    def test_list_rejects_oversized_page(self, client: TestClient) -> None:
        assert client.get(URL, params={"limit": 500}).status_code == 422

    def test_category_filter_is_normalised_like_ingest(self, client: TestClient) -> None:
        _ingest(client, merchant_category="Gift Cards")

        page = client.get(URL, params={"merchant_category": "Gift-Cards"}).json()

        assert [item["merchant_category"] for item in page["items"]] == ["gift_cards"]

    def test_control_characters_are_rejected_not_500(self, client: TestClient) -> None:
        # PostgreSQL rejects NUL in text parameters; that must be a 422, not a server error.
        assert client.post(URL, json=make_payload(merchant_name="Shop\x00")).status_code == 422
        assert client.get(URL, params={"account_id": "acc\x00"}).status_code == 422
        assert client.get(f"{URL}/txn%00").status_code == 422


def test_rules_endpoint_lists_active_rules(client: TestClient) -> None:
    response = client.get("/api/v1/rules")

    assert response.status_code == 200
    rules = {rule["name"]: rule for rule in response.json()}
    assert set(rules) == {
        "high_amount",
        "high_risk_category",
        "high_risk_country",
        "velocity",
        "geo_velocity",
        "amount_deviation",
    }
    assert rules["high_amount"]["parameters"] == {"threshold": "10000", "currency_thresholds": {}}


def test_request_id_is_propagated(client: TestClient) -> None:
    response = client.get("/health/live", headers={"X-Request-ID": "abc-123"})

    assert response.headers["x-request-id"] == "abc-123"


def test_request_id_is_generated_when_missing_or_invalid(client: TestClient) -> None:
    response = client.get("/health/live", headers={"X-Request-ID": "bad value!"})

    assert response.headers["x-request-id"] != "bad value!"
    assert len(response.headers["x-request-id"]) == 32
