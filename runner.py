"""
The whole integration: launch Claude Code, read its events.

This is the file that replaces ItineraryAI's agent. There is no loop here, no
tool dispatch, no critic wiring -- Claude Code owns all of that. What's left is
three jobs:

    1. launch it with the right context and capabilities   (build_command)
    2. read its event stream                               (run)
    3. translate its vocabulary into ours                  (normalise)

Job 3 matters more than it looks: every consumer downstream (CLI, Postgres
writer, web UI) speaks our event dicts, so none of them know Claude Code
exists. Same trick as mini-claude -- the renderers never imported an SDK.
"""
import json
import os
from datetime import datetime
import subprocess
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).parent.resolve()

# Tools the agent may use without asking. `--allowedTools` governs PERMISSION,
# not availability: the tool list stays long either way, this decides what runs
# unattended. Anything not listed would stall waiting for a human.
ALLOWED_TOOLS = [
    "Read", "Write", "Edit", "Bash", "Glob", "Grep", "WebSearch", "WebFetch",
    # Delegation to .claude/agents/. Named `Agent` since Claude Code v2.1.63;
    # `Task` is the legacy alias, kept so an older CLI still works. Without
    # this the critic subagent exists but can never be reached -- the run does
    # not error, it just silently never delegates.
    "Agent", "Task",
    # MCP tools are namespaced `mcp__<server>__<tool>` and need permitting like
    # any other, or they stall waiting for a human who isn't there.
    "mcp__trip-memory__list_past_trips",
    "mcp__trip-memory__get_past_trip",
    # Third-party: the official knowledge-graph server. Reads and appends only.
    "mcp__memory__search_nodes",
    "mcp__memory__open_nodes",
    "mcp__memory__read_graph",
    "mcp__memory__create_entities",
    "mcp__memory__create_relations",
    "mcp__memory__add_observations",
]

# Tools we actively take AWAY. `--allowedTools` is not the set of tools that
# exist -- it only governs tools that would otherwise stop and ask, so a tool
# that never prompts runs whether or not it is listed there. Measured: run 13
# used SendMessage and ListAgents, neither of which was ever in ALLOWED_TOOLS.
#
# Why these two: a subagent runs in the BACKGROUND. The right way to wait for
# one is to end your turn -- Claude Code wakes the parent when the report comes
# back. `SendMessage` + `ListAgents` let the model try to wait *inside* a turn
# instead, so it polls and sleeps; run 13 burned ~7 turns that way. Removing
# them does not make delegation synchronous, it removes the only way to busy-
# wait. `SendMessage` also *resumes* the critic, which still holds round one in
# its context -- destroying the fresh-context property the critic exists for.
DISALLOWED_TOOLS = [
    "SendMessage", "ListAgents",
    # The knowledge graph is shared, long-lived state that outlives any one
    # run. An unattended agent having a bad day should be able to add to it
    # and never to erase it -- the same reasoning that makes the critic
    # read-only. Listing them here is not belt-and-braces: leaving a tool out
    # of ALLOWED_TOOLS does not remove it.
    "mcp__memory__delete_entities",
    "mcp__memory__delete_relations",
    "mcp__memory__delete_observations",
]

DEFAULT_MODEL = "sonnet"

# Raised from 30 after run 13 died at `error_max_turns`. The budget was not
# really too small -- run 12 did the same job in 23 turns -- but a critic round
# plus a full revision is expensive, and the hard kill leaves half-written
# files behind. Fix the waste first, then leave headroom.
MAX_TURNS = 45


