# 08 — Hooks: the rules it cannot talk its way around

Checkpoint 6, and the last layer of the harness. Also the answer to the honest
weakness I left at the end of checkpoint 4.

## The weakness being fixed

`.claude/CLAUDE.md` said, for three checkpoints:

> Review at most twice. If it still objects after two rounds, ship the plan.

That is a **sentence in a prompt**. The model obeyed it because it chose to. Run
13 is the proof that it does not always choose to — it polled for the critic, it
slept, it re-messaged a critic that had already seen round one. Every one of
those was against a written instruction.

The distinction that matters, and the whole point of this checkpoint:

```
prompt = "please don't"             a request the model may decline
hook   = the call does not happen   our code, our verdict, no vote
```

A prompt cannot count to two. A counter can.

## What a hook is

A command we register against a lifecycle event. Claude Code runs it, hands it
JSON on stdin, and reads its decision from stdout. It is our process, not its
context — which is why it cannot be argued with, reasoned around, or disabled
from inside the run.

The events exist for: `PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`,
`SubagentStop`, `Notification`, `PreCompact`, `SessionStart`, `SessionEnd`.

The payload, measured rather than taken from docs:

```json
{
  "session_id": "3c376d4b-…",
  "transcript_path": "/Users/…/3c376d4b-….jsonl",
  "cwd": "/Users/…/itinerary-cc",
  "permission_mode": "acceptEdits",
  "hook_event_name": "PreToolUse",
  "tool_name": "Bash",
  "tool_input": { "command": "echo hi", "description": "Print hi" },
  "tool_use_id": "toolu_01TCH…"
}
```

**`PreToolUse` and `PostToolUse` do not speak the same dialect**, which is the
first thing to get straight:

| | how you block | why |
|---|---|---|
| `PreToolUse` | JSON on stdout: `permissionDecision: "deny"` | the call hasn't happened; you can refuse it |
| `PostToolUse` | exit code 2, message on stderr | it already ran; there is nothing left to refuse, only something to say |

A `PreToolUse` denial exits **0**. The refusal travels in the JSON, not the exit
code. And `permissionDecisionReason` goes to the *model*, so it is written for
the model: it says what to do instead, not just no.

## The three guards

All in `hooks/guard.py`, dispatched on `(hook_event_name, tool_name)`.

### 1. No busy-waiting — `PreToolUse` / `Bash`

Run 13 burned about seven turns waiting for a subagent. We removed `SendMessage`
and `ListAgents` in checkpoint 5½, which took away the polling tools — but
`sleep` is still reachable through `Bash`.

Note what is *not* banned: `Bash` itself. The validator runs through Bash and is
load-bearing. **A guard that is too broad gets switched off, which is worse than
no guard.**

### 2. The review cap — `PreToolUse` / `Agent`

The point of the checkpoint. A counter in a file, keyed by `session_id`; the
third `trip-critic` delegation is refused. Only trip-critic delegations count —
other subagents are none of our business.

### 3. The validator gate — `PostToolUse` / `Write`

Step 2 of CLAUDE.md used to ask the model to run the validator. It usually did.
**"Usually" is the problem**: the one run where it forgets is the run that ships a
plan whose costs do not add up, and we would never find out.

Now the validator runs here, on every write of `trip.json`, whether the model
remembers or not — and failures are handed back to it without being asked for.
Same division as checkpoint 4 (code owns arithmetic, the critic owns judgement),
except the code half can no longer be skipped.

CLAUDE.md changed to match, because a prompt that lies about the mechanism costs
turns:

> **The validator runs itself.** You do not need to run it yourself — just fix
> what comes back.

## Four things I got wrong first

### 1. The hooks silently did not run

Configured, valid JSON, nothing. No warning, no error, no hook events. The
reason: **settings are discovered relative to the cwd**, and our subprocess runs
in `workspace/`, one level below the repo. `--setting-sources project` means
"load the project source", and the project was the workspace.

CLAUDE.md *was* being found, because CLAUDE.md discovery walks up the directory
tree. Settings discovery does not. Two parts of the same harness disagreeing
about where "the project" is.

Fixed with `--settings <absolute path>`, which is cwd-independent. The symmetry
is worth holding on to:

| flag | says | cwd-dependent? |
|---|---|---|
| `--mcp-config <path>` | which MCP servers | no |
| `--settings <path>` | which hooks/settings | no |
| `--setting-sources project` | which *ambient* sources to trust | **yes** |

> **Ambient discovery is not a contract. Pass the path.**

Same shape as the `${ITINERARY_CC_ROOT}` lesson in checkpoint 5. Twice now.

### 2. `$CLAUDE_PROJECT_DIR` is cwd-based too

