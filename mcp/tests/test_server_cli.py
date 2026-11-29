from __future__ import annotations

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from typing import Any

from ide_agent_tabs import server_cli
from ide_agent_tabs.shared.state import HEADER_CHALLENGE, ensure_token, health_proof, parse_port, state_path
from jev_support import QuietServer
from shared_support import free_port
from support import temp_home


def run_cli(args: list[str], home: str) -> tuple[int, Any]:
    out: list[str] = []
    code = server_cli.main(args, {"IDE_AGENT_TABS_HOME": home}, out.append)
    return code, json.loads("".join(out))


class FakeServer:
    def __init__(self, health: Any, shutdown_status: int = 200) -> None:
        self.health = health
        self.shutdown_status = shutdown_status
        # The local token a real server would hold; None answers no challenge.
        self.prove_with: str | None = None
        self.shutdowns: list[str | None] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def reply(self, status: int, body: str) -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if isinstance(fake.health, str):
                    self.reply(200, fake.health)
                    return
                health = dict(fake.health)
                challenge = self.headers.get(HEADER_CHALLENGE)
                if fake.prove_with is not None and challenge is not None and isinstance(health.get("pid"), int):
                    health["proof"] = health_proof(fake.prove_with, fake.port, health["pid"], challenge)
                self.reply(200, json.dumps(health))

            def do_POST(self) -> None:
                fake.shutdowns.append(self.headers.get("authorization"))
                self.reply(fake.shutdown_status, "{}")
                if fake.shutdown_status == 200:
                    threading.Thread(target=fake.close, daemon=True).start()

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.server.shutdown()
            self.server.server_close()


def write_state(home: str, port: int, pid: int, token: str = "s" * 8) -> None:
    os.makedirs(os.path.dirname(state_path(home, port)), exist_ok=True)
    with open(state_path(home, port), "w", encoding="utf-8") as f:
        json.dump({"pid": pid, "port": port, "version": "0.8.0", "startedAt": "x", "shutdownToken": token}, f)


class Ports(unittest.TestCase):
    def test_parse_port(self) -> None:
        for text, want in {
            "1": 1,
            " 80 ": 80,
            "65535": 65535,
            "65536": None,
            "0": None,
            "080": 80,
            "1e3": None,
            "": None,
            "１": None,
        }.items():
            self.assertEqual(parse_port(text), want, text)
        self.assertIsNone(parse_port(None))

    def test_bad_arguments_print_usage(self) -> None:
        home = temp_home(self)
        for args in ([], ["restart"], ["status", "--port"], ["status", "--port", "x"], ["stop", "extra"], ["status", "--port", "1", "x"]):
            self.assertEqual(run_cli(args, home), (2, {"error": "Usage: agent-tabs server status|stop [--port <port>]"}), args)


