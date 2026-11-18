"""Demo scenarios, each run three times, outside evalkit: python evals/demo_run.py [scenario-id ...]

The scenarios are in evals/datasets/demo.json: {"scenarios": [{"id": ..., "turns": [...], "expect": [...]}]}, where
expect has one entry per turn (or null) with the facts that turn must have, e.g. {"stage": "submitted", "created": 1}.
Runs with the .env settings (the real knowledge base) and mock tickets on a fresh copy of the sheets per run, so a
ticket one run creates is not there for the next. Prints each turn's stage, validation and shipped reply, and lists
every failed expectation and every repaired or fallback reply. Exits 1 when any expectation failed."""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("TRACING", "false")
sys.path[:0] = ["src", "."]

from evals.regression_task import conversation_task  # noqa: E402
from ole5_chat.config import get_settings  # noqa: E402

TRIALS = 3
SCENARIOS = json.loads(Path("evals/datasets/demo.json").read_text(encoding="utf-8"))["scenarios"]


def fresh_sheets() -> None:
    """A copy of the current sheets, so the run starts from the same tickets each time and leaves the real ones
    untouched."""
    folder = Path(tempfile.mkdtemp(prefix="demo-sheets-"))
    for sheet in Path("sheets").glob("*.xlsx"):
        shutil.copy(sheet, folder)
    get_settings().sheets_dir = folder


def main(only: list[str]) -> int:
    failures, notes = [], []
    for scenario in SCENARIOS:
        if only and scenario["id"] not in only:
            continue
        expect = scenario.get("expect") or []
        for trial in range(1, TRIALS + 1):
            print(f"\n=== {scenario['id']}  trial {trial}", flush=True)
            fresh_sheets()
            turns = conversation_task({"turns": scenario["turns"]})["turns"]
            for n, turn in enumerate(turns, 1):
                print(f"[{n}] «{scenario['turns'][n - 1]}»  stage={turn.get('stage')} "
                      f"validation={turn.get('validation')} created={turn.get('created')}", flush=True)
                print(f"    {turn['answer']}".replace("\n", " / "), flush=True)
                where = f"{scenario['id']} trial {trial} turn {n}"
                if turn.get("validation") in {"repair", "fallback"}:
                    notes.append(f"{where}: {turn['validation']}")
                wanted = expect[n - 1] if n - 1 < len(expect) else None
                for key, value in (wanted or {}).items():
                    if turn.get(key) != value:
                        failures.append(f"{where}: {key} is {turn.get(key)!r}, expected {value!r}")
    print("\n##### Failed expectations", flush=True)
    print("\n".join(failures) or "none", flush=True)
    print("\n##### Repaired or fallback replies", flush=True)
    print("\n".join(notes) or "none", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
