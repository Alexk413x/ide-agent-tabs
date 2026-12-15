"""OAuth 2.1 authorization server for the Claude Duet connector.

claude.ai registers itself with Dynamic Client Registration (RFC 7591), sends the person to /authorize with PKCE
(S256 only), and trades the code for tokens. The person approves a sign-in by typing a one-time pairing code that
`agent-tabs connector pair` prints on this machine, so no password exists anywhere. Tokens are stored as SHA-256
hashes in a private file, and `agent-tabs connector revoke` drops them all.

Registration is open to anyone on the internet, so nothing an unpaired client does can touch a paired one: unpaired
clients expire, only unpaired clients are evicted, and wrong pairing codes count against the client that sent them,
never against the code itself. State files are changed under a file lock, because `pair` and `revoke` run in other
processes.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from collections.abc import Iterator
from typing import Any, Callable, NamedTuple
from urllib.parse import urlencode, urlsplit

from ..files import file_lock, read_text_if_exists, remove_file, write_atomically
from ..jsjson import parse, stringify

CALLBACK_URIS = ("https://claude.ai/api/mcp/auth_callback",)
CONNECTOR_DIR = "connector"
STATE_FILE = "state.json"
PAIRING_FILE = "pairing.json"
WORKSPACE_DIR = "workspace"
ACCESS_TTL_S = 3600
REFRESH_TTL_S = 30 * 24 * 3600
CODE_TTL_S = 120
PAIRING_TTL_S = 600
PAIRING_TRIES = 3
PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_LENGTH = 8
PAIRING_KDF_ROUNDS = 200_000
PENDING_CLIENT_TTL_S = 600
MAX_PENDING_CLIENTS = 32
MAX_PAIRED_CLIENTS = 8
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


def connector_workspace(home: str) -> str:
    """The folder the connector's session works in. `connector serve` adds it to network.outboundFolders."""
    return os.path.join(connector_dir(home), WORKSPACE_DIR)


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


def valid_verifier(verifier: str) -> bool:
    return _VERIFIER.fullmatch(verifier) is not None


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _pairing_hash(code: str, salt: str) -> str:
    # A salted slow hash: the code is short enough to type, so a leaked pairing.json must not give it away.
    return hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), bytes.fromhex(salt), PAIRING_KDF_ROUNDS).hex()


def normalize_pairing_code(text: str) -> str:
    return "".join(ch for ch in text.upper() if ch.isalnum())