class AgainstFakes(unittest.TestCase):
    def test_nothing_listening(self) -> None:
        home = temp_home(self)
        port = free_port()
        started = time.monotonic()
        self.assertEqual(run_cli(["status", "--port", str(port)], home), (1, {"port": port, "running": False}))
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertEqual(
            run_cli(["stop", "--port", str(port)], home),
            (1, {"port": port, "stopped": False, "problem": f"nothing listens on port {port}"}),
        )

    def test_another_program(self) -> None:
        fake = FakeServer("<html>")
        self.addCleanup(fake.close)
        home = temp_home(self)
        problem = f"port {fake.port} belongs to another program"
        self.assertEqual(
            run_cli(["status", "--port", str(fake.port)], home), (1, {"port": fake.port, "running": False, "problem": problem})
        )
        self.assertEqual(run_cli(["stop", "--port", str(fake.port)], home), (1, {"port": fake.port, "stopped": False, "problem": problem}))

    def test_status_and_stop_with_a_state_file(self) -> None:
        home = temp_home(self)
        fake = FakeServer({})
        self.addCleanup(fake.close)
        fake.health = {"service": "ide-agent-tabs", "version": "9.9.9", "pid": 4242, "port": fake.port, "2": "index key"}
        code, status = run_cli(["status", "--port", str(fake.port)], home)
        self.assertEqual(code, 0)
        self.assertEqual(list(status), ["2", "running", "service", "version", "pid", "port"])
        no_state = run_cli(["stop", "--port", str(fake.port)], home)
        self.assertEqual(no_state[1]["problem"], f"the server on port {fake.port} matches no state file in {home}")
        write_state(home, fake.port, 4242, "tok")
        fake.prove_with = ensure_token(home)
        self.assertNotIn("proof", run_cli(["status", "--port", str(fake.port)], home)[1])
        self.assertEqual(run_cli(["stop", "--port", str(fake.port)], home), (0, {"port": fake.port, "stopped": True, "pid": 4242}))
        self.assertEqual(fake.shutdowns, ["Bearer tok"])

    def test_a_holder_with_the_right_pid_but_no_proof_gets_no_shutdown_token(self) -> None:
        home = temp_home(self)
        ensure_token(home)
        fake = FakeServer({})
        self.addCleanup(fake.close)
        fake.health = {"service": "ide-agent-tabs", "version": "9.9.9", "pid": 4242, "port": fake.port}
        write_state(home, fake.port, 4242, "tok")
        refused = run_cli(["stop", "--port", str(fake.port)], home)
        self.assertEqual(refused[1]["problem"], f"the server on port {fake.port} matches no state file in {home}")
        fake.prove_with = "f" * 64
        self.assertFalse(run_cli(["stop", "--port", str(fake.port)], home)[1]["stopped"])
        self.assertEqual(fake.shutdowns, [])

    def test_a_server_older_than_the_proof_is_stopped_by_its_pid_and_port(self) -> None:
        home = temp_home(self)
        fake = FakeServer({})
        self.addCleanup(fake.close)
        fake.health = {"service": "ide-agent-tabs", "version": "0.14.6", "pid": 4242, "port": fake.port}
        write_state(home, fake.port, 4242, "tok")
        self.assertEqual(run_cli(["stop", "--port", str(fake.port)], home), (0, {"port": fake.port, "stopped": True, "pid": 4242}))
        self.assertEqual(fake.shutdowns, ["Bearer tok"])

    def test_an_older_server_with_a_wrong_proof_gets_no_shutdown_token(self) -> None:
        home = temp_home(self)
        ensure_token(home)
        fake = FakeServer({})
        self.addCleanup(fake.close)
        fake.health = {"service": "ide-agent-tabs", "version": "0.14.6", "pid": 4242, "port": fake.port}
        fake.prove_with = "f" * 64
        write_state(home, fake.port, 4242, "tok")
        self.assertFalse(run_cli(["stop", "--port", str(fake.port)], home)[1]["stopped"])
        self.assertEqual(fake.shutdowns, [])

    def test_a_refused_stop(self) -> None:
        home = temp_home(self)
        fake = FakeServer({}, shutdown_status=403)
        self.addCleanup(fake.close)
        fake.health = {"service": "ide-agent-tabs", "version": "1", "pid": 7, "port": fake.port}
        fake.prove_with = ensure_token(home)
        write_state(home, fake.port, 7)
        self.assertEqual(
            run_cli(["stop", "--port", str(fake.port)], home),
            (1, {"port": fake.port, "stopped": False, "pid": 7, "problem": "the server refused to stop (status 403)"}),
        )

    def test_port_option_from_the_environment(self) -> None:
        home = temp_home(self)
        port = free_port()
        out: list[str] = []
        server_cli.main(["status"], {"IDE_AGENT_TABS_HOME": home, "CLAUDE_PLUGIN_OPTION_SERVER_PORT": str(port)}, out.append)
        self.assertEqual(json.loads("".join(out))["port"], port)


if __name__ == "__main__":
    unittest.main()
