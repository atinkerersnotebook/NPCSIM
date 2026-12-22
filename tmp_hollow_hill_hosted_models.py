import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path


SERVICES = {
    "world": (["python", "-m", "npcworld.server"], r"c:\Repos\NPCWORLD", "http://127.0.0.1:8110/v1/health"),
    "agent": (["python", "-m", "npcagent.server"], r"c:\Repos\NPCAGENT", "http://127.0.0.1:8120/v1/health"),
    "supervisor": (["python", "-m", "npcsupervisor.server"], r"c:\Repos\NPCSUPERVISOR", "http://127.0.0.1:8130/v1/health"),
}


def get(url: str, timeout: int = 20) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def post(url: str, payload: dict, timeout: int = 300) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {error.code} for {url}: {detail}") from error


def wait_for_health(url: str, seconds: int = 180) -> None:
    deadline = time.time() + seconds
    last_error = None
    while time.time() < deadline:
        try:
            payload = get(url, timeout=5)
            if payload.get("status") == "ready":
                return
        except Exception as error:  # noqa: BLE001
            last_error = str(error)
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for health: {url}. last_error={last_error}")


def start_services(model_base_url: str, model_alias: str) -> list[subprocess.Popen]:
    processes: list[subprocess.Popen] = []

    world_cmd, world_cwd, _ = SERVICES["world"]
    processes.append(subprocess.Popen(world_cmd, cwd=world_cwd))

    agent_cmd, agent_cwd, _ = SERVICES["agent"]
    agent_env = os.environ.copy()
    agent_env["NPCAGENT_MODEL_BASE_URL"] = model_base_url
    agent_env["NPCAGENT_MODEL_ALIAS"] = model_alias
    processes.append(subprocess.Popen(agent_cmd, cwd=agent_cwd, env=agent_env))

    sup_cmd, sup_cwd, _ = SERVICES["supervisor"]
    processes.append(subprocess.Popen(sup_cmd, cwd=sup_cwd))

    return processes


def stop_services(processes: list[subprocess.Popen]) -> None:
    for proc in reversed(processes):
        if proc.poll() is None:
            proc.terminate()
    time.sleep(1)
    for proc in reversed(processes):
        if proc.poll() is None:
            proc.kill()


def run_model(model_base_url: str, model_alias: str, max_steps: int) -> dict:
    procs = start_services(model_base_url, model_alias)
    started_at = time.time()
    try:
        wait_for_health(SERVICES["world"][2])
        wait_for_health(SERVICES["agent"][2])
        wait_for_health(SERVICES["supervisor"][2])

        reset_payload = {
            "strict_agency": True,
            "reflection_enabled": True,
            "scenario_id": "hollow-hill",
        }
        reset = post("http://127.0.0.1:8130/v1/reset", reset_payload, timeout=120)

        step_count = 0
        last_step = {}
        eval_snapshot = {}
        step_failures: list[str] = []
        for _ in range(max_steps):
            try:
                last_step = post("http://127.0.0.1:8130/v1/step", {}, timeout=300)
            except RuntimeError as error:
                detail = str(error)
                step_failures.append(detail)
                if "turn_lease_busy" in detail or "HTTP 503" in detail:
                    time.sleep(0.5)
                    continue
                raise
            step_count += 1
            eval_snapshot = get("http://127.0.0.1:8110/v1/evaluate", timeout=60)
            if last_step.get("stopped") or eval_snapshot.get("complete"):
                break

        state = get("http://127.0.0.1:8130/v1/state", timeout=60)

        return {
            "model": model_alias,
            "proxy_base_url": model_base_url,
            "episode_id": state.get("episode_id"),
            "turn": state.get("turn"),
            "steps": step_count,
            "stopped": bool(last_step.get("stopped")),
            "stop_reason": last_step.get("reason"),
            "complete": bool(eval_snapshot.get("complete")),
            "pending": eval_snapshot.get("pending", []),
            "elapsed_seconds": round(time.time() - started_at, 3),
            "last_world_code": (last_step.get("world_result") or {}).get("code"),
            "step_failures": step_failures,
        }
    finally:
        stop_services(procs)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Hollow Hill against hosted models through NPCAGENT override.")
    parser.add_argument("--endpoint", required=True, help="Hosted proxy base URL, e.g. http://192.168.1.15:9901/v1")
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--max-steps", type=int, default=260)
    args = parser.parse_args()

    endpoint = args.endpoint.rstrip("/")
    results = []
    for model in args.models:
        print(json.dumps({"status": "starting", "model": model}, ensure_ascii=True), flush=True)
        result = run_model(endpoint, model, args.max_steps)
        results.append(result)
        print(json.dumps({"status": "finished", **result}, ensure_ascii=True), flush=True)

    output_dir = Path(r"c:\Repos\NPCSIM\data\run-logs")
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"hollow-hill-hosted-model-compare-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    payload = {
        "generated_at": datetime.now().isoformat(),
        "scenario": "hollow-hill",
        "endpoint": endpoint,
        "results": results,
    }
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    print("RESULT_PATH=" + str(output_path), flush=True)


if __name__ == "__main__":
    main()
