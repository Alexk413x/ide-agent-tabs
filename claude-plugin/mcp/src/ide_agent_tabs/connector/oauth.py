"""OAuth 2.1 authorization server for the Claude Duet connector.

claude.ai registers itself with Dynamic Client Registration (RFC 7591), sends the person to /authorize with PKCE
(S256 only), and trades the code for tokens. The person approves a sign-in by typing a one-time pairing code that
`agent-tabs connector pair` prints on this machine, so no password exists anywhere. Tokens are stored as SHA-256
hashes in a private file, and `agent-tabs connector revoke` drops them all.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Any, Callable, NamedTuple
from urllib.parse import urlencode, urlsplit

from ..files import read_text_if_exists, remove_file, write_atomically
from ..jsjson import parse, stringify

CALLBACK_URIS = ("https://claude.ai/api/mcp/auth_callback",)
CONNECTOR_DIR = "connector"
STATE_FILE = "state.json"
PAIRING_FILE = "pairing.json"
ACCESS_TTL_S = 3600
REFRESH_TTL_S = 30 * 24 * 3600
CODE_TTL_S = 120
PAIRING_TTL_S = 600
PAIRING_TRIES = 3
PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_LENGTH = 8
MAX_CLIENTS = 16
MAX_CHALLENGE_CHARS = 128
MAX_STATE_CHARS = 512
MAX_NAME_CHARS = 128


class AuthError(Exception):
    """An OAuth error answer: `error` is the RFC 6749 code, `description` is safe to show."""

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class AuthRequest(NamedTuple):
    client_id: str
    redirect_uri: str
    code_challenge: str
    state: str | None
    resource: str | None


class _Code(NamedTuple):
    request: AuthRequest
    expires: float


def connector_dir(home: str) -> str:
    return os.path.join(home, CONNECTOR_DIR)


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def normalize_pairing_code(text: str) -> str:
    return "".join(ch for ch in text.upper() if ch.isalnum())


def new_pairing_code(home: str, now: Callable[[], float] = time.time) -> str:
    """Start a pairing: write a fresh code's hash, replacing any earlier code, and return the code to show."""
    code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_LENGTH))
    record = {"hash": _digest(code), "expires": now() + PAIRING_TTL_S, "tries": 0}
    write_atomically(os.path.join(connector_dir(home), PAIRING_FILE), stringify(record))
    return code


def protected_resource_metadata(public_url: str) -> dict[str, Any]:
    return {"resource": f"{public_url}/mcp", "authorization_servers": [public_url], "bearer_methods_supported": ["header"]}


