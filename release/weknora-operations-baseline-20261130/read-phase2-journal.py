"""Count the latest status receipts for a WeKnora recovery plan without modifying it."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re


def summarize(plan_path, journal_path):
    plan = json.loads(plan_path.read_bytes())
    targets = plan["targets"]
    if not isinstance(targets, dict):
        raise ValueError("Plan targets must be a JSON object")

    states = {}
    partial_tail = False
    with journal_path.open("rb") as journal:
        for number, line in enumerate(journal, 1):
            if not line.endswith(b"\n"):
                partial_tail = True
                break
            try:
                row = json.loads(line)
                ident, status = row["id"], row["status"]
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Invalid journal record on line {}".format(number)) from exc
            if not isinstance(ident, str) or ident not in targets:
                raise ValueError("Journal record outside the plan on line {}".format(number))
            if not isinstance(status, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", status):
                raise ValueError("Invalid journal status on line {}".format(number))
            states[ident] = status

    counts = Counter(states.values())
    planned = len(targets)
    return {
        "planned": planned,
        "completed": counts["completed"],
        "completed_pct": round(100 * counts["completed"] / planned, 1) if planned else 0.0,
        "in_flight_receipts": counts["accepted"] + counts["unknown"],
        "without_receipt": planned - len(states),
        "receipts": dict(counts),
        "partial_journal_tail": partial_tail,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="JSON plan with a targets object")
    parser.add_argument("--journal", type=Path, help="JSONL receipts, defaults to the plan with a .jsonl suffix")
    args = parser.parse_args()
    try:
        progress = summarize(args.plan, args.journal or args.plan.with_suffix(".jsonl"))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        parser.exit(1, "Unable to read recovery progress: {}\n".format(exc))
    print(json.dumps(progress, sort_keys=True))


if __name__ == "__main__":
    main()
