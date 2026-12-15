"""Replay recorded NPC prompts with controlled action-row permutations."""

import argparse
import copy
import hashlib
import json
import ntpath
import random
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from jsonschema import SchemaError, ValidationError, validate
from pydantic import ValidationError as ModelValidationError

from npc_sim.models import Decision
from npc_sim.prompt_codec import _decode_keys, _decode_tables, _resolve_references


def inference_identity(client, endpoint, expected_alias):
    responses = [client.get(endpoint + path) for path in ("/props", "/v1/models", "/lora-adapters")]
    for response in responses:
        response.raise_for_status()
    props, models, adapters = [response.json() for response in responses]
    if props.get("model_alias") != expected_alias or not isinstance(props.get("model_path"), str):
        raise ValueError("Inference alias or model path does not match the requested model")
    entry = next((model for model in models.get("data", []) if model.get("id") == expected_alias), None)
    if entry is None or not isinstance(adapters, list):
        raise ValueError("Inference identity or adapter metadata is incomplete")
    return {"alias": expected_alias, "model_file": ntpath.basename(props["model_path"]),
            "quantization": (entry.get("meta") or {}).get("ftype"),
            "adapters": [{"file": ntpath.basename(adapter["path"]), "scale": adapter["scale"]}
                         for adapter in adapters]}


def save_results(path, output):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(output, indent=2), encoding="utf-8")
    temporary.replace(path)


def summarize(results):
    conditions = {}
    for ordering in ("original", "reversed", "shuffled"):
        entries = [item for item in results if item["ordering"] == ordering]
        valid = [item for item in entries if item.get("schema_valid")]
        look = sum(item["action"]["action_id"] == "look" for item in valid)
        n = len(valid)
        groups = {}
        for item in valid:
            groups.setdefault((item["cycle"], item["actor_id"]), []).append(
                item["action"]["action_id"] == "look")
        interval = None
        if len(groups) >= 2:
            values = list(groups.values())
            rng = random.Random(2026)
            samples = []
            for _ in range(1000):
                drawn = [rng.choice(values) for _ in values]
                samples.append(sum(sum(group) for group in drawn) / sum(len(group) for group in drawn))
            samples.sort()
            interval = [round(samples[24], 4), round(samples[974], 4)]
        conditions[ordering] = {
            "requests": len(entries), "states": len(groups), "schema_valid": n,
            "advertised_valid": sum(item.get("advertised_valid") is True for item in entries),
            "look": look, "look_share_state_bootstrap_95": interval,
            "errors": sum(bool(item.get("error")) for item in entries),
            "usefulness_labeled": sum(item.get("usefulness") is not None for item in entries),
        }
    pairs = {}
    for item in results:
        key = (item["cycle"], item["actor_id"], item["seed"])
        pairs.setdefault(key, {})[item["ordering"]] = item.get("action")
    paired = [value for value in pairs.values() if all(value.get(order)
              for order in ("original", "reversed", "shuffled"))]
    def choice(action):
        return action.get("action_id"), action.get("arguments")

    return {"conditions": conditions, "complete_pairs": len(paired),
            "changed_reverse": sum(choice(pair["original"]) != choice(pair["reversed"]) for pair in paired),
            "changed_shuffle": sum(choice(pair["original"]) != choice(pair["shuffled"]) for pair in paired)}


def _action_lists(payload):
    data = payload.get("data", payload)
    observation = data.get("obs", data.get("observation", {}))
    for container in (observation, observation.get("current", {}),
                      observation.get("current_essentials", {}), observation.get("changed", {})):
        actions = container.get("actions")
        if isinstance(actions, list):
            yield actions, None
        elif isinstance(actions, dict) and isinstance(actions.get("$table"), dict):
            table = actions["$table"]
            columns, rows = table.get("columns"), table.get("rows")
            if isinstance(columns, list) and isinstance(rows, list) and "id" in columns:
                yield rows, columns.index("id")


