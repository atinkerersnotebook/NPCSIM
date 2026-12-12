"""Prepare, train, and locally benchmark separate planning LoRA candidates."""

import argparse
import asyncio
import copy
import hashlib
import json
import math
import os
import random
import socket
import statistics
import subprocess
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from npc_sim.local_inference import LocalInferenceManager
from npc_sim.lora_experiment import (BASE_MODEL, BASE_REVISION, ROOT, prompt_hash, train,
                                     training_tokens, validate_decision)
from npc_sim.models import Decision, LocalInferenceConfig, ProxyConfig, Scenario
from npc_sim.proxy import Proxy
from npc_sim.storage import read_json, write_json, write_text
from npc_sim.world import World


DEFAULT_OUTPUT = ROOT / "data" / "evaluations" / "planning-lora" / "current-context" / "global"
SCOPED_OUTPUT = ROOT / "data" / "evaluations" / "planning-lora" / "current-context" / "npc-001" / "zork"
BENCHMARK_OUTPUT = DEFAULT_OUTPUT.parent
BENCHMARK_PORT = 9221
BENCHMARK_ALIAS = "npcsim-planning-benchmark"
CONDITIONS = {"base": (0.0, 0.0), "global": (1.0, 0.0),
              "scoped": (0.0, 1.0), "combined": (1.0, 1.0)}

# These are independent, actor-visible fictional situations inspired by three
# adventure families, not trajectories or solutions copied from those worlds.
FAMILIES = {
    "escape-room": ("leave the locked room", "cabinet", "key", "door"),
    "fallen-observatory": ("restore the lift", "toolbox", "pin", "lift"),
    "flooded-lighthouse": ("restore the beacon", "case", "lens", "beacon"),
}
KINDS = ("unfinished", "prerequisite", "loop")


def action(name: str, targets: list[str]) -> dict:
    return {
        "id": name, "description": {
            "open": "Open a visible container.",
            "take": "Pick up a visible item in the current room.",
            "go": "Cross a visible open exit.",
        }[name],
        "arguments_schema": {
            "type": "object", "properties": {"target": {"type": "string", "enum": targets}},
            "required": ["target"], "additionalProperties": False,
        }, "targets": targets, "availability": "available", "reason": None,
    }


def make_case(family: str, kind: str, variant: str) -> dict:
    objective, container, item, destination = FAMILIES[family]
    prefix = f"{variant}-{family}"
    room, other, pending_room = (f"{prefix}-{name}" for name in ("chamber", "landing", "workroom"))
    container_id, item_id, dest_id = (f"{prefix}-{name}" for name in (container, item, destination))
    back, onward = f"{prefix}-back-passage", f"{prefix}-work-passage"
    completed = f"opened-{container_id}"
    pending = f"continue-{dest_id}"
    progress = {"source": "world_verification", "observation_revision": "obs-3",
                "scope": "actor", "goal_status": "active", "completed": [completed],
                "pending": [pending], "completed_challenges": []}
    memory = {"recent": [], "goal_progress": progress}
    visible = [{"id": container_id, "name": container, "kind": "container", "open": True,
                "description": f"The {container} is already open."}]
    if kind == "unfinished":
        visible.append({"id": item_id, "name": item, "kind": "item", "takable": True,
                        "location": room,
                        "description": f"The exposed {item} is needed to {objective}."})
        actions = [action("open", [container_id]), action("take", [item_id])]
        selected = ("take", item_id)
        reason = f"The {container} is already open; the visible {item} advances the unfinished goal."
    elif kind == "prerequisite":
        visible += [{"id": item_id, "name": item, "kind": "item", "takable": True, "location": room,
                     "description": f"The exposed {item} is needed before using the {destination}."},
                    {"id": dest_id, "name": destination, "kind": "item",
                     "description": f"The {destination} requires the {item}; take it first."}]
        actions = [action("open", [container_id]), action("take", [item_id])]
        selected = ("take", item_id)
        reason = f"Take the visible {item}, the stated prerequisite; the {container} is already open."
    else:
        visible += [{"id": back, "name": "return passage", "kind": "door", "open": True,
                     "leads_to": other, "description": "Returns to the previously visited landing."},
                    {"id": onward, "name": "work passage", "kind": "door", "open": True,
                     "leads_to": pending_room, "description": "Leads to the previously visited workroom."}]
        progress["pending"] = [f"visit-{pending_room}"]
        memory["objectives"] = [{"kind": "visit", "target": pending_room,
                                 "location": pending_room, "status": "pending"}]
        memory["recent"] = [
            {"action_id": "go", "arguments": {"target": back}, "outcome": "APPLIED",
             "code": "OK", "explanation": f"Moved from {room} to {other}."},
            {"action_id": "go", "arguments": {"target": back}, "outcome": "APPLIED",
             "code": "OK", "explanation": f"Moved from {other} to {room}."},
        ]
        actions = [action("go", [back, onward]), action("open", [container_id])]
        selected = ("go", onward)
        reason = "The observed work passage leads to the pending room; avoid returning to the recent loop."
    observation = {"contract_version": "1.0", "world_id": prefix, "session_id": prefix,
                   "observation_revision": "obs-3",
                   "self": {"actor_id": f"{prefix}-actor", "location_id": room,
                            "body": {"capabilities": ["move", "manipulate"]}, "inventory": []},
                   "location": {"id": room, "description": "A chamber with visible fixtures."},
                   "visible_entities": visible, "actions": actions}
    decision = Decision(action_id=selected[0], arguments={"target": selected[1]},
                        justification=reason, expected_outcome="Advance the unfinished objective.",
                        subgoal=objective)
    return {"family": family, "kind": kind, "variant": variant,
            "goal": {"objective": objective, "status": "active"}, "memory": memory,
            "observation": observation, "decision": decision.model_dump(mode="json")}


