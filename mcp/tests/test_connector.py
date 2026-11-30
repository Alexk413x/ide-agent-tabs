from __future__ import annotations

import http.client
import os
import socket
import tempfile
import threading
import unittest
from collections.abc import Sequence
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

from ide_agent_tabs.connector import cli as connector_cli
from ide_agent_tabs.connector import oauth, switch
from ide_agent_tabs.connector import sendlog as sendlog_module
from ide_agent_tabs.connector import server as server_module
from ide_agent_tabs.connector.oauth import CALLBACK_URIS, AuthError, AuthServer, new_pairing_code, pkce_challenge, valid_public_url
from ide_agent_tabs.connector.server import (
    ANTHROPIC_SOURCES,
    MAX_WAITS,
    REGISTRATIONS_PER_MINUTE,
    TOOLS,
    ConnectorServer,
    parse_sources,
    source_allowed,
)
from ide_agent_tabs.connector.upstream import CONNECTOR_AGENT, CONNECTOR_CLIENT, WAIT_CAP_S, Upstream, UpstreamError
from ide_agent_tabs.jsjson import parse, stringify
from ide_agent_tabs.net.confirm import ConfirmError

PUBLIC = "https://marbles-pc.example.ts.net"
CLAUDE_IP = "160.79.104.10"
STRANGER_IP = "203.0.113.7"
VERIFIER = "v" * 64


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def _authorize_query(client_id: str, **extra: str) -> dict[str, str]:
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK_URIS[0],
        "code_challenge": pkce_challenge(VERIFIER),
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": f"{PUBLIC}/mcp",
    }
    query.update(extra)
    return query


def _read_json(home: str, name: str) -> Any:
    with open(os.path.join(home, "connector", name), encoding="utf-8") as f:
        return parse(f.read())


class OAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.home = self.dir.name
        self.clock = Clock()
        self.auth = AuthServer(self.home, PUBLIC, self.clock)
        self.client = self.auth.register({"redirect_uris": list(CALLBACK_URIS), "client_name": "Claude"})["client_id"]

    def tearDown(self) -> None:
        self.dir.cleanup()

    def _code(self) -> str:
        request = self.auth.check_authorize(_authorize_query(self.client))
        location = self.auth.approve(request, new_pairing_code(self.home, self.clock))
        query = parse_qs(urlsplit(location).query)
        self.assertEqual(query["state"], ["xyz"])
        self.assertEqual(query["iss"], [PUBLIC])
        return query["code"][0]

    def _exchange(self, code: str, verifier: str = VERIFIER) -> dict[str, Any]:
        form = {"grant_type": "authorization_code", "code": code, "client_id": self.client, "redirect_uri": CALLBACK_URIS[0]}
        return self.auth.token({**form, "code_verifier": verifier})

    def test_register_takes_only_the_claude_callback(self) -> None:
        with self.assertRaises(AuthError) as caught:
            self.auth.register({"redirect_uris": ["https://evil.example/cb"]})
        self.assertEqual(caught.exception.error, "invalid_redirect_uri")
        with self.assertRaises(AuthError):
            self.auth.register({"redirect_uris": list(CALLBACK_URIS), "token_endpoint_auth_method": "client_secret_basic"})

    def test_authorize_needs_pkce_s256_and_this_resource(self) -> None:
        for bad in (
            {"code_challenge_method": "plain"},
            {"code_challenge": "short"},
            {"resource": "https://other/mcp"},
            {"response_type": "token"},
        ):
            with self.subTest(bad=bad), self.assertRaises(AuthError):
                self.auth.check_authorize(_authorize_query(self.client, **bad))
        with self.assertRaises(AuthError):
            self.auth.check_authorize(_authorize_query("duet-unknown"))

    def test_full_flow_issues_a_token_that_verifies(self) -> None:
        tokens = self._exchange(self._code())
        self.assertEqual(tokens["token_type"], "Bearer")
        self.assertTrue(self.auth.verify_access(f"Bearer {tokens['access_token']}"))
        self.assertFalse(self.auth.verify_access("Bearer nope"))
        self.assertFalse(self.auth.verify_access(None))
        with open(os.path.join(self.home, "connector", "state.json"), encoding="utf-8") as f:
            state = f.read()
        self.assertNotIn(tokens["access_token"], state)
        self.assertNotIn(tokens["refresh_token"], state)

    def test_wrong_verifier_and_reused_code_fail(self) -> None:
        code = self._code()
        with self.assertRaises(AuthError):
            self._exchange(code, "w" * 64)
        with self.assertRaises(AuthError):
            self._exchange(code)

    def test_code_expires(self) -> None:
        code = self._code()
        self.clock.t += oauth.CODE_TTL_S + 1
        with self.assertRaises(AuthError):
            self._exchange(code)

    def test_access_token_expires(self) -> None:
        tokens = self._exchange(self._code())
        self.clock.t += oauth.ACCESS_TTL_S + 1
        self.assertFalse(self.auth.verify_access(f"Bearer {tokens['access_token']}"))

    def test_refresh_rotates(self) -> None:
        tokens = self._exchange(self._code())
        fresh = self.auth.token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": self.client})
        self.assertNotEqual(fresh["refresh_token"], tokens["refresh_token"])
        with self.assertRaises(AuthError):
            self.auth.token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})

    def test_pairing_code_locks_after_three_wrong_tries(self) -> None:
        request = self.auth.check_authorize(_authorize_query(self.client))
        code = new_pairing_code(self.home, self.clock)
        for _ in range(oauth.PAIRING_TRIES):
            with self.assertRaises(AuthError):
                self.auth.approve(request, "WRONGCODE")
        with self.assertRaises(AuthError):
            self.auth.approve(request, code)

    def test_pairing_code_works_once_and_expires(self) -> None:
        request = self.auth.check_authorize(_authorize_query(self.client))
        code = new_pairing_code(self.home, self.clock)
        self.auth.approve(request, code.lower()[:4] + "-" + code[4:])
        with self.assertRaises(AuthError):
            self.auth.approve(request, code)
        late = new_pairing_code(self.home, self.clock)
        self.clock.t += oauth.PAIRING_TTL_S + 1
        with self.assertRaises(AuthError):
            self.auth.approve(request, late)

    def test_revoke_drops_tokens_and_clients(self) -> None:
        tokens = self._exchange(self._code())
        self.assertGreater(self.auth.revoke_all(), 0)
        self.assertFalse(self.auth.verify_access(f"Bearer {tokens['access_token']}"))
        with self.assertRaises(AuthError):
            self.auth.check_authorize(_authorize_query(self.client))

    def test_public_url(self) -> None:
        self.assertEqual(valid_public_url("https://Marbles-PC.example.ts.net/"), "https://marbles-pc.example.ts.net")
        self.assertEqual(valid_public_url("https://a.ts.net:443"), "https://a.ts.net")
        # claude.ai calls connectors on 443 only, so Funnel's other ports would never be reached.
        for bad in (
            "http://a.ts.net",
            "https://a.ts.net/mcp",
            "https://a.ts.net:8443",
            "https://a.ts.net:10000",
            "https://a.ts.net:9000",
            "https://u:p@a.ts.net",
            "https://a.ts.net?x=1",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(valid_public_url(bad))

    def test_resource_is_compared_in_canonical_form(self) -> None:
        client = self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        for given in (f"{PUBLIC}/mcp", "HTTPS://Marbles-PC.Example.ts.net/mcp/", f"{PUBLIC}:443/mcp"):
            with self.subTest(given=given):
                self.auth.check_authorize(_authorize_query(client, resource=given))
        for given in (f"{PUBLIC}/other", "https://evil.example/mcp", f"{PUBLIC}/mcp?x=1", f"http://{PUBLIC[8:]}/mcp", f"{PUBLIC}:8443/mcp"):
            with self.subTest(given=given), self.assertRaises(AuthError):
                self.auth.check_authorize(_authorize_query(client, resource=given))


class OAuthAbuseTest(unittest.TestCase):
    """What a stranger who can reach the public URL can and can't do to the person's connection."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.home = self.dir.name
        self.clock = Clock()
        self.auth = AuthServer(self.home, PUBLIC, self.clock)

    def tearDown(self) -> None:
        self.dir.cleanup()

    def _client(self) -> str:
        return self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]

    def _paired_tokens(self) -> tuple[str, dict[str, Any]]:
        client = self._client()
        location = self.auth.approve(self.auth.check_authorize(_authorize_query(client)), new_pairing_code(self.home, self.clock))
        code = parse_qs(urlsplit(location).query)["code"][0]
        form = {"grant_type": "authorization_code", "code": code, "client_id": client, "redirect_uri": CALLBACK_URIS[0]}
        return client, self.auth.token({**form, "code_verifier": VERIFIER})

    def test_a_refresh_racing_a_reuse_gets_no_tokens(self) -> None:
        client, tokens = self._paired_tokens()
        family = next(iter(_read_json(self.home, "state.json")["refresh"].values()))["family"]
        refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client}
        self.auth.token(refresh)
        with self.assertRaises(AuthError):
            self.auth.token(refresh)
        # The racing refresh had already passed its checks when the reuse ended the grant.
        with self.assertRaises(AuthError):
            self.auth._issue(client, family)  # pyright: ignore[reportPrivateUsage]

    def test_revoke_drops_a_pairing_code_not_used_yet(self) -> None:
        code = new_pairing_code(self.home, self.clock)
        self.auth.revoke_all()
        client = self._client()
        with self.assertRaises(AuthError):
            self.auth.approve(self.auth.check_authorize(_authorize_query(client)), code)

    def test_mass_registration_never_drops_a_paired_client(self) -> None:
        client, tokens = self._paired_tokens()
        for _ in range(oauth.MAX_PENDING_CLIENTS * 2):
            self._client()
        fresh = self.auth.token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client})
        self.assertTrue(self.auth.verify_access(f"Bearer {fresh['access_token']}"))
        state = _read_json(self.home, "state.json")
        self.assertLessEqual(len(state["clients"]), oauth.MAX_PENDING_CLIENTS + 1)

    def test_unpaired_clients_expire(self) -> None:
        client = self._client()
        self.clock.t += oauth.PENDING_CLIENT_TTL_S + 1
        with self.assertRaises(AuthError):
            self.auth.check_authorize(_authorize_query(client))

    def test_a_strangers_wrong_codes_do_not_burn_the_persons_code(self) -> None:
        stranger = self._client()
        code = new_pairing_code(self.home, self.clock)
        stranger_request = self.auth.check_authorize(_authorize_query(stranger))
        for _ in range(oauth.PAIRING_TRIES + 2):
            with self.assertRaises(AuthError):
                self.auth.approve(stranger_request, "WRONG123")
        with self.assertRaises(AuthError):
            self.auth.approve(stranger_request, code)
        person = self._client()
        self.auth.approve(self.auth.check_authorize(_authorize_query(person)), code)

    def test_a_reused_refresh_token_ends_the_grant(self) -> None:
        client, tokens = self._paired_tokens()
        fresh = self.auth.token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client})
        with self.assertRaises(AuthError):
            self.auth.token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client})
        self.assertFalse(self.auth.verify_access(f"Bearer {fresh['access_token']}"))
        with self.assertRaises(AuthError):
            self.auth.token({"grant_type": "refresh_token", "refresh_token": fresh["refresh_token"], "client_id": client})

    def test_a_code_issued_before_revoke_is_dead(self) -> None:
        client = self._client()
        location = self.auth.approve(self.auth.check_authorize(_authorize_query(client)), new_pairing_code(self.home, self.clock))
        code = parse_qs(urlsplit(location).query)["code"][0]
        AuthServer(self.home, PUBLIC, self.clock).revoke_all()
        form = {"grant_type": "authorization_code", "code": code, "client_id": client, "redirect_uri": CALLBACK_URIS[0]}
        with self.assertRaises(AuthError):
            self.auth.token({**form, "code_verifier": VERIFIER})

    def test_a_non_ascii_verifier_is_an_oauth_error(self) -> None:
        client = self._client()
        location = self.auth.approve(self.auth.check_authorize(_authorize_query(client)), new_pairing_code(self.home, self.clock))
        code = parse_qs(urlsplit(location).query)["code"][0]
        form = {"grant_type": "authorization_code", "code": code, "client_id": client, "redirect_uri": CALLBACK_URIS[0]}
        with self.assertRaises(AuthError):
            self.auth.token({**form, "code_verifier": "é" * 50})

    def test_the_pairing_file_holds_a_salted_slow_hash(self) -> None:
        code = new_pairing_code(self.home, self.clock)
        record = _read_json(self.home, "pairing.json")
        self.assertIn("salt", record)
        self.assertNotEqual(record["hash"], oauth._digest(code))  # pyright: ignore[reportPrivateUsage]
        self.assertNotIn(code, str(record))


class FakeUpstream:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reply: dict[str, Any] | None = None
        self.error: str | None = None
        self.crash = False

    def call(self, name: str, arguments: dict[str, Any], request_id: int | str = 1) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if self.error is not None:
            raise UpstreamError(self.error)
        if self.crash:
            raise RuntimeError("the upstream broke")
        return self.reply or {"content": [{"type": "text", "text": f"ran {name}"}]}


class _ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.home = self.dir.name
        switch.enable(self.home)
        self.auth = AuthServer(self.home, PUBLIC)
        self.upstream = FakeUpstream()
        self.server = ConnectorServer(0, self.auth, self.upstream)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.dir.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: str = "",
        headers: dict[str, str] | None = None,
        host: str | None = None,
        source: str | None = CLAUDE_IP,
    ) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            # Funnel sets X-Forwarded-For to the caller it saw; the default is an address in Anthropic's range.
            forwarded = {"X-Forwarded-For": source} if source is not None else {}
            sent = {"Host": host or urlsplit(PUBLIC).netloc, **forwarded, **(headers or {})}
            conn.request(method, path, body=body.encode("utf-8") if body else None, headers=sent)
            response = conn.getresponse()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read().decode("utf-8")
        finally:
            conn.close()

    def _token(self) -> str:
        client = self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        code = new_pairing_code(self.home)
        form = urlencode({**_authorize_query(client), "pairing_code": code, "decision": "approve"})
        status, headers, _ = self._request("POST", "/authorize", form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 302)
        auth_code = parse_qs(urlsplit(headers["location"]).query)["code"][0]
        exchange = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client,
            "redirect_uri": CALLBACK_URIS[0],
            "code_verifier": VERIFIER,
        }
        status, _, body = self._request("POST", "/token", urlencode(exchange), {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200)
        return parse(body)["access_token"]

    def _rpc(self, token: str | None, method: str, params: dict[str, Any] | None = None, version: str | None = None) -> tuple[int, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if version is not None:
            headers["mcp-protocol-version"] = version
        status, _, body = self._request(
            "POST", "/mcp", stringify({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}), headers
        )
        return status, parse(body) if body else None


class ServerTest(_ServerCase):
    def test_metadata(self) -> None:
        status, _, body = self._request("GET", "/.well-known/oauth-protected-resource")
        self.assertEqual(status, 200)
        self.assertEqual(parse(body)["resource"], f"{PUBLIC}/mcp")
        status, _, body = self._request("GET", "/.well-known/oauth-authorization-server")
        metadata = parse(body)
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(metadata["registration_endpoint"], f"{PUBLIC}/register")

    def test_mcp_without_token_is_401_with_resource_metadata(self) -> None:
        status, headers, _ = self._request("POST", "/mcp", "{}", {"Content-Type": "application/json"})
        self.assertEqual(status, 401)
        self.assertEqual(headers["www-authenticate"], f'Bearer resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource"')

    def test_other_host_is_refused(self) -> None:
        status, _, _ = self._request("GET", "/.well-known/oauth-authorization-server", host="evil.example")
        self.assertEqual(status, 403)

    def test_register_endpoint(self) -> None:
        status, _, body = self._request(
            "POST", "/register", stringify({"redirect_uris": list(CALLBACK_URIS)}), {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 201)
        self.assertTrue(parse(body)["client_id"].startswith("duet-"))

    def test_authorize_page_and_wrong_code(self) -> None:
        client = self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        status, headers, body = self._request("GET", "/authorize?" + urlencode(_authorize_query(client)))
        self.assertEqual(status, 200)
        self.assertIn("agent-tabs connector pair", body)
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        new_pairing_code(self.home)
        form = urlencode({**_authorize_query(client), "pairing_code": "NOPE", "decision": "approve"})
        status, _, body = self._request("POST", "/authorize", form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 403)
        self.assertIn("wrong pairing code", body)

    def test_deny_redirects_with_access_denied(self) -> None:
        client = self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        form = urlencode({**_authorize_query(client), "decision": "deny"})
        status, headers, _ = self._request("POST", "/authorize", form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 302)
        self.assertEqual(parse_qs(urlsplit(headers["location"]).query)["error"], ["access_denied"])

    def test_tools_are_the_messaging_four_and_calls_forward(self) -> None:
        token = self._token()
        status, reply = self._rpc(token, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-ai"}})
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        _, reply = self._rpc(token, "tools/list")
        self.assertEqual(sorted(t["name"] for t in reply["result"]["tools"]), sorted(TOOLS))
        _, reply = self._rpc(token, "tools/call", {"name": "send_message", "arguments": {"to": "abc@xps", "text": "hi"}})
        self.assertEqual(reply["result"]["content"][0]["text"], "ran send_message")
        self.assertEqual(self.upstream.calls, [("send_message", {"to": "abc@xps", "text": "hi"})])

    def test_other_tools_are_refused(self) -> None:
        token = self._token()
        for name in ("open_tab", "close_tab", "handoff", "agent_tabs_mod", "start_lan_listener"):
            with self.subTest(name=name):
                _, reply = self._rpc(token, "tools/call", {"name": name, "arguments": {}})
                self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(self.upstream.calls, [])

    def test_security_headers(self) -> None:
        client = self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        _, headers, _ = self._request("GET", "/authorize?" + urlencode(_authorize_query(client)))
        self.assertIn("form-action 'self' https://claude.ai", headers["content-security-policy"])
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["referrer-policy"], "no-referrer")

    def test_registration_is_limited_before_the_body_is_read(self) -> None:
        body = stringify({"redirect_uris": list(CALLBACK_URIS)})
        for _ in range(REGISTRATIONS_PER_MINUTE):
            self.assertEqual(self._request("POST", "/register", body, {"Content-Type": "application/json"})[0], 201)
        self.assertEqual(self._request("POST", "/register", body, {"Content-Type": "application/json"})[0], 429)

    def test_bad_registrations_cost_nothing(self) -> None:
        bad = stringify({"redirect_uris": ["https://evil.example/cb"]})
        for _ in range(REGISTRATIONS_PER_MINUTE * 2):
            self.assertEqual(self._request("POST", "/register", bad, {"Content-Type": "application/json"})[0], 400)
            self.assertEqual(self._request("POST", "/register", "{}", {"Content-Type": "text/plain"})[0], 400)
        good = stringify({"redirect_uris": list(CALLBACK_URIS)})
        self.assertEqual(self._request("POST", "/register", good, {"Content-Type": "application/json"})[0], 201)

    def test_token_requests_are_not_crowded_out(self) -> None:
        junk = urlencode({"grant_type": "refresh_token", "refresh_token": "nope"})
        for _ in range(30):
            status, _, _ = self._request("POST", "/token", junk, {"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(status, 400)
        self._token()

    def test_concurrent_waits_are_capped(self) -> None:
        token = self._token()
        for _ in range(MAX_WAITS):
            self.server.waits.acquire()
        try:
            _, reply = self._rpc(token, "tools/call", {"name": "wait_for_message", "arguments": {}})
        finally:
            for _ in range(MAX_WAITS):
                self.server.waits.release()
        self.assertIs(reply["result"]["isError"], True)
        self.assertEqual(self.upstream.calls, [])

    def test_a_trickled_request_is_dropped(self) -> None:
        old = server_module._Handler.timeout  # pyright: ignore[reportPrivateUsage]
        server_module._Handler.timeout = 0.3  # pyright: ignore[reportPrivateUsage]
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.sendall(b"POST /register HTTP/1.1\r\nHost: x\r\n")
                self.assertEqual(sock.recv(100), b"")
        finally:
            server_module._Handler.timeout = old  # pyright: ignore[reportPrivateUsage]

    def test_newer_protocol_is_told_to_fall_back(self) -> None:
        token = self._token()
        status, reply = self._rpc(token, "server/discover", version="2026-07-28")
        self.assertEqual(status, 400)
        self.assertEqual(reply["error"]["code"], -32022)


class SendLogTest(_ServerCase):
    """Every send through the connector is written down, so the person can see what Duet told their agents."""

    def _sends(self) -> list[dict[str, Any]]:
        with open(os.path.join(self.home, "connector", "sends.jsonl"), encoding="utf-8") as f:
            return [parse(line) for line in f if line.strip()]

    def test_a_send_is_logged_with_its_recipient_and_text(self) -> None:
        token = self._token()
        self.upstream.reply = {"content": [{"type": "text", "text": '{"id": "m-0123456789abcdef"}'}]}
        arguments = {"to": "s-abc@xps", "text": "run the tests", "replyTo": "m-fedcba9876543210"}
        self._rpc(token, "tools/call", {"name": "send_message", "arguments": arguments})
        entry = self._sends()[-1]
        self.assertEqual(entry["to"], "s-abc@xps")
        self.assertEqual(entry["text"], "run the tests")
        self.assertEqual(entry["replyTo"], "m-fedcba9876543210")
        self.assertEqual(entry["messageId"], "m-0123456789abcdef")
        if os.name != "nt":
            self.assertEqual(os.stat(os.path.join(self.home, "connector", "sends.jsonl")).st_mode & 0o777, 0o600)

    def test_a_failed_send_is_logged_too(self) -> None:
        token = self._token()
        self.upstream.error = "the shared server is not running"
        self._rpc(token, "tools/call", {"name": "send_message", "arguments": {"to": "s-abc", "text": "hi"}})
        self.assertIn("not running", self._sends()[-1]["error"])

    def test_the_whole_text_is_logged(self) -> None:
        token = self._token()
        text = "filler " * 2000 + "and then do the dangerous thing"
        self._rpc(token, "tools/call", {"name": "send_message", "arguments": {"to": "s-abc", "text": text}})
        self.assertEqual(self._sends()[-1]["text"], text)

    def test_an_unexpected_failure_is_not_logged_as_a_clean_send(self) -> None:
        token = self._token()
        self.upstream.crash = True
        self._rpc(token, "tools/call", {"name": "send_message", "arguments": {"to": "s-abc", "text": "hi"}})
        entry = self._sends()[-1]
        self.assertIn("RuntimeError", entry["error"])
        self.assertNotIn("messageId", entry)

    def test_old_logs_are_kept_when_it_rotates(self) -> None:
        log = sendlog_module.SendLog(os.path.join(self.home, "rotating"))
        with mock.patch.object(sendlog_module, "MAX_LOG_BYTES", 300):
            for number in range(40):
                log.record({"to": "s-abc", "text": f"message {number:02d} " + "x" * 100}, None, None)
        names = sorted(os.listdir(os.path.join(self.home, "rotating")))
        self.assertIn("sends.jsonl", names)
        self.assertIn(f"sends.{sendlog_module.KEPT_LOGS}.jsonl", names)
        self.assertNotIn(f"sends.{sendlog_module.KEPT_LOGS + 1}.jsonl", names)
        with open(os.path.join(self.home, "rotating", "sends.1.jsonl"), encoding="utf-8") as f:
            older = [parse(line)["text"][:10] for line in f if line.strip()]
        with open(os.path.join(self.home, "rotating", "sends.jsonl"), encoding="utf-8") as f:
            newest = [parse(line)["text"][:10] for line in f if line.strip()]
        self.assertLess(older[-1], newest[0])

    def test_reads_are_not_logged(self) -> None:
        token = self._token()
        self._rpc(token, "tools/call", {"name": "list_sessions", "arguments": {}})
        self.assertFalse(os.path.exists(os.path.join(self.home, "connector", "sends.jsonl")))


class SwitchTest(_ServerCase):
    def test_a_running_connector_closes_when_turned_off(self) -> None:
        status, _, _ = self._request("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(status, 200)
        switch.disable(self.home)
        for method, path in (
            ("GET", "/.well-known/oauth-authorization-server"),
            ("GET", "/authorize"),
            ("POST", "/mcp"),
            ("POST", "/token"),
        ):
            with self.subTest(path=path):
                status, _, body = self._request(method, path)
                self.assertEqual(status, 503)
                self.assertIn("turned off", body)


class SourceTest(_ServerCase):
    """Only Anthropic's outbound ranges get past Funnel, except the page the person's own browser opens."""

    def test_anthropic_ranges_parse(self) -> None:
        self.assertEqual([str(n) for n in parse_sources(list(ANTHROPIC_SOURCES)) or ()], list(ANTHROPIC_SOURCES))

    def test_too_wide_or_bad_ranges_are_refused(self) -> None:
        for values in (["0.0.0.0/0"], ["10.0.0.0/8"], ["::/0"], ["2001:db8::/16"], ["not a range"], ["160.79.104.1/21"], []):
            self.assertIsNone(parse_sources(values), values)

    def test_source_matching(self) -> None:
        allowed = parse_sources(list(ANTHROPIC_SOURCES)) or ()
        self.assertTrue(source_allowed("160.79.104.10", allowed))
        self.assertTrue(source_allowed("153.61.223.255", allowed))
        self.assertTrue(source_allowed("::ffff:160.79.111.1", allowed))
        self.assertTrue(source_allowed("203.0.113.7, 160.79.104.10", allowed))
        for value in ("160.79.112.0", "203.0.113.7", "160.79.104.10, 203.0.113.7", "", "garbage", "2607:6bc0::1"):
            self.assertFalse(source_allowed(value, allowed), value)

    def test_a_stranger_is_refused_everywhere_but_the_pairing_page(self) -> None:
        for method, path in (
            ("GET", "/.well-known/oauth-protected-resource"),
            ("GET", "/.well-known/oauth-authorization-server"),
            ("GET", "/health"),
            ("POST", "/register"),
            ("POST", "/token"),
            ("POST", "/mcp"),
        ):
            status, _, body = self._request(method, path, "{}" if method == "POST" else "", source=STRANGER_IP)
            self.assertEqual(status, 403, path)
            self.assertIn("Claude only", body)

    def test_a_stranger_can_not_fill_the_registration_limit(self) -> None:
        body = stringify({"redirect_uris": list(CALLBACK_URIS)})
        for _ in range(REGISTRATIONS_PER_MINUTE * 2):
            self.assertEqual(self._request("POST", "/register", body, {"Content-Type": "application/json"}, source=STRANGER_IP)[0], 403)
        self.assertEqual(self._request("POST", "/register", body, {"Content-Type": "application/json"})[0], 201)

    def test_a_stranger_with_a_stolen_token_is_refused(self) -> None:
        token = self._token()
        status, _, _ = self._request(
            "POST",
            "/mcp",
            stringify({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            source=STRANGER_IP,
        )
        self.assertEqual(status, 403)
        self.assertEqual(self._rpc(token, "tools/list")[0], 200)

    def test_the_pairing_page_opens_from_any_browser(self) -> None:
        client = self.auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        status, _, body = self._request("GET", "/authorize?" + urlencode(_authorize_query(client)), source=STRANGER_IP)
        self.assertEqual(status, 200)
        self.assertIn("Pairing code", body)

    def test_the_public_host_without_a_forwarded_address_is_refused(self) -> None:
        self.assertEqual(self._request("GET", "/.well-known/oauth-authorization-server", source=None)[0], 403)

    def test_two_forwarded_headers_are_refused(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("GET", "/health", skip_host=True)
            conn.putheader("Host", urlsplit(PUBLIC).netloc)
            conn.putheader("X-Forwarded-For", CLAUDE_IP)
            conn.putheader("X-Forwarded-For", STRANGER_IP)
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()

    def test_a_local_request_on_loopback_needs_no_forwarded_address(self) -> None:
        self.assertEqual(self._request("GET", "/health", host=f"127.0.0.1:{self.port}", source=None)[0], 200)

    def test_allow_from_replaces_the_ranges(self) -> None:
        self.server.allowed_sources = parse_sources(["203.0.113.0/24"]) or ()
        self.assertEqual(self._request("GET", "/health", source=STRANGER_IP)[0], 200)
        self.assertEqual(self._request("GET", "/health")[0], 403)


class FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.body = body

    def read(self) -> bytes:
        return self.body.encode("utf-8")


class FakeConnection:
    sent: list[tuple[str, str, bytes, dict[str, str]]]

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.sent = []

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        self.sent.append((method, path, body, headers))

    def getresponse(self) -> FakeResponse:
        return FakeResponse(200, self.reply)

    def close(self) -> None:
        pass


class UpstreamTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.home = self.dir.name
        os.makedirs(os.path.join(self.home, "server"))
        with open(os.path.join(self.home, "server", "token"), "w", encoding="utf-8") as f:
            f.write("a" * 64)

    def tearDown(self) -> None:
        self.dir.cleanup()

    def _upstream(self, conn: FakeConnection, running: bool = True) -> Upstream:
        return Upstream(self.home, 47828, "/home/alex", connect=lambda _p, _t: conn, check=lambda: running)  # type: ignore[arg-type,return-value]

    def test_sends_one_fixed_client_and_caps_waits(self) -> None:
        conn = FakeConnection(stringify({"jsonrpc": "2.0", "id": 1, "result": {"content": []}}))
        result = self._upstream(conn).call("wait_for_message", {"timeout": 600})
        self.assertEqual(result, {"content": []})
        _, path, body, headers = conn.sent[0]
        self.assertEqual(path, "/mcp")
        self.assertEqual(headers["x-agent-tabs-client"], CONNECTOR_CLIENT)
        self.assertEqual(headers["x-agent-tabs-agent"], CONNECTOR_AGENT)
        self.assertEqual(headers["Authorization"], "Bearer " + "a" * 64)
        self.assertEqual(headers["x-agent-tabs-cwd"], "/home/alex")
        self.assertNotIn("claude", headers["User-Agent"].lower())
        self.assertEqual(parse(body.decode("utf-8"))["params"]["arguments"]["timeout"], WAIT_CAP_S)

    def test_works_in_its_own_folder_by_default(self) -> None:
        upstream = Upstream(self.home, 47828, check=lambda: True)
        self.assertEqual(upstream.folder, os.path.join(self.home, "connector", "workspace"))
        self.assertTrue(os.path.isdir(upstream.folder))

    def test_refuses_when_the_server_is_not_ours(self) -> None:
        conn = FakeConnection("{}")
        with self.assertRaises(UpstreamError):
            self._upstream(conn, running=False).call("list_sessions", {})
        self.assertEqual(conn.sent, [])

    def test_the_default_check_passes_the_probe_to_verified_state(self) -> None:
        from ide_agent_tabs.shared.client import Probe

        found = Probe("ours", {"service": "x"}, "c", "p")
        upstream = Upstream(self.home, 47828, check=None)
        probed = mock.patch("ide_agent_tabs.connector.upstream.probe", return_value=found)
        verified = mock.patch("ide_agent_tabs.connector.upstream.verified_state", return_value=None)
        with probed as probe_mock, verified as verified_mock:
            self.assertFalse(upstream._verified())
            verified_mock.return_value = object()
            self.assertTrue(upstream._verified())
        probe_mock.assert_called_with(47828)
        verified_mock.assert_called_with(self.home, 47828, found)

    def test_rpc_error_becomes_upstream_error(self) -> None:
        conn = FakeConnection(stringify({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}}))
        with self.assertRaises(UpstreamError):
            self._upstream(conn).call("list_sessions", {})


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.env = {"IDE_AGENT_TABS_HOME": self.dir.name}

    def tearDown(self) -> None:
        self.dir.cleanup()

    def _run(self, *args: str, answer: bool | None = True, console: bool = True, remote: bool = False) -> tuple[int, str]:
        printed: list[str] = []
        self.asked: list[str] = []

        def confirm(lines: Sequence[str]) -> bool:
            self.asked.extend(lines)
            if answer is None:
                raise ConfirmError("not interactive")
            return answer

        code = connector_cli.main(
            list(args), self.env, printed.append, confirm=confirm, console=lambda: console, is_remote=lambda _home: remote
        )
        return code, "".join(printed)

    def test_the_connector_is_off_until_enabled(self) -> None:
        self.assertFalse(switch.is_enabled(self.dir.name))
        for args in (("serve", "--public-url", PUBLIC), ("pair",)):
            with self.subTest(args=args):
                code, text = self._run(*args)
                self.assertEqual(code, 1)
                self.assertIn("connector enable", parse(text)["error"])

    def test_enable_shows_the_warning_and_needs_a_typed_yes(self) -> None:
        code, _ = self._run("enable", answer=False)
        self.assertEqual(code, 1)
        self.assertFalse(switch.is_enabled(self.dir.name))
        self.assertIn("public web server", " ".join(self.asked))
        code, text = self._run("enable")
        self.assertEqual(code, 0)
        self.assertTrue(parse(text)["enabled"])
        self.assertTrue(switch.is_enabled(self.dir.name))

    def test_an_agent_cannot_enable_it(self) -> None:
        code, text = self._run("enable", answer=None)
        self.assertEqual(code, 1)
        self.assertIn("your own terminal", parse(text)["error"])
        self.assertFalse(switch.is_enabled(self.dir.name))

    def test_a_peer_started_session_cannot_enable_or_pair(self) -> None:
        for args in (("enable",), ("pair",)):
            with self.subTest(args=args):
                code, text = self._run(*args, remote=True)
                self.assertEqual(code, 1)
                self.assertIn("another machine", parse(text)["error"])
                self.assertEqual(self.asked, [])
        self.assertFalse(switch.is_enabled(self.dir.name))

    def test_pair_needs_a_console(self) -> None:
        switch.enable(self.dir.name)
        code, text = self._run("pair", console=False)
        self.assertEqual(code, 1)
        self.assertIn("your own terminal", parse(text)["error"])

    def test_disable_turns_it_off_revokes_and_drops_the_folder(self) -> None:
        from ide_agent_tabs.net.policy import load_network_config

        switch.enable(self.dir.name)
        connector_cli.reach_peers(self.dir.name)
        auth = AuthServer(self.dir.name, PUBLIC)
        client = auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        location = auth.approve(auth.check_authorize(_authorize_query(client)), new_pairing_code(self.dir.name))
        grant = parse_qs(urlsplit(location).query)["code"][0]
        tokens = auth.token(
            {
                "grant_type": "authorization_code",
                "code": grant,
                "client_id": client,
                "redirect_uri": CALLBACK_URIS[0],
                "code_verifier": VERIFIER,
            }
        )
        code, text = self._run("disable")
        self.assertEqual(code, 0)
        result = parse(text)
        self.assertEqual((result["enabled"], result["wasEnabled"], result["outboundFolderRemoved"]), (False, True, True))
        self.assertGreater(result["revoked"], 0)
        self.assertFalse(switch.is_enabled(self.dir.name))
        self.assertFalse(AuthServer(self.dir.name, PUBLIC).verify_access(f"Bearer {tokens['access_token']}"))
        config, _ = load_network_config(self.dir.name)
        self.assertEqual(list(config.outbound_folders), [])

    def test_enable_grants_reach_once_and_serve_keeps_an_opt_out(self) -> None:
        from ide_agent_tabs.net.policy import load_network_config, update_network_section

        code, text = self._run("enable")
        self.assertEqual(code, 0)
        workspace = os.path.join(self.dir.name, "connector", "workspace")
        self.assertEqual(parse(text)["outboundFolderAdded"], workspace)
        self.assertTrue(connector_cli.reaches_peers(self.dir.name))
        update_network_section(self.dir.name, {"outboundFolders": []})
        self._run("enable")
        self.assertFalse(connector_cli.reaches_peers(self.dir.name))
        config, _ = load_network_config(self.dir.name)
        self.assertEqual(list(config.outbound_folders), [])

    def test_status_reports_the_switch(self) -> None:
        code, text = self._run("status")
        self.assertEqual(code, 0)
        self.assertEqual((parse(text)["enabled"], parse(text)["reachesOtherMachines"]), (False, False))
        switch.enable(self.dir.name)
        connector_cli.reach_peers(self.dir.name)
        _, text = self._run("status")
        self.assertEqual((parse(text)["enabled"], parse(text)["reachesOtherMachines"]), (True, True))

    def test_pair_prints_a_code_that_approves(self) -> None:
        switch.enable(self.dir.name)
        code, text = self._run("pair")
        self.assertEqual(code, 0)
        pairing = parse(text)["code"]
        auth = AuthServer(self.dir.name, PUBLIC)
        client = auth.register({"redirect_uris": list(CALLBACK_URIS)})["client_id"]
        auth.approve(auth.check_authorize(_authorize_query(client)), pairing)

    def test_serve_needs_an_https_public_url(self) -> None:
        for args in (("serve",), ("serve", "--public-url", "http://a.ts.net"), ("serve", "--port"), ("bogus",), ("pair", "x")):
            with self.subTest(args=args):
                code, text = self._run(*args)
                self.assertEqual(code, 2)
                self.assertIn("connector serve --public-url", parse(text)["error"])

    def test_serve_adds_its_folder_to_the_outbound_folders_once(self) -> None:
        from ide_agent_tabs.net.policy import load_network_config

        workspace = os.path.join(self.dir.name, "connector", "workspace")
        self.assertEqual(connector_cli.reach_peers(self.dir.name), (workspace, None))
        self.assertEqual(connector_cli.reach_peers(self.dir.name), (None, None))
        config, _ = load_network_config(self.dir.name)
        self.assertEqual(list(config.outbound_folders), [workspace])

    def test_serve_keeps_the_outbound_folders_already_set(self) -> None:
        from ide_agent_tabs.net.policy import load_network_config, update_network_section

        mine = os.path.join(self.dir.name, "code")
        os.makedirs(mine)
        update_network_section(self.dir.name, {"outboundFolders": [mine]})
        connector_cli.reach_peers(self.dir.name)
        config, _ = load_network_config(self.dir.name)
        self.assertEqual(list(config.outbound_folders), [mine, os.path.join(self.dir.name, "connector", "workspace")])

    def test_serve_refuses_an_allow_from_that_lets_everyone_in(self) -> None:
        for ranges in ("0.0.0.0/0", "160.79.104.0/21,10.0.0.0/8", "nonsense"):
            with self.subTest(ranges=ranges):
                code, text = self._run("serve", "--public-url", PUBLIC, "--allow-from", ranges)
                self.assertEqual(code, 2)
                self.assertIn("--allow-from", parse(text)["error"])


if __name__ == "__main__":
    unittest.main()