def build_command(task: str, model: str = DEFAULT_MODEL, isolated: bool = True) -> list[str]:
    """
    The isolation flags are the non-obvious part.

    Run this without them and the subprocess inherits the *developer's* personal
    Claude Code setup -- every MCP server they have connected, every plugin,
    every slash command. Measured on this machine: 107 tools, 15 MCP servers
    (including work Slack and Gmail), a ~40k-token system prompt on every turn,
    and $0.0993 to write one 6-line file.

    Three consequences, in order of how much they should scare you:
      - security: your app's agent could read the developer's work Slack
      - reproducibility: it behaves differently on every machine
      - cost: you pay for a 40k-token prefix you never asked for
    """
    cmd = [
        "claude", "-p", task,
        "--output-format", "stream-json",   # NDJSON on stdout
        "--verbose",                        # required alongside stream-json
        "--model", model,
        "--max-turns", str(MAX_TURNS),
        "--permission-mode", "acceptEdits",  # unattended; it would hang otherwise
        "--allowedTools", *ALLOWED_TOOLS,
        "--disallowedTools", *DISALLOWED_TOOLS,
        # Our own servers. This is additive and separate from isolation:
        # `--mcp-config` says which servers to load, `--strict-mcp-config`
        # (below, isolated runs only) says "and no others". Together they mean
        # exactly our list; without the second, the developer's personal
        # servers come along too.
        "--mcp-config", str(ROOT / ".mcp.json"),
        # Our hooks (.claude/settings.json). This has to be an explicit path for
        # the same reason .mcp.json does: ambient settings are discovered
        # relative to the CWD, and our cwd is workspace/, one level down. With
        # only `--setting-sources project` the repo's hooks are silently absent
        # -- measured: the guards never fired and nothing said so.
        "--settings", str(ROOT / ".claude" / "settings.json"),
        # Put every hook firing into the event stream, so a denial is visible in
        # the trace and in Postgres instead of being invisible enforcement.
        "--include-hook-events",
    ]
    if isolated:
        cmd += [
            "--setting-sources", "project",  # this repo's .claude/ only, not ~/.claude/
            "--strict-mcp-config",           # ignore every ambient MCP server
        ]
    return cmd


ARCHIVE = "archive"


def prepare_workspace(cwd: Path) -> Path | None:
    """
    Move the previous run's output aside so every run starts on a clean desk.

    Measured on run 13: with last run's `trip.json` still there, the agent's
    `Write` was refused ("File has not been read yet"), so it read a 4-day
    Meghalaya plan and *edited it into* a 3-day Goa plan -- about 4 wasted
    turns, and every leftover field from the old plan was a chance to survive
    into the new one.

    Archive rather than delete: these are the only copy of work that cost real
    money, and `workspace/` is gitignored.
    """
    cwd.mkdir(parents=True, exist_ok=True)
    stale = [p for p in cwd.iterdir() if p.is_file() and not p.name.startswith(".")]
    if not stale:
        return None

    dest = cwd / ARCHIVE / datetime.now().strftime("%Y%m%d-%H%M%S")
    dest.mkdir(parents=True, exist_ok=True)
    for p in stale:
        p.rename(dest / p.name)
    return dest


def run(task: str, cwd: Path, model: str = DEFAULT_MODEL,
        isolated: bool = True) -> Iterator[dict]:
    """Launch Claude Code and yield normalised events until it exits."""
    prepare_workspace(cwd)
    cmd = build_command(task, model=model, isolated=isolated)

    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1,
        # `.mcp.json` refers to ${ITINERARY_CC_ROOT} so the committed config
        # has no absolute path in it and works on anyone's machine. The
        # subprocess's cwd is workspace/, so a relative path there would not
        # resolve.
        env={**os.environ, "ITINERARY_CC_ROOT": str(ROOT)},
    )

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            yield {"type": "error", "message": f"unparseable line: {line[:200]}"}
            continue
        yield from normalise(raw)

    proc.wait()
    stderr = proc.stderr.read().strip()
    if proc.returncode != 0:
        yield {"type": "error",
               "message": f"claude exited {proc.returncode}: {stderr[:500]}"}