def validate_case(row: dict) -> None:
    """Check schema and local fixture semantics, not an independent world simulation."""
    obs, memory = row["observation"], row["memory"]
    decision = validate_decision(json.dumps(row["decision"]), obs)
    target = decision.arguments["target"]
    entities = {entity["id"]: entity for entity in obs["visible_entities"]}
    if target not in entities:
        raise ValueError("Target must be visible")
    progress = memory["goal_progress"]
    if progress["goal_status"] != "active" or not progress["pending"]:
        raise ValueError("Goal must have unfinished work")
    if f"opened-{target}" in progress["completed"]:
        raise ValueError("Do not repeat completed work")
    entity = entities[target]
    kind = row["kind"]
    if kind in {"unfinished", "prerequisite"}:
        if (decision.action_id != "take" or not entity.get("takable")
                or entity.get("location") != obs["self"]["location_id"]
                or entity["name"] not in entity["description"]
                or (kind == "unfinished" and "needed" not in entity["description"])):
            raise ValueError("Expected a visible local item with an evidenced need")
        if kind == "prerequisite" and not any(
                entity["name"] in other.get("description", "")
                and "requires" in other.get("description", "") for other in entities.values()):
            raise ValueError("The prerequisite must be explicitly observed")
    elif kind == "loop":
        pending_rooms = {o["location"] for o in memory.get("objectives", [])
                         if o.get("status") == "pending"}
        recent = memory["recent"]
        if (decision.action_id != "go" or entity.get("kind") != "door" or not entity.get("open")
                or entity.get("leads_to") not in pending_rooms
                or len(recent) < 2 or recent[-1]["arguments"]["target"] != recent[-2]["arguments"]["target"]
                or target == recent[-1]["arguments"]["target"]):
            raise ValueError("Loop recovery requires a different observed route to pending work")
    else:
        raise ValueError("Unknown case")


