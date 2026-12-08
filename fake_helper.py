"""Test double for the browser helper: a tiny MCP server that reports its process and call count."""
import json
import os
import sys

calls = 0
asked = False
leases = set()
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message or "method" not in message:
        continue
    method, result = message["method"], {}
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake_helper", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "js", "inputSchema": {"type": "object"}}]}
    elif method == "codex/connection/open":
        leases.add(message["params"]["leaseId"])
    elif method == "tools/call":
        if message["params"]["arguments"].get("hang"):
            continue
        lease = (message["params"].get("_meta") or {}).get("codex/connectionLease")
        if lease and lease not in leases:
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32602, "message": "unknown node_repl lease"}}), flush=True)
            continue
        if message["params"]["arguments"].get("approve") and not asked:
            # Like the real helper under MCP 2026-07-28: the first answer asks for approval, and the client calls again.
            asked = True
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"resultType": "input_required", "inputRequests": {}}}), flush=True)
            continue
        calls += 1
        result = {"content": [{"type": "text", "text": json.dumps({"calls": calls, "parent": os.getppid()})}]}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