With `--settings` in place the hooks loaded and then *failed*, because the
command was `python3 "$CLAUDE_PROJECT_DIR/hooks/guard.py"` and
`$CLAUDE_PROJECT_DIR` was `workspace/`. So the path pointed at
`workspace/hooks/guard.py`, which does not exist.

Fixed with `${ITINERARY_CC_ROOT:-$CLAUDE_PROJECT_DIR}` — the var `runner.py`
already exports, with the ambient one as a fallback so anyone running `claude` by
hand from the repo root still gets a working path.

### 3. A broken hook is FAIL-CLOSED

This is the one to remember. The bad path above did not produce a warning. It
produced:

```json
"permission_decision": {"decision": "reject", "source": "hook", "reason_type": "hook"}
```

The tool call was **denied**, the error text went to the model, and the model
stopped and asked the user what to do. In an unattended run that is a dead run —
killed by a typo in a path.

So every guard runs inside a `try` and **any** unexpected exception exits 0 and
allows:

```python
except BaseException as exc:
    print(f"[guard] {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(0)          # fail OPEN
```

> A guard I got wrong must not be able to take the agent down with it. Blocking
> is something we do deliberately, never by accident.

Note this is a *deliberate inversion* of the platform's default. The platform
fails closed, which is the right default for a tool that might be dangerous. For
a guard whose only job is to enforce a review cap, failing closed converts a
typo into an outage.

### 4. A refusal the model cannot interpret is a refusal it argues with

Testing the cap at 0, the denial read: *"The review budget for this run is spent
(0 of 0 rounds used)."* The model's answer called it out:

> That is inconsistent, since zero rounds have been used, so the budget looks
> misconfigured rather than exhausted.

It was right, and it spent a turn being right. The message now reads differently
for a spent budget and a disabled one. **Refusal text is prompt. Write it like
prompt.**

## Making enforcement visible

Hooks are invisible by default, which is a bad property for something that can
silently change a run's behaviour. `--include-hook-events` puts every firing
into the stream:

```json
{"type":"system","subtype":"hook_response","hook_name":"PreToolUse:Bash",
 "hook_event":"PreToolUse","output":"{\"hookSpecificOutput\": …}"}
```

`runner.py` normalises those into a `hook` event with `name`, `event`,
`decision` and `reason`, so denials land in Postgres like anything else — **no
schema change**, because `events.payload` is JSONB. That is the checkpoint-2
decision paying out for the fourth time.

The UI treats the two cases differently, because they deserve different
attention: allows fold into one counter line (`guards: 7 checks, 0 blocked`),
and a denial gets a red row with the reason in it. Both are stored either way;
this is only about what earns screen space.

Keeping the allows matters more than it looks. *"The cap was checked twice and
never hit"* is the evidence that the cap is currently doing nothing — which is a
thing you want to be able to find out, rather than assume either way.

## Did it work?

Run 17, same Goa prompt, hooks live:

```
guards fired: 7      PreToolUse:Bash  x3   all allowed
                     PreToolUse:Agent x2   all allowed
                     PostToolUse:Write x2  all allowed (trip.json validated)
denials:      0
```

**Zero denials, and that is the honest headline.** The guards ran and permitted
everything: no `sleep`, exactly two critic rounds, and a `trip.json` that passed
the validator on both writes. The model behaved. Run 17 proves the guards are
*wired*; it does not prove the cap *bites*.

So the denial path was proven separately, deliberately, and cheaply:

| probe | cost | result |
|---|---|---|
| piped JSON, rounds 1/2/3 | $0 | allow, allow, **deny** |
| real run, `sleep 1` | $0.0009 | **denied**; model read the reason and did not route around it |
| real run, `MAX_REVIEWS=0` | $0.0028 | delegation **denied** before the critic started |

Three cents to know the enforcement works, instead of a dollar a run hoping to
catch it misbehaving. That is why `MAX_CRITIC_ROUNDS` reads from an env var: **a
guard whose denial path has never run is a guard you are guessing about.**

Run 17's own numbers, with the caveat attached:

| | run 14 | run 17 |
|---|---|---|
| turns | 13 | 34 |
| time | 154s | 221s |
| cost | $0.2014 | $0.9696 |

**Not a fair comparison, and not a hook regression.** Hooks consume no turns —
seven of them fired and added nothing. The difference is 18 `WebSearch` calls in
run 17 against a handful in run 14, two weeks of model updates in between, and a
run that chose to verify train fares against six separate sources. Worth saying
plainly rather than putting two numbers in a table and letting them imply
something false.

The one thing run 17 shows that is directly attributable: it hit its two review
rounds, both came back `REVISE`, and it shipped anyway while disclosing what was
unresolved — *"I used both review rounds… I made changes after the second, but
they haven't been re-reviewed"* — which is exactly the designed behaviour, now
backed by a counter rather than by goodwill.

