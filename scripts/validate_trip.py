"""
Deterministic checks on a trip plan. Stdlib only, so the agent can always run it.

This file is ItineraryAI's "deterministic validation before the LLM critic",
except nothing wires it into a graph -- CLAUDE.md tells the agent to run it and
fix what it reports. The agent does the looping.

    python3 scripts/validate_trip.py trip.json
"""
import json
import re
import sys

TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def check(trip: dict) -> list[str]:
    bad = []

    def need(obj, key, where):
        if key not in obj:
            bad.append(f"{where}: missing '{key}'")
            return False
        return True

    for k in ["destination", "days_at_destination", "currency",
              "travel_in", "travel_out", "days", "total_cost"]:
        need(trip, k, "root")

    days = trip.get("days", [])
    want = trip.get("days_at_destination")
    if isinstance(want, int) and len(days) != want:
        bad.append(f"days_at_destination is {want} but there are {len(days)} day entries")

    for i, d in enumerate(days, 1):
        where = f"day {i}"
        if d.get("day") != i:
            bad.append(f"{where}: 'day' should be {i}, got {d.get('day')!r}")
        for k in ["title", "schedule", "cost"]:
            need(d, k, where)
        sched = d.get("schedule", [])
        if len(sched) < 2:
            bad.append(f"{where}: schedule needs at least 2 entries, has {len(sched)}")
        last = ""
        for s in sched:
            t = s.get("time", "")
            if not TIME.match(str(t)):
                bad.append(f"{where}: time {t!r} is not HH:MM 24-hour")
            elif t < last:
                bad.append(f"{where}: {t} comes after {last}; schedule must be in order")
            else:
                last = t
            if not str(s.get("what", "")).strip():
                bad.append(f"{where}: an entry at {t} has no 'what'")

    # the arithmetic the model is worst at
    legs = [trip.get("travel_in", {}), trip.get("travel_out", {})]
    parts = sum(float(d.get("cost", 0) or 0) for d in days) + \
            sum(float(l.get("cost", 0) or 0) for l in legs if isinstance(l, dict))
    total = float(trip.get("total_cost", 0) or 0)
    if abs(parts - total) > 1:
        bad.append(f"total_cost is {total:.0f} but the parts add up to {parts:.0f}")

    return bad


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: validate_trip.py <trip.json>")
        return 2
    try:
        trip = json.load(open(sys.argv[1]))
    except FileNotFoundError:
        print(f"FAIL: {sys.argv[1]} does not exist")
        return 1
    except json.JSONDecodeError as e:
        print(f"FAIL: not valid JSON -- {e}")
        return 1

    problems = check(trip)
    if problems:
        print(f"FAIL: {len(problems)} problem(s)")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"OK: {trip['destination']}, {len(trip['days'])} days, "
          f"total {trip.get('currency','')} {trip['total_cost']:.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
