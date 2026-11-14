# 07 — MCP: one server I wrote, one I didn't

Checkpoint 5. Until now the agent could only use the tools Claude Code ships
with. MCP is how you give it **your** capabilities.

## What MCP actually is

JSON-RPC 2.0 over stdin/stdout. That is the whole protocol.

```
client (Claude Code)            server (your process)
-----------------------------------------------------
initialize               ->
                         <-   protocolVersion, capabilities, serverInfo
notifications/initialized->    (a notification: no reply)
tools/list               ->
                         <-   [{name, description, inputSchema}, ...]
tools/call {name, args}  ->
                         <-   {content: [{type:"text", text:"..."}]}
```

I wrote `mcp/trip_memory.py` by hand, stdlib only, ~190 lines including the
comments. There is an official SDK and in production you would use it, but
writing one once is the fastest way to stop treating MCP as magic. It is a
subprocess that reads JSON lines and writes JSON lines.

**The one rule that bites everyone: stdout is the protocol.** A stray
`print()` corrupts the stream and the client drops your server with an error
that says nothing about your print. Logging goes to stderr. That is why
`trip_memory.py` has a `log()` helper that only ever writes to stderr.

## Server 1 — `trip-memory` (mine)

The agent had planned Goa three separate times and invented the prices from
scratch on every run: Rs 7,460, then Rs 13,500, then Rs 9,340. Every one of
those plans was sitting in `workspace/archive/`, and it had no idea.

Two tools over that archive:

| tool | does |
|---|---|
| `list_past_trips(destination?)` | past plans, newest first: destination, days, total cost |
| `get_past_trip(id)` | one plan in full, as JSON |

Note what the tool *descriptions* say — they are prompt, not documentation.
`list_past_trips` says "call this BEFORE planning so you can reuse prices and
places already worked out instead of inventing them again." The description is
how the model decides to call it at all.

The returned text also carries a caveat: *"these are previous plans by this
same agent. Treat their prices and place names as prior estimates to reuse or
improve, not as verified fact."* A tool result is context — it should say what
its own data is worth.

## Server 2 — `memory` (someone else's)

The official `@modelcontextprotocol/server-memory`: a persistent knowledge
graph of entities, relations and observations, kept in a JSON file.

The pairing is deliberate, because the two servers hold different *kinds* of
knowledge and conflating them would be a bug:

| | `trip-memory` (mine) | `memory` (theirs) |
|---|---|---|
| holds | plans the agent **wrote** | facts the agent **checked** |
| trust | prior estimates | verified, with a date |
| written | automatically, by archiving | deliberately, after a WebSearch |
| access | read-only | read + append |

`CLAUDE.md` now says it plainly: *"That is the knowledge graph: facts someone
actually **checked**, as opposed to plans someone wrote. The two are different
and must not be confused."*

## Wiring it up

`.mcp.json` at the repo root:

```json
{
  "mcpServers": {
    "trip-memory": {
      "command": "python3",
      "args": ["${ITINERARY_CC_ROOT}/mcp/trip_memory.py"]
    },
    "memory": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-memory"],
      "env": { "MEMORY_FILE_PATH": "${ITINERARY_CC_ROOT}/.memory.json" }
    }
  }
}
```

`${ITINERARY_CC_ROOT}` is expanded by Claude Code from the environment, so the
committed file holds no absolute path and works on anyone's machine. `runner.py`
sets it in the subprocess env — necessary because the subprocess's cwd is
`workspace/`, where a relative path would not resolve.

Two flags, and they do different jobs:

- `--mcp-config <file>` — **which** servers to load (additive)
- `--strict-mcp-config` — **and no others** (isolation, from checkpoint 1)

Together: exactly our two servers. Without the second, the developer's personal
servers come along too — the trap from checkpoint 1, still live.

## Three things I had to check rather than assume

**1. MCP tools are namespaced `mcp__<server>__<tool>`.** From the init event:

```
mcp__trip-memory__list_past_trips
mcp__memory__search_nodes
...
```

They need permitting in `--allowedTools` like anything else, under those full
names, or they stall waiting for a human who isn't there.

**2. Connection status is reported, so check it.** The init event carries
`mcp_servers: [{name, status}]`. `status: "connected"` is the only way to know
your server didn't die on startup — and a server that fails to start does not
fail the run, it just silently isn't there.

**3. `${VAR}` expansion works** in `.mcp.json`. Verified by probe before
building anything on top of it.

## The permission design: append, never delete

The memory server ships nine tools. Six are allowed; **the three `delete_*`
tools are explicitly disallowed.**

