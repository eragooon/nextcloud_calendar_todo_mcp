"""
OAuth 2.0 Authorization Server — minimal implementation for a single client.

• Single pre-registered client (from OAUTH_CLIENT_ID / OAUTH_CLIENT_SECRET).
• /authorize:     auto-approves without user interaction; the client secret
                  is what protects the token endpoint.
• Access tokens:  in memory, 1 h TTL.
• Refresh tokens: persisted to tokens.json, expire after refresh_ttl (default
                  30 days). Each refresh issues a new refresh token with a fresh
                  TTL, so a connector that is used at least once per TTL stays
                  connected; one that is idle longer has to log in again.
• /revoke:        RFC 7009. Revoking a refresh token also invalidates the access
                  tokens issued from it.
"""

import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from loguru import logger
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

_DEFAULT_TOKENS_FILE = Path(__file__).parent / "tokens.json"
ACCESS_TTL = 3600
AUTH_CODE_TTL = 300


class SimpleOAuthProvider:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        base_url: str,
        tokens_file: Path = _DEFAULT_TOKENS_FILE,
        refresh_ttl: int = 30 * 86400,
    ) -> None:
        self._base_url = base_url
        self._tokens_file = Path(tokens_file)
        self._refresh_ttl = refresh_ttl
        self._clients: dict[str, OAuthClientInformationFull] = {
            client_id: OAuthClientInformationFull(
                client_id=client_id,
                client_id_issued_at=0,
                client_secret=client_secret,
                client_secret_expires_at=None,
                redirect_uris=[AnyUrl(redirect_uri)],
                token_endpoint_auth_method="client_secret_post",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope="mcp",
            )
        }
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}
        # access token -> refresh token it was issued together with
        self._access_grant: dict[str, str] = {}
        self._load()

    # ── Persistence ────────────────────────────────────────────────────────────
    def _load(self) -> None:
        if not self._tokens_file.exists():
            return
        try:
            data = json.loads(self._tokens_file.read_text())
        except Exception as e:
            logger.warning(f"tokens.json unreadable, starting empty: {e}")
            return
        now = time.time()
        legacy = expired = 0
        for tok, info in data.items():
            expires_at = info.get("expires_at")
            if expires_at is None:
                legacy += 1      # from before token expiry existed: drop
                continue
            if expires_at < now:
                expired += 1
                continue
            self._refresh_tokens[tok] = RefreshToken(
                token=tok,
                client_id=info["client_id"],
                scopes=info["scopes"],
                expires_at=int(expires_at),
            )
        if legacy or expired:
            logger.info(
                f"tokens.json: dropped {legacy} refresh token(s) without expiry and "
                f"{expired} expired one(s); kept {len(self._refresh_tokens)}"
            )
            self._save()

    def _save(self) -> None:
        data = {
            tok: {"client_id": rt.client_id, "scopes": rt.scopes, "expires_at": rt.expires_at}
            for tok, rt in self._refresh_tokens.items()
        }
        tmp = self._tokens_file.with_suffix(".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self._tokens_file)
        except Exception as e:
            logger.error(f"could not save tokens.json: {e}")

    def _prune(self) -> None:
        now = time.time()
        self._auth_codes = {c: a for c, a in self._auth_codes.items() if a.expires_at >= now}
        for tok in [t for t, a in self._access_tokens.items()
                    if a.expires_at is not None and a.expires_at < now]:
            self._drop_access(tok)
        stale = [t for t, r in self._refresh_tokens.items()
                 if r.expires_at is not None and r.expires_at < now]
        for tok in stale:
            del self._refresh_tokens[tok]
        if stale:
            self._save()

    def _drop_access(self, token: str) -> None:
        self._access_tokens.pop(token, None)
        self._access_grant.pop(token, None)

    def _issue(self, client_id: str, scopes: list[str]) -> OAuthToken:
        """Create a new access + refresh token pair."""
        now = int(time.time())
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        self._access_tokens[access_token] = AccessToken(
            token=access_token, client_id=client_id, scopes=scopes,
            expires_at=now + ACCESS_TTL,
        )
        self._refresh_tokens[refresh_token] = RefreshToken(
            token=refresh_token, client_id=client_id, scopes=scopes,
            expires_at=now + self._refresh_ttl,
        )
        self._access_grant[access_token] = refresh_token
        self._save()
        return OAuthToken(
            access_token=access_token,
            token_type="bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh_token,
            scope=" ".join(scopes),
        )

    # ── Client registry ────────────────────────────────────────────────────────
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("Dynamic client registration is disabled")

    # ── Authorization: auto-approve ────────────────────────────────────────────
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        self._prune()
        code = secrets.token_urlsafe(24)
        self._auth_codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or ["mcp"],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        )
        parsed = urlparse(str(params.redirect_uri))
        qs = parse_qs(parsed.query)
        qs["code"] = [code]
        if params.state:
            qs["state"] = [params.state]
        return urlunparse(
            parsed._replace(query=urlencode({k: v[0] for k, v in qs.items()}))
        )

    # ── Authorization codes ────────────────────────────────────────────────────
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        return self._auth_codes.get(authorization_code)

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        del self._auth_codes[authorization_code.code]
        logger.info(f"oauth: new login for client {client.client_id!r}")
        return self._issue(client.client_id, authorization_code.scopes)

    # ── Refresh tokens ─────────────────────────────────────────────────────────
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        rt = self._refresh_tokens.get(refresh_token)
        if rt is None:
            return None
        if rt.expires_at is not None and rt.expires_at < time.time():
            del self._refresh_tokens[refresh_token]
            self._save()
            return None
        return rt

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # Rotation: the used refresh token and its access tokens become invalid
        self._revoke_grant(refresh_token.token)
        return self._issue(client.client_id, scopes)

    # ── Access tokens ──────────────────────────────────────────────────────────
    async def load_access_token(self, token: str) -> AccessToken | None:
        at = self._access_tokens.get(token)
        if at is None:
            return None
        if at.expires_at is not None and at.expires_at < time.time():
            self._drop_access(token)
            return None
        return at

    # ── Revocation (RFC 7009) ──────────────────────────────────────────────────
    def _revoke_grant(self, refresh_token: str) -> None:
        self._refresh_tokens.pop(refresh_token, None)
        for at in [a for a, r in self._access_grant.items() if r == refresh_token]:
            self._drop_access(at)
        self._save()

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, AccessToken):
            self._drop_access(token.token)
            logger.info("oauth: access token revoked")
        else:
            self._revoke_grant(token.token)
            logger.info("oauth: refresh token revoked (incl. its access tokens)")
