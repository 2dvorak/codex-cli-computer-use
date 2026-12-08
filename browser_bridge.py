"""MCP stdio stand-in for the `cua_repl` browser helper.

Desktop's browser host only answers helpers that run under ChatGPT Desktop. This process can run
under any App Server. It asks the App Server under Desktop (desktop-spawner.sock) to start the real
helper with `command/exec`, and relays MCP messages between its own stdio and that helper.

The helper ends when Desktop quits. This process stays, reports that the browser is unavailable,
and starts a new helper when Desktop is back. The new helper has none of the earlier JavaScript
state, so the first result after a restart says so.
"""
import base64
import glob
import json
import os
import queue
import sys
import threading
import time
import uuid

import stdio_relay

HOME = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
SPAWNER = os.path.join(HOME, "app-server-control", "desktop-spawner.sock")
CACHE = os.path.join(HOME, "app-server-control", "browser-bridge-cache.json")
TRACE = os.path.join(HOME, "app-server-control", "browser-bridge-trace")
PLUGIN = os.path.join(HOME, "plugins", "cache", "openai-bundled", "unified-computer-use", "*", ".mcp.json")
OFFLINE = ("Browser control is unavailable because ChatGPT Desktop is not running, or was not started "
           "through Desktop Host. Tell the user. The request can be retried once ChatGPT Desktop is open.")
QUIT = "ChatGPT Desktop quit during this call, so its result is unknown. " + OFFLINE
RESTARTED = ("Note: the browser helper restarted because ChatGPT Desktop restarted. JavaScript variables from "
             "earlier calls no longer exist. Tabs opened earlier are still open in the browser. Get them again "
             "before continuing.")
ACK_TIMEOUT = 30
# Results worth keeping for a session that starts while Desktop is closed.
CACHED = ("initialize", "server/discover", "tools/list", "codex/connection/open")
OPEN = "codex/connection/open"


def helper_spec():
    """The command and environment Desktop configured for the real helper."""
    override = os.environ.get("DESKTOP_HOST_BRIDGE_HELPER")
    if override:
        return json.loads(override)
    path = max(glob.glob(PLUGIN), key=os.path.getmtime)
    with open(path) as stream:
        spec = json.load(stream)["mcpServers"]["cua_repl"]
    return {"command": [spec["command"], *spec.get("args", [])], "env": spec.get("env", {})}


def trace(source, line, message):
    """Debug aid: record each message's shape. On while the file browser-bridge-trace exists next to
    the sockets (log: browser-bridge-trace.log), or with DESKTOP_HOST_BRIDGE_TRACE set to a log path."""
    path = os.environ.get("DESKTOP_HOST_BRIDGE_TRACE") or (TRACE + ".log" if os.path.exists(TRACE) else None)
    if path:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        detail = line[:700].decode(errors="replace") if b"ease" in line and len(line) < 4000 else ""
        if "arguments" in params:
            detail = json.dumps(params["arguments"])[:300]
        elif "result" in message:
            detail = json.dumps(message["result"])[:200]
        with open(path, "a") as stream:
            stream.write(f"{time.strftime('%H:%M:%S')} {os.getpid()} {source} id={message.get('id')!r} "
                         f"method={message.get('method')} tool={params.get('name')} "
                         f"meta={sorted(params.get('_meta') or {})} {detail}\n")


