# 01 — The inversion

## The timeline

**Gen 1 — build on an LLM call.** You own the loop. You write the `while`, the
tool schemas, the dispatch, the retry, the critic, the context assembly. The
model is a function you call. This is ItineraryAI, and it is most of
`itenary_ai/`.

**Gen 2 — build on an agent.** The loop is a product you launch. You supply
*context* and *capabilities*; it supplies control flow. Your code moves from
orchestration to the domain. This is itinerary-cc.

The bet of Gen 2: harness engineering is now commodity, and the part that was
always the actual product — knowing what a good itinerary is — is where your
time should go.

## What that looks like in files

ItineraryAI's agent is a LangGraph app: nodes, edges, conditional routing,
typed state, a critic node, retry counters, per-node prompt assembly.

itinerary-cc's "agent" is `runner.py`, and it has three jobs:

1. **launch** — build the command line
2. **read** — parse NDJSON off stdout
3. **translate** — Claude Code's event names into ours

There is no loop in it. There is no tool dispatch in it. There is no critic in
it. Those exist; they just aren't mine any more.

## The mapping

| ItineraryAI (hand-built) | itinerary-cc |
|---|---|
| LangGraph planner → tools → critic loop | Claude Code's own loop — **deleted** |
| Tool definitions + dispatch code | its built-in tools (`Read`, `Write`, `Bash`, …) |
| Per-node prompt assembly | `.claude/CLAUDE.md` |
| Deterministic validation node | `scripts/validate_trip.py`, which CLAUDE.md tells it to run |
| Critic node with fresh context | (next) a subagent in `.claude/agents/` |
| Retry counter, max 3 attempts | `--max-turns`, and it decides when to retry |
| Mongo | (next) Postgres `runs` + `events` |
| SSE to the frontend | (next) same events, re-emitted |

## What actually happened on the first real run

Task: *"2 days in Goa for 2 people, budget 18000 INR, beaches and food,
travelling from Delhi"*. Nobody told it a sequence. It:

1. `Bash` — listed the repo to see what was there
2. `Read` — **read `scripts/validate_trip.py` to learn the contract it had to meet**
3. `Write` — `trip.json`
4. `Write` — `trip.md`
5. `Bash` — ran the validator on its own output
6. reported, listing 7 assumptions and what it had not verified

Step 2 is the one to notice. I never told it to read the validator. CLAUDE.md
said "validate it before you finish", so it went and found out what validation
meant. In ItineraryAI I would have had to hand-feed the schema into a prompt.

6 turns, 76s, $0.1873.

## The trap: it inherits your machine

Run `claude -p` with no isolation flags and the subprocess loads the
*developer's* personal config — `~/.claude/`, every plugin, every MCP server.

Measured here, same trivial task both ways:

| | tools | MCP servers | cached prefix | cost |
|---|---|---|---|---|
| default | 103 | 15 | 43,882 | $0.0994 |
| `--setting-sources project --strict-mcp-config` | 25 | 0 | 33,836 | $0.0417 |

Three problems with the first row, worst first:

1. **Security.** Those 15 MCP servers included my work Slack, Gmail, Grafana
   and ClickHouse. A trip-planning agent could read company Slack.
2. **Reproducibility.** It behaves differently on every developer's laptop.
3. **Cost.** 58% of the bill was a system prompt I never asked for.

Two flags fix it. They are not in any quickstart.

Related gotcha: `--allowedTools` controls **permission, not availability**. The
tool list stays long; the flag decides what may run unattended. Without
`--permission-mode acceptEdits` a headless run just hangs waiting for a human
who isn't there.

## What it costs

mini-claude on `gpt-6-luna`: **$0.0006** per task.
itinerary-cc on Claude Code + Sonnet: **$0.1873** per task.

~300x. That is the rent on the harness: a big built-in system prompt (33k
cached tokens before you write a word) and a model that does real reasoning.
Worth it when the work is worth it; not worth it for a toy.

## Open questions for later

- Does a subagent critic beat the inline validate-then-fix loop?
- Can an MCP server replace the "tools" layer entirely?
- What goes in Postgres: every raw event, or only the normalised ones?
