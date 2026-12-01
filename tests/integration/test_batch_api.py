from fastapi.testclient import TestClient

from tests.factories import BASE_TIME, make_payload, minutes

URL = "/api/v1/transactions/batch"


def test_batch_reports_one_result_per_item_in_order(client: TestClient) -> None:
    existing = make_payload()
    assert client.post("/api/v1/transactions", json=existing).status_code == 201

    batch = [
        make_payload(transaction_id="b1", occurred_at=(BASE_TIME - minutes(30)).isoformat()),
        existing,
        {**existing, "amount": "1.00"},
        make_payload(transaction_id="b2", amount="20000"),
    ]

    response = client.post(URL, json={"transactions": batch})

    assert response.status_code == 200
    results = response.json()["results"]
    assert [(r["transaction_id"], r["outcome"]) for r in results] == [
        ("b1", "created"),
        (existing["transaction_id"], "duplicate"),
        (existing["transaction_id"], "conflict"),
        ("b2", "created"),
    ]
    assert results[2]["transaction"] is None
    assert "already exists" in results[2]["detail"]
    assert results[3]["transaction"]["flags"][0]["rule_name"] == "high_amount"


def test_batch_items_see_earlier_items_in_same_batch(client: TestClient) -> None:
    batch = [
        make_payload(country="ZA", occurred_at=(BASE_TIME - minutes(10)).isoformat()),
        make_payload(country="US"),
    ]

    results = client.post(URL, json={"transactions": batch}).json()["results"]

    assert [f["rule_name"] for f in results[1]["transaction"]["flags"]] == ["geo_velocity"]


def test_batch_size_is_bounded(client: TestClient) -> None:
    too_many = [make_payload() for _ in range(101)]

    assert client.post(URL, json={"transactions": too_many}).status_code == 422
    assert client.post(URL, json={"transactions": []}).status_code == 422


def test_invalid_item_rejects_whole_batch(client: TestClient) -> None:
    response = client.post(URL, json={"transactions": [make_payload(), make_payload(amount="-1")]})

    assert response.status_code == 422
    assert client.get("/api/v1/transactions").json()["items"] == []