The knowledge graph is shared, long-lived state that outlives any single run.
An unattended agent having a bad day should be able to add to it and never to
erase it. Same reasoning that makes the critic read-only in checkpoint 4.

And note *how* they are blocked: listing them in `DISALLOWED_TOOLS`, not
merely omitting them from `ALLOWED_TOOLS`. Leaving a tool out of the allow list
does not remove it — the lesson from run 13, where `SendMessage` was used
despite never being allowed.

`CLAUDE.md` tells the agent the same thing in words it can act on: *"You cannot
delete from the graph, so write carefully."* A constraint the model knows about
produces better behaviour than one that only trips it up.

## Did it work?

Run 15, Goa, with `trip-memory` only. The trace:

```
mcp__trip-memory__list_past_trips
mcp__trip-memory__get_past_trip     (x2 -- it read both prior Goa plans)
Write trip.json -> validate -> Write trip.md -> Agent trip-critic (x2)
```

| | run 14 (no memory) | run 15 (with memory) |
|---|---|---|
| status | success | success |
| turns | 13 | 16 |
| time | **154s** | **103s** |
| cost | $0.2014 | $0.1997 |

**A third faster on three more turns.** Those turns are cheap lookups replacing
expensive research, and the named places in the output (Curlies, Britto's,
Thalassa, Chapora Fort) came from the earlier plans rather than being
re-invented.

That is the real argument for MCP here, and it is not "more tools". It is that
**work the agent already did stopped being thrown away.**

## If checkpoint 5 had to be built without Claude Code

Mixed, and the honest answer is less flattering to Gen 2 than checkpoint 4 was.

**The server itself is identical.** `trip_memory.py` is a standalone process
speaking a published protocol. Nothing in it knows Claude Code exists. In Gen 1
I would have written the same archive-reading logic — just as a Python function
instead of a subprocess.

**The wiring is where it differs**, and Gen 1 is arguably *simpler*:

| | Gen 1 (hand-built) | Gen 2 (MCP) |
|---|---|---|
| expose a capability | write a function, add a schema to your tools list | write a server, a config file, permit the tool names |
| call it | a function call in your dispatch | JSON-RPC over a subprocess |
| debug it | a stack trace | a subprocess whose stdout you must not pollute |

For *my own* capability, MCP is strictly more work than a function call. I
would not reach for it to let my own agent read my own files.

**What MCP actually buys is the second server.** `@modelcontextprotocol/server-memory`
was a config entry — no integration code, no schema translation, no adapter.
In Gen 1, adding someone else's capability means reading their code and writing
a binding. That is the trade: **more ceremony for your own tools, near-zero
cost for everyone else's.**

The analogy that fits: MCP is USB for tools. A soldered wire is simpler than a
USB port if you only ever connect your own device.

## Things to play with

**See the payoff:**

1. Run the same destination twice. The second run should call
   `list_past_trips`, find the first, and be visibly faster. Compare with
   `runs.py models`.
2. `cat .memory.json | python3 -m json.tool` — read what the agent decided was
   worth remembering. Is any of it wrong? That is the risk of a write-enabled
   memory, and it is why only verified facts are supposed to go in.

**Break it instructively:**

3. Add `print("hello")` at the top of `main()` in `trip_memory.py`. The server
   stops connecting, and the error will not mention your print. Then move it to
   stderr and watch it work. **Do this once; it will save you an hour later.**
4. Remove `mcp__trip-memory__list_past_trips` from `ALLOWED_TOOLS`. The tool is
   still listed in `init.tools` — availability is not permission — and the run
   stalls or skips it.
5. Delete `--strict-mcp-config` and look at `mcp_servers` in the init event.
   Your personal servers are back, inside a trip planner.

**Extend it:**

6. Give `trip-memory` a third tool: `cheapest_past_trip(destination)`. Notice
   you only have to write the function and its spec — no client change.
7. Point `trip_memory.py` at **Postgres** instead of the archive directory.
   `runs` and `events` already hold every plan, and `db.py` already has the
   queries. Same two tools, better data source, and the agent cannot tell.
8. Add a `verified_facts` resource (MCP has *resources* as well as *tools* —
   tools are actions, resources are readable content). Which fits a knowledge
   store better?

## Where this leaves the brief

Arnab's original list was: run Claude Code as a subprocess, capture events to
Postgres, display them, plug in skills and MCP. All of that now exists.

**Hooks** are the one harness layer still untouched — and they are the answer
to the honest weakness from checkpoint 4: "review at most twice" is a sentence
in a prompt that the model chose to obey. A hook is a rule it cannot talk its
way around.
