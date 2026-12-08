"""Launch the stand-in the way Desktop does, in a disposable Codex home. No account is used."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import stdio_relay

HERE = Path(__file__).resolve().parent
WRAPPER = str(HERE / "codex-desktop-host")
BUNDLED = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
CLIENT = {"name": "host_test", "version": "1"}
# Desktop marks its main ("local") connection with explicitGatewayOauth. Its other connections send false.
MAIN = {"clientInfo": CLIENT, "capabilities": {"experimentalApi": True, "explicitGatewayOauth": True}}
OTHER = {"clientInfo": CLIENT, "capabilities": {"experimentalApi": True, "explicitGatewayOauth": False}}


class StandIn(unittest.TestCase):
    """Starts the stand-in as Desktop does."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = dict(os.environ, CODEX_HOME=self.home.name, CODEX_CLI_PATH=WRAPPER)
        self.control = os.path.join(self.home.name, "app-server-control")
        self.shared = os.path.join(self.control, "desktop-host.sock")

    def start(self):
        server = subprocess.Popen(
            [WRAPPER, "-c", "features.code_mode_host=true", "app-server", "--analytics-default-enabled"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env,
        )
        self.addCleanup(server.stdout.close)
        self.addCleanup(self.stop, server)
        return server

    def stop(self, server):
        if not server.stdin.closed:
            server.stdin.close()
        if server.poll() is None:
            server.kill()
            server.wait()

    def call(self, server, request_id, method, params):
        server.stdin.write((json.dumps({"id": request_id, "method": method, "params": params}) + "\n").encode())
        server.stdin.flush()
        while True:
            line = server.stdout.readline()
            self.assertTrue(line, "the stand-in closed stdout")
            message = json.loads(line)
            if message.get("id") == request_id:
                return message

    def notification(self, server, method):
        while True:
            line = server.stdout.readline()
            self.assertTrue(line, "the stand-in closed stdout")
            message = json.loads(line)
            self.assertFalse(str(message.get("id")).startswith(stdio_relay.OWN), "the relay's own reply reached Desktop")
            if message.get("method") == method:
                return message["params"]

    def join(self, request_id):
        """Initialize a second client on the shared socket, as a CLI session does."""
        sock = stdio_relay.connect(self.shared, 5)
        self.addCleanup(sock.close)
        reader = stdio_relay.Reader(sock, stdio_relay.handshake(sock))
        sock.sendall(stdio_relay.frame(1, json.dumps({"id": request_id, "method": "initialize", "params": OTHER}).encode()))
        self.reply(reader, request_id)
        return sock, reader

    def reply(self, reader, request_id):
        parts = []
        while True:
            fin, opcode, payload = reader.frame()
            if opcode in (0, 1, 2):
                parts.append(payload)
                if fin:
                    message, parts = json.loads(b"".join(parts)), []
                    if message.get("id") == request_id:
                        return message



@unittest.skipUnless(os.path.exists(BUNDLED), "ChatGPT Desktop is not installed")
class DesktopHostTest(StandIn):
    def test_desktop_stdio_and_a_socket_client_share_the_real_app_server(self):
        server = self.start()
        self.assertIn("result", self.call(server, 1, "initialize", MAIN))

        image = subprocess.run(["ps", "-o", "comm=", "-p", str(server.pid)], capture_output=True, text=True)
        self.assertEqual(image.stdout.strip(), BUNDLED)
        environment = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(server.pid)],
                                     capture_output=True, text=True).stdout.split()
        self.assertIn(f"CODEX_APP_RUNTIME_CLI_PATH={BUNDLED}", environment)
        self.assertFalse([entry for entry in environment if entry.startswith("CODEX_CLI_PATH=")])

        self.join(7)

        # Larger than one relay fragment in the request.
        large = self.call(server, 2, "thread/list", {"limit": 1, "searchTerm": "x" * (9 * 1024 * 1024)})
        self.assertIn("result", large)

        server.stdin.close()
        self.assertEqual(server.wait(10), 0)

    def test_the_shared_socket_follows_desktops_main_server(self):
        # Desktop starts two servers together with identical arguments, then restarts them on its own.
        other, main = self.start(), self.start()
        self.assertIn("result", self.call(other, 1, "initialize", OTHER))
        self.assertFalse(os.path.lexists(self.shared))
        self.assertIn("result", self.call(main, 1, "initialize", MAIN))
        self.assertEqual(os.readlink(self.shared), f"dh-{main.pid}.sock")
        self.join(7)

        main.stdin.close()
        self.assertEqual(main.wait(10), 0)
        self.assertFalse(os.path.lexists(self.shared))
        self.assertIn("result", self.call(other, 2, "thread/list", {"limit": 1}))

        restarted = self.start()
        self.assertIn("result", self.call(restarted, 1, "initialize", MAIN))
        self.assertEqual(os.readlink(self.shared), f"dh-{restarted.pid}.sock")
        self.join(8)
        self.assertFalse(os.path.lexists(os.path.join(self.control, f"dh-{main.pid}.sock")))

    def test_persist_mode_sends_desktops_main_connection_to_the_long_lived_server(self):
        other_home = tempfile.TemporaryDirectory()
        self.addCleanup(other_home.cleanup)
        persistent_socket = os.path.join(other_home.name, "p.sock")
        persistent = subprocess.Popen([BUNDLED, "app-server", "--listen", "unix://" + persistent_socket],
                                      env=dict(os.environ, CODEX_HOME=other_home.name), stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(persistent.wait)
        self.addCleanup(persistent.terminate)
        stdio_relay.connect(persistent_socket, 10).close()
        self.env.update(CODEX_DESKTOP_HOST_PERSIST="1", CODEX_DESKTOP_HOST_PERSISTENT_SOCKET=persistent_socket,
                        CODEX_DESKTOP_HOST_START_DAEMON="0", CODEX_DESKTOP_HOST_ANNOUNCE_DELAY="0")
        spawner = os.path.join(self.control, "desktop-spawner.sock")

        # A CLI session that is already running on the long-lived server when Desktop starts.
        self.shared = persistent_socket
        cli, reader = self.join(3)
        cli.sendall(stdio_relay.frame(1, json.dumps({"id": 4, "method": "thread/start", "params": {}}).encode()))
        running = self.reply(reader, 4)["result"]["thread"]["id"]
        self.shared = os.path.join(self.control, "desktop-host.sock")

        main, other = self.start(), self.start()
        answered = self.call(main, 1, "initialize", MAIN)["result"]["codexHome"]
        self.assertEqual(os.path.realpath(answered), os.path.realpath(other_home.name))
        # Desktop only gives the browser to sessions it has seen become idle, so the relay reports that one.
        # Desktop sends no "initialized" notification, so nothing more is sent here.
        seen = self.notification(main, "thread/status/changed")
        self.assertEqual(seen, {"threadId": running, "status": {"type": "idle"}})
        self.assertEqual(os.readlink(spawner), f"dh-{main.pid}.sock")
        self.assertFalse(os.path.lexists(self.shared))
        answered = self.call(other, 1, "initialize", OTHER)["result"]["codexHome"]
        self.assertEqual(os.path.realpath(answered), os.path.realpath(self.home.name))

        # Desktop clears the cua_repl entry at startup. On the long-lived server the bridge takes its place.
        clear = {"edits": [{"keyPath": "mcp_servers.cua_repl", "mergeStrategy": "replace", "value": None}],
                 "expectedVersion": None, "filePath": None, "reloadUserConfig": False}
        self.assertIn("result", self.call(main, 2, "config/batchWrite", clear))
        self.assertIn(str(HERE / "browser_bridge.py"), Path(other_home.name, "config.toml").read_text())

        # Without the long-lived server, Desktop falls back to its own server and CLI sessions can join it.
        # The bridge stays configured. It works from Desktop's own server too.
        main.stdin.close()
        self.assertEqual(main.wait(10), 0)
        self.assertFalse(os.path.lexists(spawner))
        self.env["CODEX_DESKTOP_HOST_PERSISTENT_SOCKET"] = os.path.join(other_home.name, "missing.sock")
        fallback = self.start()
        answered = self.call(fallback, 1, "initialize", MAIN)["result"]["codexHome"]
        self.assertEqual(os.path.realpath(answered), os.path.realpath(self.home.name))
        self.assertEqual(os.readlink(self.shared), f"dh-{fallback.pid}.sock")
        self.assertEqual(os.readlink(spawner), f"dh-{fallback.pid}.sock")
        self.assertIn("result", self.call(fallback, 2, "config/batchWrite", clear))
        self.assertIn(str(HERE / "browser_bridge.py"), Path(self.home.name, "config.toml").read_text())

    def test_the_relay_exits_cleanly_when_the_server_goes_first(self):
        # Desktop can stop a server while its stdin stays open. A relay that aborts raises a macOS crash dialog.
        server = self.start()
        self.assertIn("result", self.call(server, 1, "initialize", OTHER))
        server.terminate()
        server.wait(10)
        server.stdout.read()  # returns once the relay has exited
        log = Path(self.home.name, "log", "desktop-host-relay.log").read_text()
        self.assertEqual(log, "")

    def test_desktop_gets_the_real_cli_when_the_relay_is_off_or_broken(self):
        broken = Path(self.home.name, "broken_relay.py")
        broken.write_text("def half_edited(:\n")
        os.makedirs(self.control)
        for setting in ({"CODEX_DESKTOP_HOST_RELAY": str(broken)}, {}):
            if not setting:
                Path(self.control, "desktop-host-off").touch()
            self.env.update(setting)
            server = self.start()
            answered = self.call(server, 1, "initialize", MAIN)["result"]["codexHome"]
            self.assertEqual(os.path.realpath(answered), os.path.realpath(self.home.name))
            self.assertEqual(sorted(os.listdir(self.control)), ["desktop-host-off"] if not setting else [])
            server.stdin.close()
            self.assertEqual(server.wait(10), 0)
            self.env.pop("CODEX_DESKTOP_HOST_RELAY", None)

    def test_other_invocations_reach_the_real_cli(self):
        startup = ["app-server", "--print-startup-config", "--startup-client-info", json.dumps(CLIENT)]
        for arguments in (["--version"], startup):
            results = [
                subprocess.run([binary, *arguments], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               timeout=30, env=self.env)
                for binary in (WRAPPER, BUNDLED)
            ]
            self.assertEqual(results[0].returncode, results[1].returncode)
            self.assertEqual(results[0].stdout, results[1].stdout)
        self.assertFalse(os.path.lexists(self.control))


@unittest.skipUnless(os.path.exists(BUNDLED), "ChatGPT Desktop is not installed")
class BrowserBridgeTest(StandIn):
    """browser_bridge.py with fake_helper.py in place of the real browser helper."""

    def bridge(self):
        helper = {"command": ["/usr/bin/python3", "-B", str(HERE / "fake_helper.py")]}
        process = subprocess.Popen(["/usr/bin/python3", "-B", str(HERE / "browser_bridge.py")], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   env=dict(self.env, DESKTOP_HOST_BRIDGE_HELPER=json.dumps(helper)))
        self.addCleanup(process.stdout.close)
        self.addCleanup(self.stop, process)
        return process

    def mcp(self, bridge, request_id, method, params=None):
        return self.call(bridge, request_id, method, params or {})

    def tool(self, bridge, request_id, **arguments):
        # Codex opens a lease on the helper and names it in every call.
        call = {"name": "js", "arguments": arguments, "_meta": {"codex/connectionLease": "lease-1"}}
        result = self.mcp(bridge, request_id, "tools/call", call)["result"]
        return result.get("isError", False), [item["text"] for item in result["content"]]

    def desktop(self):
        server = self.start()
        self.assertIn("result", self.call(server, 1, "initialize", MAIN))
        return server

    def quit(self, server):
        server.stdin.close()
        self.assertEqual(server.wait(10), 0)

    def test_the_helper_runs_under_desktops_server_and_is_replaced_after_a_restart(self):
        desktop, bridge = self.desktop(), self.bridge()
        handshake = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": CLIENT}
        self.assertEqual(self.mcp(bridge, 1, "initialize", handshake)["result"]["serverInfo"]["name"], "fake_helper")
        self.assertEqual(self.mcp(bridge, 2, "tools/list")["result"]["tools"][0]["name"], "js")
        self.assertIn("result", self.mcp(bridge, 20, "codex/connection/open", {"leaseId": "lease-1"}))
        self.assertEqual(self.tool(bridge, 3), (False, [json.dumps({"calls": 1, "parent": desktop.pid})]))
        self.assertEqual(self.tool(bridge, 4), (False, [json.dumps({"calls": 2, "parent": desktop.pid})]))

        self.quit(desktop)
        failed, text = self.tool(bridge, 5)
        self.assertTrue(failed)
        self.assertIn("ChatGPT Desktop is not running", text[0])

        desktop = self.desktop()
        # The first answer to a call can be an approval request. The restart note waits for the real result.
        call = {"name": "js", "arguments": {"approve": True}, "_meta": {"codex/connectionLease": "lease-1"}}
        self.assertEqual(self.mcp(bridge, 60, "tools/call", call)["result"], {"resultType": "input_required", "inputRequests": {}})
        failed, text = self.tool(bridge, 6, approve=True)
        self.assertFalse(failed)
        self.assertIn("restarted", text[0])
        self.assertEqual(text[1], json.dumps({"calls": 1, "parent": desktop.pid}))
        self.assertEqual(self.tool(bridge, 7), (False, [json.dumps({"calls": 2, "parent": desktop.pid})]))

    def test_a_call_in_flight_fails_when_desktop_quits(self):
        desktop, bridge = self.desktop(), self.bridge()
        self.mcp(bridge, 1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": CLIENT})
        self.mcp(bridge, 20, "codex/connection/open", {"leaseId": "lease-1"})
        self.assertFalse(self.tool(bridge, 2)[0])
        bridge.stdin.write((json.dumps({"id": 3, "method": "tools/call", "params": {"name": "js", "arguments": {"hang": True}}}) + "\n").encode())
        bridge.stdin.flush()
        self.assertFalse(self.tool(bridge, 4)[0])  # the helper has taken request 3 by now
        self.quit(desktop)
        while True:
            message = json.loads(bridge.stdout.readline())
            if message.get("id") == 3:
                break
        self.assertTrue(message["result"]["isError"])
        self.assertIn("quit during this call", message["result"]["content"][0]["text"])

    def test_a_session_started_while_desktop_is_closed_gets_the_browser_later(self):
        desktop, bridge = self.desktop(), self.bridge()
        handshake = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": CLIENT}
        self.mcp(bridge, 1, "initialize", handshake)
        self.mcp(bridge, 2, "tools/list")
        self.mcp(bridge, 20, "codex/connection/open", {"leaseId": "lease-1"})
        self.quit(desktop)

        late = self.bridge()
        self.assertEqual(self.mcp(late, 1, "initialize", handshake)["result"]["serverInfo"]["name"], "fake_helper")
        self.assertEqual(self.mcp(late, 2, "tools/list")["result"]["tools"][0]["name"], "js")
        self.assertIn("result", self.mcp(late, 20, "codex/connection/open", {"leaseId": "lease-1"}))
        self.assertTrue(self.tool(late, 3)[0])
        desktop = self.desktop()
        self.assertEqual(self.tool(late, 4), (False, [json.dumps({"calls": 1, "parent": desktop.pid})]))


class ShellFunctionTest(unittest.TestCase):
    """shell.zsh wraps whatever `codex` function exists. Here that function prints its arguments."""

    def run_codex(self, home, *arguments):
        script = 'function codex() { print -r -- "$@" }; source "$1"; shift; codex "$@"'
        result = subprocess.run(["zsh", "-fc", script, "zsh", str(HERE / "shell.zsh"), *arguments],
                                capture_output=True, text=True, env=dict(os.environ, CODEX_HOME=home), check=True)
        return result.stdout.strip()

    def test_only_tui_sessions_join_a_live_desktop_server(self):
        with tempfile.TemporaryDirectory() as home:
            control = Path(home, "app-server-control")
            control.mkdir()
            shared = control / "desktop-host.sock"
            joined = f"--remote unix://{shared}"
            self.assertEqual(self.run_codex(home), "")

            shared.symlink_to(f"dh-{os.getpid()}.sock")
            for arguments in ([], ["resume", "0199"], ["-m", "gpt-5", "fix the bug"], ["fork", "--last"]):
                self.assertEqual(self.run_codex(home, *arguments), " ".join([joined, *arguments]).strip())
            for arguments in (["exec", "hi"], ["-c", "a=b", "mcp", "list"], ["--no-daemon"], ["resume", "--remote", "x"],
                              ["--version"], ["--cloud"]):
                self.assertEqual(self.run_codex(home, *arguments), " ".join(arguments))

            finished = subprocess.Popen(["true"])
            finished.wait()
            shared.unlink()
            shared.symlink_to(f"dh-{finished.pid}.sock")
            self.assertEqual(self.run_codex(home), "")

    def test_sourcing_twice_keeps_the_original_function(self):
        script = 'function codex() { print -r -- original "$@" }; source "$1"; source "$1"; codex --version'
        result = subprocess.run(["zsh", "-fc", script, "zsh", str(HERE / "shell.zsh")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.stdout.strip(), "original --version")


if __name__ == "__main__":
    unittest.main()
