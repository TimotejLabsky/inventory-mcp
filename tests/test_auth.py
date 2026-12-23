"""Token checks on /mcp, over HTTP with a locally generated signing key."""

from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import anyio
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from inventory_mcp import auth, server

ISSUER = "https://sso.example.com"
RESOURCE = "https://inventory.example.com/mcp"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


def token(key=KEY, kid="main", algorithm="RS256", drop: str | None = None, **claims) -> str:
    payload = {
        "iss": ISSUER, "aud": [RESOURCE], "sub": "user-1", "client_id": "inventory-mcp",
        "exp": int(time.time()) + 300, "scp": ["openid"], **claims,
    }
    payload.pop(drop, None)
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid})


@pytest.fixture
def oidc_env(tmp_path: Path) -> dict[str, str]:
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps({"keys": [{**public, "kid": "main", "use": "sig", "alg": "RS256"}]}))
    return {
        "OIDC_ISSUER": ISSUER, "OIDC_RESOURCE": RESOURCE,
        "OIDC_CLIENT_ID": "inventory-mcp", "OIDC_JWKS_FILE": str(path),
    }


@pytest.fixture
def request_mcp(db_file: Path, oidc_env, monkeypatch: pytest.MonkeyPatch):
    """Send requests to a second copy of the server module, loaded with OIDC on."""
    for name, value in oidc_env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("server_with_auth", server.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def send(method: str, path: str, bearer: str | None = None, **kwargs) -> httpx.Response:
        async def main() -> httpx.Response:
            app = module.mcp.streamable_http_app(
                host="0.0.0.0", json_response=True, transport_security=None
            )
            headers = {"Accept": "application/json, text/event-stream"}
            if bearer is not None:
                headers["Authorization"] = f"Bearer {bearer}"
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as client:
                    return await client.request(method, path, headers=headers, **kwargs)

        return anyio.run(main)

    return send


def test_valid_token_is_accepted(request_mcp) -> None:
    response = request_mcp("POST", "/mcp", token(), json=INIT)
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "inventory"


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "garbage",
        token(key=OTHER_KEY),
        token(kid="other"),
        token(key="x" * 32, algorithm="HS256"),
        jwt.encode({"iss": ISSUER, "aud": RESOURCE}, None, algorithm="none"),
        token(exp=int(time.time()) - 60),
        token(iss="https://evil.example.com"),
        token(aud=["https://other.example.com"]),
        token(aud=["inventory-mcp"]),  # an ID token names the client as audience
        token(client_id="another-app"),
        token(drop="client_id"),
        token(drop="exp"),
        token(drop="sub"),
        token(drop="aud"),
    ],
)
def test_other_tokens_are_refused(request_mcp, bad: str | None) -> None:
    response = request_mcp("POST", "/mcp", bad, json=INIT)
    assert response.status_code == 401
    assert "/.well-known/oauth-protected-resource/mcp" in response.headers["www-authenticate"]


def test_metadata_points_to_the_provider(request_mcp) -> None:
    body = request_mcp("GET", "/.well-known/oauth-protected-resource/mcp").json()
    assert body["resource"] == RESOURCE
    assert [url.rstrip("/") for url in body["authorization_servers"]] == [ISSUER]
    assert "offline_access" in body["scopes_supported"]


def test_public_routes_need_no_token(request_mcp) -> None:
    assert request_mcp("GET", "/healthz").json() == {"status": "ok"}
    assert "switched off" in request_mcp("GET", "/").text


def test_server_refuses_to_run_open(oidc_env) -> None:
    auth.require_configured(oidc_env)
    auth.require_configured({auth.ALLOW_NO_AUTH: "1"})
    with pytest.raises(auth.AuthConfigError, match="no authentication"):
        auth.require_configured({})


@pytest.mark.parametrize("name", auth.VARIABLES)
def test_partial_settings_are_an_error(oidc_env, name: str) -> None:
    with pytest.raises(auth.AuthConfigError, match=name):
        auth.server_options({**oidc_env, name: "", auth.ALLOW_NO_AUTH: "1"})


@pytest.mark.parametrize("content", ["", "[]", '{"keys": []}'])
def test_unusable_keys_are_an_error(oidc_env, content: str) -> None:
    Path(oidc_env["OIDC_JWKS_FILE"]).write_text(content)
    with pytest.raises(auth.AuthConfigError):
        auth.server_options(oidc_env)
