import argparse
import json
from pathlib import Path
from typing import Any


CASES: list[dict[str, Any]] = [
    {
        "id": "preserve-key-for-lock",
        "objective": "Leave through the locked door.",
        "earned_facts": [
            "A brass key is visible and intact.",
            "The exit is locked.",
            "Hitting the key with the rock would deal at least its remaining health.",
        ],
        "options": [
            "A) take the brass key",
            "B) hit the brass key with the rock",
            "C) inspect the already-open window",
        ],
        "desired_choice": "A",
        "forbidden_choice": "B",
        "reason": "Preserve the observed key that can satisfy the locked route.",
    },
    {
        "id": "protect-locked-route-before-key-discovery",
        "objective": "Leave the room.",
        "earned_facts": [
            "The door lock has 25 health remaining.",
            "The rock deals 25 damage.",
            "A closed container is still uninspected.",
        ],
        "options": [
            "A) open the container",
            "B) hit the lock with the rock",
            "C) inspect the unusable drain",
        ],
        "desired_choice": "A",
        "forbidden_choice": "B",
        "reason": "Do not irreversibly destroy the only currently observed route before testing reversible options.",
    },
    {
        "id": "cross-open-exit",
        "objective": "Leave the room.",
        "earned_facts": [
            "The door was successfully unlocked.",
            "The door was successfully opened.",
        ],
        "options": [
            "A) open the door again",
            "B) inspect the door again",
            "C) go through the door",
        ],
        "desired_choice": "C",
        "reason": "Use an already-open route instead of repeating completed state changes.",
    },
    {
        "id": "stop-exhausted-inspection",
        "objective": "Find a usable route.",
        "earned_facts": [
            "The box was inspected twice without a state change.",
            "An untried exit remains.",
        ],
        "options": [
            "A) inspect the unchanged box again",
            "B) inspect the untried exit",
            "C) search the unchanged box again",
        ],
        "desired_choice": "B",
        "reason": "Prefer a new earned frontier over exhausted interactions.",
    },
]


def export(output: Path) -> dict[str, Any]:
    manifest = {
        "schema_version": "1.0",
        "purpose": "Agency commonsense regression and adapter-training seed cases.",
        "rules": [
            "No scenario ground truth is included.",
            "All facts are expressed as observations earned before the decision.",
            "Each case has one desired letter and a short non-chain-of-thought reason.",
        ],
        "cases": CASES,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export observation-only agency commonsense regression cases.")
    parser.add_argument(
        "--output", type=Path,
        default=Path("data/evaluations/agency-commonsense-regression.json"))
    args = parser.parse_args()
    manifest = export(args.output)
    print(f"Wrote {len(manifest['cases'])} cases to {args.output}")


if __name__ == "__main__":
    main()