def new_pairing_code(home: str, now: Callable[[], float] = time.time) -> str:
    """Start a pairing: write a fresh code's hash, replacing any earlier code, and return the code to show."""
    code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_LENGTH))
    salt = secrets.token_hex(16)
    record = {"salt": salt, "hash": _pairing_hash(code, salt), "expires": now() + PAIRING_TTL_S}
    path = os.path.join(connector_dir(home), PAIRING_FILE)
    with file_lock(path):
        write_atomically(path, stringify(record))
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
        for key in ("clients", "access", "refresh", "used", "dropped"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        return data

    def _save(self, data: dict[str, Any]) -> None:
        now = self._now()
        for key in ("access", "refresh", "used", "dropped"):
            data[key] = {k: v for k, v in data[key].items() if isinstance(v, dict) and _number(v.get("expires")) > now}
        data["clients"] = {k: v for k, v in data["clients"].items() if isinstance(v, dict) and self._client_kept(v, now)}
        write_atomically(self._state_path(), stringify(data))

    def _client_kept(self, client: dict[str, Any], now: float) -> bool:
        return client.get("paired") is True or _number(client.get("createdAt")) > now - PENDING_CLIENT_TTL_S

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """The in-process lock and the cross-process file lock, for any read, change and write of state.json."""
        with self._lock, file_lock(self._state_path()):
            yield

    # Registration (RFC 7591)

    def check_registration(self, metadata: Any) -> list[str]:
        """Validate a registration without storing anything, so a bad one costs nothing. Returns its redirect URIs."""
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
        return [str(u) for u in uris]

    def register(self, metadata: Any) -> dict[str, Any]:
        uris = self.check_registration(metadata)
        name = metadata.get("client_name")
        name = name[:MAX_NAME_CHARS] if isinstance(name, str) else "client"
        with self._locked():
            data = self._load()
            now = self._now()
            clients = {k: v for k, v in data["clients"].items() if isinstance(v, dict) and self._client_kept(v, now)}
            pending = [c for c in clients if clients[c].get("paired") is not True]
            if len(pending) >= MAX_PENDING_CLIENTS:
                # Only an unpaired client can be pushed out, so registering many clients never drops a paired one.
                del clients[min(pending, key=lambda c: _number(clients[c].get("createdAt")))]
            client_id = "duet-" + secrets.token_urlsafe(16)
            issued = int(now)
            clients[client_id] = {"redirectUris": list(uris), "name": name, "createdAt": issued, "tries": 0}
            data["clients"] = clients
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

    def _is_this_resource(self, given: str) -> bool:
        # claude.ai sends the canonical form of the URL the person entered: lowercase scheme and host, no trailing
        # slash. Compare canonical forms rather than bytes, so a typed capital or slash doesn't fail the sign-in.
        try:
            parts = urlsplit(given.strip())
        except ValueError:
            return False
        if parts.query or parts.fragment or parts.username or parts.password:
            return False
        try:
            port = parts.port
        except ValueError:
            return False
        if parts.scheme.lower() != "https" or not parts.hostname or port not in (None, 443):
            return False
        return f"https://{parts.hostname.lower()}{parts.path.rstrip('/')}" == self.resource

    def check_authorize(self, given: dict[str, Any]) -> AuthRequest:
        """Validate an /authorize request. A failure before the redirect URI is known to be good is never redirected."""
        client_id = _text(given, "client_id", 64)
        redirect_uri = _text(given, "redirect_uri", 256)
        if client_id is None or redirect_uri is None:
            raise AuthError("invalid_request", "client_id and redirect_uri are required")
        client = self._load()["clients"].get(client_id)
        if not isinstance(client, dict) or not self._client_kept(client, self._now()):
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
        if resource is not None and not self._is_this_resource(resource):
            raise AuthError("invalid_target", "resource is not this server")
        return AuthRequest(client_id, redirect_uri, challenge, _text(given, "state", MAX_STATE_CHARS), resource)

    def approve(self, request: AuthRequest, pairing_code: str) -> str:
        """Check the pairing code, use it up, and return the redirect URL that carries the authorization code."""
        self._use_pairing(request.client_id, pairing_code)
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

    def _use_pairing(self, client_id: str, given: str) -> None:
        """Check a pairing code for one client. Wrong codes count against that client, which is locked after
        PAIRING_TRIES; the code itself stays good for the person, so a stranger's guesses can't burn it."""
        path = os.path.join(connector_dir(self.home), PAIRING_FILE)
        with self._locked():
            data = self._load()
            client = data["clients"].get(client_id)
            if not isinstance(client, dict) or not self._client_kept(client, self._now()):
                raise AuthError("access_denied", "this sign-in expired; start connecting again from Claude", 403)
            if _number(client.get("tries")) >= PAIRING_TRIES:
                raise AuthError("access_denied", "too many wrong codes for this sign-in; start connecting again from Claude", 403)
            with file_lock(path):
                text = read_text_if_exists(path)
                try:
                    record = parse(text) if text is not None else None
                except ValueError:
                    record = None
                if not isinstance(record, dict) or not isinstance(record.get("hash"), str) or not isinstance(record.get("salt"), str):
                    raise AuthError("access_denied", "no pairing code is waiting; run agent-tabs connector pair on this machine", 403)
                if _number(record.get("expires")) <= self._now():
                    remove_file(path)
                    raise AuthError("access_denied", "the pairing code expired; run agent-tabs connector pair again", 403)
                try:
                    given_hash = _pairing_hash(normalize_pairing_code(given)[: PAIRING_LENGTH * 2], record["salt"])
                except ValueError:
                    given_hash = ""
                if hmac.compare_digest(given_hash, record["hash"]):
                    remove_file(path)
                    client["paired"] = True
                    client["pairedAt"] = int(self._now())
                    client["tries"] = 0
                    self._save(data)
                    self._trim_paired(data)
                    return
            client["tries"] = _number(client.get("tries")) + 1
            self._save(data)
        raise AuthError("access_denied", "wrong pairing code", 403)

    def _trim_paired(self, data: dict[str, Any]) -> None:
        # Only the person can pair a client, so this cap only drops their own oldest connection.
        clients = data["clients"]
        paired = sorted((c for c in clients if clients[c].get("paired") is True), key=lambda c: _number(clients[c].get("pairedAt")))
        dropped = paired[: max(0, len(paired) - MAX_PAIRED_CLIENTS)]
        if not dropped:
            return
        for client_id in dropped:
            del clients[client_id]
        for key in ("access", "refresh"):
            data[key] = {k: v for k, v in data[key].items() if v.get("client") not in dropped}
        self._save(data)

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
        if not valid_verifier(verifier) or not hmac.compare_digest(pkce_challenge(verifier), request.code_challenge):
            raise AuthError("invalid_grant", "the PKCE code_verifier does not match")
        resource = form.get("resource")
        if resource is not None and not self._is_this_resource(resource):
            raise AuthError("invalid_target", "resource is not this server")
        return self._issue(request.client_id, secrets.token_hex(8))

    def _refresh(self, form: dict[str, str]) -> dict[str, Any]:
        refresh = form.get("refresh_token") or ""
        digest = _digest(refresh)
        with self._locked():
            data = self._load()
            reused = data["used"].get(digest)
            if isinstance(reused, dict):
                # A rotated refresh token came back: someone holds a copy, so the whole grant ends (OAuth 2.1 4.3.1).
                self._drop_family(data, reused.get("family"))
                self._save(data)
                raise AuthError("invalid_grant", "the refresh token was already used; the connection was revoked")
            record = data["refresh"].pop(digest, None)
            if not isinstance(record, dict) or _number(record.get("expires")) <= self._now():
                self._save(data)
                raise AuthError("invalid_grant", "the refresh token is unknown, used or expired")
            client_id = record.get("client")
            family = record.get("family")
            data["used"][digest] = {"family": family, "expires": record.get("expires")}
            client = data["clients"].get(client_id) if isinstance(client_id, str) else None
            if form.get("client_id") not in (None, client_id) or not isinstance(client, dict) or client.get("paired") is not True:
                self._save(data)
                raise AuthError("invalid_grant", "the refresh token belongs to another client")
            self._save(data)
        return self._issue(str(client_id), str(family))

    def _drop_family(self, data: dict[str, Any], family: Any) -> None:
        if not isinstance(family, str):
            return
        for key in ("access", "refresh"):
            data[key] = {k: v for k, v in data[key].items() if v.get("family") != family}
        # A refresh of the same grant that is racing this one must not write fresh tokens after it ends.
        data["dropped"][family] = {"expires": self._now() + REFRESH_TTL_S}

    def _issue(self, client_id: str, family: str) -> dict[str, Any]:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        with self._locked():
            data = self._load()
            client = data["clients"].get(client_id)
            if not isinstance(client, dict) or client.get("paired") is not True:
                # The client was revoked after its code was issued, possibly by `revoke` in another process.
                raise AuthError("invalid_grant", "this client is no longer connected")
            if family in data["dropped"]:
                raise AuthError("invalid_grant", "the refresh token was already used; the connection was revoked")
            now = self._now()
            data["access"][_digest(access)] = {"client": client_id, "family": family, "expires": now + ACCESS_TTL_S}
            data["refresh"][_digest(refresh)] = {"client": client_id, "family": family, "expires": now + REFRESH_TTL_S}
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
        with self._locked():
            data = self._load()
            count = len(data["access"]) + len(data["refresh"])
            data["access"] = {}
            data["refresh"] = {}
            data["used"] = {}
            data["clients"] = {}
            self._codes = {}
            self._save(data)
        # A pairing code shown before the revoke must not connect anyone after it.
        remove_file(os.path.join(connector_dir(self.home), PAIRING_FILE))
        return count


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def valid_public_url(text: str) -> str | None:
    """The connector's public base URL: https, a host name, port 443, no path, query or fragment.

    claude.ai calls connectors on port 443 only, so a Funnel on 8443 or 10000 could never be reached.
    """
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
    if port not in (None, 443):
        return None
    return f"https://{parts.hostname.lower()}"
