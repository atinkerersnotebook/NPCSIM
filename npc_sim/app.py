import asyncio
import json
import logging
import os
import subprocess
from ipaddress import ip_address
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx

from npc_sim.controller import Controller
from npc_sim.models import AgentProfile, AppConfig, BudgetExtension, ClockRequest, EpisodeLoadRequest, EpisodeSaveRequest, ExternalAgentConfig, NeedToggle, PlayerActionRequest, ReopenRequest, RunModeRequest, Scenario, StartRequest, VillageConfigurationRequest
from npc_sim.storage import EventStore, StoryStore, read_json, write_json
from npc_sim.report_formats import REPORT_FORMATS
from npc_sim.agents import default_profile_id, load_profiles, save_profile, slots
from npc_sim.dungeon_master import DungeonMasterConfig, load_config as load_dungeon_master
from npc_sim.interactions import ApprovalRequest, ChatRequest, DungeonAppealResponse, EditRequest
from npc_sim.local_inference import LocalInferenceManager
from npc_sim.dungeon_master_service import ManagedDungeonMaster
from npc_sim.process_utils import service_python


ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("NPCSIM_DATA", str(ROOT / "data"))).resolve()
LOGGER = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = AppConfig.model_validate(read_json(DATA / "config.json"))
    controller = Controller(ROOT, DATA, config)
    app.state.controller = controller
    app.state.local_inference_manager = LocalInferenceManager()
    app.state.agent_processes = {}
    app.state.dungeon_master_manager = ManagedDungeonMaster(ROOT)
    global _event_compaction
    _event_compaction = None
    try:
        await app.state.dungeon_master_manager.start(load_dungeon_master(DATA))
        await controller.start_worker()
        _event_compaction = asyncio.create_task(_compact_event_history(), name="event-compaction")
        yield
    finally:
        if _event_compaction:
            _event_compaction.cancel()
        try:
            await controller.shutdown()
        finally:
            try:
                await _stop_agent_processes(app.state.agent_processes)
            finally:
                try:
                    await app.state.dungeon_master_manager.stop()
                finally:
                    await app.state.local_inference_manager.stop_all()


app = FastAPI(title="NPCSIM Admin", lifespan=lifespan)
_story_backfills: dict[str, asyncio.Task[None]] = {}
_story_errors: dict[str, str] = {}
_event_compaction: asyncio.Task[None] | None = None


async def _compact_event_history() -> None:
    while True:
        controller = app.state.controller
        if controller.events and await asyncio.to_thread(controller.events.compact):
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(30)


async def _backfill_story(store: StoryStore, directory: Path) -> None:
    try:
        after = await asyncio.to_thread(store.position)
        try:
            events = EventStore(directory, store.run_id, validate=False)
        except ValueError as error:
            if "Non-contiguous event sequence" in str(error):
                raise ValueError(f"Missing narrative source event after sequence {after}") from error
            raise
        for sequence in range(after + 1, events.count + 1):
            if sequence != after + 1:
                raise ValueError(f"Missing narrative source event after sequence {after}")
            await asyncio.to_thread(store.append, await asyncio.to_thread(events.get, sequence))
            after = sequence
            if sequence % 100 == 0:
                await asyncio.sleep(0)
        _story_errors.pop(store.run_id, None)
    except Exception as error:
        LOGGER.exception("Narrative backfill failed for %s", store.run_id)
        _story_errors[store.run_id] = str(error)


def _schedule_story(store: StoryStore, directory: Path, count: int) -> bool:
    if store.position() >= count:
        return False
    task = _story_backfills.get(store.run_id)
    if task is None or task.done():
        if store.run_id not in _story_errors:
            task = asyncio.create_task(_backfill_story(store, directory))
            _story_backfills[store.run_id] = task
    return True


@app.middleware("http")
async def trusted_admin_host(request: Request, call_next: Any):
    host = request.headers.get("host", "").split(":")[0]
    allowed_hosts = {"127.0.0.1", "localhost", "testserver"}
    lan_host = os.environ.get("NPCSIM_LAN_HOST", "")
    try:
        if lan_host and ip_address(lan_host).version == 4:
            allowed_hosts.add(lan_host)
    except ValueError:
        pass
    if host not in allowed_hosts:
        return JSONResponse({"detail": "Admin API is restricted to configured hosts."}, status_code=403)
    origin = request.headers.get("origin")
    if origin and origin not in {"http://" + request.headers.get("host", ""),
                                 "http://127.0.0.1:5173", "http://localhost:5173"}:
        return JSONResponse({"detail": "Untrusted admin origin."}, status_code=403)
    return await call_next(request)


