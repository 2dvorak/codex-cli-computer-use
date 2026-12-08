"""Relay Desktop's newline-delimited JSON on stdio to an App Server WebSocket on a Unix socket.

Usage: stdio_relay.py OWN_SOCKET SERVER_PID CONTROL_DIR [PERSISTENT_SOCKET]

Desktop's main connection normally goes to the App Server that the stand-in started (OWN_SOCKET),
and CLI sessions join that server through desktop-host.sock. With PERSISTENT_SOCKET, the main
connection goes to that long-lived server instead, so its sessions outlive Desktop. Either way
desktop-spawner.sock names the server under Desktop, where browser_bridge.py starts browser helpers.
"""
import base64
import hashlib
import itertools
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

FRAGMENT = 4 * 1024 * 1024
BRIDGE = {"command": "/usr/bin/python3", "startup_timeout_sec": 120, "enabled_tools": ["js", "js_reset", "turn_ended"],
          "args": ["-B", os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_bridge.py")]}
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OWN = "desktop-host-relay-"  # ids of the relay's own requests on Desktop's connection
LISTED = threading.Event()   # the long-lived server has answered the relay's session list request


def connect(path, timeout):
    deadline = time.monotonic() + timeout
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(path)
            return sock
        except OSError:
            sock.close()
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def handshake(sock):
    key = base64.b64encode(os.urandom(16))
    sock.sendall(
        b"GET /rpc HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        b"Sec-WebSocket-Key: " + key + b"\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("App Server closed during the WebSocket handshake")
        data += chunk
    head, rest = data.split(b"\r\n\r\n", 1)
    accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
    lines = head.split(b"\r\n")
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(b":") for line in lines[1:])}
    if not lines[0].startswith(b"HTTP/1.1 101") or headers.get(b"sec-websocket-accept") != accept:
        raise ConnectionError("App Server refused the WebSocket handshake")
    return rest


def frame(opcode, payload, fin=True):
    size = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += bytes([0x80 | 126]) + size.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + size.to_bytes(8, "big")
    key = os.urandom(4)
    if size:
        pad = (key * (size // 4 + 1))[:size]
        payload = (int.from_bytes(payload, "big") ^ int.from_bytes(pad, "big")).to_bytes(size, "big")
    return head + key + payload


class Reader:
    def __init__(self, sock, initial):
        self.sock = sock
        self.buffer = bytearray(initial)

    def take(self, size):
        while len(self.buffer) < size:
            chunk = self.sock.recv(max(65536, size - len(self.buffer)))
            if not chunk:
                raise ConnectionError("App Server closed the connection")
            self.buffer += chunk
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def frame(self):
        first, second = self.take(2)
        size = second & 0x7F
        if size == 126:
            size = int.from_bytes(self.take(2), "big")
        elif size == 127:
            size = int.from_bytes(self.take(8), "big")
        if second & 0x80:
            raise ConnectionError("App Server sent a masked frame")
        return first & 0x80, first & 0x0F, self.take(size)


def write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def is_main(message):
    """Desktop sets explicitGatewayOauth only on its "local" connection, the one that runs browser tools."""
    try:
        request = json.loads(message)
        return request["method"] == "initialize" and request["params"]["capabilities"]["explicitGatewayOauth"] is True
    except (ValueError, KeyError, TypeError):
        return False


def publish(path, shared):
    """Give this server the shared socket name. Replacing the link keeps the name usable throughout."""
    os.symlink(os.path.basename(path), path + ".link")
    os.replace(path + ".link", shared)


def start_daemon():
    """Start the CLI's own daemon the way a terminal would, without Desktop's per-launch settings."""
    prefixes = ("BROWSER_USE_", "CODEX_APP_", "CODEX_CLI_", "CODEX_DESKTOP_", "NODE_REPL_", "ARTIFACT_", "ELECTRON_", "CUA_")
    env = {key: value for key, value in os.environ.items() if not key.startswith(prefixes)}
    try:
        subprocess.run(["/bin/zsh", "-lic", "command codex app-server daemon start"], env=env, timeout=60,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"relay could not start the daemon: {exc}", file=sys.stderr, flush=True)


def connect_persistent(path):
    """Connect to the long-lived server, starting it once if needed. None means it is unavailable."""
    wait = 0
    while True:
        try:
            sock = connect(path, wait)
            return sock, handshake(sock)
        except OSError as exc:
            if wait or os.environ.get("CODEX_DESKTOP_HOST_START_DAEMON", "1") != "1":
                print(f"relay could not reach {path}, using Desktop's own server: {exc}", file=sys.stderr, flush=True)
                return None
            start_daemon()
            wait = 20


def withdraw(path, shared):
    try:
        if os.readlink(shared) == os.path.basename(path):
            os.unlink(shared)
    except OSError:
        pass


def use_bridge(message):
    """At startup Desktop clears mcp_servers.cua_repl in config.toml so that the plugin's own helper
    is used. That helper cannot reach the browser from the long-lived server, so name the bridge."""
    if b"mcp_servers.cua_repl" not in message:
        return message
    request = json.loads(message)
    params = request.get("params") or {}
    edits = params.get("edits") if request.get("method") == "config/batchWrite" else [params]
    kept = False
    for edit in edits if request.get("method") in ("config/batchWrite", "config/value/write") else []:
        if edit.get("keyPath") == "mcp_servers.cua_repl" and edit.get("value") is None:
            edit["value"] = BRIDGE
            kept = True
    print(f"relay: {request.get('method')} names cua_repl, bridge kept: {kept}", file=sys.stderr, flush=True)
    return json.dumps(request, separators=(",", ":")).encode() if kept else message


def send(sock, lock, message):
    with lock:
        for start in range(0, len(message), FRAGMENT):
            part = message[start:start + FRAGMENT]
            sock.sendall(frame(1 if start == 0 else 0, part, start + FRAGMENT >= len(message)))


def request(sock, lock, name, method, params):
    send(sock, lock, json.dumps({"id": OWN + name, "method": method, "params": params}).encode())


def list_loaded(sock, lock):
    """Desktop grants browser access only to sessions it has seen start or become idle on this
    connection. Sessions that were already running on the long-lived server when Desktop connected
    are unknown to it, and their first turn would be refused. Ask for them; announce() reports them.

    Desktop sends no "initialized" notification, so this runs on a delay after its "initialize"."""
    try:
        for _ in range(5):
            time.sleep(float(os.environ.get("CODEX_DESKTOP_HOST_ANNOUNCE_DELAY", "5")))
            request(sock, lock, "loaded", "thread/loaded/list", {})
            if LISTED.wait(5):
                return
    except OSError:
        pass


def announce(sock, lock, message):
    """Handle a reply to one of the relay's own requests. Returns the lines to give Desktop instead."""
    try:
        reply = json.loads(message)
    except ValueError:
        return [message]
    if not isinstance(reply, dict) or "method" in reply or not str(reply.get("id")).startswith(OWN):
        return [message]
    result = reply.get("result") if isinstance(reply.get("result"), dict) else {}
    if "error" in reply:
        print(f"relay: {reply['id']} failed: {reply['error']}", file=sys.stderr, flush=True)
    elif reply["id"] == OWN + "loaded":
        LISTED.set()
        print(f"relay: {len(result.get('data') or [])} sessions were open before Desktop connected", file=sys.stderr, flush=True)
    if reply["id"] == OWN + "loaded":
        for thread in result.get("data") or []:
            request(sock, lock, "read", "thread/read", {"threadId": thread, "includeTurns": False})
        return []
    thread = result.get("thread") if isinstance(result.get("thread"), dict) else {}
    status = thread.get("status") if isinstance(thread.get("status"), dict) else {}
    if not isinstance(thread.get("id"), str) or status.get("type") not in ("idle", "active"):
        return []
    # Desktop registers a session on "idle" and then reads it. A running session gets its real status back.
    statuses = [{"type": "idle"}] + ([status] if status["type"] == "active" else [])
    print(f"relay: announced session {thread['id']} to Desktop", file=sys.stderr, flush=True)
    return [json.dumps({"method": "thread/status/changed", "params": {"threadId": thread["id"], "status": each},
                        "emittedAtMs": int(time.time() * 1000)}, separators=(",", ":")).encode() for each in statuses]


def to_server(sock, lock, done, first, bridged):
    try:
        for line in itertools.chain([first], sys.stdin.buffer):
            message = line.rstrip(b"\r\n")
            if not message:
                continue
            if bridged:
                message = use_bridge(message)
            send(sock, lock, message)
    except (OSError, ValueError):
        pass
    done.set()


def to_client(sock, lock, initial, done):
    reader = Reader(sock, initial)
    parts = []
    try:
        while True:
            fin, opcode, payload = reader.frame()
            if opcode == 8:
                break
            if opcode == 9:
                with lock:
                    sock.sendall(frame(10, payload))
            elif opcode in (0, 1, 2):
                parts.append(payload)
                if fin:
                    message = b"".join(parts)
                    parts = []
                    # A raw newline is only legal between JSON tokens, where a space is equivalent.
                    for line in announce(sock, lock, message) if OWN.encode() in message else [message]:
                        write_all(1, line.replace(b"\n", b" ") + b"\n")
    except OSError:
        pass
    done.set()


def main():
    own, server, control = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    persistent = sys.argv[4] if len(sys.argv) > 4 else None
    joined, spawner = os.path.join(control, "desktop-host.sock"), os.path.join(control, "desktop-spawner.sock")
    status = 0
    try:
        first = sys.stdin.buffer.readline()
        sock = connect(own, 60)
        bridged = bool(persistent)  # every connection writes the same config.toml
        announcing = False
        if is_main(first.strip()):
            publish(own, spawner)
            remote = connect_persistent(persistent) if persistent else None
            if remote:
                sock.close()
                sock, initial = remote
                announcing = True
            else:
                publish(own, joined)
                initial = handshake(sock)
        else:
            initial = handshake(sock)
        lock, done = threading.Lock(), threading.Event()
        threading.Thread(target=to_server, args=(sock, lock, done, first, bridged), daemon=True).start()
        if announcing:
            threading.Thread(target=list_loaded, args=(sock, lock), daemon=True).start()
        threading.Thread(target=to_client, args=(sock, lock, initial, done), daemon=True).start()
        done.wait()
    except OSError as exc:
        print(f"relay failed for {own}: {exc}", file=sys.stderr, flush=True)
        status = 1
    withdraw(own, joined)
    withdraw(own, spawner)
    # Desktop owns this App Server. When either side ends, stop it as a stdio server would stop.
    if os.getppid() == server:
        try:
            os.kill(server, signal.SIGTERM)
        except OSError:
            pass
    return status


if __name__ == "__main__":
    # A thread may still be blocked reading stdin. A normal exit then aborts in interpreter shutdown.
    os._exit(main())
