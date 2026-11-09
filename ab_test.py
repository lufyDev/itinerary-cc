"""A/B: what does isolation actually buy? Same task, both ways."""
import sys
from pathlib import Path
import runner

TASK = "Create note.md containing exactly the line: hello"
WS = Path("workspace-ab")

for isolated in (False, True):
    label = "ISOLATED  " if isolated else "INHERITED "
    tools = mcp = 0
    usd = cache = 0.0
    for ev in runner.run(TASK, WS, isolated=isolated):
        if ev["type"] == "session":
            tools, mcp = len(ev["tools"]), len(ev["mcp_servers"])
        if ev["type"] == "done":
            usd = ev["usd"] or 0
            cache = ev["usage"]["cache_read"]
        if ev["type"] == "error":
            print(" ", label, "ERROR:", ev["message"][:200])
    print(f"  {label} tools={tools:<4} mcp={mcp:<3} cache_read={cache:<7} cost=${usd:.4f}")
