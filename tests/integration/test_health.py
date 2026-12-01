from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_liveness(client: TestClient) -> None:
    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_when_database_is_reachable(client: TestClient) -> None:
    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_when_database_is_unreachable() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://user:pass@127.0.0.1:1/unreachable?connect_timeout=1",
        log_level="WARNING",
    )

    response = TestClient(create_app(settings)).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