class Helper:
    """One helper process under Desktop's App Server."""

    def __init__(self, events):
        self.events = events
        self.process = "cua-" + uuid.uuid4().hex
        self.lock = threading.Lock()
        self.acks = {}
        self.next_id = 0
        self.sock = stdio_relay.connect(SPAWNER, 0)
        try:
            self.reader = stdio_relay.Reader(self.sock, stdio_relay.handshake(self.sock))
            started = self.send("initialize", {"clientInfo": {"name": "desktop_host_browser_bridge", "version": "1"},
                                               "capabilities": {"experimentalApi": True}})
            while self.read().get("id") != started:
                pass
            spec = helper_spec()
            self.exec_id = self.send("command/exec", {
                "command": spec["command"], "env": spec.get("env", {}), "cwd": HOME, "processId": self.process,
                "streamStdin": True, "streamStdoutStderr": True, "disableTimeout": True, "disableOutputCap": True,
                "sandboxPolicy": {"type": "dangerFullAccess"},
            })
        except BaseException:
            self.sock.close()
            raise
        threading.Thread(target=self.read_loop, daemon=True).start()

    def send(self, method, params, ack=None):
        with self.lock:
            self.next_id += 1
            if ack:
                self.acks[self.next_id] = ack
            self.sock.sendall(stdio_relay.frame(1, json.dumps({"id": self.next_id, "method": method, "params": params}).encode()))
            return self.next_id

    def read(self):
        parts = []
        while True:
            fin, opcode, payload = self.reader.frame()
            if opcode == 8:
                raise ConnectionError("App Server closed the connection")
            if opcode == 9:
                with self.lock:
                    self.sock.sendall(stdio_relay.frame(10, payload))
            elif opcode in (0, 1, 2):
                parts.append(payload)
                if fin:
                    return json.loads(b"".join(parts))

    def read_loop(self):
        buffered = b""
        try:
            while True:
                message = self.read()
                params = message.get("params") or {}
                if message.get("method") == "command/exec/outputDelta" and params.get("processId") == self.process:
                    data = base64.b64decode(params["deltaBase64"])
                    if params["stream"] == "stdout":
                        *lines, buffered = (buffered + data).split(b"\n")
                        for line in lines:
                            if line.strip():
                                self.events.put(("helper", self, line))
                    else:
                        os.write(2, data)
                elif message.get("id") == self.exec_id:
                    break
                elif message.get("id") in self.acks:
                    self.acks.pop(message["id"]).set()
        except (OSError, ValueError):
            pass
        self.close()
        self.events.put(("exit", self, None))

    def write(self, line):
        """Send one MCP line to the helper's stdin. Each write waits for its reply to keep the order."""
        done = threading.Event()
        self.send("command/exec/write", {"processId": self.process, "deltaBase64": base64.b64encode(line + b"\n").decode()}, done)
        if not done.wait(ACK_TIMEOUT):
            raise ConnectionError("the helper did not accept input")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def stop(self):
        try:
            self.send("command/exec/terminate", {"processId": self.process})
        except OSError:
            pass
        self.close()


