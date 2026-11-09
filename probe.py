"""
Step 0: find out what Claude Code actually emits.

Before writing any integration, run it once and record every event shape.
Everything in runner.py is written against what this prints, not against
what the docs imply.

    .venv/bin/python probe.py
"""
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

WORKSPACE = Path(__file__).parent / "workspace"
TASK = "Create trip.md with a 2-day Goa outline. Keep it to 6 lines."

cmd = [
    "claude", "-p", TASK,
    "--output-format", "stream-json",   # NDJSON instead of prose
    "--verbose",                        # stream-json needs it
    "--model", "sonnet",                # probing is cheap on sonnet
    "--max-turns", "6",
    "--permission-mode", "acceptEdits",  # headless hangs without this
    "--allowedTools", "Read", "Write", "Bash",
]

WORKSPACE.mkdir(exist_ok=True)
print("$", " ".join(cmd), "\n")

seen = Counter()
raw = []

proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True, bufsize=1)
for line in proc.stdout:
    line = line.strip()
    if not line:
        continue
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        print("NON-JSON:", line[:200])
        continue
    raw.append(ev)
    key = ev.get("type", "?")
    if ev.get("subtype"):
        key += "/" + ev["subtype"]
    # what kind of content blocks does an assistant/user turn carry?
    blocks = ev.get("message", {}).get("content")
    if isinstance(blocks, list):
        key += " [" + ",".join(sorted({b.get("type", "?") for b in blocks})) + "]"
    seen[key] += 1

proc.wait()
err = proc.stderr.read()
if err.strip():
    print("STDERR:", err.strip()[:500], "\n")

print("=== event shapes seen ===")
for k, n in seen.most_common():
    print(f"  {n:>4}  {k}")

Path("notes/raw-events.json").write_text(json.dumps(raw, indent=2)[:200_000])
print(f"\n{len(raw)} events -> notes/raw-events.json")
print("exit:", proc.returncode)
