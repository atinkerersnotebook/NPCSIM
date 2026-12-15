"""Replay recorded DM defeat reviews with and without highlighted current evidence."""

import argparse
import copy
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from npc_sim.adventure_order_experiment import inference_identity, save_results
from npc_sim.dungeon_master import DungeonMasterReview


def highlight(messages):
    result = copy.deepcopy(messages)
    result[0]["content"] += (
        "\nBefore judging defeat, reconcile current_evidence actor inventories, the latest action "
        "and the latest verification with their observation revisions. A carried item is available, "
        "and an objective not yet delivered is not proof of futility. Cite supplied evidence IDs.")
    value = json.loads(result[-1]["content"])
    team = value.get("team") or {}
    evidence = value.get("evidence") or []
    value["current_evidence"] = {
        "actors": {
            actor: {"observation_revision": (member.get("observation") or {}).get("observation_revision"),
                    "self": (member.get("observation") or {}).get("self"),
                    "goal_progress": (member.get("memory") or {}).get("goal_progress")}
            for actor, member in team.items()},
        "latest_action": next((event for event in reversed(evidence)
                               if event.get("kind") == "action_result"), None),
        "latest_verification": next((event for event in reversed(evidence)
                                     if event.get("kind") == "verification"), None),
    }
    result[-1]["content"] = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    return result


def recorded_reviews(report):
    pending = {}
    reviews = []
    for event in report["events"]:
        key = (event.get("actor_id"), event.get("cycle"))
        if event.get("kind") == "dungeon_master_request":
            pending[key] = event["payload"]["messages"]
        elif event.get("kind") == "dungeon_master_review" and event["payload"].get("verdict") == "defeat":
            if key not in pending:
                raise ValueError(f"Missing original review request for {key}")
            reviews.append({"cycle": key[1], "actor_id": key[0], "messages": pending[key]})
    return reviews


def run(report_path, output_path, base_url, model, seed, resume=False):
    url = urlsplit(base_url)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or not url.port:
        raise ValueError("Replay is restricted to a local HTTP inference endpoint with an explicit port")
    raw = report_path.read_bytes()
    report = json.loads(raw)
    reviews = recorded_reviews(report)
    output = {"schema_version": "dm-evidence-experiment/1.1", "source_sha256": hashlib.sha256(raw).hexdigest(),
              "run_id": report.get("run_id"), "model_alias": model, "seed": seed,
              "reviews": len(reviews), "results": [], "identity_before": None, "identity_after": None}
    if resume:
        previous = json.loads(output_path.read_text(encoding="utf-8"))
        for field in ("schema_version", "source_sha256", "run_id", "model_alias", "seed", "reviews"):
            if previous.get(field) != output[field]:
                raise ValueError(f"Cannot resume: {field} differs from the original experiment")
        output = previous
    done = {(item["cycle"], item["actor_id"], item["condition"]) for item in output["results"]}
    if len(done) != len(output["results"]):
        raise ValueError("Experiment contains duplicate condition results")
    endpoint = f"http://[{url.hostname}]:{url.port}" if ":" in url.hostname else f"http://{url.hostname}:{url.port}"
    with httpx.Client(timeout=180, trust_env=False) as client:
        identity = inference_identity(client, endpoint, model)
        if resume and output.get("identity_before") != identity:
            raise ValueError("Cannot resume after an inference model or adapter change")
        output["identity_before"] = identity
        save_results(output_path, output)
        for review in reviews:
            for condition in ("original", "highlighted"):
                if (review["cycle"], review["actor_id"], condition) in done:
                    continue
                messages = review["messages"] if condition == "original" else highlight(review["messages"])
                context = json.loads(messages[-1]["content"])
                schema = DungeonMasterReview.model_json_schema()
                schema["properties"]["findings"]["maxItems"] = 2
                schema["$defs"]["Finding"]["properties"]["evidence_ids"]["maxItems"] = 2
                schema["$defs"]["Finding"]["properties"]["evidence_ids"]["items"] = {
                    "type": "string", "enum": context["citation_ids"]}
                if "configure_village" not in context.get("config", {}).get("capabilities", []):
                    schema["properties"]["village_configuration"] = {"type": "null", "default": None}
                request = {"model": model, "messages": messages, "temperature": 0.2, "seed": seed,
                           "cache_prompt": False, "stream": False, "max_tokens": 512,
                           "response_format": {"type": "json_schema", "json_schema": {
                               "name": "npcsim_dungeon_master_review", "strict": True, "schema": schema}}}
                result = {"cycle": review["cycle"], "actor_id": review["actor_id"], "condition": condition,
                          "review": None, "citations_valid": None, "error": None}
                started = time.monotonic()
                try:
                    response = client.post(base_url.rstrip("/") + "/chat/completions", json=request)
                    response.raise_for_status()
                    body = response.json()
                    parsed = DungeonMasterReview.model_validate_json(body["choices"][0]["message"]["content"])
                    result["review"] = parsed.model_dump(mode="json")
                    result["citations_valid"] = all(eid in context["citation_ids"]
                                                    for finding in parsed.findings for eid in finding.evidence_ids)
                    result["usage"] = body.get("usage")
                except (httpx.HTTPError, ValidationError, ValueError, KeyError, IndexError, TypeError) as error:
                    result["error"] = f"{type(error).__name__}: {str(error)[:300]}"
                result["elapsed_seconds"] = round(time.monotonic() - started, 3)
                output["results"].append(result)
                save_results(output_path, output)
                print(f"{len(output['results'])}/{len(reviews) * 2}: cycle={review['cycle']} "
                      f"{condition} verdict={(result['review'] or {}).get('verdict')} "
                      f"error={result['error']}", flush=True)
        output["identity_after"] = inference_identity(client, endpoint, model)
    output["identity_unchanged"] = output["identity_before"] == output["identity_after"]
    save_results(output_path, output)
    if not output["identity_unchanged"]:
        raise RuntimeError("Inference identity or adapter configuration changed during the experiment")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:9204/v1")
    parser.add_argument("--model", default="dm-qwen3-4b")
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--resume", action="store_true", help="Resume a matching, partially completed experiment")
    args = parser.parse_args()
    run(args.report, args.output, args.base_url, args.model, args.seed, args.resume)


if __name__ == "__main__":
    main()
