from fastapi.testclient import TestClient

from proveryalka.api.app import create_app
from proveryalka.services import UnavailableBackend


def test_health_and_missing_components_are_honest():
    client = TestClient(create_app(backend=UnavailableBackend()))
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/sessions").status_code == 503
    response = client.post("/api/models/m/versions", json={"spec": {}}, headers={"Idempotency-Key": "v1"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_errors_do_not_reflect_request_content():
    client = TestClient(create_app())
    response = client.post("/api/sessions", json={"title": "ok", "secret": "sensitive"}, headers={"Idempotency-Key": "s1"})
    assert response.status_code == 422
    assert "sensitive" not in response.text
    assert "error" in client.get("/unknown").json()


def test_capability_discovery_includes_nested_routes_and_message_fields():
    client = TestClient(create_app())
    compact = client.get("/capabilities").json()
    schema = client.get("/openapi.json").json()
    assert compact["paths"] == {
        path: dict.fromkeys(operations, {}) for path, operations in schema["paths"].items()
        if path.startswith("/api/")
    }
    assert compact["components"]["schemas"]["MessageCreate"]["properties"].keys() == (
        schema["components"]["schemas"]["MessageCreate"]["properties"].keys()
    )
