"""Offline smoke test for dependency updates; intentionally skip the app lifespan."""

from main import app


def test_public_http_contract() -> None:
    """Existing endpoints must remain registered with their original HTTP methods."""
    paths = app.openapi()["paths"]
    assert paths["/v1"]["post"]["operationId"] == "read_item_v1_post"
    for path, method in (("/health", "get"), ("/load", "post"), ("/v1", "post")):
        assert method in paths[path], f"Missing {method.upper()} {path}"