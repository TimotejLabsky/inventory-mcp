"""OAuth access-token checks for the ``/mcp`` endpoint.

The server is an OAuth resource server: an external OpenID provider signs users
in and issues JWT access tokens (RFC 9068), which are verified here against the
provider's public keys from a local file, so no network access is needed.

Environment (all four or none):

- ``OIDC_ISSUER``: issuer URL, exactly as in the tokens.
- ``OIDC_RESOURCE``: public URL of this endpoint; tokens must be issued for it.
- ``OIDC_CLIENT_ID``: comma-separated ids of the clients allowed to connect.
- ``OIDC_JWKS_FILE``: the provider's public keys (its ``jwks_uri`` document).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings

logger = logging.getLogger(__name__)

VARIABLES = ("OIDC_ISSUER", "OIDC_RESOURCE", "OIDC_CLIENT_ID", "OIDC_JWKS_FILE")
ALLOW_NO_AUTH = "INVENTORY_ALLOW_NO_AUTH"
ALGORITHMS = ["RS256"]
SCOPES = ["openid", "offline_access"]
"""What clients are told to request; offline_access gives them a refresh token."""


class AuthConfigError(RuntimeError):
    """The OIDC settings are incomplete or unusable."""


class JwtVerifier:
    """Accepts tokens signed by the issuer, for this resource and a known client."""

    def __init__(self, issuer: str, resource: str, client_ids: set[str], jwks: dict) -> None:
        self._issuer = issuer
        self._resource = resource
        self._client_ids = client_ids
        try:
            keys = jwt.PyJWKSet.from_dict(jwks).keys
        except (jwt.PyJWTError, AttributeError, TypeError) as exc:
            raise AuthConfigError("OIDC_JWKS_FILE holds no usable keys") from exc
        self._keys = {key.key_id: key for key in keys}

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            key = self._keys.get(jwt.get_unverified_header(token).get("kid"))
            if key is None:
                raise jwt.InvalidKeyError("unknown signing key")
            claims = jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                issuer=self._issuer,
                audience=self._resource,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
            client_id = claims.get("client_id")
            if client_id not in self._client_ids:
                raise jwt.InvalidTokenError("client is not allowed")
        except (jwt.PyJWTError, TypeError, ValueError) as exc:
            logger.warning("access token refused: %s", type(exc).__name__)
            return None
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=_scopes(claims),
            expires_at=int(claims["exp"]),
            resource=self._resource,
            subject=claims["sub"],
        )


def _scopes(claims: Mapping[str, Any]) -> list[str]:
    value = claims.get("scope") or claims.get("scp") or []
    return value.split() if isinstance(value, str) else [str(scope) for scope in value]


def server_options(env: Mapping[str, str]) -> dict[str, Any]:
    """``auth`` and ``token_verifier`` for ``MCPServer``; empty without OIDC settings."""
    values = {name: env.get(name, "").strip() for name in VARIABLES}
    if not any(values.values()):
        return {}
    if missing := [name for name, value in values.items() if not value]:
        raise AuthConfigError(f"incomplete OIDC settings, missing: {', '.join(missing)}")
    try:
        jwks = json.loads(Path(values["OIDC_JWKS_FILE"]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthConfigError(f"cannot read OIDC_JWKS_FILE: {type(exc).__name__}") from exc
    client_ids = {part.strip() for part in values["OIDC_CLIENT_ID"].split(",") if part.strip()}
    return {
        "auth": AuthSettings(
            issuer_url=values["OIDC_ISSUER"],
            resource_server_url=values["OIDC_RESOURCE"],
            validate_token_resource=True,
            scopes_supported=SCOPES,
        ),
        "token_verifier": JwtVerifier(
            values["OIDC_ISSUER"], values["OIDC_RESOURCE"], client_ids, jwks
        ),
    }


def require_configured(env: Mapping[str, str]) -> None:
    """Refuse to serve an open endpoint unless that was asked for explicitly."""
    if server_options(env):
        return
    if env.get(ALLOW_NO_AUTH) == "1":
        logger.warning("serving WITHOUT authentication (%s=1)", ALLOW_NO_AUTH)
        return
    raise AuthConfigError(
        f"no authentication configured: set {', '.join(VARIABLES)}, "
        f"or {ALLOW_NO_AUTH}=1 for local use"
    )
