# 02 — How it actually works

Written for someone coming from Node, new to Python.

---

## 1. Who pays, and who logged in?

`runner.py` passes **no API key**. It just runs `claude`. The binary finds its
own credentials.

Checked on this machine:

```
~/.claude.json  ->  oauthAccount: { billingType, seatTier, organizationName, ... }
                    hasAvailableSubscription: true
ANTHROPIC_API_KEY: not set
```

So: **you logged into Claude Code once in a browser, and every run here spends
your Claude Code subscription quota.** Nothing in this repo authenticated
anything — it inherited your login, the same way it inherited your MCP servers
in checkpoint 1.

### The `$0.1873` is not a bill

`total_cost_usd` is *what this would have cost on the pay-per-token API*. On a
subscription you aren't charged that; you consume rate limit instead. It's a
useful comparable, not an invoice.

### Why this blocks shipping

A Claude Code subscription is a **licence for one human**. You cannot point a
public web app at it — every visitor would be spending your personal seat, and
it breaks the terms.

To ship, you set `ANTHROPIC_API_KEY` in the environment the subprocess sees.
Then `claude` uses the API instead of your seat, and `total_cost_usd` becomes a
real bill. That is also when [[llm-cost-controls]] starts to matter.

**Rule of thumb:** subscription for development, API key for anything with users.

---

## 2. High-level design

```
          YOU                                       CLAUDE CODE (a separate program)
  ┌──────────────────┐                      ┌────────────────────────────────────┐
  │ main.py          │   1. launch          │  system prompt                     │
  │   renderer       │ ───────────────────► │  agent loop   ◄──┐                 │
  │                  │   (argv flags)       │  tool dispatch   │ it loops here,  │
  │ runner.py        │                      │  model calls     │ not you         │
  │   build_command  │   2. NDJSON stdout   │  context mgmt ───┘                 │
  │   run            │ ◄─────────────────── │                                    │
  │   normalise      │   one JSON per line  └──────────────┬─────────────────────┘
  └──────────────────┘                                     │ reads + writes
                                                           ▼
                                        ┌──────────────────────────────────┐
                                        │ the working directory            │
                                        │  .claude/CLAUDE.md   (rules)     │
                                        │  schema/             (contract)  │
                                        │  scripts/validate_*  (checks)    │
                                        │  workspace/trip.json (output)    │
                                        └──────────────────────────────────┘
```

Two separate channels, and keeping them straight is most of the mental model:

- **Control plane (before it starts):** flags on the command line + files on
  disk. This is the *only* way you influence it.
- **Data plane (while it runs):** newline-delimited JSON on stdout. Read-only.
  You are a spectator.

Notice what is **not** in the diagram: a loop in your code. That's the point.

### The capability plane is just… files

The weirdest idea to absorb coming from Node: you give the agent abilities by
**putting files in a folder**, not by registering handlers.

`.claude/CLAUDE.md` is prepended to its system prompt. `scripts/validate_trip.py`
is a file it can choose to run. Nothing imports anything. You are writing for a
reader who happens to be a program.

---

## 3. Low-level: every file

| File | Role | Keep? |
|---|---|---|
| `probe.py` | One-off recon: run it once, dump every event shape to `notes/raw-events.json` | throwaway, kept for teaching |
| `runner.py` | **The whole integration.** 3 functions | the real code |
| `main.py` | Terminal renderer over runner's events | one of several possible UIs |
| `ab_test.py` | Experiment: isolated vs inherited, same task | throwaway |
| `.claude/CLAUDE.md` | Domain rules, injected into its system prompt | the "prompt engineering" |
| `schema/trip.schema.json` | The shape a trip must have — **documentation the agent reads** | contract |
| `scripts/validate_trip.py` | Deterministic checks, run by the agent | the "critic" |
| `workspace/` | Where it writes output. Gitignored | scratch |

### `runner.py` — three functions, that's it

**`build_command(task)`** — assembles the argv list. All the behaviour lives in
these flags:

| Flag | Why |
|---|---|
| `-p` | print mode: run once, exit. Without it you get the interactive TUI |
| `--output-format stream-json` | NDJSON instead of prose |
| `--verbose` | required with stream-json, or you get only the final line |
| `--max-turns 30` | hard backstop against an infinite agent |
| `--permission-mode acceptEdits` | unattended. Without it, it **hangs** waiting for a human |
| `--allowedTools ...` | what may run without asking. **Permission, not availability** |
| `--setting-sources project` | load *this repo's* `.claude/`, not your `~/.claude/` |
| `--strict-mcp-config` | ignore every MCP server you personally have connected |

**`run(task, cwd)`** — starts the process and yields events:

```python
proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, text=True, bufsize=1)
for line in proc.stdout:          # blocks until the next line arrives
    raw = json.loads(line)
    yield from normalise(raw)
```

`bufsize=1` means line-buffered — we get each event as it is printed, which is
what makes the trace live rather than arriving in one lump at the end.

**`normalise(raw)`** — renames its vocabulary to ours:

| Claude Code emits | we emit |
|---|---|
| `system/init` | `session` |
| `assistant` with a `text` block | `text` |
| `assistant` with a `tool_use` block | `tool_start` |
| `user` with a `tool_result` block | `tool_result` |
| `result` | `done` (turns, ms, usd, tokens) |
| everything else | `meta` (kept raw, rendered by nobody) |

Why bother? So that `main.py`, the future Postgres writer and the future web UI
**never mention Claude Code**. Same trick as mini-claude: if the vendor changes,
one function changes.

---

## 4. Python, for a Node developer

| Node | Python | Note |
|---|---|---|
| `node_modules/` + nvm | `.venv/` | a folder holding this project's deps *and* its own `python` binary |
| `npm install x` | `.venv/bin/pip install x` | |
| `package.json` deps | `requirements.txt` | just a list of names |
| `require('./x')` | `import x` | no `./`; same folder works |
| `module.exports` | nothing — every top-level name is importable | |
| `require.main === module` | `if __name__ == "__main__":` | "only run this when executed directly" |
| `` `hi ${n}` `` | `f"hi {n}"` | the `f` prefix is mandatory |
| `{}` object | `dict` | `ev["type"]`, `ev.get("type")` (no KeyError) |
| `[]` array | `list` | |
| async iterator / stream | **generator** | see below |
| `try/finally` for cleanup | `with open(...) as f:` | auto-closes |
| TypeScript types | type hints (`task: str`) | **not enforced**, documentation only |

### Two things that will trip you

**`python` doesn't exist on macOS — only `python3`.** That's the error in your
terminal. And `.venv/bin/python main.py` runs the *project's* python, which can
see the project's packages. Plain `python3 main.py` uses the system one and
won't find them.

**Generators are the big idea here.** A function containing `yield` doesn't
return a value — it returns a lazy stream:

```python
def run(...):
    for line in proc.stdout:
        yield {"type": "text", ...}      # hand one item back, pause here
```

```python
for ev in runner.run(task, ws):          # pulls one, body runs, pauses again
    print(ev)
```

Closest Node equivalent is an `async function*` with `for await`. Nothing is
collected in memory; the subprocess and your renderer run in lockstep. That's
why events appear on screen as they happen.

`yield from normalise(raw)` means "yield every item that generator produces" —
one raw event can become 0, 1 or several of ours.

---

## 5. One run, step by step

Your command:

```
.venv/bin/python main.py "2 days in Goa for 2, budget 18000 INR, beaches and food"
```

1. `main.py` joins argv into a task string, calls `runner.run(task, workspace/)`
2. `runner` builds the argv list and `Popen`s `claude`
3. `claude` starts, reads `.claude/CLAUDE.md`, prints `system/init` →
   we print `25 tools · 0 mcp servers`
4. It decides to look around: `Bash: ls` → `tool_use` → we print `Bash`
5. Claude Code runs it, feeds the output back to the model, prints `tool_result`
6. It reads `validate_trip.py` **to learn what validation means** (nobody told
   it to — CLAUDE.md just said "validate before you finish")
7. `Write trip.json`, `Write trip.md`
8. `Bash: python3 ../scripts/validate_trip.py trip.json` → `OK: …`
9. Final `text`, then `result` → we print turns, seconds, cost

Steps 4–8 are a loop **inside Claude Code**. Your Python never decided anything.

