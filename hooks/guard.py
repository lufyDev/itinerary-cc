"""
Hooks: the rules the model cannot talk its way around.

Checkpoint 4 ended with an honest weakness. `.claude/CLAUDE.md` says "review at
most twice" and "sleep is always the wrong answer" -- and those are *sentences in
a prompt*. The model obeyed them because it chose to. Run 13 is the proof that it
does not always choose to: it polled, it slept, it re-messaged the critic.

A hook is different in kind. It is our code, in our process, running before the
tool does, and it returns a verdict the model does not get a vote on.

    prompt  = "please don't"          (a request)
    hook    = the call does not happen (an enforcement)

Three guards live here, dispatched on (hook_event_name, tool_name):

    PreToolUse  + Bash         -> no_busy_wait   deny `sleep`
    PreToolUse  + Agent/Task   -> review_cap     deny the 3rd critic round
    PostToolUse + Write        -> validator_gate run the validator, always

THE RULE THAT SHAPES EVERYTHING HERE: a hook that crashes DENIES the tool call.
Measured -- a bad path in the hook command produced
`permission_decision: {decision: "reject", source: "hook"}`, the error text went
back to the model, and the model stopped and asked the user what to do. In an
unattended run that is a dead run.

So every guard runs inside `main()`'s try/except and ANY unexpected exception
exits 0 with no output = allow. A guard we got wrong must not be able to take the
agent down with it. Blocking is something we do deliberately, never by accident.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

# $CLAUDE_PROJECT_DIR is the *cwd*, which for our runs is workspace/ -- one level
# below the repo. The same trap as the relative path in .mcp.json (checkpoint 5),
# and the reason runner.py exports ITINERARY_CC_ROOT.
ROOT = Path(os.environ.get("ITINERARY_CC_ROOT", Path(__file__).resolve().parent.parent))
STATE = ROOT / ".runtime" / "hooks"

# CLAUDE.md asks for two rounds. Here it is true. Overridable by env so the cap
# can be *tested* -- a guard whose denial path has never run is a guard you are
# guessing about, and setting this to 0 proves the refusal end to end for a cent
# instead of a dollar.
MAX_CRITIC_ROUNDS = int(os.environ.get("ITINERARY_CC_MAX_REVIEWS", "2"))
CRITIC = "trip-critic"


# --------------------------------------------------------------------------
# replies. PreToolUse and PostToolUse do NOT speak the same dialect.
# --------------------------------------------------------------------------

def allow():
    """Say nothing, exit 0. Silence is consent."""
    sys.exit(0)


def deny(reason: str):
    """
    PreToolUse: refuse the call before it runs. `reason` is shown to the MODEL,
    so it is written for the model -- it says what to do instead, not just no.
    """
    json.dump({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}, sys.stdout)
    sys.exit(0)


def feed_back(message: str):
    """
    PostToolUse: the tool already ran, so there is nothing left to refuse. Exit 2
    puts stderr into the model's context as a result it has to deal with. This is
    not a block, it is an interruption with information in it.
    """
    print(message, file=sys.stderr)
    sys.exit(2)


# --------------------------------------------------------------------------
# guard 1 -- no busy-waiting
# --------------------------------------------------------------------------

def no_busy_wait(ev: dict):
    """
    `Agent` is asynchronous: the right way to wait for a subagent is to end your
    turn and be woken. Checkpoint 6's predecessor removed SendMessage and
    ListAgents to take away the polling tools -- but `sleep` is still reachable
    through Bash, and run 13 used it.

    Note what is NOT banned: Bash itself. The validator runs through Bash and is
    load-bearing. A guard that is too broad gets switched off, which is worse
    than no guard.
    """
    cmd = str(ev.get("tool_input", {}).get("command", ""))
    first_words = {w.strip("();&|`") for w in cmd.replace("&&", " ").replace(";", " ").split()}
    if "sleep" in first_words:
        deny(
            "`sleep` is never the right answer in this project. Delegation with "
            "the Agent tool is asynchronous: it returns the critic's report to "
            "you directly, and there is nothing to wait for. If you were waiting "
            "on a subagent, just end your turn -- you will be woken when the "
            "report lands. Re-run your command without sleep."
        )
    allow()


# --------------------------------------------------------------------------
# guard 2 -- the review cap that is actually a cap
# --------------------------------------------------------------------------

def review_cap(ev: dict):
    """
    The point of checkpoint 6.

    `CLAUDE.md` asks for at most two critic rounds. A prompt cannot count, and a
    model mid-revision has every incentive to try once more. This counts, in a
    file, keyed by session -- and the third request does not happen.

    Only trip-critic delegations count. Other subagents are none of our business.
    """
    tool_input = ev.get("tool_input", {}) or {}
    if tool_input.get("subagent_type") != CRITIC:
        allow()

    session = str(ev.get("session_id", "nosession")).replace("/", "_")
    STATE.mkdir(parents=True, exist_ok=True)
    counter = STATE / f"{session}.critic"

    try:
        used = int(counter.read_text().strip())
    except (OSError, ValueError):
        used = 0

    if used >= MAX_CRITIC_ROUNDS:
        # Worth the care: a confusing refusal costs turns. An earlier version
        # said "the budget is spent (0 of 0 used)" when the cap was 0, and the
        # model called it out as misconfigured and stopped to reason about it --
        # correctly. A refusal the model cannot interpret is a refusal it argues
        # with, so the two cases read differently on purpose.
        if MAX_CRITIC_ROUNDS == 0:
            why = "Critic review is switched off for this run."
        else:
            why = (f"The review budget for this run is spent: "
                   f"{used} of {MAX_CRITIC_ROUNDS} round(s) used, and round "
                   f"{used + 1} will not run.")
        deny(
            f"{why} This is enforced outside your context -- it is not a "
            "suggestion and there is no way to raise it from in here. Ship the "
            "plan as it stands and state any unresolved objection plainly in "
            "your final answer, as step 4 of CLAUDE.md requires. Do not look "
            "for another route to a review, and do not stop to ask the user."
        )

    counter.write_text(str(used + 1))
    allow()


# --------------------------------------------------------------------------
# guard 3 -- validation stops being optional
# --------------------------------------------------------------------------

def validator_gate(ev: dict):
    """
    Step 2 of CLAUDE.md asks the model to run the validator. It usually does.
    "Usually" is the problem: the one run where it forgets is the run that ships
    a plan whose costs do not add up, and we would never know.

    So the validator runs here instead, on every write of trip.json, whether the
    model remembers or not. Same division as checkpoint 4 -- code owns the
    arithmetic, the critic owns the judgement -- except now the code half cannot
    be skipped.
    """
    path = str(ev.get("tool_input", {}).get("file_path", ""))
    if Path(path).name != "trip.json":
        allow()

    validator = ROOT / "scripts" / "validate_trip.py"
    if not validator.is_file():
        allow()                      # nothing to enforce; never block on our own gaps

    proc = subprocess.run(
        [sys.executable, str(validator), path],
        capture_output=True, text=True, timeout=30,
    )
    if proc.returncode != 0:
        out = (proc.stdout + proc.stderr).strip()[:2000]
        feed_back(
            "The trip.json you just wrote does not validate. This ran "
            "automatically; you do not need to run the validator yourself.\n\n"
            f"{out}\n\n"
            "Fix these and write the file again."
        )
    allow()


GUARDS = {
    ("PreToolUse", "Bash"): no_busy_wait,
    ("PreToolUse", "Agent"): review_cap,
    ("PreToolUse", "Task"): review_cap,          # legacy alias, same guard
    ("PostToolUse", "Write"): validator_gate,
    ("PostToolUse", "Edit"): validator_gate,
}


def main() -> None:
    try:
        ev = json.loads(sys.stdin.read() or "{}")
        guard = GUARDS.get((ev.get("hook_event_name"), ev.get("tool_name")))
        if guard:
            guard(ev)
    except SystemExit:
        raise                        # allow()/deny()/feed_back() land here
    except BaseException as exc:     # noqa: BLE001 -- deliberate: see the docstring
        # Fail OPEN. A broken guard must not be able to stop the agent.
        print(f"[guard] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(0)
    allow()


if __name__ == "__main__":
    main()