def authorization_server_metadata(public_url: str) -> dict[str, Any]:
    return {
        "issuer": public_url,
        "authorization_endpoint": f"{public_url}/authorize",
        "token_endpoint": f"{public_url}/token",
        "registration_endpoint": f"{public_url}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


def _text(given: dict[str, Any], key: str, limit: int) -> str | None:
    value = given.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > limit:
        raise AuthError("invalid_request", f"{key} is not valid")
    return value


class AuthServer:
    """Clients, codes and tokens for one connector. Thread safe; the state file is read on every check, so a
    `revoke` from another process takes effect at once."""

    def __init__(self, home: str, public_url: str, now: Callable[[], float] = time.time) -> None:
        self.home = home
        self.public_url = public_url
        self.resource = f"{public_url}/mcp"
        self._now = now
        self._lock = threading.Lock()
        self._codes: dict[str, _Code] = {}

    # Storage

    def _state_path(self) -> str:
        return os.path.join(connector_dir(self.home), STATE_FILE)

    def _load(self) -> dict[str, Any]:
        text = read_text_if_exists(self._state_path())
        data: Any = None
        if text is not None:
            try:
                data = parse(text)
            except ValueError:
                data = None
        if not isinstance(data, dict):
            data = {}
        for key in ("clients", "access", "refresh"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        return data

    def _save(self, data: dict[str, Any]) -> None:
        now = self._now()
        for key in ("access", "refresh"):
            data[key] = {k: v for k, v in data[key].items() if isinstance(v, dict) and _number(v.get("expires")) > now}
        write_atomically(self._state_path(), stringify(data))

    # Registration (RFC 7591)

    def register(self, metadata: Any) -> dict[str, Any]:
        if not isinstance(metadata, dict):
            raise AuthError("invalid_client_metadata", "send a JSON object")
        uris = metadata.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            raise AuthError("invalid_redirect_uri", "redirect_uris must list at least one URI")
        if any(u not in CALLBACK_URIS for u in uris):
            raise AuthError("invalid_redirect_uri", "only the claude.ai callback is allowed")
        method = metadata.get("token_endpoint_auth_method", "none")
        if method != "none":
            raise AuthError("invalid_client_metadata", "token_endpoint_auth_method must be none")
        name = metadata.get("client_name")
        name = name[:MAX_NAME_CHARS] if isinstance(name, str) else "client"
        with self._lock:
            data = self._load()
            clients = data["clients"]
            if len(clients) >= MAX_CLIENTS:
                oldest = min(clients, key=lambda c: _number(clients[c].get("createdAt")))
                del clients[oldest]
            client_id = "duet-" + secrets.token_urlsafe(16)
            issued = int(self._now())
            clients[client_id] = {"redirectUris": list(uris), "name": name, "createdAt": issued}
            self._save(data)
        return {
            "client_id": client_id,
            "client_id_issued_at": issued,
            "client_name": name,
            "redirect_uris": list(uris),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    # Authorization

    def check_authorize(self, given: dict[str, Any]) -> AuthRequest:
        """Validate an /authorize request. A failure before the redirect URI is known to be good is never redirected."""
        client_id = _text(given, "client_id", 64)
        redirect_uri = _text(given, "redirect_uri", 256)
        if client_id is None or redirect_uri is None:
            raise AuthError("invalid_request", "client_id and redirect_uri are required")
        client = self._load()["clients"].get(client_id)
        if not isinstance(client, dict):
            raise AuthError("invalid_client", "unknown client")
        if redirect_uri not in (client.get("redirectUris") or []) or redirect_uri not in CALLBACK_URIS:
            raise AuthError("invalid_request", "redirect_uri is not registered for this client")
        if given.get("response_type") != "code":
            raise AuthError("unsupported_response_type", "response_type must be code")
        challenge = _text(given, "code_challenge", MAX_CHALLENGE_CHARS)
        if challenge is None or len(challenge) < 43:
            raise AuthError("invalid_request", "a PKCE code_challenge is required")
        if given.get("code_challenge_method") != "S256":
            raise AuthError("invalid_request", "code_challenge_method must be S256")
        resource = _text(given, "resource", 512)
        if resource is not None and resource != self.resource:
            raise AuthError("invalid_target", "resource is not this server")
        return AuthRequest(client_id, redirect_uri, challenge, _text(given, "state", MAX_STATE_CHARS), resource)

    def approve(self, request: AuthRequest, pairing_code: str) -> str:
        """Check the pairing code, use it up, and return the redirect URL that carries the authorization code."""
        self._use_pairing(pairing_code)
        code = secrets.token_urlsafe(32)
        with self._lock:
            now = self._now()
            self._codes = {k: v for k, v in self._codes.items() if v.expires > now}
            self._codes[_digest(code)] = _Code(request, now + CODE_TTL_S)
        query = {"code": code, "iss": self.public_url}
        if request.state is not None:
            query["state"] = request.state
        return f"{request.redirect_uri}?{urlencode(query)}"

    def denied_redirect(self, request: AuthRequest) -> str:
        query = {"error": "access_denied", "iss": self.public_url}
        if request.state is not None:
            query["state"] = request.state
        return f"{request.redirect_uri}?{urlencode(query)}"

    def _use_pairing(self, given: str) -> None:
        path = os.path.join(connector_dir(self.home), PAIRING_FILE)
        with self._lock:
            text = read_text_if_exists(path)
            try:
                record = parse(text) if text is not None else None
            except ValueError:
                record = None
            if not isinstance(record, dict) or not isinstance(record.get("hash"), str):
                raise AuthError("access_denied", "no pairing code is waiting; run agent-tabs connector pair on this machine", 403)
            if _number(record.get("expires")) <= self._now() or _number(record.get("tries")) >= PAIRING_TRIES:
                remove_file(path)
                raise AuthError("access_denied", "the pairing code expired; run agent-tabs connector pair again", 403)
            if hmac.compare_digest(_digest(normalize_pairing_code(given)), record["hash"]):
                remove_file(path)
                return
            record["tries"] = _number(record.get("tries")) + 1
            if record["tries"] >= PAIRING_TRIES:
                remove_file(path)
            else:
                write_atomically(path, stringify(record))
        raise AuthError("access_denied", "wrong pairing code", 403)

    # Tokens

    def token(self, form: dict[str, str]) -> dict[str, Any]:
        grant = form.get("grant_type")
        if grant == "authorization_code":
            return self._exchange_code(form)
        if grant == "refresh_token":
            return self._refresh(form)
        raise AuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")

    def _exchange_code(self, form: dict[str, str]) -> dict[str, Any]:
        code = form.get("code") or ""
        verifier = form.get("code_verifier") or ""
        with self._lock:
            found = self._codes.pop(_digest(code), None)
        if found is None or found.expires <= self._now():
            raise AuthError("invalid_grant", "the code is unknown, used or expired")
        request = found.request
        if form.get("client_id") != request.client_id or form.get("redirect_uri") != request.redirect_uri:
            raise AuthError("invalid_grant", "client_id or redirect_uri does not match the authorization")
        if not (43 <= len(verifier) <= 128) or not hmac.compare_digest(pkce_challenge(verifier), request.code_challenge):
            raise AuthError("invalid_grant", "the PKCE code_verifier does not match")
        resource = form.get("resource")
        if resource is not None and resource != self.resource:
            raise AuthError("invalid_target", "resource is not this server")
        return self._issue(request.client_id)

    def _refresh(self, form: dict[str, str]) -> dict[str, Any]:
        refresh = form.get("refresh_token") or ""
        with self._lock:
            data = self._load()
            record = data["refresh"].pop(_digest(refresh), None)
            if not isinstance(record, dict) or _number(record.get("expires")) <= self._now():
                self._save(data)
                raise AuthError("invalid_grant", "the refresh token is unknown, used or expired")
            client_id = record.get("client")
            if form.get("client_id") not in (None, client_id) or client_id not in data["clients"]:
                self._save(data)
                raise AuthError("invalid_grant", "the refresh token belongs to another client")
            self._save(data)
        return self._issue(str(client_id))

    def _issue(self, client_id: str) -> dict[str, Any]:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        with self._lock:
            data = self._load()
            now = self._now()
            data["access"][_digest(access)] = {"client": client_id, "expires": now + ACCESS_TTL_S}
            data["refresh"][_digest(refresh)] = {"client": client_id, "expires": now + REFRESH_TTL_S}
            self._save(data)
        return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL_S, "refresh_token": refresh}

    def verify_access(self, header: str | None) -> bool:
        if header is None:
            return False
        scheme, _, value = header.strip().partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            return False
        record = self._load()["access"].get(_digest(value.strip()))
        return isinstance(record, dict) and _number(record.get("expires")) > self._now()

    def revoke_all(self) -> int:
        with self._lock:
            data = self._load()
            count = len(data["access"]) + len(data["refresh"])
            data["access"] = {}
            data["refresh"] = {}
            data["clients"] = {}
            self._codes = {}
            self._save(data)
        return count


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def valid_public_url(text: str) -> str | None:
    """The connector's public base URL: https, a host name, no port other than 443, no path, query or fragment."""
    try:
        parts = urlsplit(text.strip())
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port not in (None, 443, 8443, 10000):
        return None
    host = parts.hostname.lower()
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"
