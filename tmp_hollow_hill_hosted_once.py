import argparse
import json
import os
import subprocess
import time
import urllib.request


SERVICES = {
    "world": (["python", "-m", "npcworld.server"], r"c:\Repos\NPCWORLD", "http://127.0.0.1:8110/v1/health"),
    "agent": (["python", "-m", "npcagent.server"], r"c:\Repos\NPCAGENT", "http://127.0.0.1:8120/v1/health"),
    "supervisor": (["python", "-m", "npcsupervisor.server"], r"c:\Repos\NPCSUPERVISOR", "http://127.0.0.1:8130/v1/health"),
}


def get(url: str, timeout: int = 60) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def post(url: str, payload: dict, timeout: int = 300) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {error.code} for {url}: {detail}") from error


def wait_health(url: str, timeout_s: int = 180) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if get(url, timeout=5).get("status") == "ready":
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise TimeoutError(f"health timeout: {url}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-actions", type=int, default=220)
    args = parser.parse_args()

    procs = []
    started = time.time()
    try:
        world_cmd, world_cwd, world_health = SERVICES["world"]
        procs.append(subprocess.Popen(world_cmd, cwd=world_cwd))

        agent_cmd, agent_cwd, agent_health = SERVICES["agent"]
        env = os.environ.copy()
        env["NPCAGENT_MODEL_BASE_URL"] = args.endpoint.rstrip("/")
        env["NPCAGENT_MODEL_ALIAS"] = args.model
        procs.append(subprocess.Popen(agent_cmd, cwd=agent_cwd, env=env))

        sup_cmd, sup_cwd, sup_health = SERVICES["supervisor"]
        procs.append(subprocess.Popen(sup_cmd, cwd=sup_cwd))

        wait_health(world_health)
        wait_health(agent_health)
        wait_health(sup_health)

        reset = post(
            "http://127.0.0.1:8130/v1/reset",
            {"strict_agency": True, "reflection_enabled": True, "scenario_id": "hollow-hill"},
            timeout=120,
        )
        post_reset_eval = get("http://127.0.0.1:8110/v1/evaluate")
        print(json.dumps({
            "reset_episode_id": reset.get("episode_id"),
            "reset_scenario_id": post_reset_eval.get("scenario_id"),
            "reset_clock": post_reset_eval.get("clock"),
        }), flush=True)

        try:
            run_timeout = max(1800, args.max_actions * 30)
            run = post(
                "http://127.0.0.1:8130/v1/run",
                {"actor_id": "Ada", "max_actions": args.max_actions},
                timeout=run_timeout,
            )
        except Exception as error:  # noqa: BLE001
            profile = {}
            state = {}
            evaluate = {}
            try:
                profile = get("http://127.0.0.1:8120/v1/profile")
            except Exception:
                pass
            try:
                state = get("http://127.0.0.1:8130/v1/state")
            except Exception:
                pass
            try:
                evaluate = get("http://127.0.0.1:8110/v1/evaluate")
            except Exception:
                pass
            compact_events = []
            for entry in (state.get("events") or [])[-6:]:
                compact_events.append({
                    "turn": entry.get("turn"),
                    "type": entry.get("type"),
                    "action": (entry.get("action") or {}).get("name"),
                    "result_code": (entry.get("result") or {}).get("code"),
                })
            print(json.dumps({
                "error": str(error),
                "agent_model_calls_tail": profile.get("model_calls", [])[-8:],
                "state_turn": state.get("turn"),
                "state_history_tail": compact_events,
                "evaluate": evaluate,
            }, indent=2), flush=True)
            raise

        evaluate = get("http://127.0.0.1:8110/v1/evaluate")
        state = get("http://127.0.0.1:8130/v1/state")

        summary = {
            "model": args.model,
            "endpoint": args.endpoint,
            "reset_episode_id": reset.get("episode_id"),
            "run_turn": run.get("turn"),
            "history_count": len(run.get("history") or []),
            "eval_complete": evaluate.get("complete"),
            "pending": evaluate.get("pending"),
            "state_turn": state.get("turn"),
            "elapsed_seconds": round(time.time() - started, 3),
        }
        print(json.dumps(summary, indent=2), flush=True)
    finally:
        for p in reversed(procs):
            if p.poll() is None:
                p.terminate()
        time.sleep(1)
        for p in reversed(procs):
            if p.poll() is None:
                p.kill()


if __name__ == "__main__":
    main()