def reorder(messages, ordering, seed):
    result = copy.deepcopy(messages)
    content = json.loads(result[-1]["content"])
    arrays = list(_action_lists(content))
    if not arrays:
        raise ValueError("No recorded action rows are available in this prompt")
    first, first_column = arrays[0]
    ids = [row[first_column] if first_column is not None else row.get("id") for row in first]
    if not ids or any(not isinstance(item, str) for item in ids) or len(set(ids)) != len(ids):
        raise ValueError("Action IDs must be unique strings")
    order = ids.copy()
    if ordering == "reversed":
        order.reverse()
    elif ordering == "shuffled":
        random.Random(seed).shuffle(order)
    elif ordering != "original":
        raise ValueError(f"Unknown action ordering: {ordering}")
    for rows, column in arrays:
        existing = [row[column] if column is not None else row.get("id") for row in rows]
        if existing != ids:
            raise ValueError("Action copies differ; refusing to alter prompt semantics")
        by_id = dict(zip(existing, rows))
        rows[:] = [by_id[item] for item in order]
    result[-1]["content"] = json.dumps(content, ensure_ascii=True, separators=(",", ":"))
    return result


def recorded_states(report, limit, offset=0):
    decisions = {(event.get("actor_id"), event.get("cycle")): event["payload"]
                 for event in report["events"] if event.get("kind") == "decision"}
    states = []
    for event in report["events"]:
        if event.get("kind") != "proxy_request" or event.get("payload", {}).get("repair"):
            continue
        decision = decisions.get((event.get("actor_id"), event.get("cycle")))
        if decision is None:
            continue
        messages = event["payload"].get("messages") or []
        reorder(messages, "original", 0)
        states.append({"cycle": event.get("cycle"), "actor_id": event.get("actor_id"),
                       "messages": messages, "original_action": decision.get("action_id")})
    if len(states) < limit + offset:
        raise ValueError(f"Need {limit + offset} recorded states; found {len(states)}")
    indices = sorted(random.Random(2026).sample(range(len(states)), len(states))[offset:offset + limit])
    return [states[index] for index in indices]


def without_brief(messages):
    result = copy.deepcopy(messages)
    payload = json.loads(result[-1]["content"])
    data = payload.get("data", payload)
    memory = data.get("memory")
    if not isinstance(memory, dict) or "objective_brief" not in memory:
        raise ValueError("No unambiguous objective brief is present for shadow replay")
    del memory["objective_brief"]
    references = (payload.get("compression") or {}).get("references")
    if isinstance(references, list):
        used = set()

        def find_refs(value):
            if isinstance(value, dict):
                if isinstance(value.get("$ref"), int):
                    used.add(value["$ref"])
                for child in value.values():
                    find_refs(child)
            elif isinstance(value, list):
                for child in value:
                    find_refs(child)

        find_refs(data)
        for index in range(len(references)):
            if index not in used:
                references[index] = None
    result[-1]["content"] = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return result


def action_valid(messages, decision):
    payload = json.loads(messages[-1]["content"])
    compression = payload.get("compression") or {}
    data = _decode_keys(payload.get("data", payload), compression.get("key_aliases") or {})
    data = _resolve_references(data, compression.get("references") or [])
    data = _decode_tables(data)
    actions, _ = next(_action_lists(data))
    action = next((item for item in actions if item.get("id") == decision.action_id), None)
    if action is None or action.get("availability") == "blocked":
        return False
    target = decision.arguments.get("target")
    if target and target not in (action.get("targets") or []):
        return False
    if target and (action.get("target_requirements") or {}).get(target):
        return False
    try:
        validate(decision.arguments, action["arguments_schema"])
    except (SchemaError, ValidationError, KeyError):
        return False
    return True