class Bridge:
    def __init__(self):
        self.events = queue.Queue()
        self.backlog = []
        self.helper = None
        self.handshake = None  # the client's initialize request, replayed to each new helper
        self.leases = {}       # lease id -> the client's open request, replayed to each new helper
        self.pending = {}      # client request id -> request, for requests the helper has not answered
        self.had_helper = False
        self.restarted = False
        self.listed_offline = False
        try:
            with open(CACHE) as stream:
                self.cache = json.load(stream)
        except (OSError, ValueError):
            self.cache = {}

    def emit(self, message):
        stdio_relay.write_all(1, json.dumps(message, separators=(",", ":")).encode() + b"\n")

    def read_client(self):
        for line in sys.stdin.buffer:
            if line.strip():
                self.events.put(("client", None, line.strip()))
        self.events.put(("eof", None, None))

    def next_event(self):
        return self.backlog.pop(0) if self.backlog else self.events.get()

    def online(self, replay):
        """Make sure a helper is running. A helper started after the first one gets the handshake replayed."""
        if self.helper:
            return True
        helper = None
        try:
            helper = Helper(self.events)
            for request in ([self.handshake] if self.handshake else []) + list(self.leases.values()) if replay else []:
                private = "desktop-host-bridge-" + uuid.uuid4().hex
                helper.write(json.dumps(dict(request, id=private)).encode())
                held = []
                while True:
                    event = self.events.get(timeout=120)
                    if event[1] is helper and event[0] == "exit":
                        raise ConnectionError("the helper exited during startup")
                    if event[1] is helper and json.loads(event[2]).get("id") == private:
                        break
                    held.append(event)
                self.backlog = held + self.backlog
                if request is self.handshake:
                    helper.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        except (OSError, ValueError, KeyError, queue.Empty) as exc:
            print(f"browser bridge: no helper: {exc!r}", file=sys.stderr, flush=True)
            if helper:
                helper.stop()
            return False
        self.helper = helper
        self.restarted = self.had_helper
        self.had_helper = True
        if self.listed_offline:
            self.listed_offline = False
            self.emit({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        return True

    def forward(self, line):
        try:
            self.helper.write(line)
            return True
        except OSError as exc:
            print(f"browser bridge: lost the helper: {exc}", file=sys.stderr, flush=True)
            self.drop(self.helper)
            return False

    def unavailable(self, message, text):
        """Answer a client request without a helper."""
        method, reply = message["method"], {"jsonrpc": "2.0", "id": message["id"]}
        if method == "tools/call":
            reply["result"] = {"content": [{"type": "text", "text": text}], "isError": True}
        elif method in self.cache:
            reply["result"] = self.cache[method]
        elif method == "initialize":
            reply["result"] = {
                "protocolVersion": (message.get("params") or {}).get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {"listChanged": True}}, "serverInfo": {"name": "desktop-host-browser-bridge", "version": "1"}}
        elif method == "tools/list":
            self.listed_offline = True
            reply["result"] = {"tools": []}
        elif method == "ping" or method.startswith("codex/connection/"):
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32000, "message": text}
        self.emit(reply)

    def from_client(self, line):
        message = json.loads(line)
        trace("client", line, message)
        if "method" not in message or "id" not in message:
            # A response or a notification. Nothing answers these, so they need no bookkeeping.
            if self.helper:
                self.forward(line)
            return
        method, key = message["method"], json.dumps(message["id"])
        if method == "initialize":
            self.handshake = message
        available = self.online(replay=method != "initialize")
        lease = (message.get("params") or {}).get("leaseId")
        if method == OPEN and lease:
            self.leases[lease] = message
        elif method.startswith("codex/connection/"):
            self.leases.pop(lease, None)
        if not available:
            return self.unavailable(message, OFFLINE)
        self.pending[key] = message
        if not self.forward(line) and key in self.pending:
            self.unavailable(self.pending.pop(key), OFFLINE)

    def from_helper(self, helper, line):
        if helper is not self.helper:
            return
        message = json.loads(line)
        trace("helper", line, message)
        key = json.dumps(message.get("id"))
        if "method" not in message and key in self.pending:
            request = self.pending.pop(key)
            method, result = request["method"], message.get("result")
            if method in CACHED and result is not None and self.cache.get(method) != result:
                self.cache[method] = result
                with open(CACHE + f".{os.getpid()}", "w") as stream:
                    json.dump(self.cache, stream)
                os.replace(stream.name, CACHE)
            # Codex can get an approval request first and send the call again, so the note goes on
            # the first `js` result that has content.
            if (self.restarted and method == "tools/call" and (request.get("params") or {}).get("name") == "js"
                    and isinstance(result, dict) and isinstance(result.get("content"), list)):
                self.restarted = False
                result["content"].insert(0, {"type": "text", "text": RESTARTED})
        self.emit(message)

    def drop(self, helper):
        if helper is not self.helper:
            return
        helper.close()
        self.helper = None
        pending, self.pending = self.pending, {}
        for message in pending.values():
            self.unavailable(message, QUIT)

    def run(self):
        threading.Thread(target=self.read_client, daemon=True).start()
        while True:
            kind, helper, line = self.next_event()
            if kind == "eof":
                if self.helper:
                    self.helper.stop()
                return
            if kind == "client":
                self.from_client(line)
            elif kind == "helper":
                self.from_helper(helper, line)
            else:
                self.drop(helper)


if __name__ == "__main__":
    Bridge().run()
    # Threads may still be blocked on stdin or the socket. A normal exit can abort in interpreter shutdown.
    os._exit(0)