def controller(request: Request) -> Controller:
    return request.app.state.controller


@app.get("/api/health")
async def health(request: Request) -> JSONResponse:
    worker = controller(request).worker
    if worker is None or worker.done():
        return JSONResponse({"status": "error", "reason": "Simulation worker stopped"}, status_code=503)
    return JSONResponse({"status": "ok"})


@app.get("/api/state")
async def state(request: Request) -> JSONResponse:
    return JSONResponse(controller(request).status())


@app.get("/api/benchmarks/overview")
async def benchmark_overview() -> JSONResponse:
    from npc_sim.benchmark_dashboard import dashboard_overview

    try:
        return JSONResponse(await asyncio.to_thread(dashboard_overview, ROOT, DATA),
                            headers={"Cache-Control": "no-store"})
    except (OSError, ValueError) as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/town-supply")
async def town_supply(request: Request) -> JSONResponse:
    return JSONResponse(controller(request).town_supply(), headers={"Cache-Control": "no-store"})


@app.get("/api/town-supply/playback")
async def town_supply_playback(request: Request) -> dict[str, Any]:
    try:
        return {"checkpoints": await asyncio.to_thread(controller(request).town_supply_playback_checkpoints)}
    except (OSError, ValueError) as error:
        raise HTTPException(409, str(error)) from error


@app.get("/api/town-supply/playback/{sequence}")
async def town_supply_playback_snapshot(sequence: int, request: Request) -> JSONResponse:
    try:
        snapshot = await asyncio.to_thread(controller(request).town_supply_playback, sequence)
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})
    except (OSError, ValueError) as error:
        raise HTTPException(409, str(error)) from error


@app.get("/api/world/playback/{sequence}")
async def world_playback_snapshot(sequence: int, request: Request) -> JSONResponse:
    try:
        snapshot = await asyncio.to_thread(controller(request).world_playback, sequence)
        return JSONResponse(snapshot, headers={"Cache-Control": "no-store"})
    except (OSError, ValueError) as error:
        raise HTTPException(409, str(error)) from error


@app.get("/api/scenarios")
async def scenarios() -> dict[str, Any]:
    choices = [Scenario.model_validate(read_json(path)) for path in sorted((DATA / "scenarios").glob("*.json"))]
    return {"scenarios": [{"id": choice.id, "title": choice.title, "objective": choice.initial_objective or choice.objective,
                          "public_details": choice.resolved_public_details,
                          "has_private_details": choice.resolved_private_details is not None,
                          "agent_slots": [{"id": slot, "profile_id": default_profile_id(choice, slot),
                                           "start_location": next((agent.start_location or choice.start_location
                                                                   for agent in choice.agents if agent.id == slot),
                                                                  choice.start_location)}
                                          for slot in slots(choice)]}
                          for choice in choices]}


@app.get("/api/agents")
async def agents() -> dict[str, Any]:
    try:
        return {"agents": [profile.model_dump(mode="json") for profile in load_profiles(DATA).values()]}
    except ValueError as error:
        LOGGER.warning("Invalid agent configuration: %s", error)
        raise HTTPException(422, str(error)) from error

@app.get("/api/dungeon-master")
async def dungeon_master() -> dict[str, Any]:
    return load_dungeon_master(DATA).model_dump(mode="json")


@app.put("/api/dungeon-master")
async def save_dungeon_master(config: DungeonMasterConfig) -> dict[str, Any]:
    write_json(DATA / "dungeon-master.json", config.model_dump(mode="json"))
    return config.model_dump(mode="json")


