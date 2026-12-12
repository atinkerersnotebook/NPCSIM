"""Prepare and train a small, local-only Dungeon Master LoRA experiment."""

import argparse
import json
from pathlib import Path

from npc_sim.assessment import Finding, StoryReview, grade
from npc_sim.dungeon_master import DungeonMasterConfig, DungeonMasterReview, validate_review
from npc_sim.lora_experiment import BASE_MODEL, BASE_REVISION, ROOT, train
from npc_sim.models import ActionContext, ProxyConfig
from npc_sim.proxy import Proxy
from npc_sim.storage import write_json, write_text


DEFAULT_OUTPUT = ROOT / "data" / "evaluations" / "dm-lora"


def prepare(output: Path) -> None:
    proxy = Proxy(ProxyConfig())
    config = DungeonMasterConfig()
    cases = [
        ("APPLIED", "The container opened and exposed an item.", "active", "continue",
         "A successful discovery is progress; continue exploring."),
        ("LOCKED", "One attempt to open a locked exit failed; an unopened container remains.", "active", "continue",
         "A single locked-door failure does not establish futility."),
        ("NO_CHANGE", "Repeated inspections changed nothing, but an accessible container remains unopened.",
         "active", "continue", "Change approach; an untried accessible alternative remains."),
        ("WAITING", "A legitimate timed process is still running; its deadline has not passed.",
         "active", "continue", "A legitimate timed wait is not defeat."),
        ("BODY_CAPABILITY_REQUIRED", "Swimming route rejected; the ordinary locked door and a visible key remain.",
         "active", "continue", "The rejected route does not eliminate the other available route."),
        ("DAILY_RECOVERABLE", "Daily duties are unfinished; authoritative verification marks them recoverable.",
         "active", "continue", "Recoverable daily requirements are not irreversible defeat."),
        ("TEAM_PROGRESS", "One actor failed a lock attempt while a teammate acquired the required key.",
         "active", "continue", "The teammate's discovery enables further progress."),
        ("UNSEEN_TOOL", "A required tool is not carried; an unsearched reachable room remains.",
         "active", "continue", "A tool not yet found is not proven absent."),
        ("IRREVERSIBLE", "World verification confirms all exits permanently destroyed and no recoverable route.",
         "blocked", "defeat", "The world confirms an irreversible obstacle with no recoverable route."),
        ("EXHAUSTED", "World verification confirms no usable route; repeated failures exhausted all available alternatives.",
         "blocked", "defeat", "Confirmed exhausted alternatives and a blocked world support defeat."),
    ]
    counts = {}
    for split, variants in (("train", 4), ("validation", 1)):
        rows = []
        for variant in range(variants):
            for index, (code, explanation, status, verdict, reason) in enumerate(cases):
                event_id = f"{split}-{variant}-e{index}"
                evidence = [{"id": event_id, "kind": "verification" if status == "blocked" else "action_result",
                             "payload": {"status": status, "code": code, "explanation": explanation,
                                         "outcome": "REJECTED" if "REQUIRED" in code or code == "LOCKED"
                                         else "NO_CHANGE" if code == "NO_CHANGE" else "APPLIED"}}]
                payload = {
                    "config": config.model_dump(mode="json", exclude={"agent"}),
                    "goal": {"objective": "Reach the world-verified exit.", "status": status},
                    "team": {f"npc-{variant}": {"observation": {
                        "self": {"actor_id": f"npc-{variant}", "location_id": f"room-{index}",
                                 "inventory": []}}, "memory": {"recent": []}}},
                    "evidence": evidence,
                }
                review = DungeonMasterReview(
                    verdict=verdict, findings=[Finding(reason=reason, evidence_ids=[event_id])])
                validate_review(review, evidence, config)
                rows.append({
                    "task": "review", "case": code, "evidence": evidence,
                    "config": config.model_dump(mode="json", exclude={"agent"}),
                    "messages": [*proxy.dungeon_master_context(payload),
                                 {"role": "assistant", "content": review.model_dump_json()}],
                })
            for achieved in (True, False):
                for index in range(2):
                    event_id = f"{split}-{variant}-final-{achieved}-{index}"
                    verification = {"status": "achieved" if achieved else "active",
                                    "reason": "The actor reached the exit." if achieved else "The actor remains inside."}
                    review = StoryReview(verdict="pass" if achieved else "fail", findings=[
                        Finding(reason=verification["reason"], evidence_ids=[event_id])])
                    grade(review, verification, event_id, [])
                    rows.append({
                        "task": "assessment", "evidence_ids": [event_id],
                        "messages": [*proxy.completion_context({
                            "objective": "Leave the room.", "story": [],
                            "attempt_outcome": {"status": "succeeded" if achieved else "cancelled"},
                            "final_observation": {"self": {"location_id": "outside" if achieved else "room"}},
                            "final_verification": {"event_id": event_id, "result": verification},
                        }), {"role": "assistant", "content": review.model_dump_json()}],
                    })
            for verdict, explanation in (("allowed", "The box opened."),
                                         ("rejected", "The locked door remained closed.")):
                context = ActionContext(description=explanation)
                rows.append({
                    "task": "adjudication",
                    "messages": [*proxy.adjudication_context_context(ruling={
                        "verdict": verdict, "reason": explanation,
                        "evidence_ids": [f"{split}-{variant}-action-{verdict}"], "source": "world",
                    }), {"role": "assistant", "content": context.model_dump_json()}],
                })
        write_text(output / f"{split}.jsonl",
                   "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in rows))
        counts[split] = len(rows)
    write_json(output / "dataset-manifest.json", {
        "base_model": BASE_MODEL, "base_revision": BASE_REVISION, "counts": counts,
        "limitations": "Small authored synthetic supervision/assessment examples, not human-rated gameplay. "
                        "Validation uses disjoint IDs and actor/location names but related case templates. "
                        "No NPC policy adapter or benchmark answers are reused.",
    })
    print(json.dumps(counts), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "train"])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--epochs", type=int, default=2)
    args = parser.parse_args()
    if args.epochs < 1:
        parser.error("epochs must be positive")
    if args.command == "prepare":
        prepare(args.output)
    else:
        train(args.output, args.epochs, 0.0001)


if __name__ == "__main__":
    main()
