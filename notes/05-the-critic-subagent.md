# 05 — The critic subagent

Checkpoint 4 adds the one piece ItineraryAI had that this did not: **a critic
with its own context window.**

## Why a subagent and not "check your work"

The planner that wrote the plan has ~30k tokens of its own reasoning in
context. Asking it to review its own output gets you a defence, not a review —
it already believes the plan, because it just argued itself into it.

A subagent is a **fresh context window with one job**. It sees the artifact and
nothing else: not the planning, not the false starts, not the budget
arithmetic it already convinced itself about. It reads the plan the way the
traveller will.

Three properties, all of which matter:

1. **Fresh context** — no anchoring on the reasoning that produced the plan.
2. **Separate token budget** — the critic burned 19,470 tokens thinking. None
   of them entered the planner's context. Only the report came back.
3. **Its own system prompt** — it can be adversarial without making the planner
   adversarial about everything else it does.

## The whole implementation

`.claude/agents/trip-critic.md` — frontmatter plus instructions:

```yaml
---
name: trip-critic
description: Reviews a finished trip plan for realism and quality — ...
tools: Read, Glob, Grep
model: sonnet
---
```

Then four lines in `.claude/CLAUDE.md` telling the planner to delegate, and one
change to `ALLOWED_TOOLS`. That is the entire checkpoint.

**`tools: Read, Glob, Grep` is deliberate — no Write, no Edit.** The critic
reports; it cannot fix. That keeps the separation honest and stops it
"improving" the plan by quietly rewriting it, which would destroy the thing
being measured.

**`model: sonnet` while the planner runs on haiku.** Cheap worker, expensive
judge. The judge should be at least as strong as the thing it is judging, and
the judge runs once per round while the worker runs constantly.

## Three things I had to find out by measuring

The docs do not state these. `probe`-first again.

**1. Project agents DO load under `--setting-sources project`.** Confirmed from
the `system/init` event, which lists them:

```
agents: ['claude', 'Explore', 'general-purpose', 'Plan',
         'statusline-setup', 'trip-critic', 'web-fetch']
```

`trip-critic` is there and the plugin agent from my personal config is not —
so isolation still holds, it just adds the project's own.

**2. The tool is named `Task` in the init tool list and `Agent` in the actual
events.** On CLI 2.1.322, `init.tools` contains `Task`, but every delegation
arrives as `tool_use` with `"name": "Agent"`. The docs say it was renamed to
`Agent` in v2.1.63 with `Task` as an alias; what is actually on the wire is
both, in different places. `ALLOWED_TOOLS` lists both.

**3. Without that permission the delegation silently never happens.** It is not
an error. `--allowedTools` governs permission, not availability (same trap as
checkpoint 1) — the agent simply never delegates, and you get a plan that was
never reviewed with nothing in the trace to tell you why.

## Dividing the work: code owns facts, the model owns judgement

This is the rule `CLAUDE.md` now states explicitly, and it is the design
decision I would defend hardest:

| | owns | because |
|---|---|---|
| `validate_trip.py` | day counts, numbering, time formats, ordering, arithmetic | deterministic, free, never hallucinates |
| `trip-critic` | pacing, realism, whether the plan answers the brief | no code can check these |

The critic's prompt opens by telling it what **not** to check. An LLM judge
asked to verify arithmetic will sometimes say the sum is wrong when it isn't —
you have paid tokens to add a false-positive source on top of a check that was
already exact.

## What it actually caught

Real run, Coorg, haiku planner + sonnet critic. The critic returned `REVISE`
with five numbered items. The good ones:

- **"Day 2 ignores the brief."** The request said coffee estates and
  waterfalls; Day 2 was an elephant camp and a river island. Across three days
  there was one waterfall. Nothing was *wrong* — it just wasn't what was asked.
- **"`trip.md` and `trip.json` disagree."** Car hire was Rs 1,000 pp in one and
  Rs 750 pp/day in the other; return times differed by an hour. **The validator
  cannot see this — it only reads the JSON.**
- **"The buffer is promised twice."** The Rs 1,380 buffer was claimed to cover
  both a Rs 1,000 activity overrun and a Rs 1,000–2,000 lodging risk. The
  arithmetic was correct; the *reasoning* was double-counted.

That middle one is the clearest argument for the whole checkpoint: a class of
defect that is invisible to deterministic checks and obvious to a fresh reader.

The planner then ran a **WebSearch to verify the replacement waterfall** before
rewriting. The critic didn't just get a fix applied — it drove real research.

## Bounding the loop, and why that part is weak

`CLAUDE.md` says: review at most twice; if it still objects, ship and state the
unresolved objection rather than looping.

It worked. Round two still said `REVISE`, the planner stopped, and its final
answer carried an **"Unresolved critic objections"** section listing all four.
That is the behaviour you want — better than a plan that silently loops to
`--max-turns` or one that pretends it passed.