---

## 6. Versus ItineraryAI

| | ItineraryAI (Gen 1) | itinerary-cc (Gen 2) |
|---|---|---|
| Who runs the loop | your LangGraph graph | Claude Code |
| Tools | you define schemas + write dispatch | built in |
| Deciding which tool | you route it | it decides |
| Prompts | assembled per node in code | one `CLAUDE.md` |
| Critic | a node you wired, with retry counters | a script it chooses to run |
| Failure handling | your `try/except` per tool | its own |
| Your code size | thousands of lines | ~90 in `runner.py` |
| Cost per run | ~$0.01 | ~$0.19 |
| You control | everything | the context and the capabilities |

**The trade is explicit: you pay money instead of engineering time**, and you
give up fine control over the loop.

---

## 7. "What if I had to build checkpoint 1 manually?"

You already did — twice. It's [[project-mini-claude]], and it's ItineraryAI.

To replace what `claude -p` gave us here, you would have to write:

1. **An API client** with streaming
2. **Tool schemas** for Read, Write, Edit, Bash, Glob, Grep — JSON Schema each
3. **Tool implementations** — path confinement, timeouts, output truncation
4. **The loop** — send, check for tool calls, run them, append results, repeat
5. **Stop conditions** — max turns, detecting "done"
6. **Context assembly** — system prompt, CLAUDE.md, history, append-only for caching
7. **Streaming parse** — deltas into blocks
8. **Error handling** — a crashed tool must become text, not an exception
9. **Cost accounting** — token math per model
10. **Permissions** — what may run unattended
11. The thing it did unprompted: **noticing `validate_trip.py` exists and reading
    it.** In Gen 1 you must hand-feed the schema into the prompt. There is no
    cheap way to get "go and find out what the contract is".

That is roughly 600–1000 lines, and it is *mini-claude*, which took a day.
`runner.py` is 90 lines and took an hour.

Checkpoint 2+ (Postgres, web trace) is the part you'd still write yourself in
**both** worlds — persistence and UI were never the agent's job. Which is the
real lesson: Gen 2 deletes the *agent* code, not the *product* code.

---

## 8. Is there a UI?

Not yet. Checkpoint 1 is terminal only; `static/` is an empty placeholder.
The web trace comes in checkpoint 3, reading from Postgres (checkpoint 2).

---

## 9. Things to try

Change one thing, run, watch what moves. Cheap on `sonnet`, ~$0.05–0.20 each.

**Context (`.claude/CLAUDE.md`)**
1. Add `- Never suggest trains. This traveller only takes buses.` → re-run. It
   should replan travel legs. *Capability by text, not by code.*
2. Delete the "validate it before you finish" line → it stops validating.
   **That line is the entire critic.**
3. Add `- Every day must have at least 12 schedule entries.` → watch it pad.

**Breaking it on purpose**
4. Make the validator always fail: add `bad.append("forced failure")` at the top
   of `check()`. Re-run and watch it try, re-read, try again — until
   `--max-turns` stops it. *That's the retry loop you used to write by hand.*
5. Remove `"Write"` from `ALLOWED_TOOLS` in `runner.py` → it can't save, and
   you'll see how it reacts to being blocked.
6. `--max-turns 2` → it gets cut off mid-task. Watch `result` say so.

**The flags**
7. `.venv/bin/python main.py --inherited "..."` → tool count jumps to ~103, cost
   roughly doubles. The checkpoint-1 trap, live.
8. Change `DEFAULT_MODEL` to `"haiku"` then `"opus"` → compare cost and quality
   on the same prompt. This is how you pick a model with evidence.

**Seeing more**
9. In `main.py`, add `print(ev["raw"])` at the top of the loop → every raw event.
10. Add `--include-partial-messages` to `build_command` → token-by-token deltas
    arrive as `meta` events. Wire them into `normalise` for a typewriter effect.
11. Ask for `5 days` but hand-edit `trip.json` to 3 days and run the validator
    yourself: `python3 scripts/validate_trip.py workspace/trip.json`.

**Python practice**
12. Make `main.py` write a one-line summary to `runs.log` after each run.
13. Add a `--model` command-line flag instead of editing the constant.
