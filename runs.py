"""
Query what the agent has already done. Checkpoint 2.

    .venv/bin/python runs.py list            # recent runs
    .venv/bin/python runs.py show 3          # replay run 3 from the DATABASE
    .venv/bin/python runs.py models          # cost/latency per model, measured
    .venv/bin/python runs.py tools           # which tools get used
    .venv/bin/python runs.py spend           # what this project has cost you

Every one of these was impossible in checkpoint 1, and none of them re-runs the
agent. That is the entire argument for the database.
"""
import sys

import db

DIM, BLUE, GREEN, RED, YELLOW, RESET = (
    "\033[2m", "\033[34m", "\033[32m", "\033[31m", "\033[33m", "\033[0m",
)


def one_line(value, width=80) -> str:
    s = str(value).replace("\n", " ")
    return s[:width] + ("…" if len(s) > width else "")


def table(rows: list[dict]) -> None:
    """Print any list of dicts as an aligned table. Columns come from the data."""
    if not rows:
        print(f"{DIM}(nothing yet){RESET}")
        return
    cols = list(rows[0].keys())
    width = {c: max(len(c), *(len(str(r[c])) for r in rows)) for c in cols}
    print(DIM + "  ".join(c.ljust(width[c]) for c in cols) + RESET)
    print(DIM + "  ".join("-" * width[c] for c in cols) + RESET)
    for r in rows:
        print("  ".join(str(r[c]).ljust(width[c]) for c in cols))


def cmd_list() -> None:
    rows = db.list_runs()
    table([{
        "id": r["id"],
        "when": r["started_at"].strftime("%m-%d %H:%M"),
        "model": r["model"],
        "iso": "y" if r["isolated"] else "N",
        "status": r["status"],
        "turns": r["turns"] or "-",
        "secs": f"{r['duration_ms'] / 1000:.0f}" if r["duration_ms"] else "-",
        "usd": f"{r['cost_usd']:.4f}" if r["cost_usd"] else "-",
        "task": one_line(r["task"], 50),
    } for r in rows])


def cmd_show(run_id: int) -> None:
    run = db.get_run(run_id)
    if not run:
        print(f"{RED}no run {run_id}{RESET}")
        return

    print(f"{YELLOW}run #{run['id']}{RESET} {DIM}{run['status']} · {run['model']} · "
          f"{'isolated' if run['isolated'] else 'INHERITED'}{RESET}")
    print(f"{DIM}task: {run['task']}{RESET}")
    if run["cost_usd"] is not None:
        print(f"{DIM}{run['turns']} turns · {run['duration_ms'] / 1000:.1f}s · "
              f"${run['cost_usd']:.4f} · in {run['tokens_in']} / out {run['tokens_out']} "
              f"/ cached {run['cache_read']}{RESET}")
    if run["error"]:
        print(f"{RED}error: {run['error']}{RESET}")
    if run["status"] != "success":
        print(f"{RED}! stopped mid-step -- trip.json / trip.md in the workspace "
              f"are probably half-written. Do not trust them.{RESET}")
    print(f"{DIM}{'-' * 70}{RESET}")

    # Exactly what the browser will do in checkpoint 3: replay, then tail.
    for row in db.get_events(run_id):
        ev, kind = row["payload"], row["type"]
        if kind == "session":
            print(f"{DIM}  session {str(ev.get('session_id'))[:8]} · "
                  f"{len(ev.get('tools', []))} tools · "
                  f"{len(ev.get('mcp_servers', []))} mcp{RESET}")
        elif kind == "thinking":
            print(f"{DIM}  thinking: {one_line(ev.get('text'))}{RESET}")
        elif kind == "text":
            print(f"\n{ev.get('text')}\n")
        elif kind == "tool_start":
            print(f"{BLUE}  {ev.get('name')}{RESET} {DIM}{one_line(ev.get('input'), 70)}{RESET}")
        elif kind == "tool_result":
            colour = GREEN if ev.get("ok") else RED
            print(f"{colour}    -> {one_line(ev.get('result'))}{RESET}")
        elif kind == "error":
            print(f"{RED}! {ev.get('message')}{RESET}")

    if run["answer"]:
        print(f"{DIM}{'-' * 70}\nfinal:{RESET} {one_line(run['answer'], 400)}")


def cmd_models() -> None:
    table([dict(r) for r in db.model_comparison()])


def cmd_tools() -> None:
    table([dict(r) for r in db.tool_usage()])


def cmd_spend() -> None:
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT started_at::date AS day,
                      count(*)                AS runs,
                      round(sum(cost_usd), 4) AS usd
               FROM runs WHERE cost_usd IS NOT NULL
               GROUP BY 1 ORDER BY 1 DESC"""
        ).fetchall()
    table([dict(r) for r in rows])
    total = sum(float(r["usd"]) for r in rows) if rows else 0.0
    print(f"\n{DIM}total (API-equivalent, billed to your subscription): "
          f"${total:.4f}{RESET}")


def main() -> int:
    db.init()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"

    if cmd == "list":
        cmd_list()
    elif cmd == "show":
        cmd_show(int(sys.argv[2]))
    elif cmd == "models":
        cmd_models()
    elif cmd == "tools":
        cmd_tools()
    elif cmd == "spend":
        cmd_spend()
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
