"""Opt-in local decision LoRA experiment; never modifies the live engine."""

import argparse
import copy
import hashlib
import json
import math
import random
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from jsonschema import ValidationError as SchemaError, validate

from npc_sim.models import AppConfig, Decision, Scenario
from npc_sim.proxy import Proxy
from npc_sim.storage import EventStore, read_json, write_json, write_text
from npc_sim.world import World


ROOT = Path(__file__).resolve().parent.parent
BASE_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
BASE_REVISION = "cdbee75f17c01a7cc42f958dc650907174af0554"
DEFAULT_OUTPUT = ROOT / "data" / "evaluations" / "lora-experiment"
BENCHMARK_RUN = "e3da1765e34943e6a6bb2a9d1d5c5eed"


def prompt_hash(messages: list[dict[str, str]]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()


def variant_scenario(index: int, split: str) -> tuple[Scenario, dict[str, str]]:
    source = read_json(ROOT / "data" / "scenarios" / "escape-room.json")
    names = {key: f"{split}-{index}-{key}" for key in source["entities"]}

    references = {"start_location", "exit_location", "location", "destination", "key_id", "lock_id"}

    def rename(value: Any, field: str = "") -> Any:
        if isinstance(value, str):
            return names.get(value, value) if field in references else value
        if isinstance(value, list):
            return [rename(item, field) for item in value]
        if isinstance(value, dict):
            return {(names.get(key, key) if field == "entities" else key): rename(item, key)
                    for key, item in value.items()}
        return value

    source = rename(source)
    source["id"] = f"lora-{split}-{index}"
    source["title"] = f"Decision training variant {split} {index}"
    container_name = ("Chest", "Cabinet", "Crate", "Trunk")[index % 4]
    source["entities"][names["box"]]["name"] = container_name
    source["entities"][names["box"]]["description"] = f"A closed {container_name.lower()}."
    source["entities"][names["key"]]["name"] = ("Iron key", "Silver key")[index % 2]
    return Scenario.model_validate(source), names


def validate_decision(content: str, observation: dict[str, Any]) -> Decision:
    decision = Decision.model_validate_json(content)
    action = next((item for item in observation["actions"]
                   if item["id"] == decision.action_id), None)
    if action is None:
        raise ValueError(f"Unadvertised action: {decision.action_id}")
    validate(decision.arguments, action["arguments_schema"])
    return decision


def recorded_prompts(run_id: str) -> list[dict[str, Any]]:
    directory = ROOT / "data" / "runs" / run_id
    store = EventStore(directory, run_id)
    observation = None
    result = []
    for event in store.events:
        if event["kind"] == "observation":
            observation = event["payload"]
        if event["kind"] == "proxy_request" and isinstance(event["payload"].get("messages"), list):
            if observation is None:
                raise ValueError("Recorded decision has no preceding observation")
            result.append({"sequence": event["sequence"], "messages": event["payload"]["messages"],
                           "observation": observation})
            if len(result) == 3:
                break
    if len(result) != 3:
        raise ValueError("Benchmark requires three recorded decision prompts")
    return result


def prepare(output: Path, run_id: str) -> None:
    config = AppConfig.model_validate(read_json(ROOT / "data" / "config.json"))
    proxy = Proxy(config.proxy)
    benchmark = recorded_prompts(run_id)
    heldout_hashes = {prompt_hash(item["messages"]) for item in benchmark}
    counts = {}
    with tempfile.TemporaryDirectory(prefix="npcsim-lora-data-") as temporary:
        for split, variants in (("train", 8), ("validation", 2)):
            rows = []
            for index in range(variants):
                scenario, names = variant_scenario(index, split)
                world = World(scenario, Path(temporary) / f"{split}-{index}.json",
                              f"{split}-{index}", "npc-001", f"session-{index}")
                memory: dict[str, Any] = {"schema_version": "1.0", "recent": []}

                def apply(action: str, arguments: dict[str, str]) -> dict[str, Any]:
                    result = world.act(uuid4().hex, world.revision(), action, arguments)
                    memory["recent"].append({
                        "action_id": action, "arguments": arguments,
                        **{key: result[key] for key in ("outcome", "code", "explanation")},
                    })
                    return result

                if index % 2:
                    apply("open", {"target": names["door"]})
                if index % 4 >= 2:
                    apply("take", {"target": names["rock"]})
                steps = [
                    ("open", {"target": names["box"]}, "Inspect the closed container.", "Expose its contents."),
                ]
                if index % 4 >= 2:
                    steps.append(("drop", {"target": names["rock"]},
                                  "Free carrying capacity for the visible key.", "Put down the rock."))
                steps.extend([
                    ("take", {"target": names["key"]}, "Carry the visible key.", "Have the key available."),
                    ("unlock", {"target": names["door"], "item": names["key"]},
                     "Try the carried key on the locked exit.", "Unlock the exit if the key fits."),
                    ("open", {"target": names["door"]}, "The exit is unlocked.", "Open the exit."),
                    ("go", {"target": names["door"]}, "The exit is open.", "Leave through the exit."),
                ])
                for action, arguments, reason, outcome in steps:
                    obs = copy.deepcopy(world.observe())
                    messages = proxy.context(
                        {"objective": scenario.objective, "status": "active"}, obs, memory)
                    decision = Decision(action_id=action, arguments=arguments,
                                        justification=reason, expected_outcome=outcome,
                                        subgoal="Leave the room.")
                    response = decision.model_dump_json()
                    validate_decision(response, obs)
                    if prompt_hash(messages) in heldout_hashes:
                        raise ValueError("Benchmark prompt leaked into training data")
                    result = apply(action, arguments)
                    if result["outcome"] != "APPLIED":
                        raise ValueError(f"Teacher action was not applied: {result['code']}")
                    rows.append({"variant": scenario.id, "messages": [
                        *messages, {"role": "assistant", "content": response}],
                        "observation": obs})
                if world.evaluate_goal(scenario.goal_type)["status"] != "achieved":
                    raise ValueError("Teacher trajectory did not achieve its goal")
            write_text(output / f"{split}.jsonl",
                       "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in rows))
            counts[split] = len(rows)
    write_json(output / "benchmark-prompts.json", benchmark)
    write_json(output / "dataset-manifest.json", {
        "base_model": BASE_MODEL, "base_revision": BASE_REVISION, "counts": counts,
        "benchmark_run": run_id, "benchmark_sequences": [item["sequence"] for item in benchmark],
        "benchmark_prompt_hashes": sorted(heldout_hashes),
        "limitations": "Synthetic renamed escape-room variants, not broad agent training. "
                        "Targets are authored decisions verified by the world; no benchmark responses used.",
    })
    print(json.dumps(counts), flush=True)


def training_tokens(tokenizer: Any, messages: list[dict[str, str]],
                    max_length: int) -> tuple[list[int], list[int]]:
    prompt = tokenizer.apply_chat_template(messages[:-1], tokenize=True, add_generation_prompt=True)
    full = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=False)
    if full[:len(prompt)] != prompt:
        raise ValueError("Chat-template assistant boundary does not match the inference prefix")
    if len(full) > max_length:
        raise ValueError(f"Training example has {len(full)} tokens, exceeding {max_length}; not truncating")
    if len(full) <= len(prompt):
        raise ValueError("Training example has no assistant target tokens")
    return full, [-100] * len(prompt) + full[len(prompt):]


def train(output: Path, epochs: int, learning_rate: float) -> None:
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for this local training experiment")
    random.seed(42)
    torch.manual_seed(42)
    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, revision=BASE_REVISION)
    datasets = {}
    for split in ("train", "validation"):
        datasets[split] = [
            training_tokens(tokenizer, json.loads(line)["messages"], 8192)
            for line in (output / f"{split}.jsonl").read_text(encoding="utf-8").splitlines()
        ]
    model = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL, revision=BASE_REVISION, torch_dtype=torch.bfloat16,
        attn_implementation="sdpa", device_map={"": "cuda"})
    model = get_peft_model(model, LoraConfig(
        task_type="CAUSAL_LM", r=8, lora_alpha=16, lora_dropout=0.05,
        target_modules=["q_proj", "v_proj"], bias="none"))
    model.config.use_cache = False
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    model.print_trainable_parameters()
    optimizer = torch.optim.AdamW(
        (parameter for parameter in model.parameters() if parameter.requires_grad),
        lr=learning_rate, weight_decay=0.01)

    def loss_for(example: tuple[list[int], list[int]]) -> Any:
        ids, labels = example
        return model(input_ids=torch.tensor([ids], device="cuda"),
                     labels=torch.tensor([labels], device="cuda")).loss

    def validation_loss() -> float:
        model.eval()
        with torch.no_grad():
            losses = [float(loss_for(example)) for example in datasets["validation"]]
        return statistics.mean(losses)

    before = validation_loss()
    print(json.dumps({"validation_loss_before": before}), flush=True)
    history = []
    started = time.monotonic()
    accumulation = 4
    for epoch in range(epochs):
        model.train()
        order = list(datasets["train"])
        random.shuffle(order)
        optimizer.zero_grad(set_to_none=True)
        for index, example in enumerate(order):
            group_size = min(accumulation, len(order) - (index // accumulation) * accumulation)
            loss = loss_for(example)
            if not torch.isfinite(loss):
                raise RuntimeError("Non-finite training loss; refusing to save adapter")
            (loss / group_size).backward()
            if (index + 1) % accumulation == 0 or index + 1 == len(order):
                torch.nn.utils.clip_grad_norm_(
                    [parameter for parameter in model.parameters() if parameter.requires_grad], 1.0)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                row = {"epoch": epoch + 1, "example": index + 1, "loss": float(loss.detach()),
                       "elapsed_seconds": round(time.monotonic() - started, 1)}
                history.append(row)
                print(json.dumps(row), flush=True)
        model.save_pretrained(output / "adapter")
        print(json.dumps({"epoch": epoch + 1, "validation_loss": validation_loss()}), flush=True)
    after = validation_loss()
    write_json(output / "training-result.json", {
        "base_model": BASE_MODEL, "base_revision": BASE_REVISION,
        "epochs": epochs, "learning_rate": learning_rate, "rank": 8, "alpha": 16,
        "target_modules": ["q_proj", "v_proj"], "seed": 42,
        "validation_loss_before": before, "validation_loss_after": after,
        "peak_cuda_allocated_gib": torch.cuda.max_memory_allocated() / 1024 ** 3,
        "elapsed_seconds": time.monotonic() - started, "history": history,
        "torch_version": torch.__version__,
    })


def benchmark(output: Path, url: str, model: str, rounds: int) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Use an isolated loopback test server, never a remote server")
    prompts = read_json(output / "benchmark-prompts.json")
    rows = []
    with httpx.Client(timeout=120, trust_env=False) as client:
        response = client.get(url + "/lora-adapters")
        response.raise_for_status()
        adapters = response.json()
        if len(adapters) != 1:
            raise ValueError("Use an isolated test server with exactly one loaded adapter")
        adapter_id = adapters[0]["id"]
        try:
            for round_index in range(rounds):
                for index, prompt in enumerate(prompts):
                    conditions = [("base", 0.0), ("lora", 1.0)]
                    if (index + round_index) % 2:
                        conditions.reverse()
                    for label, scale in conditions:
                        response = client.post(url + "/lora-adapters",
                                               json=[{"id": adapter_id, "scale": scale}])
                        response.raise_for_status()
                        started = time.perf_counter()
                        row: dict[str, Any] = {
                            "condition": label, "round": round_index + 1,
                            "sequence": prompt["sequence"], "valid": False,
                        }
                        try:
                            response = client.post(url + "/v1/chat/completions", json={
                                "model": model, "messages": prompt["messages"],
                                "temperature": 0.2, "seed": 42, "max_tokens": 512,
                                "cache_prompt": False, "stream": False,
                                "response_format": {"type": "json_schema", "json_schema": {
                                    "name": "npcsim_decision", "strict": True,
                                    "schema": Decision.model_json_schema()}},
                            })
                            response.raise_for_status()
                            payload = response.json()
                            content = payload["choices"][0]["message"]["content"]
                            row.update(response=content, usage=payload.get("usage"),
                                       timings=payload.get("timings"),
                                       finish_reason=payload["choices"][0].get("finish_reason"))
                            decision = validate_decision(content, prompt["observation"])
                            row.update(valid=True, action=decision.action_id, arguments=decision.arguments)
                        except (httpx.HTTPError, ValueError, SchemaError) as error:
                            row["error"] = str(error)
                        row["latency_ms"] = round((time.perf_counter() - started) * 1000)
                        rows.append(row)
                        write_json(output / "benchmark-results.json", {"rows": rows})
                        print(json.dumps({key: value for key, value in row.items()
                                          if key not in {"response", "timings", "usage"}}), flush=True)
        finally:
            response = client.post(url + "/lora-adapters", json=[{"id": adapter_id, "scale": 0.0}])
            response.raise_for_status()
    summary = {}
    for label in ("base", "lora"):
        group = [row for row in rows if row["condition"] == label]
        valid = [row for row in group if row["valid"]]
        summary[label] = {
            "requests": len(group), "valid": len(valid),
            "median_latency_ms": statistics.median(row["latency_ms"] for row in group),
            "median_completion_tokens": statistics.median(
                row["usage"]["completion_tokens"] for row in valid) if valid else None,
        }
    write_json(output / "benchmark-results.json", {
        "settings": {"temperature": 0.2, "seed": 42, "max_tokens": 512,
                     "cache_prompt": False, "rounds": rounds},
        "summary": summary, "rows": rows,
        "limitations": "Advertised action/schema validity only, not episode success. "
                        "Three previously inspected prompts are a regression benchmark, not an unseen test set.",
    })
    print(json.dumps(summary, indent=2), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "train", "benchmark"])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--run-id", default=BENCHMARK_RUN)
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--learning-rate", type=float, default=0.0001)
    parser.add_argument("--url", default="http://127.0.0.1:9221")
    parser.add_argument("--model", default="npc-lora-test")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if args.epochs < 1 or args.rounds < 1 or not math.isfinite(args.learning_rate) or args.learning_rate <= 0:
        parser.error("epochs, rounds and learning-rate must be positive")
    if args.command == "prepare":
        prepare(args.output, args.run_id)
    elif args.command == "train":
        train(args.output, args.epochs, args.learning_rate)
    else:
        benchmark(args.output, args.url.rstrip("/"), args.model, args.rounds)


if __name__ == "__main__":
    main()