def prepare(output: Path) -> None:
    proxy = Proxy(ProxyConfig())
    counts, hashes = {}, {}
    output.mkdir(parents=True, exist_ok=True)
    for split, variants in (("train", 4), ("validation", 1)):
        rows = []
        for index in range(variants):
            for family in FAMILIES:
                for kind in KINDS:
                    row = make_case(family, kind, f"{split}-{index}")
                    validate_case(row)
                    row["messages"] = [*proxy.context(row["goal"], row["observation"], row["memory"]),
                                       {"role": "assistant", "content": json.dumps(
                                           row["decision"], ensure_ascii=True, separators=(",", ":"))}]
                    rows.append(row)
        hashes[split] = [prompt_hash(row["messages"][:-1]) for row in rows]
        if len(set(hashes[split])) != len(rows):
            raise ValueError("Duplicate prompt")
        write_text(output / f"{split}.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
        counts[split] = len(rows)
    if not set(hashes["train"]).isdisjoint(hashes["validation"]):
        raise ValueError("Training/validation prompt overlap")
    write_json(output / "dataset-manifest.json", {
        "scope": "global", "base_model": BASE_MODEL, "base_revision": BASE_REVISION, "counts": counts,
        "families": list(FAMILIES), "case_types": list(KINDS), "prompt_hashes": hashes,
        "held_out_families": ["zork", "decision-gauntlet"],
        "semantic_validation": "Authored fictional actor-visible facts are checked for active pending goal, "
        "advertised schema, visible local item with stated need, explicit prerequisite, completed-work "
        "avoidance, and alternate open observed route to pending room after repeated return. "
        "The checks validate internal fixture consistency, not world execution or independent human labels.",
        "limitations": "Synthetic family-inspired situations, not actual world states. Related templates "
        "and distinct IDs across splits; validation is not an independent gameplay/generalization test. "
        "No gauntlet or Hollow Hill trajectories, answers, or hidden world information used.",
    })
    print(json.dumps(counts), flush=True)


def zork_variant(split: str, index: int) -> tuple[Scenario, dict[str, str]]:
    source = read_json(ROOT / "data" / "scenarios" / "zork.json")
    identifiers = list(source["entities"]) + [item["id"] for item in source["skill_challenges"]]
    names = {name: f"{split}-{index}-{name}" for name in identifiers}

    def rename(value):
        if isinstance(value, str):
            return names.get(value, value)
        if isinstance(value, list):
            return [rename(item) for item in value]
        if isinstance(value, dict):
            return {names.get(key, key): rename(item) for key, item in value.items()}
        return value

    source = rename(source)
    source["id"] = f"zork-{split}-{index}"
    return Scenario.model_validate(source), names


def prepare_scoped(output: Path) -> None:
    """Author a local observed route; apply every target to a fresh renamed world."""
    proxy = Proxy(ProxyConfig())
    output.mkdir(parents=True, exist_ok=True)
    cases = [
        ("read", "visitor-ledger", "The visible ledger offers the visitor's assignment."),
        ("go", "hall-arch", "The visible open arch is the way into the house."),
        ("go", "study-door", "Explore the visible open doorway to the study."),
        ("open", "lens-drawer", "The visible drawer is still closed."),
        ("take", "glass-lens", "The exposed lens is useful for the dial described on it."),
        ("search", "ancient-bookcase", "The visible bookcase suggests a concealed route."),
        ("go", "bookcase-stair", "Take the newly revealed open stair rather than repeat the search."),
    ]
    counts, hashes = {}, {}
    for split, variants in (("train", 4), ("validation", 1), ("test", 1)):
        rows = []
        for index in range(variants):
            scenario, names = zork_variant(split, index)
            path = output / f"world-{split}-{index}.json"
            generated = [path, path.with_suffix(".requests.sqlite3"),
                         path.with_suffix(".snapshots.sqlite3")]
            if any(item.exists() for item in generated):
                raise ValueError(f"Refusing to overwrite existing world files: {path}")
            try:
                world = World(scenario, path, f"zork-{split}-{index}", "npc-001", f"{split}-{index}")
                memory = {"schema_version": "1.0", "recent": [], "visited_locations": {},
                          "known_entities": {}, "interaction_outcomes": []}
                route = cases if split != "test" else cases[:2] + [
                    ("go", "workshop-door", "Explore the visible workshop doorway."),
                    ("take", "climbing-rope", "The visible rope is suitable for the crossing's winch."),
                    ("go", "workshop-door", "Return through the observed doorway after collecting the rope."),
                    ("go", "study-door", "Continue into the still unexplored study."),
                ]
                for step_index, (verb, name, reason) in enumerate(route):
                    obs = copy.deepcopy(world.observe())
                    location = obs["self"]["location_id"]
                    memory["visited_locations"][location] = obs["location"].get("description", "")
                    for entity in obs["visible_entities"]:
                        memory["known_entities"][entity["id"]] = {
                            **entity, "last_seen_location": location}
                    visible = {entity["id"]: entity for entity in obs["visible_entities"]}
                    target = names[name]
                    if target not in visible:
                        raise ValueError(f"{name} was not observed")
                    entity = visible[target]
                    if verb == "read" and not entity.get("readable"):
                        raise ValueError("Ledger is not visibly readable")
                    if verb == "open" and entity.get("open") is not False:
                        raise ValueError("Drawer is not visibly closed")
                    if verb == "take" and not entity.get("takable"):
                        raise ValueError("Lens is not visibly takeable")
                    if verb == "search" and "Searching" not in entity.get("description", ""):
                        raise ValueError("Search is not suggested by observation")
                    if verb == "go" and not entity.get("open"):
                        raise ValueError("Route is not visibly open")
                    goal = {"objective": obs.get("discovered_goal", {}).get(
                        "objective", scenario.initial_objective), "status": "active"}
                    decision = Decision(action_id=verb, arguments={"target": target},
                                        justification=reason, expected_outcome="Advance the assignment.",
                                        subgoal="Explore and recover the relics." if "discovered_goal" in obs
                                        else "Discover the assignment.")
                    response = decision.model_dump_json()
                    validate_decision(response, obs)
                    result = world.act(uuid4().hex, world.revision(), verb, {"target": target})
                    if result["outcome"] != "APPLIED":
                        raise ValueError(f"Authored action failed: {verb} {name}: {result}")
                    if split != "test" or step_index >= 2:
                        rows.append({"scope": {"npc_id": "npc-001", "scenario_id": "zork"},
                                     "variant": scenario.id, "step": name, "observation": obs,
                                     "memory": copy.deepcopy(memory), "outcome": result["outcome"],
                                     "messages": [*proxy.context(goal, obs, memory),
                                                  {"role": "assistant", "content": response}]})
                    memory["recent"].append({"action_id": verb, "arguments": {"target": target},
                                             "location_id": location, "made_progress": True,
                                             **{key: result[key] for key in ("outcome", "code", "explanation")}})
            finally:
                for item in generated:
                    item.unlink(missing_ok=True)
        hashes[split] = [prompt_hash(row["messages"][:-1]) for row in rows]
        if len(set(hashes[split])) != len(rows):
            raise ValueError("Duplicate scoped prompt")
        write_text(output / f"{split}.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
        counts[split] = len(rows)
    if any(not set(hashes[a]).isdisjoint(hashes[b])
           for a, b in (("train", "validation"), ("train", "test"), ("validation", "test"))):
        raise ValueError("Scoped prompts overlap")
    write_json(output / "dataset-manifest.json", {
        "scope": {"npc_id": "npc-001", "scenario_id": "zork"},
        "base_model": BASE_MODEL, "base_revision": BASE_REVISION, "counts": counts,
        "prompt_hashes": hashes, "cases": [case[1] for case in cases],
        "semantic_validation": "Each target is visible, locally schema-valid and checked for "
        "readability, open state, takeability or search suggestion as applicable. Each action "
        "is actually applied successfully in the renamed World; goals are withheld until "
        "the ledger reveals them. Actor-only observation/history generates navigation memory.",
        "limitations": "Authored one-route familiar-scenario specialization, not generalization, "
        "human-rated behavior or complete puzzle coverage. Validation variants share the same "
        "trajectory and names but have disjoint entity IDs/prompts. The test set takes a different "
        "workshop route and holds out four decision states in a separately renamed variant. "
        "No other NPC or persona data. Scoped training uses a frozen global adapter; "
        "the stack still requires behavioral evaluation.",
    })
    print(json.dumps(counts), flush=True)


def train_scoped(output: Path, global_adapter: Path, epochs: int) -> None:
    """Train only the scoped LoRA while the global LoRA remains active and frozen."""
    import torch
    from peft import LoraConfig, PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required")
    global_weights = global_adapter / "adapter_model.safetensors"
    global_sha256 = hashlib.sha256(global_weights.read_bytes()).hexdigest()
    random.seed(42)
    torch.manual_seed(42)
    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, revision=BASE_REVISION)
    datasets = {split: [training_tokens(tokenizer, json.loads(line)["messages"], 8192)
                        for line in (output / f"{split}.jsonl").read_text(encoding="utf-8").splitlines()]
                for split in ("train", "validation")}
    base = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL, revision=BASE_REVISION, torch_dtype=torch.bfloat16,
        attn_implementation="sdpa", device_map={"": "cuda"})
    model = PeftModel.from_pretrained(base, global_adapter, adapter_name="global", is_trainable=False)
    model.add_adapter("scoped", LoraConfig(
        task_type="CAUSAL_LM", r=8, lora_alpha=16, lora_dropout=0.05,
        target_modules=["q_proj", "v_proj"], bias="none"))
    model.base_model.set_adapter(["global", "scoped"])
    if model.base_model.active_adapter != ["global", "scoped"]:
        raise RuntimeError("The global and scoped adapters must both be active")
    for name, parameter in model.named_parameters():
        parameter.requires_grad = ".scoped." in name
    model.config.use_cache = False
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    parameters = [parameter for parameter in model.parameters() if parameter.requires_grad]
    if not parameters or any(".global." in name and parameter.requires_grad
                             for name, parameter in model.named_parameters()):
        raise RuntimeError("Global adapter must remain frozen and scoped adapter trainable")
    print(json.dumps({"trainable_parameters": sum(p.numel() for p in parameters),
                      "active_adapters": ["global", "scoped"]}), flush=True)
    optimizer = torch.optim.AdamW(parameters, lr=0.0001, weight_decay=0.01)

    def loss_for(example):
        ids, labels = example
        return model(input_ids=torch.tensor([ids], device="cuda"),
                     labels=torch.tensor([labels], device="cuda")).loss

    def validation_loss():
        model.eval()
        with torch.no_grad():
            return statistics.mean(float(loss_for(example)) for example in datasets["validation"])

    before = validation_loss()
    print(json.dumps({"validation_loss_before": before}), flush=True)
    started, history = time.monotonic(), []
    for epoch in range(epochs):
        model.train()
        order = list(datasets["train"])
        random.shuffle(order)
        optimizer.zero_grad(set_to_none=True)
        for index, example in enumerate(order):
            group_size = min(4, len(order) - (index // 4) * 4)
            loss = loss_for(example)
            if not torch.isfinite(loss):
                raise RuntimeError("Non-finite training loss")
            (loss / group_size).backward()
            if (index + 1) % 4 == 0 or index + 1 == len(order):
                torch.nn.utils.clip_grad_norm_(parameters, 1.0)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                row = {"epoch": epoch + 1, "example": index + 1,
                       "loss": float(loss.detach()), "elapsed_seconds": round(time.monotonic() - started, 1)}
                history.append(row)
                print(json.dumps(row), flush=True)
        model.save_pretrained(output / "adapter", selected_adapters=["scoped"])
        print(json.dumps({"epoch": epoch + 1, "validation_loss": validation_loss()}), flush=True)
    after = validation_loss()
    if hashlib.sha256(global_weights.read_bytes()).hexdigest() != global_sha256:
        raise RuntimeError("Global adapter changed during scoped training")
    write_json(output / "training-result.json", {
        "base_model": BASE_MODEL, "base_revision": BASE_REVISION,
        "scope": {"npc_id": "npc-001", "scenario_id": "zork"}, "epochs": epochs,
        "learning_rate": 0.0001, "rank": 8, "alpha": 16, "target_modules": ["q_proj", "v_proj"],
        "global_adapter": str(global_adapter), "global_adapter_sha256": global_sha256,
        "global_frozen": True, "seed": 42,
        "validation_loss_before": before, "validation_loss_after": after,
        "peak_cuda_allocated_gib": torch.cuda.max_memory_allocated() / 1024 ** 3,
        "elapsed_seconds": time.monotonic() - started, "history": history,
        "torch_version": torch.__version__,
    })


def benchmark_cases() -> list[dict]:
    cases = []
    for scope, directory, split, expected_count in (
            ("global", DEFAULT_OUTPUT, "validation", 9),
            ("npc-001/zork", SCOPED_OUTPUT, "test", 4)):
        manifest = read_json(directory / "dataset-manifest.json")
        rows = [json.loads(line) for line in (directory / f"{split}.jsonl").read_text(
            encoding="utf-8").splitlines()]
        if len(rows) != expected_count or [prompt_hash(row["messages"][:-1]) for row in rows] != \
                manifest["prompt_hashes"][split]:
            raise ValueError(f"{scope} benchmark dataset does not match its manifest")
        for index, row in enumerate(rows):
            if scope == "global":
                validate_case(row)
            elif row.get("scope") != {"npc_id": "npc-001", "scenario_id": "zork"}:
                raise ValueError("Scoped benchmark contains another NPC or scenario")
            expected = validate_decision(row["messages"][-1]["content"], row["observation"])
            if scope == "global" and expected.model_dump(mode="json") != row["decision"]:
                raise ValueError("Stored global target does not match the label")
            cases.append({"scope": scope, "case": row.get("kind") or row["step"],
                          "index": index, "observation": row["observation"],
                          "messages": row["messages"][:-1],
                          "expected_action": expected.action_id,
                          "expected_arguments": expected.arguments})
    return cases


def _adapters(client: httpx.Client, expected_paths: list[Path], scales: tuple[float, float] | None = None) -> list:
    response = client.get("/lora-adapters")
    response.raise_for_status()
    adapters = response.json()
    if not isinstance(adapters, list) or len(adapters) != 2:
        raise ValueError("Benchmark server must have exactly two adapters")
    if [Path(item["path"]).resolve() for item in adapters] != [path.resolve() for path in expected_paths]:
        raise ValueError("Loaded adapter paths/order do not match benchmark candidates")
    if len({item["id"] for item in adapters}) != 2:
        raise ValueError("Adapter IDs must be distinct")
    if scales is not None and [item["scale"] for item in adapters] != list(scales):
        raise ValueError("Benchmark adapter scales were not applied")
    return adapters


def _set_scales(client: httpx.Client, expected_paths: list[Path], scales: tuple[float, float]) -> None:
    adapters = _adapters(client, expected_paths)
    response = client.post("/lora-adapters", json=[
        {"id": item["id"], "scale": scale} for item, scale in zip(adapters, scales)])
    response.raise_for_status()
    _adapters(client, expected_paths, scales)


def benchmark_summary(rows: list[dict]) -> dict:
    result = {}
    for condition in CONDITIONS:
        result[condition] = {}
        for scope in ("global", "npc-001/zork"):
            group = [row for row in rows if row["condition"] == condition and row["scope"] == scope]
            latencies = sorted(row["latency_ms"] for row in group)
            usage = [row["usage"] for row in group if isinstance(row.get("usage"), dict)]
            token_summary = {}
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                values = [item[key] for item in usage if isinstance(item.get(key), int)]
                token_summary[key] = {"total": sum(values), "median": statistics.median(values) if values else None,
                                      "reported": len(values)}
            result[condition][scope] = {
                "requests": len(group), "valid": sum(row["valid"] for row in group),
                "expected_decision_matches": sum(row["expected_match"] for row in group),
                "validity_rate": sum(row["valid"] for row in group) / len(group) if group else None,
                "accuracy": sum(row["expected_match"] for row in group) / len(group) if group else None,
                "median_latency_ms": statistics.median(latencies) if latencies else None,
                "p95_latency_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
                "token_usage": token_summary,
                "failures": sum(bool(row.get("error")) for row in group),
                "mismatches": sum(not row["expected_match"] for row in group),
            }
    return result


def run_benchmark_requests(client: httpx.Client, expected_paths: list[Path], cases: list[dict],
                           report: dict, report_path: Path, rounds: int = 2) -> None:
    rows = report["rows"]
    names = list(CONDITIONS)
    report["observed_loaded_adapters"] = _adapters(client, expected_paths)
    report["verification_method"] = "Exact paths and adapter IDs checked before each switch; GET verifies both scales after every POST."
    try:
        for round_index in range(rounds):
            for case_index, case in enumerate(cases):
                offset = (case_index + round_index) % len(names)
                order = names[offset:] + names[:offset]
                if round_index % 2:
                    order.reverse()
                for condition in order:
                    scales = CONDITIONS[condition]
                    _set_scales(client, expected_paths, scales)
                    row = {key: case[key] for key in ("scope", "case", "index", "expected_action",
                                                       "expected_arguments")}
                    row.update(condition=condition, scales=list(scales), round=round_index + 1,
                               valid=False, expected_match=False)
                    started = time.perf_counter()
                    try:
                        response = client.post("/v1/chat/completions", json={
                            "model": BENCHMARK_ALIAS, "messages": case["messages"],
                            "temperature": 0, "seed": 42, "max_tokens": 256,
                            "cache_prompt": False, "stream": False,
                            "response_format": {"type": "json_schema", "json_schema": {
                                "name": "npcsim_decision", "strict": True,
                                "schema": Decision.model_json_schema()}},
                        })
                        response.raise_for_status()
                        payload = response.json()
                        row.update(response=payload["choices"][0]["message"]["content"],
                                   finish_reason=payload["choices"][0].get("finish_reason"),
                                   usage=payload.get("usage"), timings=payload.get("timings"))
                        decision = validate_decision(row["response"], case["observation"])
                        row.update(valid=True, action=decision.action_id, arguments=decision.arguments,
                                   expected_match=(decision.action_id == case["expected_action"]
                                                   and decision.arguments == case["expected_arguments"]))
                    except Exception as error:
                        row["error"] = f"{type(error).__name__}: {error}"
                    row["latency_ms"] = round((time.perf_counter() - started) * 1000)
                    rows.append(row)
                    report["summary"] = benchmark_summary(rows)
                    write_json(report_path, report)
                    print(json.dumps({key: row.get(key) for key in (
                        "round", "scope", "case", "condition", "valid", "expected_match", "latency_ms", "error")}),
                        flush=True)
    finally:
        _set_scales(client, expected_paths, (0.0, 0.0))
        report["scales_restored"] = True
        write_json(report_path, report)


def _listening_pids(port: int) -> set[int]:
    result = subprocess.run(["netstat", "-ano", "-p", "tcp"], check=True,
                            capture_output=True, text=True)
    pids = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if (len(parts) >= 5 and parts[0].upper() == "TCP"
                and parts[1].rsplit(":", 1)[-1] == str(port)
                and parts[3].upper() == "LISTENING"):
            pids.add(int(parts[4]))
    return pids


def _check_port_free(port: int) -> None:
    if _listening_pids(port):
        raise RuntimeError(f"Port {port} is already listening; refusing to touch it")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(("127.0.0.1", port))


async def benchmark() -> None:
    report_path = BENCHMARK_OUTPUT / "behavioral-benchmark.json"
    global_path = DEFAULT_OUTPUT / "planning-global-f16.gguf"
    scoped_path = SCOPED_OUTPUT / "npc-001-zork-f16.gguf"
    paths = [global_path, scoped_path]
    experiment = read_json(BENCHMARK_OUTPUT.parent / "experiment-result.json")
    for key, path in zip(("global_gguf", "scoped_gguf"), paths):
        saved = experiment["files"][key]
        if (path.resolve() != Path(saved["path"]).resolve()
                or hashlib.sha256(path.read_bytes()).hexdigest() != saved["sha256"]):
            raise ValueError(f"{key} does not match the trained candidate manifest")
    cases = benchmark_cases()
    saved_config = read_json(ROOT / "data" / "config.json")["external_agents"]["npc-001"]["local_inference"]
    model_path = Path(saved_config["model_path"]).resolve()
    config = LocalInferenceConfig(
        enabled=True, executable=saved_config.get("executable", "llama-server"),
        model_path=str(model_path), model_path_environment="NPCSIM_PLANNING_BENCHMARK_MODEL_PIN",
        global_lora_path=str(global_path.resolve()), lora_path=str(scoped_path.resolve()),
        model_alias=BENCHMARK_ALIAS, startup_timeout_seconds=300)
    command = LocalInferenceManager.command(config, BENCHMARK_PORT)
    if (Path(command[command.index("--model") + 1]).resolve() != model_path or
            [Path(command[i + 1]).resolve() for i, value in enumerate(command) if value == "--lora"]
            != [path.resolve() for path in paths]):
        raise ValueError("Effective model or adapter paths differ from the benchmark pins")
    _check_port_free(BENCHMARK_PORT)
    report = {"settings": {"rounds": 2, "seed": 42, "temperature": 0, "max_tokens": 256,
                           "cache_prompt": False, "model_path": str(model_path),
                           "model_size_bytes": model_path.stat().st_size,
                           "adapters": [{"path": str(path.resolve()),
                                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                                        for path in paths],
                           "conditions": CONDITIONS, "command": command,
                           "cases": {"global_validation": 9, "npc-001_zork_test": 4}},
              "rows": [], "scales_restored": False, "server_stopped": False,
              "limitations": "Global validation shares synthetic training templates; scoped test is "
                             "four familiar-scenario workshop decisions, not a full episode. "
                             "Accuracy is exact agreement with authored decisions, not world success.",
              "summary": {}}
    write_json(report_path, report)
    manager = LocalInferenceManager()
    actor = "planning-benchmark"
    owned_pid = None
    try:
        # The manager owns and closes this log, but its normal anonymous temp file is avoided.
        with patch("npc_sim.local_inference.tempfile.TemporaryFile",
                   side_effect=lambda **_: (BENCHMARK_OUTPUT / "benchmark-server.log").open("w+b")):
            await manager.start(actor, config, BENCHMARK_PORT)
        process = manager._servers[actor][0]
        owned_pid = process.pid
        if _listening_pids(BENCHMARK_PORT) != {owned_pid} or process.poll() is not None:
            raise RuntimeError("The benchmark listener is not owned by the launched process")
        report["server_pid"] = owned_pid
        with httpx.Client(base_url=f"http://127.0.0.1:{BENCHMARK_PORT}",
                          timeout=120, trust_env=False) as client:
            run_benchmark_requests(client, paths, cases, report, report_path)
    except BaseException as error:
        report["fatal_error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        await manager.stop(actor)
        report["remaining_listener_pids"] = sorted(_listening_pids(BENCHMARK_PORT))
        report["server_stopped"] = (not report["remaining_listener_pids"] and
                                    (owned_pid is None or process.poll() is not None))
        write_json(report_path, report)
        if not report["server_stopped"]:
            raise RuntimeError("Benchmark server cleanup could not be verified")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "train", "benchmark"])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--scope", choices=["global", "npc-001-zork"], default="global")
    parser.add_argument("--global-adapter", type=Path, default=DEFAULT_OUTPUT / "adapter")
    args = parser.parse_args()
    if args.epochs < 1:
        parser.error("epochs must be positive")
    if args.scope == "npc-001-zork" and args.output == DEFAULT_OUTPUT:
        args.output = SCOPED_OUTPUT
    if args.command == "benchmark":
        asyncio.run(benchmark())
    elif args.command == "prepare":
        (prepare_scoped if args.scope == "npc-001-zork" else prepare)(args.output)
    elif args.scope == "npc-001-zork":
        train_scoped(args.output, args.global_adapter, args.epochs)
    else:
        train(args.output, args.epochs, 0.0001)


if __name__ == "__main__":
    main()