@app.put("/api/agents/{agent_id}")
async def save_agent(agent_id: str, profile: AgentProfile) -> dict[str, Any]:
    if agent_id != profile.id:
        raise HTTPException(422, "Agent ID must match the profile ID.")
    if any(path.stem.casefold() == profile.id.casefold() and path.stem != profile.id
           for path in (DATA / "agents").glob("*.json")):
        raise HTTPException(409, "Agent IDs cannot differ only in letter case.")
    try:
        return save_profile(DATA, profile).model_dump(mode="json")
    except ValueError as error:
        LOGGER.warning("Invalid agent configuration: %s", error)
        raise HTTPException(422, str(error)) from error


@app.get("/api/models")
async def models(request: Request) -> dict[str, Any]:
    try:
        return {"models": await controller(request).proxy.models()}
    except Exception as error:
        LOGGER.warning("Model discovery failed: %s", controller(request).safe_error(error))
        raise HTTPException(502, controller(request).safe_error(error)) from error


@app.put("/api/config")
async def configure(config: AppConfig, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("configure", config.model_dump(mode="json"))
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


def _port_pids(port: int) -> list[int]:
    if os.name != "nt":
        raise ValueError("Local NPC service synchronization is currently supported on Windows only.")
    command = ("Get-CimInstance Win32_Process | Where-Object { "
               f"($_.CommandLine -match 'npc_sim[.]agent_service' "
               f"-or $_.CommandLine -match '(^|[\\\\/ ])(llama-server|llama)([.]exe)?([ ]|$)') "
               f"-and $_.CommandLine -match '--port {port}' "
               "} | Select-Object -ExpandProperty ProcessId -Unique")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0 and result.stderr.strip():
        raise RuntimeError(result.stderr.strip() or f"Could not inspect local port {port}.")
    pids: set[int] = set()
    for line in result.stdout.splitlines():
        if line.strip().isdigit():
            pids.add(int(line.strip()))
    return sorted(pids)


def _stop_port_processes(port: int) -> None:
    for pid in _port_pids(port):
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                                 f"Stop-Process -Id {pid} -ErrorAction Stop"],
                                capture_output=True, text=True, check=False)
        if result.returncode != 0 and "Cannot find a process" not in result.stderr:
            raise RuntimeError(result.stderr.strip() or f"Could not stop PID {pid}.")


async def _wait_for_port_free(port: int, timeout: float = 5) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if not _port_pids(port):
            return
        await asyncio.sleep(0.1)
    raise RuntimeError(f"Existing listener on port {port} did not stop.")


async def _wait_for_actor(port: int, actor_id: str, timeout: float = 10) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            async with httpx.AsyncClient(timeout=0.5) as client:
                response = await client.get(f"http://127.0.0.1:{port}/health")
                if response.is_success and response.json().get("actor_id") == actor_id:
                    return
        except (httpx.RequestError, ValueError):
            pass
        await asyncio.sleep(0.1)
    raise RuntimeError(f"NPC service on port {port} did not become ready for {actor_id}.")