def normalise(raw: dict) -> Iterator[dict]:
    """
    Claude Code's vocabulary -> ours.

    Deliberately lossy: we keep the raw event too (callers that persist it can
    store the original), but everything downstream renders off these few types.
    """
    kind, sub = raw.get("type"), raw.get("subtype")

    # A subagent's own events are inlined into the parent's stream, and without
    # this they are indistinguishable from the planner's. `parent_tool_use_id`
    # is the id of the `Agent` tool_use that launched them, so it both marks
    # them and says which delegation they belong to.
    parent = raw.get("parent_tool_use_id")

    # Claude Code ticks out a `system/thinking_tokens` event roughly every 200
    # thinking tokens -- 47 of them in one measured run. Left as `meta` they are
    # 47 dead rows; named, they are the only progress signal available while the
    # model reasons without emitting text. The UI collapses them into one line.
    if sub == "thinking_tokens":
        yield {
            "type": "progress",
            "thinking_tokens": raw.get("estimated_tokens"),
            "delta": raw.get("estimated_tokens_delta"),
            "raw": raw,
        }

    # A hook firing. `hook_started` is noise -- the verdict is what matters, and
    # it only exists on the response -- so only the response becomes an event.
    # `decision` is None for the overwhelmingly common case: a guard that looked
    # and allowed. Those are worth keeping anyway; "the cap was checked 4 times
    # and never hit" is the evidence that the cap is doing nothing, which is a
    # thing you want to be able to find out.
    elif sub == "hook_response":
        yield {
            "type": "hook",
            "name": raw.get("hook_name"),               # e.g. "PreToolUse:Bash"
            "event": raw.get("hook_event"),
            "decision": _hook_decision(raw.get("output")),
            "reason": _hook_reason(raw.get("output")),
            "parent": parent,
            "raw": raw,
        }

    elif sub == "hook_started":
        pass                                            # swallowed; see above

    elif sub == "init":
        yield {
            "type": "session",
            "session_id": raw.get("session_id"),
            "model": raw.get("model"),
            "cwd": raw.get("cwd"),
            "tools": raw.get("tools", []),
            "mcp_servers": [m.get("name") for m in raw.get("mcp_servers", [])],
            "raw": raw,
        }

    elif kind == "assistant":
        for block in raw.get("message", {}).get("content", []):
            if block.get("type") == "text" and block.get("text", "").strip():
                yield {"type": "text", "text": block["text"], "parent": parent, "raw": raw}
            elif block.get("type") == "thinking":
                yield {"type": "thinking", "text": block.get("thinking", ""),
                       "parent": parent, "raw": raw}
            elif block.get("type") == "tool_use":
                yield {
                    "type": "tool_start",
                    "id": block.get("id"),
                    "name": block.get("name"),
                    "input": block.get("input", {}),
                    "parent": parent,
                    "raw": raw,
                }

    elif kind == "user":
        for block in raw.get("message", {}).get("content", []):
            if block.get("type") == "tool_result":
                yield {
                    "type": "tool_result",
                    "id": block.get("tool_use_id"),
                    "ok": not block.get("is_error"),
                    "result": _text_of(block.get("content")),
                    "parent": parent,
                    "raw": raw,
                }

    elif kind == "result":
        usage = raw.get("usage", {}) or {}
        yield {
            "type": "done",
            "ok": sub == "success",
            "answer": raw.get("result", ""),
            "turns": raw.get("num_turns"),
            "ms": raw.get("duration_ms"),
            "usd": raw.get("total_cost_usd"),
            "usage": {
                "input": usage.get("input_tokens", 0),
                "output": usage.get("output_tokens", 0),
                "cache_read": usage.get("cache_read_input_tokens", 0),
            },
            "raw": raw,
        }

    # system/hook_*, rate_limit_event, stream_event and friends: kept verbatim
    # so the Postgres writer can store them, but nothing renders them.
    else:
        yield {"type": "meta", "kind": kind, "subtype": sub, "raw": raw}


def _hook_payload(output) -> dict:
    """A hook's stdout, parsed. It is a string of JSON, or not JSON at all."""
    if not isinstance(output, str) or not output.strip():
        return {}
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError:
        return {}
    return parsed.get("hookSpecificOutput", parsed) if isinstance(parsed, dict) else {}


def _hook_decision(output) -> str | None:
    p = _hook_payload(output)
    return p.get("permissionDecision") or p.get("decision")


def _hook_reason(output) -> str | None:
    p = _hook_payload(output)
    return p.get("permissionDecisionReason") or p.get("reason")


def _text_of(content) -> str:
    """tool_result content is a string, or a list of blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    return "" if content is None else str(content)