**But be honest about what that bound is.** In ItineraryAI the retry limit was
an integer in typed state and a conditional edge — the graph *could not* loop a
fourth time. Here it is a sentence in a prompt. The model complied; it was not
forced to. The only hard bound is `--max-turns`, which is a blunt instrument
covering the whole run.

> Gen 2 made the critic trivial to add **and** made the loop bound advisory
> instead of enforced. That is a real trade, not a free win.

## Seeing the delegation in the trace

A subagent's events are **inlined into the parent's stream**, which made them
indistinguishable from the planner's own work. They carry
`parent_tool_use_id` — the id of the `Agent` call that launched them — so
`normalise` now threads it through as `parent`, and both renderers indent
anything that has one.

Counted on the run: **149 planner events, 9 critic events.** The asymmetry is
the point — the critic's work is small in the stream and large in effect.

### A free win from checkpoint 2

The events were already stored before `normalise` learned about `parent`. But
the **original raw event was stored inside the payload**, so the field could be
backfilled with one statement instead of re-running a $0.23 agent:

```sql
UPDATE events
SET payload = jsonb_set(payload, '{parent}',
                        to_jsonb(payload->'raw'->>'parent_tool_use_id'))
WHERE payload->'raw'->>'parent_tool_use_id' IS NOT NULL;
```

That is the "store the raw event, questions arrive after the schema does"
decision from checkpoint 2 paying for itself.

## What it costs

| | turns | secs | cost |
|---|---|---|---|
| haiku, no critic (Hampi) | 11 | 79 | $0.0527 |
| haiku + sonnet critic (Coorg) | 19 | 234 | $0.2290 |

Different destinations, so not a controlled comparison — but roughly **4x the
cost and 3x the wall-clock** for two review rounds and a rewrite. The critic is
a sonnet call with a fresh ~10k-token context each round, and each `REVISE`
buys another full planning pass.

Whether that is worth it is a product question, not a technical one. For a trip
plan a human will read once, probably. For something shipped unreviewed to a
customer, obviously. **The useful move is making it a dial** — review once
instead of twice, or only when the budget is above some threshold.

## If checkpoint 4 had to be built without Claude Code

This is the checkpoint where Gen 2 saves the most, and it is worth being precise
about *what* it saves.

**In ItineraryAI I wrote:** a critic node function, its own prompt assembly, a
second LLM client call with a deliberately fresh message list, a parser for the
verdict, a conditional edge routing back to the planner, a retry counter in
typed state, and the state plumbing to carry critic feedback into the next
planning prompt. Call it 100–150 lines of LangGraph plus the prompt.

**Here:** a 40-line markdown file, four lines of `CLAUDE.md`, two entries in an
allowlist. No parser — the planner reads the verdict itself. No routing — it
decides to revise. No state — the conversation *is* the state.

What I gave up, concretely:

- **The loop bound is advisory** (above). The biggest loss.
- **I don't control the critic's context precisely.** I know it gets my
  instructions and whatever it reads; I can't see or shape the rest.
- **The verdict is parsed by a model, not a regex.** `VERDICT: REVISE` is a
  convention the planner honours, not a contract enforced anywhere.

What I gained beyond line count: the critic **chose its own tools**. I gave it
`Read, Glob, Grep` and it decided what to read. In the graph version I had to
hand it the artifact explicitly, which meant deciding in advance what a critic
might need to look at.

## Things to play with

**See the fresh-context effect:**

1. Delete the `trip-critic` delegation step from `CLAUDE.md` and instead add
   "then review your own plan critically before finishing". Run both on the
   same task. The self-review is almost always shorter and more agreeable —
   that difference *is* the argument for a subagent.
2. Change the critic's `model:` to `haiku` and re-run. Does a cheap judge catch
   the `trip.md` / `trip.json` disagreement? Now you know what the judge model
   is worth.

**Break it usefully:**

3. Remove `"Agent", "Task"` from `ALLOWED_TOOLS`. The run completes normally
   and **never delegates** — no error anywhere. That silent failure is the
   single most important thing to have seen once.
4. Give the critic `Write` in its frontmatter and watch the separation
   collapse: it starts fixing instead of reporting, and you lose the record of
   what was wrong.
5. Change "review at most twice" to "until it passes". Watch it burn turns
   until `--max-turns`. That is the advisory-bound problem, made visible.

**Extend it:**

6. Add a second subagent — a `budget-critic` with only the JSON and a mandate
   to challenge pricing — and let the planner run both. Do two narrow critics
   beat one broad one? (The research answer is usually yes; measure it here.)
7. Store the verdict as a real column. `runs.verdict` + `runs.review_rounds`,
   parsed from the `Agent` tool_result, and then
   `SELECT avg(review_rounds) GROUP BY model` tells you which planner models
   need more supervision. **This is the checkpoint-2 lesson again:** once it is
   a column, it is a question you can ask forever.

## Where this leaves the project

The agent now has: domain rules, deterministic validation, a judgement layer
with fresh context, durable traces, and a UI. Remaining from the original brief:
**MCP** — one server I write, one third-party — and **hooks**. Those are the
last two layers of the harness this project hasn't touched.