def run(report_path, output_path, base_url, model, limit, seeds, resume=False, offset=0, shadow=False):
    url = urlsplit(base_url)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or not url.port:
        raise ValueError("Replay is restricted to a local HTTP inference endpoint with an explicit port")
    raw = report_path.read_bytes()
    report = json.loads(raw)
    states = recorded_states(report, limit, offset)
    output = {"schema_version": "action-order-experiment/1.2", "source_sha256": hashlib.sha256(raw).hexdigest(),
              "run_id": report.get("run_id"), "model_alias": model, "seeds": seeds,
              "selection_seed": 2026, "selection_offset": offset,
              "decoding": {"temperature": 0.2, "max_tokens": 512, "cache_prompt": False},
              "brief_mode": "removed_for_shadow" if shadow else "original",
              "states": [{"cycle": state["cycle"], "actor_id": state["actor_id"]}
                                                    for state in states],
              "identity_before": None, "identity_after": None, "results": []}
    if resume:
        previous = json.loads(output_path.read_text(encoding="utf-8"))
        for field in ("schema_version", "source_sha256", "run_id", "model_alias", "seeds",
                      "selection_offset", "decoding", "brief_mode", "states"):
            if previous.get(field) != output[field]:
                raise ValueError(f"Cannot resume: {field} differs from the original experiment")
        output = previous
        output.pop("summary", None)
    done = {(item["cycle"], item["actor_id"], item["seed"], item["ordering"])
            for item in output["results"]}
    if len(done) != len(output["results"]):
        raise ValueError("Experiment contains duplicate condition results")
    endpoint = f"http://[{url.hostname}]:{url.port}" if ":" in url.hostname else f"http://{url.hostname}:{url.port}"
    with httpx.Client(timeout=180, trust_env=False) as client:
        identity = inference_identity(client, endpoint, model)
        if resume and output.get("identity_before") != identity:
            raise ValueError("Cannot resume after an inference model or adapter change")
        output["identity_before"] = identity
        save_results(output_path, output)
        for state in states:
            for seed in seeds:
                for ordering in ("original", "reversed", "shuffled"):
                    if (state["cycle"], state["actor_id"], seed, ordering) in done:
                        continue
                    original = without_brief(state["messages"]) if shadow else state["messages"]
                    messages = reorder(original, ordering, seed)
                    request = {"model": model, "messages": messages, "temperature": 0.2,
                               "seed": seed, "cache_prompt": False, "stream": False, "max_tokens": 512,
                               "response_format": {"type": "json_schema", "json_schema": {
                                   "name": "npcsim_decision", "strict": True,
                                   "schema": Decision.model_json_schema()}}}
                    started = time.monotonic()
                    result = {"cycle": state["cycle"], "actor_id": state["actor_id"],
                              "seed": seed, "ordering": ordering, "action": None,
                              "schema_valid": False, "advertised_valid": None,
                              "world_legal": None, "usefulness": None, "error": None}
                    try:
                        response = client.post(base_url.rstrip("/") + "/chat/completions", json=request)
                        response.raise_for_status()
                        body = response.json()
                        decision = Decision.model_validate_json(body["choices"][0]["message"]["content"])
                        result.update({"action": decision.model_dump(mode="json"), "schema_valid": True,
                                       "usage": body.get("usage")})
                        result["advertised_valid"] = action_valid(messages, decision)
                    except (httpx.HTTPError, ModelValidationError, ValueError, KeyError, IndexError, TypeError) as error:
                        result["error"] = f"{type(error).__name__}: {str(error)[:300]}"
                    result["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    output["results"].append(result)
                    save_results(output_path, output)
                    print(f"{len(output['results'])}/{len(states) * len(seeds) * 3}: "
                          f"cycle={state['cycle']} {ordering} seed={seed} "
                          f"action={(result['action'] or {}).get('action_id')} error={result['error']}", flush=True)
        output["identity_after"] = inference_identity(client, endpoint, model)
    output["identity_unchanged"] = output["identity_before"] == output["identity_after"]
    output["summary"] = summarize(output["results"])
    save_results(output_path, output)
    if not output["identity_unchanged"]:
        raise RuntimeError("Inference identity or adapter configuration changed during the experiment")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:9201/v1")
    parser.add_argument("--model", default="llama4:8b")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--seeds", type=int, nargs="+", default=[11, 23, 37])
    parser.add_argument("--resume", action="store_true", help="Resume a matching, partially completed experiment")
    parser.add_argument("--offset", type=int, default=0, help="Offset in the fixed shuffled state selection")
    parser.add_argument("--without-brief", action="store_true", help="Remove objective brief for offline shadow replay")
    args = parser.parse_args()
    if args.limit < 1 or args.offset < 0 or len(args.seeds) != len(set(args.seeds)) or not args.seeds:
        parser.error("Provide a positive state count and distinct seeds")
    run(args.report, args.output, args.base_url, args.model, args.limit, args.seeds,
        args.resume, args.offset, args.without_brief)


if __name__ == "__main__":
    main()
