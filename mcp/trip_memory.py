"""
An MCP server, written by hand, stdlib only.

MCP is JSON-RPC 2.0 over stdin/stdout. That is the whole thing. There is an
official SDK and in production you would use it, but writing one by hand once
is the fastest way to stop treating MCP as magic:

    client (Claude Code)            server (this file)
    ----------------------------------------------------
    initialize               ->
                             <-   protocolVersion, capabilities, serverInfo
    notifications/initialized->    (a notification: no reply)
    tools/list               ->
                             <-   [{name, description, inputSchema}, ...]
    tools/call {name, args}  ->
                             <-   {content: [{type:"text", text:"..."}]}

One absolute rule: **stdout carries JSON-RPC and nothing else.** A stray
print() corrupts the stream and the client drops the server with an error that
does not mention your print. Logging goes to stderr.

What this server is for
-----------------------
The agent has planned Goa three separate times and invented the prices from
scratch on each run (Rs 7,460, then Rs 13,500, then Rs 9,340). Every past plan
is sitting in `workspace/archive/`, and the agent has no idea. This gives it
institutional memory: what did we say last time, and what did it cost?

    python3 mcp/trip_memory.py        # speaks JSON-RPC on stdin/stdout
"""
import json
import sys
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / "workspace" / "archive"
NAME, VERSION = "trip-memory", "0.1.0"
DEFAULT_PROTOCOL = "2025-06-18"


def log(msg: str) -> None:
    """stderr only. Never stdout."""
    print(f"[{NAME}] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# the actual capability
# --------------------------------------------------------------------------

def _plans() -> Iterator[tuple[str, dict]]:
    """Every archived trip.json, newest first, as (label, parsed)."""
    if not ARCHIVE.is_dir():
        return
    files = sorted(ARCHIVE.rglob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files:
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict) and "destination" in data:
            yield str(path.relative_to(ARCHIVE)), data


def list_past_trips(destination: str = "") -> str:
    needle = destination.strip().lower()
    rows = []
    for label, plan in _plans():
        dest = str(plan.get("destination", ""))
        if needle and needle not in dest.lower():
            continue
        rows.append(
            f"- id: {label}\n"
            f"  destination: {dest}\n"
            f"  days: {plan.get('days_at_destination')}  "
            f"total_cost: {plan.get('total_cost')} {plan.get('currency', '')}"
        )
    if not rows:
        return (f"No past trips found for {destination!r}." if needle
                else "No past trips archived yet.")
    head = (f"{len(rows)} past trip(s)"
            + (f" matching {destination!r}" if needle else "")
            + ". Use get_past_trip with an id to read one in full.\n"
            + "These are previous plans by this same agent. Treat their prices and "
              "place names as prior estimates to reuse or improve, not as verified "
              "fact.\n")
    return head + "\n".join(rows)


def get_past_trip(id: str) -> str:
    wanted = id.strip()
    for label, plan in _plans():
        if label == wanted or Path(label).name == wanted:
            return json.dumps(plan, indent=2, ensure_ascii=False)
    return f"No archived trip with id {id!r}. Call list_past_trips first."


TOOLS: dict[str, dict] = {
    "list_past_trips": {
        "fn": list_past_trips,
        "spec": {
            "name": "list_past_trips",
            "description": (
                "List trip plans this agent has produced before, newest first, with "
                "their destination, length and total cost. Call this BEFORE planning "
                "so you can reuse prices and places already worked out for the same "
                "place instead of inventing them again."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "destination": {
                        "type": "string",
                        "description": "Optional case-insensitive substring filter, e.g. 'goa'.",
                    }
                },
                "required": [],
            },
        },
    },
    "get_past_trip": {
        "fn": get_past_trip,
        "spec": {
            "name": "get_past_trip",
            "description": (
                "Read one past trip plan in full as JSON, by the id shown by "
                "list_past_trips. Use it to lift specific costs, named places and "
                "schedules from a previous plan for the same destination."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "id from list_past_trips"}
                },
                "required": ["id"],
            },
        },
    },
}


# --------------------------------------------------------------------------
# JSON-RPC plumbing
# --------------------------------------------------------------------------

def handle(req: dict) -> dict | None:
    """Return a response dict, or None for a notification (which gets no reply)."""
    method, params = req.get("method"), req.get("params") or {}
    rid = req.get("id")

    if method == "initialize":
        # Echo the client's protocol version back when they named one; a
        # mismatch here is the single most common reason a server "just
        # doesn't connect".
        version = params.get("protocolVersion") or DEFAULT_PROTOCOL
        log(f"initialize from {params.get('clientInfo', {}).get('name', '?')} "
            f"(protocol {version})")
        return ok(rid, {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": NAME, "version": VERSION},
        })

    if method in ("notifications/initialized", "initialized"):
        return None                      # notifications have no id and no reply

    if method == "ping":
        return ok(rid, {})

    if method == "tools/list":
        return ok(rid, {"tools": [t["spec"] for t in TOOLS.values()]})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        tool = TOOLS.get(name)
        if tool is None:
            return ok(rid, text(f"No such tool: {name}", is_error=True))
        try:
            out = tool["fn"](**args)
        except Exception as exc:        # a crash here must not kill the server
            log(f"{name} failed: {type(exc).__name__}: {exc}")
            return ok(rid, text(f"{name} failed: {type(exc).__name__}: {exc}",
                                is_error=True))
        return ok(rid, text(out))

    if rid is None:
        return None                      # unknown notification: ignore
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}


def ok(rid: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def text(body: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": body}], "isError": is_error}


def main() -> int:
    log(f"started, reading {ARCHIVE}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            log(f"unparseable line: {line[:120]}")
            continue

        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()           # unbuffered, or the client waits forever
    log("stdin closed, exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
