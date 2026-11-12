"""
Terminal renderer over runner.run(). Checkpoint 2: every run is persisted.

    .venv/bin/python main.py "3 days in Goa, budget 15000, likes beaches and food"
    .venv/bin/python main.py --inherited "..."    # show the un-isolated run
    .venv/bin/python main.py --no-db "..."        # checkpoint-1 behaviour, pipe only

Note how little changed to gain durability: one wrapper around the event
stream. The rendering code below does not know a database exists.
"""
import sys
from pathlib import Path

import runner

DIM, BLUE, GREEN, RED, YELLOW, RESET = (
    "\033[2m", "\033[34m", "\033[32m", "\033[31m", "\033[33m", "\033[0m",
)
WORKSPACE = Path(__file__).parent / "workspace"
FLAGS = {"--inherited", "--no-db"}


def one_line(value, width=90) -> str:
    s = str(value).replace("\n", " ")
    return s[:width] + ("…" if len(s) > width else "")


def main() -> int:
    flags = {a for a in sys.argv[1:] if a in FLAGS}
    args = [a for a in sys.argv[1:] if a not in FLAGS]
    isolated = "--inherited" not in flags
    use_db = "--no-db" not in flags
    task = " ".join(args) or "3 days in Goa for 2 people, budget 20000 INR, beaches and food"

    print(f"{YELLOW}itinerary-cc{RESET} {DIM}— claude code as the agent{RESET}")
    print(f"{DIM}task: {task}{RESET}\n")

    events = runner.run(task, WORKSPACE, isolated=isolated)
    if use_db:
        import db
        db.init()
        events = db.record(events, task=task, model=runner.DEFAULT_MODEL,
                           isolated=isolated, cwd=str(WORKSPACE))

    progress_open = False

    for ev in events:
        kind = ev["type"]

        # `progress` arrives dozens of times per run, so it overwrites its own
        # line with \r instead of scrolling. Anything else has to clear it first.
        if kind == "progress":
            print(f"\r{DIM}  thinking… {ev['thinking_tokens']} tokens{RESET}",
                  end="", flush=True)
            progress_open = True
            continue
        if progress_open:
            print("\r" + " " * 40 + "\r", end="")
            progress_open = False

        # Subagent work is inlined in the parent's stream; indent it so a
        # delegation reads as a delegation.
        pad = "    " if ev.get("parent") else ""

        if kind == "run":
            print(f"{DIM}run #{ev['run_id']} · recording to postgres{RESET}")

        elif kind == "session":
            mode = "isolated" if isolated else "INHERITED from ~/.claude"
            print(f"{DIM}session {ev['session_id'][:8]} · {ev['model']} · {mode}")
            print(f"        {len(ev['tools'])} tools · {len(ev['mcp_servers'])} mcp servers{RESET}\n")

        elif kind == "thinking":
            print(f"{DIM}{pad}  thinking: {one_line(ev['text'])}{RESET}")

        elif kind == "text":
            print(f"\n{pad}{ev['text']}\n")

        elif kind == "tool_start":
            print(f"{BLUE}{pad}  {ev['name']}{RESET} {DIM}{one_line(ev['input'], 70)}{RESET}")

        elif kind == "tool_result":
            colour = GREEN if ev["ok"] else RED
            print(f"{colour}{pad}    -> {one_line(ev['result'], 80)}{RESET}")

        elif kind == "error":
            print(f"{RED}! {ev['message']}{RESET}")

        elif kind == "done":
            u = ev["usage"]
            status = "ok" if ev["ok"] else "failed"
            print(f"{DIM}{'-' * 70}")
            print(f"{status} · {ev['turns']} turns · {ev['ms'] / 1000:.1f}s · "
                  f"${ev['usd']:.4f}")
            print(f"tokens in {u['input']} · out {u['output']} · "
                  f"cache read {u['cache_read']}{RESET}")
            if use_db:
                print(f"{DIM}stored: .venv/bin/python runs.py show {ev['run_id']}{RESET}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