async def _stop_agent_processes(processes: dict[str, subprocess.Popen[bytes]]) -> None:
    for actor_id, process in list(processes.items()):
        del processes[actor_id]
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(asyncio.to_thread(process.wait), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
                await asyncio.to_thread(process.wait)


@app.post("/api/agent-services/sync")
async def sync_agent_services(request: Request) -> dict[str, Any]:
    simulator = controller(request)
    if not simulator.run:
        raise HTTPException(409, "Start or load a scenario before synchronizing NPC services.")
    if simulator.run["status"] not in {"ready", "paused"} and simulator.run["status"] not in {
            "succeeded", "failed", "blocked", "cancelled", "budget_exceeded", "error"}:
        raise HTTPException(409, "Pause the episode before changing NPC services.")
    actor_ids = list((simulator.status().get("world") or {}).get("actors") or {})
    if not actor_ids:
        raise HTTPException(409, "The active scenario has no actors.")
    scenario_path = Path(simulator.events.directory) / "scenario.json" if simulator.events else None
    scenario = Scenario.model_validate(read_json(scenario_path)) if scenario_path and scenario_path.exists() else None
    selected = ([scenario.mystery.detective_id] if scenario and scenario.mystery else actor_ids[:3])
    ports = [9101, 9102, 9103]
    config = simulator.config.model_copy(deep=True)
    config.external_agents = {}
    inference_configs = {}
    default_external = next(iter(simulator.config.external_agents.values()), None)
    for index, (actor_id, port) in enumerate(zip(selected, ports)):
        existing = simulator.config.external_agents.get(actor_id)
        template = existing or default_external
        inference = simulator.config.local_inference
        if template and template.local_inference is not None:
            inference = inference.model_copy(update={
                field: getattr(template.local_inference, field)
                for field in template.local_inference.model_fields_set
            })
        llm = (template.llm if template else simulator.config.proxy).model_copy(deep=True)
        if inference.enabled:
            inference_port = inference.port_start + index
            inference_url = f"http://127.0.0.1:{inference_port}/v1"
            llm = llm.model_copy(update={
                "base_url": inference_url,
                "model": inference.model_alias,
                "decision_model": inference.model_alias,
            })
            inference_configs[actor_id] = (inference.for_scenario(simulator.run["scenario_id"]), inference_port)
        config.external_agents[actor_id] = ExternalAgentConfig(
            service_url=f"http://127.0.0.1:{port}",
            service_token_environment=(
                template.service_token_environment if template else None),
            llm=llm,
            local_inference=inference if inference.enabled else None,
            health_timeout_seconds=template.health_timeout_seconds if template else 5,
            lease_timeout_seconds=template.lease_timeout_seconds if template else 30,
            max_model_retries=template.max_model_retries if template else 1,
        )

    replacing = False
    try:
        selected_ports = ports[:len(selected)]
        for actor_id in selected:
            inference = inference_configs.get(actor_id)
            if inference:
                LocalInferenceManager.command(inference[0], inference[1])
        replacing = True
        managed_ports = ports + [entry[1] for entry in inference_configs.values()]
        for port in managed_ports:
            _stop_port_processes(port)
        for port in managed_ports:
            await _wait_for_port_free(port)
        await _stop_agent_processes(request.app.state.agent_processes)
        await request.app.state.local_inference_manager.stop_all()
        python = service_python(ROOT)
        creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0
        for actor_id, port in zip(selected, selected_ports):
            inference = inference_configs.get(actor_id)
            if inference:
                await request.app.state.local_inference_manager.start(
                    actor_id, inference[0], inference[1])
            agent_config = config.external_agents[actor_id]
            model = agent_config.llm.model_for("decision") or config.proxy.model or "text-helper"
            scope_args = (["--scenario", simulator.run["scenario_id"]]
                          if agent_config.local_inference and agent_config.local_inference.scenario_lora_paths else [])
            thinking_args = []
            if agent_config.llm.enable_thinking is not None:
                thinking_args = [
                    "--enable-thinking" if agent_config.llm.enable_thinking
                    else "--no-enable-thinking",
                ]
            process = subprocess.Popen([
                python, "-m", "npc_sim.agent_service", "--actor", actor_id,
                "--port", str(port), "--llm-url", agent_config.llm.base_url,
                "--model", model, *thinking_args, *scope_args,
            ], cwd=ROOT, creationflags=creation_flags,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            request.app.state.agent_processes[actor_id] = process
            await _wait_for_actor(port, actor_id)
        await simulator.command("configure", config.model_dump(mode="json"))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        if replacing:
            await _stop_agent_processes(request.app.state.agent_processes)
            await request.app.state.local_inference_manager.stop_all()
        LOGGER.exception("Local NPC services could not be synchronized")
        raise HTTPException(500, f"NPC service synchronization failed: {error}") from error
    return {
        "services": [
            {
                "actor_id": actor_id,
                "port": port,
                "inference_port": inference_configs[actor_id][1]
                if actor_id in inference_configs else None,
                "model": config.external_agents[actor_id].llm.model_for("decision"),
            }
            for actor_id, port in zip(selected, selected_ports)
        ],
        "in_process_actors": [actor_id for actor_id in actor_ids if actor_id not in selected],
        "state": simulator.status(),
    }


@app.post("/api/control/{command}")
async def control(command: str, body: StartRequest, request: Request) -> dict[str, Any]:
    if command not in {"start", "reset", "step", "run", "pause", "resume", "cancel", "assess"}:
        raise HTTPException(404, "Unknown control")
    try:
        return await controller(request).command(command, body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.post("/api/budget/extend")
async def extend_budget(body: BudgetExtension, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("extend_budget", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.post("/api/adventure/reopen")
async def reopen(body: ReopenRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("reopen", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.post("/api/adventure/run-mode")
async def run_mode(body: RunModeRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("run_mode", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.post("/api/adventure/action")
async def player_action(body: PlayerActionRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("player_action", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        LOGGER.exception("Player action failed")
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.post("/api/village/configure")
async def village_configuration(body: VillageConfigurationRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("configure_village", body.model_dump(mode="json", exclude_none=True))
    except ValueError as error:
        LOGGER.warning("Village configuration rejected: %s", error)
        raise HTTPException(409, str(error)) from error


@app.put("/api/actors/{actor_id}/needs/{need}")
async def need_toggle(actor_id: str, need: str, body: NeedToggle, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("need", {
            "actor_id": actor_id, "need": need, "enabled": body.enabled})
    except ValueError as error:
        raise HTTPException(409, str(error)) from error

@app.post("/api/interactions/{operation}")
async def interact(operation: str, body: ChatRequest | EditRequest | ApprovalRequest | DungeonAppealResponse, request: Request) -> dict[str, Any]:
    commands = {"chat": ("npc_chat", ChatRequest), "propose": ("propose_edit", EditRequest),
                "approve": ("approve_edit", ApprovalRequest),
                "appeal-response": ("respond_dungeon_appeal", DungeonAppealResponse)}
    if operation not in commands:
        raise HTTPException(404, "Unknown interaction.")
    command, expected = commands[operation]
    if not isinstance(body, expected):
        raise HTTPException(422, "Interaction payload does not match the operation.")
    try:
        return await controller(request).command(command, body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        LOGGER.exception("Operator interaction failed")
        raise HTTPException(502, controller(request).safe_error(error)) from error


@app.put("/api/clock")
async def clock_settings(body: ClockRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("clock", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


def live_event(event: dict[str, Any]) -> dict[str, Any]:
    if event["kind"] not in {"proxy_request", "dungeon_master_request", "assessment_request"}:
        return event
    payload = {key: value for key, value in event["payload"].items() if key != "messages"}
    return {**event, "payload": {**payload, "technical_payload_omitted": True}}


@app.get("/api/events")
async def events(request: Request, after: int = 0, compact: bool = False, limit: int | None = None):
    active = controller(request)
    if limit is not None:
        if not 1 <= limit <= 500:
            raise HTTPException(422, "Invalid event page size")
    if not active.events:
        recorded = []
    elif not isinstance(active.events, EventStore):
        recorded = active.events.events
        recorded = (recorded[after:after + limit] if after > 0 else recorded[-limit:]) if limit else recorded[max(0, after):]
    elif limit:
        if after > 0:
            recorded = active.events.page(after, limit)
        else:
            recorded = active.events.page(max(0, active.events.count - limit), limit)
    else:
        recorded = active.events.page(max(0, after), active.events.count - max(0, after))
    payload = {"run_id": active.run["id"] if active.run else None,
               "events": [live_event(event) for event in recorded] if compact else recorded}
    return await asyncio.to_thread(JSONResponse, payload)


@app.get("/api/events/{sequence}")
async def event_detail(sequence: int, run_id: str, request: Request):
    active = controller(request)
    if not active.run or active.run["id"] != run_id:
        raise HTTPException(409, "The adventure changed. Refresh before inspecting an event.")
    count = active.events.count if isinstance(active.events, EventStore) else len(active.events.events)
    if not active.events or not 1 <= sequence <= count:
        raise HTTPException(404, "Unknown event sequence")
    return JSONResponse(active.events.get(sequence) if isinstance(active.events, EventStore)
                        else active.events.events[sequence - 1])


@app.get("/api/stream")
async def stream(request: Request, run_id: str = "", after: int = 0, compact: bool = False):
    active = controller(request)
    last_id = request.headers.get("last-event-id", f"{run_id}:{max(0, after)}" if run_id else "")

    async def generate():
        run_id, sequence = "", 0
        previous_snapshot = ""
        if ":" in last_id:
            run_id, raw_sequence = last_id.rsplit(":", 1)
            if raw_sequence.isdigit():
                sequence = int(raw_sequence)
        while not await request.is_disconnected():
            current = active.run["id"] if active.run else ""
            if current != run_id:
                run_id, sequence = current, 0
                previous_snapshot = ""
            snapshot = json.dumps(active.status())
            if snapshot != previous_snapshot:
                previous_snapshot = snapshot
                yield f"event: snapshot\ndata: {snapshot}\n\n"
            if active.events:
                page = (active.events.page(sequence, active.events.count - sequence)
                        if hasattr(active.events, "page") else list(active.events.events)[sequence:])
                for index, event in enumerate(page):
                    sequence = event["sequence"]
                    yield f"id: {event['id']}\nevent: run-event\ndata: {json.dumps(live_event(event) if compact else event)}\n\n"
                    if index % 20 == 19:
                        await asyncio.sleep(0)
                        if await request.is_disconnected():
                            return
            yield ": heartbeat\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/transcript")
async def transcript(request: Request):
    active = controller(request)
    return JSONResponse({
        "schema_version": "1.0", "run": active.public_value(active.run),
        "events": list(active.events.events) if active.events else [],
    }, headers={"Content-Disposition": 'attachment; filename="npc-transcript.json"'})


@app.get("/api/history")
async def history(request: Request) -> dict[str, Any]:
    project = controller(request).public_value
    runs = [project(read_json(path))
            for path in DATA.glob("runs/*/run.json")]
    return {"runs": sorted(runs, key=lambda run: run["created_at"], reverse=True)}


@app.get("/api/story/{run_id}")
async def recorded_story(run_id: str, request: Request, day: int | None = None,
                         actor: str | None = None, after: int = 0, limit: int = 100,
                         format: str = "narrative") -> dict[str, Any]:
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        raise HTTPException(400, "Invalid run ID")
    if limit < 1 or limit > 100 or after < 0 or (day is not None and day < 1):
        raise HTTPException(422, "Invalid narrative page")
    directory = DATA / "runs" / run_id
    if not (directory / "run.json").exists():
        raise HTTPException(404, "Run not found")
    run = await asyncio.to_thread(read_json, directory / "run.json")
    if actor is not None and actor not in (run.get("agents") or {run["actor_id"]: {}}):
        raise HTTPException(422, "Unknown story actor")
    store = StoryStore(
        directory, run_id, team=bool(run.get("agents")),
        actor_names={actor: profile["name"]
                     for actor, profile in run.get("agent_profiles", {}).items()})
    active = controller(request)
    count = (active.events.count if active.run and active.run["id"] == run_id and active.events
             else EventStore(directory, run_id).count)
    backfilling = _schedule_story(store, directory, count)
    if format not in REPORT_FORMATS:
        raise HTTPException(422, "Unknown report format")
    page = await asyncio.to_thread(store.page, day=day, actor=actor, after=after, limit=limit,
                                   report_format=format)
    return {**page, "backfilling": backfilling, "total_events": count,
            "error": _story_errors.get(run_id)}


@app.get("/api/saves")
async def episode_saves() -> dict[str, Any]:
    from npc_sim.episode_saves import list_saves
    try:
        return {"saves": await asyncio.to_thread(list_saves, DATA)}
    except (ValueError, OSError) as error:
        LOGGER.exception("Saved episodes could not be listed")
        raise HTTPException(409, str(error)) from error


@app.post("/api/saves")
async def save_episode(body: EpisodeSaveRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("save_episode", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.post("/api/saves/load")
async def load_episode(body: EpisodeLoadRequest, request: Request) -> dict[str, Any]:
    try:
        return await controller(request).command("load_episode", body.model_dump())
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    except Exception as error:
        raise HTTPException(500, controller(request).safe_error(error)) from error


@app.get("/api/history/{run_id}")
async def historical_run(run_id: str):
    if len(run_id) != 32 or any(char not in "0123456789abcdef" for char in run_id):
        raise HTTPException(400, "Invalid run ID")
    directory = DATA / "runs" / run_id
    if not (directory / "run.json").exists():
        raise HTTPException(404, "Run not found")
    return {"run": read_json(directory / "run.json"),
            "events": [read_json(path) for path in sorted((directory / "events").glob("*.json"))]}


DIST = ROOT / "ui" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/")
async def dashboard():
    if not (DIST / "index.html").exists():
        raise HTTPException(503, "Build the TypeScript UI: cd ui; npm install; npm run build")
    return FileResponse(DIST / "index.html")