## If checkpoint 6 had to be built without Claude Code

**This is the one where Gen 1 wins outright, and it is worth being honest about.**

In Gen 1 I owned the dispatch loop. Every one of these three guards is an `if`
statement I was going to write anyway:

```python
# Gen 1: this is the whole "hooks system"
if name == "bash" and "sleep" in args["command"]:
    return "sleep is never the answer here"
if name == "delegate_critic":
    if reviews >= 2:
        return "review budget spent"
    reviews += 1
```

No subprocess. No JSON protocol. No stdin/stdout contract. No fail-closed
surprise. No cwd-relative discovery bug. `reviews` is a local variable instead of
a file keyed by session id. And a crash is a stack trace in my own process, not
a silently denied tool call.

So what does the hook system buy, given it is strictly more machinery?

**It is the price of not owning the loop.** Gen 2 took the dispatch loop away —
which is the thing I wanted, because that loop was 600 lines of LangGraph — and
hooks are the interface it hands back so I can still get a word in. They are not
a feature Gen 2 added. They are compensation for something it removed.

Which reframes the project's thesis in a usefully uncomfortable way:

> Gen 2 deletes your agent code. Hooks are the part it makes you write again,
> in a harder language, to get back the control that deleting it cost you.

The trade is still worth it here — three guards in 150 lines against 600 lines of
graph — but anyone claiming Gen 2 is strictly less work has not had to enforce an
invariant.

One thing Gen 1 genuinely cannot do, for balance: these guards apply to the
**subagent** too, without my writing a line for it. The critic runs in its own
context with its own tool calls, and `PreToolUse` fires for those the same way.
In Gen 1 I would have had to thread the guard through a second dispatch loop and
remember to keep them in sync.

## Things to play with

**See the enforcement:**

1. Run with `ITINERARY_CC_MAX_REVIEWS=1` and watch the second review get
   refused. Read the final answer: does the model ship and disclose, or does it
   go looking for another route?
2. `runs.py` doesn't know about hooks yet. Add a `guards` subcommand:
   ```sql
   SELECT payload->>'name', payload->>'decision', count(*)
   FROM events WHERE type = 'hook' GROUP BY 1, 2;
   ```
   Across every run so far, how often has any guard actually blocked anything?

**Break it instructively:**

3. Put a typo in the hook command in `.claude/settings.json`. Every matched tool
   call is now denied and the run dies. **Do this once** — it is the fastest way
   to understand fail-closed, and it is the bug most likely to bite you later.
4. Remove the `except BaseException` from `main()` and raise inside a guard. Same
   outcome, from your own code this time.
5. Delete `--settings` from `runner.py`. The guards vanish and *nothing says so*
   — no warning, no event, no error. Sit with how bad that failure mode is.

**Extend it:**

6. A `PreToolUse` guard on `WebSearch` that caps searches per run. Run 17 did 18
   and that is where its dollar went. What is the right number, and should
   exceeding it deny or just warn?
7. A `SessionEnd` hook that writes the run's own summary row — the same job
   `db.close_run` does from our side. Which is the better place for it, and what
   happens to each if the process is killed?
8. A `PostToolUse` hook on `Write` that refuses any file outside `workspace/`.
   Compare it with doing the same thing via `--allowedTools`: which is stronger,
   and which would you rather debug?
9. Hardest, and the most valuable: a guard that refuses a `trip.json` whose
   `total_cost` exceeds the budget *in the original prompt*. The prompt is in the
   hook payload's `session_id` transcript, not in `tool_input` — so this one
   makes you deal with the fact that a hook sees a tool call, not the task.

## Where this leaves the project

Arnab's brief was: run Claude Code as a subprocess, capture events to Postgres,
display them, plug in skills and MCP. That is all done, plus hooks, which were
not in the brief and turned out to be the layer that made the rest trustworthy.

The six checkpoints, as one sentence each:

1. **Subprocess** — the loop is a product you launch, and it inherits more than
   you think.
2. **Postgres** — write the event durably, then forward it; store the raw
   payload so later questions stay answerable.
3. **Replay-then-tail** — a UI over a live-only stream is broken by design.
4. **Critic** — a model cannot review its own work from inside the context that
   produced it; code owns facts, the model owns judgement.
5. **MCP** — more ceremony for your own tools, near-zero cost for everyone
   else's; work the agent already did stops being thrown away.
6. **Hooks** — if correctness depends on the model remembering a step, it is not
   enforced.

And the thesis, now with its caveat attached:

> **Gen 2 deletes your agent code, not your product code** — and hands you hooks
> so you can write back, by hand, the enforcement that deleting the loop took
> away.
