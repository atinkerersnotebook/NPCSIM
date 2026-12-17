import asyncio
import copy
import hashlib
import json
import logging
import math
import re
import shutil
import time
from collections import Counter
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from typing import Any, Awaitable, Literal, TypeVar
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from jsonschema import ValidationError as SchemaError, validate
from pydantic import ValidationError

from npc_sim.contracts import action_result, goal_result, observation
from npc_sim.mcp_client import WorldClient
from npc_sim.models import AgencyChoice, AgencyConfig, AppConfig, BudgetExtension, Budgets, ClockMode, ClockRequest, CognitiveCheckpoint, Decision, DecisionMode, DecisionPolicy, DependencyStep, EpisodeLoadRequest, EpisodeSave, EpisodeSaveRequest, PlayerActionRequest, ReopenRequest, RunModeRequest, Scenario, SkillMode, TurnLeaseResult, TurnMode, VillagePlanStep, WorldState
from npc_sim import agency
from npc_sim.proxy import EmptyModelResponse, Proxy
from npc_sim.prompt_context import REVIEW_EVENTS, memory_context, public_proxy_messages
from npc_sim.storage import EventStore, StoryStore, read_json, write_json
from npc_sim.world_storage import WorldStorage, read_world_state
from npc_sim.assessment import CompletionAnalysis, grade, load_memory, record_feedback, remove_feedback
from npc_sim.story import build_narrative
from npc_sim.agents import assign_profiles, load_profiles, profile_context
from npc_sim.dungeon_master import DungeonMasterConfig, DungeonMasterReview, load_config as load_dungeon_master, validate_review
from npc_sim.agent_executors import AgentExecutor, ExternalAgentExecutor, InProcessAgentExecutor, create_turn_lease
from npc_sim.dungeon_master_service import DungeonMasterClient
from npc_sim import skill_memory as learned_skills


LOGGER = logging.getLogger(__name__)
TERMINAL = {"succeeded", "blocked", "stalled", "budget_exceeded", "cancelled", "error"}
ProxyResult = TypeVar("ProxyResult")


class LLMUnavailable(RuntimeError):
    def __init__(self, message: str, phase: Literal["decision", "dungeon_master"]):
        super().__init__(message)
        self.phase = phase


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Controller:
    def __init__(self, root: Path, data: Path, config: AppConfig):
        self.root, self.data, self.config = root, data, config
        self.proxy = Proxy(config.proxy)
        self.world: WorldClient | None = None
        self.run: dict[str, Any] | None = None
        self.observation: dict[str, Any] | None = None
        self.memory: dict[str, Any] = {"schema_version": "1.0", "recent": [], "discoveries": [], "plan": [], "subgoal": ""}
        self.events: EventStore | None = None
        self.story: StoryStore | None = None
        self.queue: asyncio.Queue[tuple[str, dict[str, Any], asyncio.Future[Any]]] = asyncio.Queue()
        self.worker: asyncio.Task[None] | None = None
        self._llm_retry_at: float | None = None
        self._llm_retry_delay = 2.0
        self.started_clock: float | None = None
        self.patterns: list[str] = []
        self.replan_count = 0
        self.in_flight = False
        self.wait_until: float | None = None
        self.wait_revision: str | None = None
        self.agents: dict[str, dict[str, Any]] = {}
        self._snapshot_key: tuple[Path, int, int] | None = None
        self._world_snapshot: dict[str, Any] | None = None
        self._supply_key: tuple[Any, ...] | None = None
        self._supply_snapshot: dict[str, Any] | None = None
        self._external_acknowledgements: set[asyncio.Task[None]] = set()

    def _save_agent(self) -> None:
        if self.run and self.agents:
            self.agents[self.run["actor_id"]].update(
                memory=self.memory, observation=self.observation, patterns=self.patterns,
                replan_count=self.replan_count, wait_until=self.wait_until,
                wait_revision=self.wait_revision, goal=self.run["goal"])

    async def _select_turn(self, forced_actor_id: str | None = None) -> bool:
        if not self.agents or not self.run or not self.world:
            return True
        self._save_agent()
        ids = list(self.agents)
        scheduler = self.world.manifest.get("village_scheduler") if self.run["status"] != "ready" else None
        retry_actor = self.run.pop("pending_actor_id", None) or self.run.pop("pending_budget_actor", None)
        if forced_actor_id is not None:
            if forced_actor_id not in self.agents:
                raise ValueError("Round contains an unknown actor")
            index = ids.index(forced_actor_id)
        elif retry_actor:
            index = ids.index(retry_actor)
        elif scheduler:
            stop = self.run.get("village_stop_minute")
            chosen = await self.world.call(scheduler, {} if stop is None else {"stop_at_minute": stop})
            actor_id = chosen.get("actor_id")
            if actor_id is None and stop is not None and chosen.get("minute") == stop:
                self.observation = observation(await self.world.operation("observe", {}), self.world.session_id)
                self.emit("observation", self.observation)
                self.run.pop("village_stop_minute")
                self.run.update(status="paused", reason="Reached midnight (00:00). Continue when ready.")
                self._pause_budget()
                self.emit("control", {"command": "pause", "source": "midnight",
                                      "reason": self.run["reason"]})
                return False
            if actor_id not in self.agents:
                raise ValueError("Village scheduler returned an unknown actor")
            index = ids.index(actor_id)
        else:
            index = self.run.get("next_agent_index", 0) % len(ids)
        for offset in range(len(ids)):
            candidate = (index + offset) % len(ids)
            saved = self.agents[ids[candidate]]
            if (self.run["goal"]["type"] == "all_actors_at_exit_location"
                    and (saved.get("observation") or {}).get("self", {}).get("location_id") == self.run["exit_location"]):
                continue
            index = candidate
            break
        actor_id = ids[index]
        saved = self.agents[actor_id]
        observed = observation(await self.world.select_actor(actor_id), saved["session_id"])
        if self.run["goal"]["type"] == "tic_tac_toe_completed":
            next_player = (observed.get("tic_tac_toe") or {}).get("next_player")
            if next_player in self.agents and next_player != actor_id:
                actor_id = next_player
                index = ids.index(actor_id)
                saved = self.agents[actor_id]
                observed = observation(await self.world.select_actor(actor_id), saved["session_id"])
        self.run.update(actor_id=actor_id, session_id=saved["session_id"],
                        goal=saved["goal"], next_agent_index=(index + 1) % len(ids))
        self.memory, self.observation = saved["memory"], observed
        self.patterns, self.replan_count = saved["patterns"], saved["replan_count"]
        self.wait_until, self.wait_revision = saved["wait_until"], saved["wait_revision"]
        return True

    @property
    def budgets(self) -> Budgets:
        return Budgets.model_validate(self.run["config"]["budgets"]) if self.run else self.config.budgets

    @property
    def run_until_complete(self) -> bool:
        return bool(self.run and self.run.get("run_until_complete", False))

    def task_model(self, task: Literal["text_generation", "decision", "reasoning", "evaluation"]) -> str | None:
        if self.run:
            try:
                proxy = AppConfig.model_validate(self.run["config"]).proxy
            except (KeyError, ValidationError):
                proxy = self.config.proxy
        else:
            proxy = self.config.proxy
        return proxy.model_for(task)

    def agent_executor(self, actor_id: str) -> AgentExecutor:
        external = self.config.external_agents.get(actor_id)
        if external is not None:
            return ExternalAgentExecutor(external)
        return InProcessAgentExecutor(self.proxy)

    def dungeon_master_client(self) -> DungeonMasterClient | None:
        config = (DungeonMasterConfig.model_validate(self.run["dungeon_master"]["config"])
                  if self.run and self.run.get("dungeon_master") else load_dungeon_master(self.data))
        return DungeonMasterClient(config.agent) if config.agent else None

    async def require_task_model(self, task: Literal["text_generation", "decision", "reasoning", "evaluation"]) -> str:
        selected = self.task_model(task)
        if selected:
            return selected
        models = await self._call_proxy(self.proxy.models())
        if len(models) != 1:
            raise ValueError("Multiple models are available. Select models for each task in Admin view before running.")
        return models[0]

    def _arm_cycle_boundary(self) -> None:
        if (self.run_until_complete and self.run and self.world
                and self.world.manifest.get("village_scheduler")
                and "village_stop_minute" not in self.run):
            self.run["village_stop_minute"] = (self.run["village_minute"] // 1440 + 1) * 1440

    def _normalize_decision(self, decision: Decision) -> tuple[Decision, bool]:
        if (decision.action_id == "village_plan_supplies"
                and {"product", "quantity", "deadline", "required_fresh_until"} <= decision.arguments.keys()
                and any(action["id"] == "village_propose_order" for action in self.observation.get("actions", []))):
            return decision.model_copy(update={"action_id": "village_propose_order"}, deep=True), True
        return decision, False

    def _safe_invalid_action_fallback(self) -> Decision | None:
        preferred = ("wait_until_next_relevant_event", "village_wait", "village_observe", "look")
        for action_id in preferred:
            descriptor = next((item for item in self.observation.get("actions", [])
                               if item.get("id") == action_id and item.get("availability") != "blocked"), None)
            if descriptor is None:
                continue
            try:
                validate({}, descriptor["arguments_schema"])
            except (SchemaError, ValidationError):
                continue
            return Decision(
                action_id=action_id, arguments={},
                justification=f"Use the advertised {action_id} action after an invalid model action ID.",
                expected_outcome="Preserve progress without executing an unadvertised action.",
                subgoal="Recover from an invalid action ID",
            )
        return None

    def _continuous_clock(self) -> bool:
        clock = self.observation.get("clock") if self.observation else None
        return clock is not None and clock.get("mode", "continuous") == "continuous"

    def _write_clock(self, running: bool, rate: float | None = None, mode: ClockMode | None = None) -> bool:
        if not self.world or not self.run:
            return False
        snapshot = self.status()["world"]
        if snapshot is None or snapshot["clock"] is None:
            return False
        write_json(self.world.state_path.parent / "clock-command.json", {
            "id": uuid4().hex, "world_id": self.world.world_id,
            "running": running, "rate": rate if rate is not None else snapshot["clock"]["rate"],
            "mode": mode if mode is not None else snapshot["clock"]["mode"]})
        return True

    async def _set_clock(self, running: bool, rate: float | None = None, mode: ClockMode | None = None) -> None:
        if self._write_clock(running, rate, mode) and self.world:
            self.observation = observation(await self.world.operation("observe", {}), self.world.session_id)
            if self.wait_until is not None:
                self.wait_revision = self.observation["observation_revision"]

    def _pause_budget(self) -> None:
        if self.run and self.started_clock is not None:
            self.run["elapsed_seconds"] = time.monotonic() - self.started_clock
            self.started_clock = None

    async def start_worker(self) -> None:
        self._restore_history()
        if self.story and self.events and self.story.position() < self.events.count:
            from npc_sim.app import _schedule_story
            _schedule_story(self.story, self.events.directory, self.events.count)
        self.worker = asyncio.create_task(self._worker(), name="npc-loop")
        if self.run and self.run["status"] == "paused" and self.run.get("safe_checkpoint"):
            try:
                await self.command("restore_saved_episode")
            except Exception as error:
                LOGGER.exception("Saved paused episode could not reconnect")
                self.run.update(status="error", reason=f"Saved episode could not reconnect: {self.safe_error(error)}")
                self.run["completion_analysis"] = CompletionAnalysis(
                    status="error", error=self.run["reason"]).model_dump(mode="json")
                self.checkpoint()

    def _restore_history(self) -> None:
        paths = sorted((self.data / "runs").glob("*/run.json"), key=lambda path: path.stat().st_mtime)
        if not paths:
            return
        self.run = read_json(paths[-1])
        if not isinstance(self.run, dict):
            raise ValueError("Invalid saved run document.")
        if self.run.get("schema_version") != "1.0":
            raise ValueError("Unsupported saved run schema")
        frozen = AppConfig.model_validate(self.run["config"])
        self.proxy = Proxy(frozen.proxy)
        self.events = EventStore(paths[-1].parent, self.run["id"])
        self.story = StoryStore(
            paths[-1].parent, self.run["id"], team=bool(self.run.get("agents")),
            actor_names={actor: profile["name"]
                         for actor, profile in self.run.get("agent_profiles", {}).items()})
        self.memory = read_json(paths[-1].parent / "npc-memory.json")
        self.agents = self.run.get("agents", {})
        self.observation = self.run.get("observation")
        saved = self.agents.get(self.run["actor_id"]) or self.run.get("turn_state")
        if saved:
            self.patterns, self.replan_count = saved["patterns"], saved["replan_count"]
            self.wait_until, self.wait_revision = saved["wait_until"], saved["wait_revision"]
        safely_paused = self.run["status"] == "paused" and self.run.get("safe_checkpoint")
        if self.run["status"] not in TERMINAL and not safely_paused:
            self.run["status"] = "error"
            self.run["reason"] = "Interrupted by process restart; inspect saved requests before starting a fresh episode."
            self.emit("interrupted", {"reason": self.run["reason"]})
            self._summary()
        if self.run["status"] in TERMINAL and (
                not self.run.get("completion_analysis") or self.run["completion_analysis"]["status"] in {"pending", "running"}):
            self.run["completion_analysis"] = CompletionAnalysis().model_dump(mode="json")
            self.run["successful"] = None
        self.checkpoint()

    async def shutdown(self, *, preserve_paused: bool = False) -> None:
        if self.worker:
            await self.command("shutdown", {"preserve_paused": preserve_paused})
            await self.worker

    async def command(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        future = asyncio.get_running_loop().create_future()
        await self.queue.put((name, arguments or {}, future))
        return await asyncio.shield(future)

    async def _worker(self) -> None:
        while True:
            if self.run and self.run["status"] in TERMINAL and self.run.get("completion_analysis", {}).get("status") == "pending":
                await self.assess_completion()
            automatic = self.run is not None and self.run["status"] == "running"
            retrying = self._llm_retry_at is not None and self.run is not None and self.run["status"] == "paused"
            try:
                if automatic:
                    item = await asyncio.wait_for(self.queue.get(), timeout=0.05)
                elif retrying and self._llm_retry_at is not None:
                    item = await asyncio.wait_for(self.queue.get(), timeout=max(0, self._llm_retry_at - time.monotonic()))
                else:
                    item = await self.queue.get()
            except asyncio.TimeoutError:
                if automatic:
                    try:
                        await self.cycle()
                    except Exception as error:
                        LOGGER.exception("Simulation worker cycle failed outside action handling")
                        if self.run:
                            self.finish("error", self.safe_error(error))
                        else:
                            raise
                else:
                    try:
                        await self._retry_llm()
                    except Exception as error:
                        LOGGER.exception("Simulation worker reconnect failed")
                        if self.run:
                            self.finish("error", self.safe_error(error))
                        else:
                            raise
                continue
            name, arguments, future = item
            self._llm_retry_at = None
            if name in {"run", "resume", "start", "reset"}:
                self._llm_retry_delay = 2.0
            previous_run_id = self.run["id"] if self.run else None
            try:
                if name == "shutdown":
                    if (self.run and self.run["status"] not in TERMINAL
                            and not ((arguments.get("preserve_paused") or self.run.get("safe_checkpoint"))
                                     and self.run["status"] == "paused")):
                        self.finish("cancelled", "Simulator shut down.")
                        await self.assess_completion()
                    if self.world:
                        await self.world.close()
                    future.set_result(None)
                    return
                result = await self._command(name, arguments)
                if self.run and self.run["status"] in TERMINAL and self.run.get("completion_analysis", {}).get("status") == "pending":
                    await self.assess_completion()
                    result = self.status()
                future.set_result(result)
            except Exception as error:
                LOGGER.exception("Control operation %s failed", name)
                if self.run and name in {"start", "reset"} and self.run["id"] != previous_run_id:
                    self.finish("error", self.safe_error(error))
                future.set_exception(error)

    async def _command(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name in {"npc_chat", "propose_edit", "approve_edit", "respond_dungeon_appeal"}:
            from npc_sim.interactions import handle
            await handle(self, name, args)
        elif name == "player_action":
            await self.player_action(PlayerActionRequest.model_validate(args))
        elif name in {"start", "reset"}:
            scenario_id = args.get("scenario_id")
            if name == "reset" and scenario_id is None and self.run:
                scenario_id = self.run["scenario_id"]
            assignments = args.get("agent_assignments")
            skill_mode = args.get("skill_mode")
            turn_mode = args.get("turn_mode")
            if (name == "reset" and assignments is None and self.run
                    and scenario_id == self.run["scenario_id"]):
                assignments = self.run.get("agent_assignments")
            if (name == "reset" and skill_mode is None and self.run
                    and scenario_id == self.run["scenario_id"]):
                skill_mode = self.run.get("skill_mode")
            turn_mode = turn_mode or "shared_round"
            decision_mode = args.get("decision_mode", self.run.get("decision_mode", "hybrid")
                                       if name == "reset" and self.run else "hybrid")
            decision_policy = args.get("decision_policy", self.run.get("decision_policy", "directed")
                                       if name == "reset" and self.run else "directed")
            agency_config = args.get("agency", self.run.get("agency") if name == "reset" and self.run else None)
            decision_seed = args.get("decision_seed")
            if decision_seed is None and name == "reset" and self.run:
                decision_seed = self.run.get("decision_seed")
            await self.new_run(args.get("objective"), scenario_id, assignments, skill_mode, turn_mode,
                               args.get("generation_save_id"), args.get("player_controlled", False),
                               decision_mode, decision_seed, decision_policy, agency_config)
        elif name == "assess":
            if not self.run or self.run["status"] not in TERMINAL:
                raise ValueError("End the attempt before assessing its completed story.")
            await self.assess_completion()
        elif name == "extend_budget":
            await self.extend_budget(BudgetExtension.model_validate(args))
        elif name == "run_mode":
            await self.set_run_mode(RunModeRequest.model_validate(args))
        elif name == "restore_saved_episode":
            if not self.run or self.run["status"] != "paused" or not self.run.get("safe_checkpoint"):
                raise ValueError("This episode has no saved safe checkpoint.")
            await self._connect_saved_world(require_frozen=True)
        elif name == "save_episode":
            saved = await self.save_episode(EpisodeSaveRequest.model_validate(args))
            return {"save": saved, "state": self.status()}
        elif name == "load_episode":
            await self.load_episode(EpisodeLoadRequest.model_validate(args))
        elif name == "reopen":
            await self.reopen(ReopenRequest.model_validate(args))
        elif name == "configure":
            if self.run and self.run["status"] not in TERMINAL | {"ready", "paused"}:
                raise ValueError("Pause the episode before changing proxy configuration.")
            config = AppConfig.model_validate(args)
            if config.world != self.config.world:
                raise ValueError("Change world transport/scenario in data/config.json and restart.")
            write_json(self.data / "config.json", config.model_dump(mode="json"))
            self.config, self.proxy = config, Proxy(config.proxy)
            if self.run:
                episode_budgets = self.run["config"]["budgets"]
                self.run["config"] = config.model_dump(mode="json")
                frozen_path = self.events.directory / "scenario.json"
                scenario_budgets = read_json(frozen_path).get("budgets") if frozen_path.exists() else None
                if scenario_budgets is not None or self.run["scenario_id"] == "bread-bakery":
                    self.run["config"]["budgets"] = episode_budgets
                self.run["config"]["world"]["scenario"] = self.run["scenario_id"]
                self.run["model"] = config.proxy.model_for("decision")
                self.emit("configuration", {"config": config.model_dump(mode="json")})
                self.checkpoint()
        elif name == "clock":
            if not self.world or not self.run or self.run["status"] in TERMINAL:
                raise ValueError("Start an active timed episode before changing its clock.")
            if self.config.world.command or self.world.manifest.get("admin_inspection") != "local_json":
                raise ValueError("Clock controls require the built-in local world adapter.")
            request = ClockRequest.model_validate(args)
            snapshot = self.status()["world"]
            if snapshot is None or snapshot["clock"] is None:
                raise ValueError("This scenario does not have a real-time clock.")
            mode = request.mode or snapshot["clock"]["mode"]
            running = self.run["status"] == "running" and (mode == "continuous" or self.wait_until is not None)
            await self._set_clock(running, request.rate, mode)
            self.emit("clock_rate", request.model_dump())
            self.checkpoint()
        elif name == "need":
            if not self.world or not self.run or self.run["status"] in TERMINAL:
                raise ValueError("Start an active episode before changing needs.")
            if self.world.manifest.get("admin_inspection") != "local_json" or self.config.world.command:
                raise ValueError("This world requires its own compatible privileged admin adapter.")
            snapshot = self.status()["world"]
            if snapshot is None or args["actor_id"] not in snapshot["actors"]:
                raise ValueError("Unknown actor")
            if args["need"] not in snapshot["actors"][args["actor_id"]]["needs"]:
                raise ValueError("Unknown need")
            write_json(self.world.state_path.parent / "needs-command.json", {
                "schema_version": "1.0", "id": uuid4().hex, "world_id": self.world.world_id,
                "actor_id": args["actor_id"], "need": args["need"], "enabled": args["enabled"],
            })
            self.observation = observation(await self.world.operation("observe", {}), self.world.session_id)
            self.emit("need_toggle", args)
            self.emit("observation", self.observation)
            self.checkpoint()
        elif name == "configure_village":
            if not self.run or not self.world or args["run_id"] != self.run["id"]:
                raise ValueError("Village configuration must reference the connected current adventure")
            if self.run["status"] == "running":
                raise ValueError("Pause before changing village configuration")
            tool = self.world.manifest.get("village_configuration")
            if not tool:
                raise ValueError("This world does not support village configuration")
            result = await self.world.call(tool, {
                "request_id": args["request_id"], "expected_revision": args["expected_revision"],
                "configuration": args["configuration"],
            })
            self.observation = observation(await self.world.operation("observe", {}), self.world.session_id)
            self.emit("village_configuration", result)
            self.emit("observation", self.observation)
            self.checkpoint()
        else:
            if not self.run or self.run["status"] in TERMINAL or not self.world:
                raise ValueError("Start a new episode first.")
            if name in {"run", "resume"}:
                if self.run["status"] == "running":
                    raise ValueError("The episode is already running.")
                self._arm_cycle_boundary()
                self.run.pop("safe_checkpoint", None)
                self.run.pop("snapshot_questions", None)
                self._activate_clock()
                self.run["status"] = "running"
                self.run["reason"] = ""
                self.checkpoint()
                await self._set_clock(self._continuous_clock() or self.wait_until is not None)
                self.emit("control", {"command": name})
            elif name == "pause":
                self.run["status"] = "paused"
                await self._set_clock(False)
                self._pause_budget()
                self.emit("control", {"command": name})
            elif name == "step":
                if self.run["status"] == "running":
                    raise ValueError("Pause before stepping.")
                self._arm_cycle_boundary()
                self.run.pop("safe_checkpoint", None)
                self.run.pop("snapshot_questions", None)
                self.checkpoint()
                self._activate_clock()
                self.run["status"] = "paused"
                self.run["reason"] = ""
                await self._set_clock(self._continuous_clock())
                await self.cycle()
                await self._set_clock(False)
                self._pause_budget()
            elif name == "cancel":
                self.finish("cancelled", "Cancelled by administrator.")
            else:
                raise ValueError(f"Unknown command: {name}")
            self.checkpoint()
        return self.status()

    async def player_action(self, request: PlayerActionRequest) -> None:
        if not self.run or not self.world or not self.events:
            raise ValueError("Start an adventure before taking a player action.")
        if request.run_id != self.run["id"]:
            raise ValueError("The adventure changed. Refresh before entering a command.")
        if self.run["status"] == "running" or self.in_flight:
            raise ValueError("Pause the automatic simulation before taking a player turn.")
        if self.run["status"] in TERMINAL:
            raise ValueError("This adventure has ended. Start or reopen an adventure to continue.")
        if self.agents and request.actor_id not in self.agents:
            raise ValueError("Choose an agent from the current adventure.")
        if not self.agents and request.actor_id != self.run["actor_id"]:
            raise ValueError("Choose the agent currently bound to this adventure.")
        if self.run["actions"] >= self.budgets.max_actions and not self.run_until_complete:
            if not await self.verify(final=True):
                self.finish("budget_exceeded", "Episode action budget exhausted.")
            return

        if self.agents:
            if not await self._select_turn(request.actor_id):
                raise ValueError("The selected agent cannot take a turn.")
        self.observation = observation(await self.world.operation("observe", {}, 15), self.world.session_id)
        if self.observation["self"]["actor_id"] != request.actor_id:
            raise ValueError("The world could not bind the selected agent.")
        self.emit("observation", self.observation)
        self.remember(self.observation)
        descriptor = next((action for action in self.observation["actions"]
                           if action["id"] == request.action_id), None)
        if descriptor is None:
            raise ValueError("That action is not available here.")
        if descriptor.get("availability") == "blocked":
            raise ValueError(descriptor.get("reason") or "That action is currently blocked.")
        try:
            validate(request.arguments, descriptor["arguments_schema"])
        except SchemaError as error:
            raise ValueError(self.safe_error(error)) from error
        except ValidationError as error:
            raise ValueError(str(error)) from error

        self.run["cycles"] += 1
        decision = Decision(
            action_id=request.action_id,
            arguments=request.arguments,
            justification=request.command or f"Player chose {request.action_id.replace('_', ' ')}.",
            expected_outcome="Apply the player-selected action to the current world.",
            subgoal="Player-controlled adventure turn",
        )
        self.emit("decision", decision.model_dump(mode="json"))
        operation = {
            "request_id": uuid4().hex,
            "expected_observation_revision": self.observation["observation_revision"],
            "action_id": request.action_id,
            "arguments": request.arguments,
        }
        self.emit("action_request", operation)
        goal_was_revealed = self.run["goal"].get("revealed", True)
        self.run["actions"] += 1
        self.checkpoint()
        result = action_result(await self.world.operation("act", operation, 15),
                               operation["request_id"], self.world.session_id)
        self._accept_action_result(operation, result, decision, goal_was_revealed)
        self._save_agent()
        self.run["status"] = "paused"
        self.run["reason"] = "Waiting for the player's next command."
        await self._describe_action_result(operation, result)
        if await self.verify(final=False):
            return
        self.emit("control", {"command": "player_action", "actor_id": request.actor_id})
        self.checkpoint()

    async def _pause_for_save(self) -> None:
        if not self.run:
            raise ValueError("No current episode.")
        await self._set_clock(False)
        self._pause_budget()
        if self.run["status"] in {"ready", "running", "paused"}:
            self.run["status"] = "paused"
            self.emit("control", {"command": "pause", "source": "episode_save"})
        self.checkpoint()

    async def save_episode(self, request: EpisodeSaveRequest) -> dict[str, Any]:
        from npc_sim import episode_saves

        if not self.run or not self.events or request.run_id != self.run["id"]:
            raise ValueError("The episode changed. Refresh before saving.")
        config = AppConfig.model_validate(self.run["config"])
        if config.world.transport != "stdio" or config.world.command:
            raise ValueError("Episode saves require the built-in local world.")
        scenario_path = self.events.directory / "scenario.json"
        state_path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        if not scenario_path.exists() or not state_path.exists():
            raise ValueError("The frozen scenario or saved world is missing; no save was created.")
        if self.world is None and self.run["status"] not in TERMINAL:
            raise ValueError("Reconnect the active episode before saving.")
        await self._pause_for_save()
        if self.world:
            self.observation = observation(await self.world.operation("observe", {}), self.world.session_id)
            self.emit("observation", self.observation)
            self.checkpoint()
        results = {event["payload"]["request_id"]
                   for event in self.events.matching(kinds={"action_result"})}
        pending = any(event["payload"]["request_id"] not in results
                  for event in self.events.matching(kinds={"action_request"}))
        resumable = self.run["status"] == "paused" and not pending
        saved = EpisodeSave(
            id=uuid4().hex, name=request.name, saved_at=utc_now(), resumable=resumable,
            run=copy.deepcopy(self.run), memory=copy.deepcopy(self.memory),
            scenario=Scenario.model_validate(read_json(scenario_path)),
            world=read_world_state(state_path, include_history=True),
            events=copy.deepcopy(self.events.events),
        )
        if saved.world.clock:
            saved.world.clock.running = False
        result = await asyncio.to_thread(episode_saves.write_save, self.data, saved)
        if resumable:
            self.run["safe_checkpoint"] = True
        self.emit("episode_saved", result)
        self.checkpoint()
        return result

    def _maybe_emit_independent_progress_summary(
            self, *, force: bool = False) -> dict[str, Any] | None:
        if not self.run or not self.events:
            return None
        now = time.time()
        previous = self.memory.get("independent_progress_baseline") or {}
        last_at = float(previous.get("wall_time") or 0)
        if not force and last_at and now - last_at < 60:
            return None

        progress = self.memory.get("goal_progress") or {}
        completed = list(progress.get("completed") or [])
        pending = list(progress.get("pending") or [])
        visited = list((self.memory.get("visited_locations") or {}).keys())
        discoveries = list(self.memory.get("discoveries") or [])
        previous_completed = set(previous.get("completed") or [])
        previous_visited = set(previous.get("visited") or [])
        previous_discoveries = set(previous.get("discoveries") or [])
        previous_action = int(previous.get("actions") or 0)

        recent_results = [
            event for event in self.events.events
            if event.get("kind") == "action_result"
            and int(event.get("cycle") or 0) > previous_action
        ][-40:]
        no_change = sum(
            event.get("payload", {}).get("outcome") == "NO_CHANGE"
            for event in recent_results
        )
        rejected = sum(
            event.get("payload", {}).get("outcome") == "REJECTED"
            for event in recent_results
        )
        signatures: dict[str, int] = {}
        for event in recent_results:
            payload = event.get("payload") or {}
            action = next((
                request for request in reversed(self.events.events)
                if request.get("kind") == "action_request"
                and request.get("payload", {}).get("request_id") == payload.get("request_id")
            ), None)
            if not action:
                continue
            request = action.get("payload") or {}
            signature = str(request.get("action_id") or "") + ":" + json.dumps(
                request.get("arguments") or {}, sort_keys=True, separators=(",", ":"))
            signatures[signature] = signatures.get(signature, 0) + 1
        repetitions = sorted(
            (
                {"signature": signature, "count": count}
                for signature, count in signatures.items()
                if count > 1
            ),
            key=lambda item: (-item["count"], item["signature"]),
        )[:8]
        model_failures = sum(
            event.get("kind") == "agency_model_failure"
            for event in self.events.events[previous.get("event_sequence", 0):]
        )
        newly_completed = [
            item for item in completed if item not in previous_completed
        ]
        newly_visited = [
            item for item in visited if item not in previous_visited
        ]
        newly_discovered = [
            item for item in discoveries if item not in previous_discoveries
        ]
        active_tracks = [
            {
                "id": track.get("id"),
                "next_dependency": track.get("next_dependency"),
                "source": track.get("plan_source"),
            }
            for track in self.memory.get("dependency_tracks") or []
            if isinstance(track, dict)
        ]

        if newly_completed:
            verdict = "objective_progress"
        elif newly_visited or newly_discovered:
            verdict = "exploration_progress"
        elif no_change + rejected > 0 and not newly_visited:
            verdict = "looping_or_blocked"
        else:
            verdict = "working_without_new_goal_delta"
        inventory = [
            item.get("id")
            for item in (self.observation or {}).get("self", {}).get("inventory") or []
            if item.get("id")
        ]
        location = (self.observation or {}).get("self", {}).get("location_id")
        summary = {
            "verdict": verdict,
            "summary": (
                f"Independent progress check at action {self.run['actions']}: "
                f"{len(newly_completed)} new completed condition(s), "
                f"{len(newly_visited)} new location(s), "
                f"{len(newly_discovered)} new discovery/discoveries; "
                f"{no_change} no-change and {rejected} rejected result(s)."
            ),
            "actions_since_previous": max(
                0, int(self.run["actions"]) - previous_action),
            "location": location,
            "inventory": inventory,
            "completed": completed,
            "newly_completed": newly_completed,
            "pending": pending,
            "visited_location_count": len(visited),
            "newly_visited": newly_visited,
            "discovery_count": len(discoveries),
            "newly_discovered": newly_discovered,
            "no_change_results": no_change,
            "rejected_results": rejected,
            "repeated_actions": repetitions,
            "model_failures": model_failures,
            "active_dependency_tracks": active_tracks,
            "controller_actions": (
                self.run.get("agency_result") or {}
            ).get("controller_issued_actions", 0),
            "tokens_used": self.run.get("tokens_used", 0),
        }
        self.emit("independent_progress_summary", summary)
        self.memory["independent_progress_baseline"] = {
            "wall_time": now,
            "actions": int(self.run["actions"]),
            "event_sequence": len(self.events.events),
            "completed": completed,
            "visited": visited,
            "discoveries": discoveries,
        }
        return summary

    def _capture_rollback_snapshot(self) -> dict[str, Any] | None:
        from npc_sim import episode_saves

        if not self.run or not self.events:
            return None
        scenario_path = self.events.directory / "scenario.json"
        state_path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        if not scenario_path.exists() or not state_path.exists():
            self.emit("rollback_snapshot_error", {
                "reason": "The frozen scenario or saved world is missing.",
            })
            return None
        results = {
            event["payload"]["request_id"]
            for event in self.events.matching(kinds={"action_result"})
        }
        pending = any(
            event["payload"]["request_id"] not in results
            for event in self.events.matching(kinds={"action_request"})
        )
        saved = EpisodeSave(
            id=uuid4().hex,
            name=f"[auto rollback] action {self.run['actions']}",
            saved_at=utc_now(),
            resumable=self.run["status"] in {"ready", "running", "paused"} and not pending,
            run=copy.deepcopy(self.run),
            memory=copy.deepcopy(self.memory),
            scenario=Scenario.model_validate(read_json(scenario_path)),
            world=read_world_state(state_path, include_history=True),
            events=copy.deepcopy(self.events.events),
        )
        if saved.world.clock:
            saved.world.clock.running = False
        try:
            result = episode_saves.write_save(self.data, saved)
            removed = episode_saves.prune_automatic_saves(
                self.data, self.run["id"], keep=20)
            self.emit("rollback_snapshot", {
                **result, "action_number": self.run["actions"],
                "pruned_save_ids": removed,
            })
            return result
        except (ValueError, OSError) as error:
            LOGGER.exception("Automatic rollback snapshot failed")
            self.emit("rollback_snapshot_error", {
                "reason": self.safe_error(error),
                "action_number": self.run["actions"],
            })
            return None

    async def load_episode(self, request: EpisodeLoadRequest) -> None:
        from npc_sim import episode_saves

        if request.current_run_id != (self.run["id"] if self.run else None):
            raise ValueError("The current episode changed. Refresh before loading a save point.")
        saved = await asyncio.to_thread(episode_saves.read_save, self.data, request.save_id)
        data = episode_saves.branch(saved, utc_now())
        candidate = Controller(self.root, self.data, self.config)
        loaded_run = data["run"]
        candidate.run, candidate.memory = loaded_run, data["memory"]
        candidate.agents = loaded_run.get("agents", {})
        candidate.observation = loaded_run["observation"]
        turn = candidate.agents.get(loaded_run["actor_id"]) or loaded_run.get("turn_state")
        if turn:
            candidate.patterns, candidate.replan_count = turn["patterns"], turn["replan_count"]
            candidate.wait_until, candidate.wait_revision = turn["wait_until"], turn["wait_revision"]
        directory = self.data / "runs" / loaded_run["id"]
        world_directory = self.data / "worlds" / loaded_run["world_id"]
        if directory.exists() or world_directory.exists():
            raise ValueError("The restored episode identity already exists; no files were changed.")
        had_world = self.world is not None
        try:
            if self.run:
                await self._pause_for_save()
            if self.world:
                await self.world.close()
                self.world = None
            episode_saves.stage_branch(self.data, data)
            candidate.events = EventStore(directory, loaded_run["id"])
            candidate.story = StoryStore(
                directory, loaded_run["id"], team=bool(loaded_run.get("agents")),
                actor_names={actor: profile["name"]
                             for actor, profile in loaded_run.get("agent_profiles", {}).items()})
            await candidate._connect_saved_world(require_frozen=True)
            if candidate.world is None:
                raise ValueError("The loaded world did not connect.")
            fresh = observation(await candidate.world.operation("observe", {}), candidate.world.session_id)
            if fresh["world_id"] != loaded_run["world_id"]:
                raise ValueError("The loaded world returned a different identity.")
            candidate.observation = fresh
            candidate.emit("episode_loaded", loaded_run["loaded_from_save"])
            candidate.checkpoint()
            from npc_sim.app import _schedule_story
            _schedule_story(candidate.story, directory, candidate.events.count)
        except Exception:
            LOGGER.exception("Loading save point failed; preserving the current episode")
            if candidate.world:
                await candidate.world.close()
            if candidate.story is not None:
                del candidate.story
                import gc
                gc.collect()
            for path in (directory, world_directory):
                if path.exists():
                    shutil.rmtree(path)
            if had_world:
                await self._connect_saved_world(require_frozen=True)
            raise
        self.run, self.memory, self.events = loaded_run, candidate.memory, candidate.events
        if type(self.proxy) is Proxy:
            self.proxy = Proxy(AppConfig.model_validate(loaded_run["config"]).proxy)
        self.story = candidate.story
        self.world, self.observation, self.agents = candidate.world, candidate.observation, candidate.agents
        self.patterns, self.replan_count = candidate.patterns, candidate.replan_count
        self.wait_until, self.wait_revision = candidate.wait_until, candidate.wait_revision
        self.started_clock = None
        self._snapshot_key, self._world_snapshot = None, None
        self._summary()

    async def set_run_mode(self, request: RunModeRequest) -> None:
        if not self.run or request.run_id != self.run["id"]:
            raise ValueError("The adventure changed. Refresh before changing its run mode.")
        if self.run["status"] not in {"ready", "running", "paused", "budget_exceeded"}:
            raise ValueError("Only active or budget-exhausted adventures can change run mode.")
        if request.stop_after_days is not None and (
                not request.run_until_complete or self.run["status"] == "running"):
            raise ValueError("A multi-day stop requires a paused timed village in run-until-complete mode.")
        if request.stop_after_days is not None and (not self.world or not self.world.manifest.get("village_scheduler")):
            raise ValueError("A multi-day stop requires a connected timed village.")
        reopening = self.run["status"] == "budget_exceeded"
        if reopening and not request.run_until_complete:
            raise ValueError("Enable run until complete or extend the exhausted budgets before continuing.")
        if self.world is None:
            config = AppConfig.model_validate(self.run["config"]).world
            if not reopening or config.command or config.transport != "stdio":
                raise ValueError("This adventure's live world is unavailable; its run mode cannot be changed.")
            await self._connect_saved_world(require_frozen=True)
        if reopening:
            self._reopen_attempt("Run until complete enabled. Continue when ready.")
        if self.run_until_complete and not request.run_until_complete:
            self.run.pop("village_stop_minute", None)
        self.run["run_until_complete"] = request.run_until_complete
        if request.stop_after_days is not None:
            self.run["village_stop_minute"] = (
                self.run["village_minute"] // 1440 + request.stop_after_days) * 1440
        self._arm_cycle_boundary()
        self.emit("run_mode_changed", request.model_dump(exclude={"run_id"}))
        self.checkpoint()
        self._summary()

    async def extend_budget(self, request: BudgetExtension) -> None:
        if not self.run or request.run_id != self.run["id"]:
            raise ValueError("The adventure changed. Refresh before extending its budget.")
        if self.run["status"] not in {"ready", "running", "paused", "budget_exceeded"}:
            raise ValueError("Only active or budget-exhausted adventures can be extended.")
        previous = self.budgets.model_dump(mode="json")
        updated = Budgets.model_validate({
            **previous,
            "max_actions": previous["max_actions"] + request.add_actions,
            "max_model_calls": previous["max_model_calls"] + request.add_model_calls,
            "max_seconds": previous["max_seconds"] + request.add_seconds,
        })
        agency_config = None
        if self.run.get("decision_policy") in {"agency", "strict_agency"}:
            agency_config = AgencyConfig.model_validate(self.run.get("agency") or {}).model_copy(
                update={"token_budget": AgencyConfig.model_validate(
                    self.run.get("agency") or {}).token_budget + request.add_tokens})
        if not math.isfinite(updated.max_seconds):
            raise ValueError("The extended time limit must be finite.")
        reopening = self.run["status"] == "budget_exceeded"
        if reopening:
            limits = [("tokens", self.run.get("tokens_used", 0), agency_config.token_budget)] \
                if agency_config is not None else [
                    ("actions", self.run["actions"], updated.max_actions),
                ]
            limits += [
                    ("model calls", self.run["model_calls"], updated.max_model_calls),
                    ("active seconds", self.run["elapsed_seconds"], updated.max_seconds),
                ]
            exhausted = [label for label, used, limit in limits if used >= limit]
            if exhausted:
                raise ValueError(f"Also extend the exhausted limits before continuing: {', '.join(exhausted)}.")
        if self.world is None:
            world_config = AppConfig.model_validate(self.run["config"]).world
            if not reopening or world_config.command or world_config.transport != "stdio":
                raise ValueError("This adventure's live world is unavailable; its budget cannot be extended.")
            await self._connect_saved_world(require_frozen=True)
        if reopening:
            self._reopen_attempt("Budget extended. Continue when ready.")
        self.run["config"]["budgets"] = updated.model_dump(mode="json")
        if agency_config is not None:
            self.run["agency"] = agency_config.model_dump(mode="json")
        self.emit("budget_extended", {
            "previous": previous, "budgets": self.run["config"]["budgets"],
            "additions": request.model_dump(exclude={"run_id"}), "reopened": reopening,
        })
        self.checkpoint()
        self._summary()

    def _reopen_attempt(self, reason: str, *, reset_achieved: bool = False) -> None:
        if not self.run:
            raise ValueError("No adventure to reopen.")
        remove_feedback(self.data, self.run["scenario_id"], self.run["id"])
        analysis = self.run.pop("completion_analysis", {})
        self.run["previous_review_model_calls"] = (
            self.run.get("previous_review_model_calls", 0) + analysis.get("model_calls", 0))
        for memory in [self.memory, *(agent["memory"] for agent in self.agents.values())]:
            if memory.get("completion_feedback", {}).get("source_run_id") == self.run["id"]:
                memory.pop("completion_feedback")
        for goal in [self.run["goal"], *(agent["goal"] for agent in self.agents.values())]:
            if goal["status"] == "failed" or (reset_achieved and goal["status"] in {"achieved", "blocked"}):
                goal["status"] = "active" if goal.get("revealed", True) else "undiscovered"
        self.started_clock = None
        self.run.update(status="paused", reason=reason, successful=None)

    @staticmethod
    def _daily_requirements_recoverable(verification: dict[str, Any]) -> bool:
        evidence = verification.get("evidence", {})
        return (verification.get("status") == "active"
                and evidence.get("completion_scope") == "full_village_day"
                and evidence.get("daily_requirements_recoverable") is True)

    @staticmethod
    def _skill_requirements_recoverable(verification: dict[str, Any]) -> bool:
        evidence = verification.get("evidence", {})
        return (verification.get("status") == "active"
                and bool(evidence.get("recoverable_requirements")))

    def _confirmed_timeout_action(self, saved_world: WorldState, path: Path
                                  ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        message = ("The timed-out turn is not a confirmed free-action boundary or durable action result; "
                   "inspect outstanding requests before recovery.")
        if not self.run or not self.events or not {"actor_id", "session_id", "cycles"} <= self.run.keys():
            raise ValueError(message)
        requests = self.events.matching(kinds={"action_request"})
        results = self.events.matching(kinds={"action_result"})
        result_ids = {event["payload"]["request_id"] for event in results}
        pending = [event for event in requests if event["payload"]["request_id"] not in result_ids]
        event = requests[-1] if requests else None
        if (event is None or len(pending) > 1 or (pending and pending[0] is not event)
                or event.get("actor_id") != self.run["actor_id"]
                or event.get("session_id") != self.run["session_id"]
                or event.get("cycle") != self.run["cycles"]):
            raise ValueError(message)
        actor = saved_world.actors.get(event["actor_id"])
        if actor is None or actor.session_id != event["session_id"]:
            raise ValueError(message)
        request = event["payload"]
        cached = WorldStorage(path).get_request(
            saved_world, f"{event['session_id']}:{request['request_id']}")
        if cached is None or cached.get("request") != {
                key: value for key, value in request.items() if key != "request_id"}:
            raise ValueError(message)
        result = action_result(cached["result"], request["request_id"], event["session_id"])
        observed = result["observation"]
        recorded = [item for item in results if item["payload"]["request_id"] == request["request_id"]]
        if (observed["world_id"] != self.run["world_id"]
                or observed["self"]["actor_id"] != event["actor_id"]
                or observed["observation_revision"] != f"obs-{saved_world.revision}"
                or len(recorded) > 1
                or (recorded and (recorded[0]["payload"] != result
                                 or recorded[0]["actor_id"] != event["actor_id"]))):
            raise ValueError(message)
        return event, result, not recorded

    async def reopen(self, request: ReopenRequest) -> None:
        if not self.run or request.run_id != self.run["id"]:
            raise ValueError("The adventure changed. Refresh before reopening it.")
        if not self.events:
            raise ValueError("Saved adventure history is unavailable.")
        analysis = self.run.get("completion_analysis", {})
        previous_status = self.run["status"]
        timeout_recovery = (
            previous_status == "error"
            and (self.run.get("reason", "").startswith("Timed out while waiting for response to ClientRequest.")
                 or self.run.get("reason") == "TimeoutError")
        )
        storage_recovery = (
            previous_status == "error"
            and self.run.get("reason", "").startswith(
                "MCP tool world_act failed: Error executing tool world_act: Cannot access world retry history ")
            and self.run.get("reason", "").endswith(": attempt to write a readonly database")
        )
        scheduler_recovery = (
            previous_status == "error"
            and self.run.get("reason", "").startswith("MCP tool world_next_village_actor failed:")
            and (self.run.get("reason", "").endswith("list index out of range")
                 or ("validation errors for VillageDashboard" in self.run.get("reason", "")
                     and "visitors.0.stock" in self.run.get("reason", "")
                     and "visitors.0.coins" in self.run.get("reason", "")))
        )
        actor_selection_recovery = (
            previous_status == "error"
            and self.run.get("reason") in {
                "MCP tool world_select_actor failed: Error executing tool world_select_actor: 'status'",
                "MCP tool world_select_actor failed: Error executing tool world_select_actor: name 'location' is not defined",
            })
        restart_recovery = (
            previous_status == "error"
            and self.run.get("reason") ==
            "Interrupted by process restart; inspect saved requests before starting a fresh episode."
        )
        decision_validation_recovery = (
            previous_status == "error"
            and self.run.get("reason", "").startswith("Decision remained invalid after one repair:")
            and ("Select an action from the current advertised action IDs." in self.run.get("reason", "")
                 or ("Additional properties are not allowed" in self.run.get("reason", "")
                     and "required_fresh_until" in self.run.get("reason", "")
                     and "On instance" in self.run.get("reason", "")))
        )
        proxy_recovery = (
            previous_status == "error"
            and self.run.get("reason") == "LLM proxy returned HTTP 400; no direct-provider fallback."
        )
        premature = (previous_status == "succeeded" and analysis.get("status") == "completed"
                     and analysis.get("verdict") == "fail")
        last_ruling = next((event["payload"] for event in reversed(self.events.events)
                            if event["kind"] == "dungeon_master_ruling"
                            and event["payload"].get("scope") == "episode"), {})
        ai_defeat_recovery = (previous_status == "blocked"
                              and last_ruling.get("source") == "ai"
                              and last_ruling.get("verdict") == "defeat")
        active_stall_recovery = (
            previous_status == "stalled"
            and self.run.get("verification", {}).get("status") == "active"
        )
        deadline_extension = (previous_status == "blocked" and request.deadline_minute is not None
                              and self.run["goal"]["type"] == "village_snapshot_completed")
        village_goal = self.run["goal"]["type"] in {"village_restored", "village_snapshot_completed"}
        error_recovery = restart_recovery or (village_goal and any((
            premature, timeout_recovery, scheduler_recovery, actor_selection_recovery,
            storage_recovery, decision_validation_recovery, deadline_extension,
            proxy_recovery,
        )))
        if not ai_defeat_recovery and not active_stall_recovery and not error_recovery:
            raise ValueError("Only a prematurely completed village adventure, an AI-declared defeat contradicted by "
                             "the active world, or a confirmed recoverable world error can be reopened.")
        if self.run.get("decision_policy") in {"agency", "strict_agency"}:
            agency_result = self.run.setdefault("agency_result", {
                "label": "autonomous", "controller_issued_actions": 0,
            })
            agency_result["label"] = "recovery"
        config = AppConfig.model_validate(self.run["config"]).world
        if config.command or config.transport != "stdio":
            raise ValueError("Reopening requires the built-in saved local world.")
        retry_actor = None
        stop_at_minute = None
        recovered_action = None
        pending_replay = None
        if (timeout_recovery or scheduler_recovery or actor_selection_recovery or restart_recovery
                or decision_validation_recovery
                or storage_recovery or proxy_recovery or request.until_midnight):
            state_path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
            saved_world = WorldState.model_validate(read_json(state_path))
            if (saved_world.world_id != self.run["world_id"]
                    or village_goal and saved_world.village is None):
                raise ValueError("The saved world identity does not match this adventure.")
            if request.until_midnight:
                stop_at_minute = (saved_world.village.minute // 1440 + 1) * 1440
            if storage_recovery:
                results = {event["payload"]["request_id"] for event in self.events.events
                           if event["kind"] == "action_result"}
                requests = [event for event in self.events.events if event["kind"] == "action_request"]
                pending = [event for event in requests if event["payload"]["request_id"] not in results]
                if len(pending) != 1 or pending[0] is not requests[-1]:
                    raise ValueError("Expected exactly one outstanding action for retry-history recovery.")
                event = pending[0]
                actor_id, session_id = self.run["actor_id"], self.run["session_id"]
                actor = saved_world.actors.get(actor_id)
                if (event["actor_id"] != actor_id or event["session_id"] != session_id
                        or event["cycle"] != self.run["cycles"] or actor is None or actor.session_id != session_id):
                    raise ValueError("The failed action does not match the saved actor and turn.")
                payload = event["payload"]
                cached = WorldStorage(state_path).get_request(saved_world, f"{session_id}:{payload['request_id']}")
                if cached is not None:
                    recovered_action = self._confirmed_timeout_action(saved_world, state_path)
                elif payload["expected_observation_revision"] == f"obs-{saved_world.revision}":
                    pending_replay = event
                else:
                    raise ValueError("The failed action no longer matches the saved world revision.")
            if restart_recovery:
                results = {event["payload"]["request_id"] for event in self.events.events
                           if event["kind"] == "action_result"}
                requests = [event for event in self.events.events if event["kind"] == "action_request"]
                pending_requests = [event for event in requests
                                    if event["payload"]["request_id"] not in results]
                pending = bool(pending_requests)
                last_action = next((event for event in reversed(self.events.events)
                                    if event["kind"] == "action_result"), None)
                if pending:
                    if len(pending_requests) != 1 or pending_requests[0] is not requests[-1]:
                        raise ValueError("The interrupted episode has more than one uncertain action request.")
                    event = pending_requests[0]
                    actor = saved_world.actors.get(event["actor_id"])
                    payload = event["payload"]
                    if (event["cycle"] != self.run["cycles"] or actor is None
                            or actor.session_id != event["session_id"]
                            or event["actor_id"] != self.run["actor_id"]
                            or payload["expected_observation_revision"] != f"obs-{saved_world.revision}"):
                        raise ValueError("The interrupted request no longer matches the saved world boundary.")
                    pending_replay = event
                elif (last_action is None or last_action.get("free_action")
                      or last_action["payload"]["observation"]["observation_revision"]
                      != f"obs-{saved_world.revision}"):
                    raise ValueError("The interrupted episode is not at a confirmed durable action boundary.")
            if actor_selection_recovery:
                results = {event["payload"]["request_id"] for event in self.events.events
                           if event["kind"] == "action_result"}
                pending = any(event["payload"]["request_id"] not in results for event in self.events.events
                              if event["kind"] == "action_request")
                last_action = next((event for event in reversed(self.events.events)
                                    if event["kind"] == "action_result"), None)
                retry_actor = saved_world.village.last_scheduled_actor
                if (pending or last_action is None or last_action["cycle"] != self.run["cycles"]
                        or last_action["actor_id"] != self.run["actor_id"]
                        or saved_world.village.free_turn_actor is not None
                        or retry_actor not in self.agents
                        or retry_actor == self.run["actor_id"]):
                    raise ValueError("The failed actor selection is not at a confirmed durable turn boundary.")
            if scheduler_recovery:
                from npc_sim import village_turns
                from npc_sim.world import World
                from tempfile import TemporaryDirectory
                import shutil
                with TemporaryDirectory(prefix="npcsim-scheduler-recovery-") as temp_dir:
                    copied = Path(temp_dir) / "world-state.json"
                    shutil.copy2(state_path, copied)
                    history = state_path.with_suffix(".requests.sqlite3")
                    if saved_world.request_history_id is not None:
                        shutil.copy2(history, copied.with_suffix(".requests.sqlite3"))
                    scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
                    probe = World(scenario, copied, self.run["world_id"],
                                  self.run["actor_id"], self.run["session_id"])
                    if self.run["reason"].endswith("list index out of range"):
                        if (saved_world.village.trader_activities
                                or saved_world.village.minute % 1440 != 1075
                                or saved_world.village.trader_day != saved_world.village.minute // 1440
                                or "iron-trader" not in saved_world.entities
                                or saved_world.entities["iron-trader"].location != "village-square"):
                            raise ValueError("The saved trader state does not match the confirmed scheduler failure.")
                    elif not (saved_world.village.incidents
                              and saved_world.village.incidents.config.templates
                              and saved_world.village.minute == 540):
                        raise ValueError("The saved visitor schedule does not match the confirmed scheduler failure.")
                    village_turns.next_actor(probe, self.run.get("village_stop_minute"))
                    if probe.state.village.minute <= saved_world.village.minute:
                        raise ValueError("The scheduler did not advance beyond the failed trader departure.")
                    if not self.run["reason"].endswith("list index out of range") and not probe.state.village.incidents.visitors:
                        raise ValueError("The corrected scheduler did not activate a visitor.")
                results = {event["payload"]["request_id"] for event in self.events.events
                           if event["kind"] == "action_result"}
                last_action = next((event for event in reversed(self.events.events)
                                    if event["kind"] == "action_result"), None)
                pending = any(event["payload"]["request_id"] not in results for event in self.events.events
                              if event["kind"] == "action_request")
                if (pending or last_action is None or last_action.get("free_action")
                        or last_action["actor_id"] != saved_world.village.last_scheduled_actor
                        or last_action["payload"]["observation"]["observation_revision"]
                        != f"obs-{saved_world.revision}"):
                    raise ValueError("The scheduler failure is not at a confirmed durable action boundary.")
            if timeout_recovery:
                results = {event["payload"]["request_id"] for event in self.events.events
                           if event["kind"] == "action_result"}
                last_action = next((event for event in reversed(self.events.events)
                                    if event["kind"] == "action_result"), None)
                pending = any(event["payload"]["request_id"] not in results for event in self.events.events
                              if event["kind"] == "action_request")
                retry_actor = saved_world.village.free_turn_actor
                if pending or self.run.get("reason") == "TimeoutError":
                    recovered_action = self._confirmed_timeout_action(saved_world, state_path)
                    if retry_actor is not None and retry_actor != self.run["actor_id"]:
                        raise ValueError("The durable action result does not match the saved free turn.")
                free_turn = (last_action is not None and last_action.get("free_action")
                             and retry_actor == last_action["actor_id"])
                scheduled_actor = saved_world.village.last_scheduled_actor
                selected_turn = (last_action is not None and scheduled_actor != last_action["actor_id"]
                                 and self.run.get("actor_id") == last_action["actor_id"]
                                 and saved_world.village.free_turn_actor is None
                                 and not last_action.get("free_action"))
                if recovered_action is None and not free_turn and selected_turn:
                    retry_actor = scheduled_actor
                if recovered_action is None and (
                        pending or not (free_turn or selected_turn) or retry_actor not in self.agents):
                    raise ValueError("The timed-out turn is not a confirmed free-action boundary or saved next turn; inspect outstanding requests before recovery.")
            if proxy_recovery:
                results = {event["payload"]["request_id"] for event in self.events.events
                           if event["kind"] == "action_result"}
                pending = [event for event in self.events.events if event["kind"] == "action_request"
                           and event["payload"]["request_id"] not in results]
                last_action = next((event for event in reversed(self.events.events)
                                    if event["kind"] == "action_result"), None)
                scheduled_actor = saved_world.village.last_scheduled_actor
                if (pending or last_action is None
                        or last_action["payload"]["observation"]["observation_revision"]
                        != f"obs-{saved_world.revision}"
                        or scheduled_actor not in self.agents):
                    raise ValueError("The proxy failure is not at a confirmed durable world boundary.")
                retry_actor = scheduled_actor
        if self.world is None:
            await self._connect_saved_world(require_frozen=True)
        if self.world is None:
            raise ValueError("The saved world is unavailable.")
        if deadline_extension:
            state_path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
            saved = WorldState.model_validate(read_json(state_path))
            if (saved.village is None or request.deadline_minute <= saved.village.minute):
                raise ValueError("The extended deadline must be later than the current game minute.")
            frozen_path = self.events.directory / "scenario.json"
            frozen = Scenario.model_validate(read_json(frozen_path))
            if frozen.village is None or frozen.village.snapshot is None:
                raise ValueError("Only snapshot scenarios can extend a deadline.")
            frozen.village.snapshot.deadline = request.deadline_minute
            frozen.objective = frozen.objective.replace("By 11:00,", "Before the extended deadline,")
            write_json(frozen_path, frozen.model_dump(mode="json"))
            self.run["deadline_extended_to"] = request.deadline_minute
            self.run["goal"]["objective"] = self.run["goal"]["objective"].replace(
                "By 11:00,", "Before the extended deadline,")
            for agent in self.agents.values():
                if agent.get("goal", {}).get("objective"):
                    agent["goal"]["objective"] = agent["goal"]["objective"].replace(
                        "By 11:00,", "Before the extended deadline,")
            if self.world is not None:
                await self.world.close()
                self.world = None
            await self._connect_saved_world(require_frozen=True)
        if request.until_midnight and not self.world.manifest.get("village_scheduler"):
            raise ValueError("Midnight stopping requires timed village turns.")
        verification = goal_result(await self.world.operation(
            "evaluate_goal", {"goal_type": self.run["goal"]["type"]}, 5))
        snapshot_goal = self.run["goal"]["type"] == "village_snapshot_completed"
        if verification["status"] != "active":
            raise ValueError("The world does not confirm an active, recoverable objective; no result was changed.")
        if village_goal and (
                (not snapshot_goal
                 and verification.get("evidence", {}).get("completion_scope") != "full_village_day")
                or (ai_defeat_recovery and not deadline_extension
                    and not self._daily_requirements_recoverable(verification))):
            raise ValueError("The world does not confirm unfinished, recoverable daily-life requirements; "
                             "no result was changed.")
        if pending_replay is not None:
            payload = pending_replay["payload"]
            if self.world.session_id != pending_replay["session_id"]:
                raise ValueError("The connected world does not match the failed action's session.")
            result = action_result(await self.world.operation("act", payload),
                                   payload["request_id"], self.world.session_id)
            recovered_action = pending_replay, result, True
        if recovered_action is not None:
            event, result, missing = recovered_action
            decision_event = next((item for item in reversed(self.events.events)
                                   if item["kind"] == "decision" and item["cycle"] == event["cycle"]
                                   and item["actor_id"] == event["actor_id"]), None)
            decision = (Decision.model_validate({
                key: decision_event["payload"][key] for key in Decision.model_fields})
                if decision_event is not None else None)
            if missing:
                self._accept_action_result(event["payload"], result, decision,
                                           self.run["goal"].get("revealed", True))
            else:
                self.observation = result["observation"]
                self.remember(self.observation)
            self.emit("action_result_recovered", {
                "request_id": event["payload"]["request_id"], "request_event_id": event["id"],
                "source": "durable_world_retry_history", "action_replayed": pending_replay is not None})
        self._reopen_attempt("Warehouse deadline extended. Continue when ready."
                             if deadline_extension else "Saved world recovered. Continue when ready."
                             if timeout_recovery or scheduler_recovery or actor_selection_recovery or storage_recovery
                             else "The world confirms the objective remains active. Continue when ready.",
                             reset_achieved=True)
        if storage_recovery:
            self.run["safe_checkpoint"] = True
        self.run["verification"] = verification
        if stop_at_minute is not None:
            self.run["village_stop_minute"] = stop_at_minute
        if retry_actor:
            self.run["pending_actor_id"] = retry_actor
        elif self.agents:
            last_action = next((event for event in reversed(self.events.events)
                                if event["kind"] == "action_result"), None)
            if (last_action is None or last_action["cycle"] != self.run["cycles"]
                    or last_action["actor_id"] != self.run["actor_id"]):
                self.run["pending_actor_id"] = self.run["actor_id"]
        self.emit("adventure_reopened", {"previous_status": previous_status, "verification": verification,
                                         "stop_at_minute": self.run.get("village_stop_minute"),
                                         "recovered_ai_defeat": ai_defeat_recovery})
        self.checkpoint()
        self._summary()

    async def new_run(self, objective: str | None, scenario_id: str | None = None,
                      agent_assignments: dict[str, str] | None = None,
                      skill_mode: SkillMode | None = None,
                      turn_mode: TurnMode = "shared_round",
                      generation_save_id: str | None = None,
                      player_controlled: bool = False,
                      decision_mode: DecisionMode = "hybrid", decision_seed: int | None = None,
                      decision_policy: DecisionPolicy = "directed",
                      agency_config: AgencyConfig | dict[str, Any] | None = None) -> None:
        policy_config = (agency_config if isinstance(agency_config, AgencyConfig)
                         else AgencyConfig.model_validate(agency_config or {}))
        if decision_policy in {"agency", "strict_agency"} and decision_mode != "llm":
            raise ValueError(f"{decision_policy.replace('_', ' ').title()} decision policy requires decision_mode: llm.")
        if decision_policy == "strict_agency":
            policy_config = policy_config.model_copy(update={
                "semantic_candidate_tags": False,
                "destructive_action_confirmation": False,
                "protect_required_items": False,
                "prompt_guardrails": False,
                "max_safety_confirmations": 0,
                "scenario_recoveries": False,
            })
        if decision_seed is not None and (type(decision_seed) is not int or not 0 <= decision_seed < 4294967295):
            raise ValueError("Decision seed must be an integer from 0 through 4294967294.")
        turn_mode = turn_mode or "shared_round"
        scenario_id = scenario_id or self.config.world.scenario
        if not scenario_id or any(not (character.isascii() and (character.isalnum() or character in "_-")) for character in scenario_id):
            raise ValueError("Invalid scenario ID")
        scenario_path = self.data / "scenarios" / f"{scenario_id}.json"
        if not scenario_path.exists():
            raise ValueError(f"Unknown scenario: {scenario_id}")
        scenario = Scenario.model_validate(read_json(scenario_path))
        scenario, profiles = assign_profiles(scenario, load_profiles(self.data), agent_assignments, skill_mode)
        generation_save = None
        if generation_save_id is not None:
            from npc_sim import episode_saves
            generation_save = await asyncio.to_thread(episode_saves.read_save, self.data, generation_save_id)
            if (scenario.village is None or scenario.village.legacy is None
                    or generation_save.scenario.id != scenario.id
                    or generation_save.scenario.village is None
                    or generation_save.scenario.village.legacy is None
                    or not generation_save.resumable
                    or generation_save.world.village is None
                    or generation_save.world.village.minute < 1440
                    or generation_save.world.village.minute % 1440):
                raise ValueError("Generation handoff requires a resumable midnight save from the same legacy scenario")
            from npc_sim import village_legacy
            from npc_sim.world import World
            from tempfile import TemporaryDirectory
            with TemporaryDirectory() as temporary:
                candidate = World(scenario, Path(temporary) / "generation.json", uuid4().hex,
                                  scenario.agents[0].id, uuid4().hex)
                village_legacy.successor_state(generation_save.scenario, generation_save.world,
                                               candidate, generation_save.id)
            for agent in scenario.agents:
                successor = scenario.village.legacy.families[agent.id].successor
                if successor:
                    agent.role = (f"{successor}, successor in the {agent.id} household: pursue the assigned "
                                  "village task using the inherited role's actual skills and possessions.")
                    profiles[agent.id].name = successor
                    profiles[agent.id].identity = (
                        f"{successor}, Millhaven's {scenario.village.residents[agent.id].occupation}, "
                        "succeeding a retired family member with private knowledge and commitments.")
                    from npc_sim.agent_documents import default_documents
                    original_documents = profiles[agent.id].documents
                    profiles[agent.id].documents = {
                        **original_documents,
                        "IDENTITY.md": default_documents(profiles[agent.id])["IDENTITY.md"],
                        "MEMORY.md": (f"# Inherited family background\n\n"
                                      f"{scenario.village.legacy.families[agent.id].history}\n\n"
                                      "Other events must be learned in the world; these notes do not grant "
                                      "access to another resident's private knowledge.\n")}
        dungeon_master = load_dungeon_master(self.data)
        if ((agent_assignments is not None or scenario.skill_mode == "npc_only")
                and (self.config.world.command or self.config.world.transport != "stdio")):
            raise ValueError("Agent assignment requires the built-in local stdio world adapter.")
        if len(scenario.agents) > 1 and (self.config.world.command or self.config.world.transport != "stdio"):
            raise ValueError("Multi-agent episodes require the built-in single-process stdio world adapter.")
        load_memory(self.data, scenario.id)
        if objective and objective.strip() != scenario.objective:
            raise ValueError(f"This scenario verifies '{scenario.objective}'; arbitrary objectives need a world-supported evaluator.")
        if self.run and self.run["status"] not in TERMINAL:
            self.finish("cancelled", "Replaced by a fresh episode.")
            await self.assess_completion()
        if self.world:
            await self.world.close()
            self.world = None
        self.agents = {}
        rid, world_id, session_id = uuid4().hex, uuid4().hex, uuid4().hex
        actor_id = scenario.agents[0].id if scenario.agents else "npc-001"
        external_actor = self.config.external_agents.get(actor_id)
        effective_decision_model = (
            external_actor.llm.model_for("decision")
            if external_actor is not None
            else self.config.proxy.model_for("decision")
        )
        directory = self.data / "runs" / rid
        self.run = {
            "schema_version": "1.0", "id": rid, "world_id": world_id,
            "session_id": session_id, "actor_id": actor_id, "scenario_id": scenario.id,
            "title": scenario.title, "status": "ready", "reason": "",
            "created_at": utc_now(), "actions": 0, "model_calls": 0, "cycles": 0,
            "model": effective_decision_model, "elapsed_seconds": 0,
            "successful": None,
            "goal": {"id": f"{rid}-goal",
                     "objective": scenario.initial_objective if scenario.goal_note_id is not None else scenario.objective,
                     "type": scenario.goal_type,
                     "status": "undiscovered" if scenario.goal_note_id is not None else "active",
                     "revealed": scenario.goal_note_id is None},
            "config": self.config.model_dump(mode="json"),
            "agent_assignments": {slot: profile.id for slot, profile in profiles.items()},
            "skill_mode": scenario.skill_mode, "turn_mode": turn_mode,
            "player_controlled": player_controlled,
            "decision_mode": decision_mode,
            "decision_policy": decision_policy,
            **({"agency": policy_config.model_dump(mode="json"),
                "agency_result": {"label": "autonomous", "controller_issued_actions": 0},
                "tokens_used": 0}
               if decision_policy in {"agency", "strict_agency"} else {}),
            **({"decision_seed": decision_seed} if decision_seed is not None else {}),
            "agent_profiles": {slot: profile.model_dump(mode="json") for slot, profile in profiles.items()},
            "dungeon_master": {"config": dungeon_master.model_dump(mode="json"), "model_calls": 0,
                               "last_review_action": 0},
            **({"village_minute": scenario.village.start_minute} if scenario.village else {}),
        }
        self.events = EventStore(directory, rid)
        self.story = StoryStore(
            directory, rid, team=bool(self.run.get("agents")),
            actor_names={actor: profile["name"]
                         for actor, profile in self.run.get("agent_profiles", {}).items()})
        self.memory = {"schema_version": "1.0", "recent": [], "discoveries": [], "plan": [], "subgoal": ""}
        self.memory["scenario_details"] = {
            "public": scenario.resolved_public_details,
            **({"private": scenario.resolved_private_details}
               if scenario.resolved_private_details is not None else {}),
        }
        self.memory["scenario_instruction_modules"] = scenario.instruction_modules
        self.memory["agent_profile"] = profile_context(profiles[actor_id])
        previous = load_memory(self.data, scenario.id)
        self.memory["previous_attempt_feedback"] = {
            "kind": "previous_experience_not_current_discoveries",
            "failures": ([failure.model_dump(mode="json") for failure in previous.failures[-12:]]
                         if self.run["goal"]["revealed"] else []),
        }
        self.observation, self.started_clock = None, None
        self.wait_until, self.wait_revision = None, None
        self.patterns, self.replan_count = [], 0
        state_path = self.data / "worlds" / world_id / "world-state.json"
        world_config = self.config.world.model_copy(update={"scenario": scenario.id})
        self.run["config"]["world"]["scenario"] = scenario.id
        if scenario.budgets is not None:
            self.run["config"]["budgets"] = scenario.budgets.model_dump()
        elif scenario.bakery:
            self.run["config"]["budgets"] = Budgets(
                max_actions=100, max_model_calls=120, max_seconds=600).model_dump()
        frozen_scenario = directory / "scenario.json"
        write_json(frozen_scenario, scenario.model_dump(mode="json"))
        if generation_save is not None:
            from npc_sim.world import World
            initial = World(scenario, state_path, world_id, actor_id, session_id)
            village_legacy.successor_state(generation_save.scenario, generation_save.world,
                                           initial, generation_save.id)
            initial.save()
            self.run["generation_handoff"] = initial.state.village.legacy.handoff
        if scenario.village and scenario.village.research and scenario.id.startswith("millhaven-"):
            from npc_sim import village_research_archive
            from npc_sim.world import World
            village_research_archive.backfill(self.data)
            initial = World(scenario, state_path, world_id, actor_id, session_id)
            village_research_archive.import_into(self.data, initial)
            initial.save()
        self.world = WorldClient(world_config, self.root, frozen_scenario, state_path,
                                 world_id, actor_id, session_id)
        await self.world.connect()
        if scenario.goal_type not in self.world.manifest["goal_types"]:
            raise ValueError("World does not support the configured goal evaluator.")
        if self.world.manifest.get("admin_inspection") != "local_json":
            raise ValueError("Admin-enabled MVP requires a local JSON snapshot adapter.")
        self.observation = observation(await self.world.operation("observe", {}), session_id)
        if self.observation["world_id"] != world_id or self.observation["self"]["actor_id"] != actor_id:
            raise ValueError("World response does not match its configured world/actor binding.")
        if not state_path.exists():
            raise ValueError("World advertised local JSON admin inspection but did not supply its snapshot.")
        self.world.session_id = self.observation["session_id"]
        self.run["session_id"] = self.world.session_id
        self.run["world_id"] = self.observation["world_id"]
        self.run["actor_id"] = self.observation["self"]["actor_id"]
        if len(scenario.agents) > 1:
            self.run["exit_location"] = scenario.exit_location
            for agent in scenario.agents:
                agent_goal = copy.deepcopy(self.run["goal"])
                if scenario.id == "millhaven-snapshot-i" and agent.id != "elsie":
                    agent_goal["objective"] = (
                        "Continue your ordinary local duties. Act only on personally observed conditions, "
                        "received messages, and funded requests; do not infer another resident's private task.")
                self.agents[agent.id] = {
                    "session_id": self.world.manifest["actor_sessions"][agent.id],
                    "role": agent.role, "memory": copy.deepcopy(self.memory),
                    "observation": None, "patterns": [], "replan_count": 0,
                    "wait_until": None, "wait_revision": None, "goal": agent_goal}
                self.agents[agent.id]["memory"]["agent_profile"] = profile_context(profiles[agent.id])
            for agent in scenario.agents:
                self.run["actor_id"] = agent.id
                self.run["session_id"] = self.agents[agent.id]["session_id"]
                self.memory = self.agents[agent.id]["memory"]
                self.run["goal"] = self.agents[agent.id]["goal"]
                self.observation = observation(await self.world.select_actor(agent.id), self.run["session_id"])
                self.remember(self.observation)
                self.emit("observation", self.observation)
                self._save_agent()
            self.run["next_agent_index"] = 0
            await self._select_turn()
            self.run["next_agent_index"] = 0
        self.remember(self.observation)
        self.emit("started", {"goal": self.run["goal"].copy(), "tools": list(self.world.tools)})
        self.emit("observation", self.observation)
        await self._describe_world_state()
        self.checkpoint()

    def _activate_clock(self) -> None:
        if self.started_clock is None:
            self.started_clock = time.monotonic() - (self.run["elapsed_seconds"] if self.run else 0)

    def remember(self, value: dict[str, Any]) -> None:
        self.memory["interaction_state"] = self._interaction_fingerprint(value)
        location = value["self"]["location_id"]
        self.memory.setdefault("visited_locations", {})[location] = value["location"]["description"]
        observations = [value]
        if "completed_challenges" not in self.memory:
            observations.extend(event["payload"] for event in getattr(self.events, "events", [])
                                if event.get("kind") == "observation")
        completed = self.memory.setdefault("completed_challenges", [])
        for observed in observations:
            if observed.get("self", {}).get("actor_id") != value["self"]["actor_id"]:
                continue
            for challenge in observed.get("skill_challenges", []):
                if challenge.get("completed_by") and challenge["id"] not in completed:
                    completed.append(challenge["id"])
        known = self.memory.setdefault("known_entities", {})
        for entity in value["visible_entities"]:
            previous = known.get(entity["id"]) or {}
            inspection = previous.get("inspection")
            if inspection is not None:
                previous_state = {
                    key: item for key, item in previous.items()
                    if key not in {"inspection", "last_seen_location"}
                }
                if any(previous_state.get(key) != item
                       for key, item in entity.items()):
                    inspection["needs_reinspection"] = True
                    inspection["invalidated_by"] = "world_change"
                    inspection["invalidated_at_revision"] = value.get("observation_revision")
            known[entity["id"]] = {**entity, "last_seen_location": location}
            if entity.get("locked") is True and entity.get("key_id"):
                exhausted = set(self.memory.get("exhausted_item_uses") or [])
                exhausted.discard(entity["key_id"])
                self.memory["exhausted_item_uses"] = sorted(exhausted)
            if inspection is not None:
                known[entity["id"]]["inspection"] = inspection
            if entity["id"] not in self.memory["discoveries"]:
                self.memory["discoveries"].append(entity["id"])
            if entity.get("kind") == "door" and entity.get("leads_to"):
                route_memory = self.memory.setdefault("route_memory", {"edges": {}})
                key = f"{location}:{entity['id']}:{entity['leads_to']}"
                route_memory["edges"][key] = {
                    "origin": location,
                    "destination": entity["leads_to"],
                    "action_id": "go",
                    "arguments": {"target": entity["id"]},
                    "route_id": entity["id"],
                    "observation_revision": value.get("observation_revision"),
                }
        self._refresh_required_later(known, value)
        self._refresh_scenario_objectives(value)
        discovered = value.get("discovered_goal")
        if self.run and discovered is not None:
            source = known.get(discovered["source_id"])
            if source is None or not source.get("text"):
                raise ValueError("A discovered goal must be supported by a previously observed, read note")
            if discovered["type"] != self.run["goal"]["type"]:
                raise ValueError("The discovered goal uses an unsupported evaluator")
            if not self.run["goal"].get("revealed", True):
                self.run["goal"].update(objective=discovered["objective"], revealed=True, status="active")
                self.memory["plan"], self.memory["subgoal"] = [], ""
                previous = load_memory(self.data, self.run["scenario_id"])
                self.memory["previous_attempt_feedback"]["failures"] = [
                    failure.model_dump(mode="json") for failure in previous.failures[-12:]]
                self.emit("goal_discovered", {"goal": self.run["goal"].copy(), "source_id": discovered["source_id"]})
            elif discovered["objective"] != self.run["goal"]["objective"]:
                raise ValueError("The discovered goal conflicts with the assigned objective")

    def _refresh_required_later(
            self, known: dict[str, Any], observation: dict[str, Any]) -> None:
        sources: list[tuple[str, str]] = []
        for entity in observation.get("visible_entities") or []:
            for field in ("description", "text", "readable_text"):
                text = entity.get(field)
                if isinstance(text, str) and text.strip():
                    sources.append((str(entity.get("id") or "observation"), text.strip()))
        for item in (self.memory.get("recent") or [])[-2:]:
            explanation = item.get("explanation")
            if isinstance(explanation, str) and explanation.strip():
                sources.append((str(item.get("action_id") or "action result"), explanation.strip()))
        entries = {
            entry.get("item"): entry
            for entry in self.memory.get("required_later") or []
            if isinstance(entry, dict) and entry.get("item")
        }
        for source, text in sources:
            lowered = text.casefold()
            if not any(word in lowered for word in ("require", "needed", "needs", "must have")):
                continue
            labels = {
                str(item_id): str((item or {}).get("name") or "")
                for item_id, item in known.items()
            }
            matches = {
                item_id for item_id, name in labels.items()
                if item_id.casefold() in lowered or name and name.casefold() in lowered
            }
            for match in re.finditer(
                    r"\b(?:requires?|requires? the|required|needs?|must have|needed later)"
                    r"\s+(?:an? |the )?([a-z][a-z0-9]*(?:[- ][a-z0-9]+){0,3})",
                    text, re.IGNORECASE):
                phrase = match.group(1).strip().rstrip(".,;:")
                if phrase and len(phrase) > 2:
                    matches.add(phrase.casefold().replace(" ", "-"))
            for item_id in matches:
                entries[item_id] = {
                    "item": item_id,
                    "why": text,
                    "source": source,
                    "observation_revision": observation.get("observation_revision"),
                }
        self.memory["required_later"] = list(entries.values())[-20:]

    def _refresh_scenario_objectives(self, value: dict[str, Any]) -> None:
        if (not self.run or not self.events
                or self.run.get("goal", {}).get("type") != "mystery_solved"):
            return
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        mystery = scenario.mystery
        if mystery is None:
            return
        actor_id = value["self"]["actor_id"]
        location = value["self"]["location_id"]
        mode = "investigate" if actor_id == mystery.detective_id else "routine"
        self.memory["mode"] = mode
        if mode == "routine":
            self.memory["objectives"] = []
            self.memory["routine_index"] = max(0, int(self.memory.get("routine_index", 0)))
            self.memory["last_planning_revision"] = value["observation_revision"]
            return
        objectives = {objective["id"]: objective for objective in self.memory.setdefault("objectives", [])}
        self._sync_failed_accusations()

        def add(objective_id: str, kind: str, target: str, target_location: str | None,
                priority: int, prerequisites: list[str] | None = None) -> None:
            existing = objectives.get(objective_id)
            if existing is not None:
                if existing["status"] == "completed" and existing.get("revision") != value["observation_revision"]:
                    return
                existing.update(location=target_location)
                return
            objectives[objective_id] = {
                "id": objective_id, "kind": kind, "target": target,
                "location": target_location, "status": "pending", "priority": priority,
                "prerequisites": prerequisites or [], "evidence": [],
                "created_revision": value["observation_revision"], "revision": None,
            }

        if mode == "investigate":
            for entity_id in mystery.required_evidence:
                add(f"read-evidence:{entity_id}", "read", entity_id, None, 10)
            for room in mystery.rooms:
                add(f"investigate-room:{room}", "investigate_location", room, room, 40)
            for entity in value["visible_entities"]:
                if entity["id"] in mystery.required_evidence and entity.get("readable"):
                    add(f"read-evidence:{entity['id']}", "read", entity["id"], location, 10)
                elif entity.get("kind") == "door" and entity.get("open") is False:
                    add(f"inspect-door:{entity['id']}", "inspect_exit", entity["id"], location, 30)
            for actor in value.get("visible_actors") or []:
                if actor.get("actor_id") in mystery.suspects:
                    add(f"question:{actor['actor_id']}", "question", actor["actor_id"], location, 20)
            add("return-for-accusation", "travel", mystery.accusation_location,
                mystery.accusation_location, 5,
                [f"read-evidence:{entity_id}" for entity_id in mystery.required_evidence])
            add("make-accusation", "accuse", mystery.accusation_location,
                mystery.accusation_location, 0, ["return-for-accusation"])
            for objective in objectives.values():
                if objective["kind"] == "read" \
                        and objective["target"] in {entity.get("id") for entity in value["visible_entities"]
                                                     if entity.get("text") is not None}:
                    objective["status"] = "completed"
                    objective["revision"] = value["observation_revision"]
            for room in mystery.rooms:
                unresolved_local = [objective for objective in objectives.values()
                                    if objective.get("location") == room
                                    and objective["kind"] in {"read", "inspect", "inspect_exit", "question"}
                                    and objective["status"] in {"pending", "active", "blocked"}]
                room_objective = objectives.get(f"investigate-room:{room}")
                if room_objective is None:
                    continue
                if unresolved_local:
                    if room_objective["status"] == "completed":
                        room_objective["status"] = "pending"
                        room_objective["revision"] = None
                elif room == location and room_objective["status"] in {"pending", "active"}:
                    room_objective["status"] = "completed"
                    room_objective["revision"] = value["observation_revision"]
        self.memory["objectives"] = sorted(objectives.values(),
                                            key=lambda item: (item["priority"], item["id"]))
        self.memory["last_planning_revision"] = value["observation_revision"]

    def _decision_goal_for_actor(self) -> dict[str, Any]:
        goal = self.run["goal"] if self.run else {}
        if (goal.get("type") != "mystery_solved"
                or self.memory.get("mode") != "routine"):
            return goal
        role = (self.observation or {}).get("role") or "Continue your assigned personal routine."
        return {
            "type": "personal_routine", "objective": role,
            "status": "active", "revealed": True,
        }

    def _refresh_goal_progress(self) -> None:
        if (not self.run or not self.run["goal"].get("revealed", True)
                or self.memory.get("mode") == "routine"):
            self.memory.pop("goal_progress", None)
            return
        verification = self.run.get("verification")
        if not verification:
            self.memory.pop("goal_progress", None)
            return
        actor_id = self.run["actor_id"]
        evidence = verification.get("evidence") or {}
        scoped = verification
        if "agents" in evidence:
            scoped = evidence["agents"].get(actor_id)
            if not scoped:
                self.memory.pop("goal_progress", None)
                return
            evidence = scoped.get("evidence") or {}
        if evidence.get("actor_id", actor_id) != actor_id:
            self.memory.pop("goal_progress", None)
            return
        raw_checks = evidence.get("checks")
        checks = {key: value for key, value in raw_checks.items() if isinstance(value, bool)} \
            if isinstance(raw_checks, dict) else {}
        if not checks:
            checks = {"objective": scoped["status"] == "achieved"}
        self.memory["goal_progress"] = {
            "source": "world_verification",
            "observation_revision": verification["observation_revision"],
            "scope": "actor" if scoped is not verification else "goal",
            "goal_status": verification["status"],
            "completed": [key for key, complete in checks.items() if complete],
            "pending": [key for key, complete in checks.items() if not complete],
            "completed_challenges": list(self.memory.get("completed_challenges") or []),
            **({"objective_location_id": evidence["objective_location_id"]}
               if isinstance(evidence.get("objective_location_id"), str) else {}),
        }

    def _investigation_decision(self) -> Decision | None:
        if (not self.run or not self.observation
                or self.memory.get("mode") not in {"investigate", "routine"}):
            return None
        actions = {action["id"]: action for action in self.observation.get("actions", [])}
        location = self.observation["self"]["location_id"]

        if self.memory.get("mode") == "routine":
            return self._routine_decision(actions, location)
        objectives = self.memory.get("objectives", [])

        def available(action_id: str) -> dict[str, Any] | None:
            action = actions.get(action_id)
            return action if action and action.get("availability") != "blocked" else None

        completed_reads = {item["target"] for item in objectives
                           if item["kind"] == "read" and item["status"] == "completed"}
        required_reads = {item["target"] for item in objectives if item["kind"] == "read"}
        for objective in objectives:
            if objective["status"] != "pending":
                continue
            if objective["kind"] == "read" and objective["location"] == location:
                read = available("read")
                if read and objective["target"] in set(read.get("targets") or []):
                    objective["status"] = "active"
                    return self._validated_deterministic_action(
                        read, "read", {"target": objective["target"]},
                        f"Read the unexamined evidence in this room: {objective['target']}.",
                        f"investigation:{objective['id']}")
            if objective["kind"] in {"inspect", "inspect_exit"} and objective["location"] == location:
                look = available("look")
                if look and objective["target"] in set(look.get("targets") or []):
                    objective["status"] = "active"
                    return self._validated_deterministic_action(
                        look, "look", {"target": objective["target"]},
                        f"Inspect the unexamined local object: {objective['target']}.",
                        f"investigation:{objective['id']}")
            if objective["kind"] == "question":
                say = available("say")
                visible = {actor.get("actor_id") for actor in self.observation.get("visible_actors") or []}
                if say and objective["target"] in visible:
                    objective["status"] = "active"
                    message = (f"What did you personally observe about Dr. Hale, the evidence, "
                               f"or your movements on the night of the murder, {objective['target']}?")
                    return self._validated_deterministic_action(
                        say, "say", {"message": message},
                        f"Question a nearby suspect who has not yet been interviewed: {objective['target']}.",
                        f"investigation:{objective['id']}")

        if required_reads and required_reads <= completed_reads:
            final_travel = next((objective for objective in objectives
                                 if objective["id"] == "return-for-accusation"
                                 and objective["status"] in {"pending", "active"}), None)
            if final_travel is not None:
                if location == final_travel["target"]:
                    final_travel["status"] = "completed"
                    final_travel["revision"] = self.observation["observation_revision"]
                else:
                    go = available("go")
                    if go and self.events:
                        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
                        distances = self._scenario_distances_to(scenario, final_travel["target"])
                        candidates = []
                        for target in go.get("targets") or []:
                            if (go.get("target_requirements") or {}).get(target):
                                continue
                            door = scenario.entities.get(target)
                            if door is None:
                                continue
                            destination = next((endpoint for endpoint in (door.location, door.destination)
                                                if endpoint and endpoint != location), None)
                            if destination in distances:
                                candidates.append((distances[destination], target))
                        if candidates:
                            final_travel["status"] = "active"
                            route = min(candidates)[1]
                            return self._validated_deterministic_action(
                                go, "go", {"target": route},
                                f"Return to {final_travel['target']} now that all required evidence is read.",
                                f"investigation:{final_travel['id']}")

        pending_rooms = [objective for objective in objectives
                         if objective["kind"] == "investigate_location"
                         and objective["status"] in {"active", "pending"}
                         and objective["target"] != location]
        go = available("go")
        if pending_rooms and go and self.events:
            scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
            for room in sorted(pending_rooms,
                               key=lambda item: (item["status"] != "active", item["priority"], item["id"])):
                distances = self._scenario_distances_to(scenario, room["target"])
                candidates = []
                for target in go.get("targets") or []:
                    if (go.get("target_requirements") or {}).get(target):
                        continue
                    door = scenario.entities.get(target)
                    if door is None:
                        continue
                    destination = next((endpoint for endpoint in (door.location, door.destination)
                                        if endpoint and endpoint != location), None)
                    if destination in distances:
                        candidates.append((distances[destination], target))
                if candidates:
                    room["status"] = "active"
                    route = min(candidates)[1]
                    return self._validated_deterministic_action(
                        go, "go", {"target": route},
                        f"Travel toward the uninvestigated location {room['target']}.",
                        f"investigation:{room['id']}")

        if required_reads and required_reads <= completed_reads:
            return None
        return None

    def _routine_decision(self, actions: dict[str, Any], location: str) -> Decision | None:
        if not self.events:
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        agent = next((item for item in scenario.agents if item.id == self.run.get("actor_id")), None)
        routine = agent.routine_locations if agent is not None else []
        if not routine:
            return None
        index = int(self.memory.get("routine_index", 0)) % len(routine)
        target = routine[index]
        if location == target:
            index = (index + 1) % len(routine)
            self.memory["routine_index"] = index
            target = routine[index]
        go = actions.get("go")
        if go is None or go.get("availability") == "blocked":
            return None
        distances = self._scenario_distances_to(scenario, target)
        candidates = []
        for route in go.get("targets") or []:
            if (go.get("target_requirements") or {}).get(route):
                continue
            door = scenario.entities.get(route)
            if door is None:
                continue
            destination = next((endpoint for endpoint in (door.location, door.destination)
                                if endpoint and endpoint != location), None)
            if destination in distances:
                candidates.append((distances[destination], route))
        if not candidates:
            return None
        route = min(candidates)[1]
        return self._validated_deterministic_action(
            go, "go", {"target": route},
            f"Continue the assigned routine toward {target}.",
            f"mystery-routine:{target}",
        )

    def _investigation_step_available(self) -> bool:
        if not self.run or self.run["goal"].get("type") != "mystery_solved":
            return False
        detective = self.agents.get(next(
            (actor_id for actor_id, agent in self.agents.items()
             if (agent.get("memory") or {}).get("mode") == "investigate"), ""))
        if not detective:
            return False
        observation = detective.get("observation") or {}
        memory = detective.get("memory") or {}
        location = (observation.get("self") or {}).get("location_id")
        actions = {action.get("id"): action for action in observation.get("actions", [])}

        def targets(action_id: str) -> set[str]:
            action = actions.get(action_id)
            if not action or action.get("availability") == "blocked":
                return set()
            return set(action.get("targets") or [])

        read_targets = targets("read")
        look_targets = targets("look")
        go_targets = targets("go")
        accuse = actions.get("accuse")
        nearby = {actor.get("actor_id") for actor in observation.get("visible_actors") or []}
        for objective in memory.get("objectives", []):
            if objective.get("status") not in {"pending", "active"}:
                continue
            kind = objective.get("kind")
            if kind == "read" and objective.get("target") in read_targets \
                    and objective.get("location") == location:
                return True
            if kind in {"inspect", "inspect_exit"} and objective.get("target") in look_targets \
                    and objective.get("location") == location:
                return True
            if kind == "question" and objective.get("target") in nearby:
                return True
            if kind == "investigate_location" and objective.get("target") != location \
                    and go_targets:
                return True
            if kind == "travel" and objective.get("target") != location and go_targets:
                return True
            if kind == "accuse" and accuse is not None \
                    and accuse.get("availability") != "blocked":
                return True
        return False

    def _mystery_accusation_ready(self) -> bool:
        if not self.run or not self.observation \
                or self.run["goal"].get("type") != "mystery_solved":
            return False
        self._sync_failed_accusations()
        evidence = (self.run.get("verification") or {}).get("evidence") or {}
        required = set(evidence.get("required_evidence") or [])
        read = set(evidence.get("read_evidence") or [])
        accuse = next((action for action in self.observation.get("actions", [])
                       if action.get("id") == "accuse"), None)
        return bool(required and required <= read and accuse is not None
                    and accuse.get("availability") != "blocked")

    def _repeated_failed_mystery_accusation(self, decision: Decision) -> bool:
        if decision.action_id != "accuse" or not self.run \
                or self.run["goal"].get("type") != "mystery_solved":
            return False
        self._sync_failed_accusations()
        return any(attempt.get("arguments") == decision.arguments
                   for attempt in self.memory.get("accusation_attempts", []))

    def _sync_failed_accusations(self) -> None:
        if not self.run or self.run["goal"].get("type") != "mystery_solved":
            return
        attempts = self.memory.setdefault("accusation_attempts", [])
        known_attempts = {json.dumps(item.get("arguments") or {}, sort_keys=True)
                          for item in attempts}
        verification = (self.run.get("verification") or {}).get("evidence") or {}
        for accusation in verification.get("accusations") or []:
            if accusation.get("correct"):
                continue
            arguments = {key: accusation[key] for key in ("killer", "victim", "room", "weapon")
                         if key in accusation}
            signature = json.dumps(arguments, sort_keys=True)
            if signature not in known_attempts:
                attempts.append({
                    "arguments": arguments, "code": "ACCUSATION_RECORDED",
                    "explanation": "A prior accusation was recorded as incorrect by the world.",
                })
                known_attempts.add(signature)
        self.memory["accusation_attempts"] = attempts[-8:]

    def remaining(self) -> float:
        if self.run_until_complete:
            return math.inf
        elapsed = time.monotonic() - self.started_clock if self.started_clock is not None else 0
        reserve = min(5, self.budgets.max_seconds * 0.1)
        return max(0, self.budgets.max_seconds - elapsed - reserve)

    async def verify(self, final: bool = False) -> bool:
        if not self.world or not self.run or not self.events:
            raise ValueError("No active world")
        elapsed = time.monotonic() - self.started_clock if self.started_clock is not None else 0
        deadline_remaining = math.inf if self.run_until_complete else self.budgets.max_seconds - elapsed
        if deadline_remaining <= 0:
            raise TimeoutError("No time remains for authoritative goal verification.")
        timeout = min(5, deadline_remaining) if final else min(15, max(0.1, self.remaining()))
        result = goal_result(await self.world.operation(
            "evaluate_goal", {"goal_type": self.run["goal"]["type"]}, timeout))
        self.run["verification"] = result
        self._refresh_goal_progress()
        self.emit("verification", result)
        if result["status"] == "achieved":
            if self.run["goal"]["type"] == "relic_quest_completed":
                self.run["goal"]["status"] = "achieved"
                return False
            stop = self.run.get("village_stop_minute")
            if (self.run["goal"]["type"] == "village_restored"
                    and stop is not None and self.run.get("village_minute", 0) < stop):
                return False
            reason = ("The world verified that this NPC reached the final exit."
                      if self.run["goal"]["type"] in {"actor_outside_start_location", "actor_at_exit_location"}
                      else "The world verified that this NPC achieved its goal.")
            self.finish("succeeded", reason)
            return True
        if result["status"] in {"blocked", "failed"}:
            self.dungeon_master_ruling("episode", "defeat", result.get("reason") or
                                       "The world verified that this objective is blocked.",
                                       [self.events.events[-1]["id"]], "world")
            self.finish("blocked", result.get("reason") or "The world reported the goal cannot currently be completed.")
            return True
        return False

    async def cycle(self) -> None:
        if self.in_flight:
            raise RuntimeError("A cycle is already executing")
        self.in_flight = True
        actions_before = self.run["actions"] if self.run else 0
        selected_turn = False
        automatic = self.run is not None and self.run["status"] == "running"
        try:
            if self.run and self.run.get("pending_dungeon_master_review"):
                await self.review_team_progress(force=True)
                if self.run["status"] in TERMINAL:
                    return
                self.run.pop("pending_dungeon_master_review")
            shared_round = (self.run.get("turn_mode", "round_robin") == "shared_round"
                            and bool(self.agents) and len(self.agents) > 1 and self.world is not None
                            and not self.world.manifest.get("village_scheduler"))
            if shared_round:
                pending = self.run.get("round_pending_actor_ids")
                if not pending:
                    self.run["cycles"] += 1
                    pending = [actor_id for actor_id, saved in self.agents.items()
                               if not (self.run["goal"]["type"] == "all_actors_at_exit_location"
                                       and (saved.get("observation") or {}).get("self", {}).get("location_id")
                                       == self.run["exit_location"])]
                    self.run["round_pending_actor_ids"] = pending.copy()
                    self.run["round_action_index"] = 0
                while self.run.get("round_pending_actor_ids"):
                    if self.run["status"] in TERMINAL:
                        break
                    actor_id = self.run["round_pending_actor_ids"][0]
                    if not await self._select_turn(actor_id):
                        break
                    selected_turn = True
                    self.run["round_action_index"] += 1
                    await self._cycle(advance_cycle=False)
                    if actor_id in self.run.get("round_pending_actor_ids", []):
                        self.run["round_pending_actor_ids"].remove(actor_id)
                    if self.run["status"] in TERMINAL:
                        break
                if not self.run.get("round_pending_actor_ids"):
                    self.run.pop("round_pending_actor_ids", None)
                    self.run["round_action_index"] = 0
            else:
                if not await self._select_turn():
                    return
                selected_turn = True
                await self._cycle()
            self._llm_retry_delay = 2.0
        except LLMUnavailable as error:
            LOGGER.warning("Pausing adventure: %s", error, exc_info=True)
            if not self.run:
                raise
            self.run["status"] = "paused"
            self.run["reason"] = (f"{error} Adventure paused; waiting to reconnect to the LLM."
                                  if automatic else f"{error} Adventure paused; resume when the LLM is available.")
            if error.phase == "decision" and self.agents:
                self.run["next_agent_index"] = list(self.agents).index(self.run["actor_id"])
            elif error.phase == "dungeon_master":
                self.run["pending_dungeon_master_review"] = True
            await self._set_clock(False)
            self._pause_budget()
            self.emit("control", {"command": "pause", "source": "llm_unavailable",
                                  "reason": self.run["reason"]})
            if automatic:
                self._llm_retry_at = time.monotonic() + self._llm_retry_delay
                self._llm_retry_delay = min(self._llm_retry_delay * 2, 60)
        except Exception as error:
            LOGGER.exception("NPC decision/action cycle failed")
            self.emit("error", {"kind": type(error).__name__, "message": self.safe_error(error)})
            self.finish("error", self.safe_error(error))
        finally:
            if (selected_turn and self.run and self.run["status"] == "budget_exceeded" and self.agents
                    and self.run["actions"] == actions_before):
                self.run["next_agent_index"] = list(self.agents).index(self.run["actor_id"])
                self.run["pending_actor_id"] = self.run["actor_id"]
            self.in_flight = False
            self.checkpoint()

    async def _retry_llm(self) -> None:
        if not self.run or self.run["status"] != "paused" or self._llm_retry_at is None:
            return
        try:
            dm = self.dungeon_master_client()
            external = self.config.external_agents.get(self.run["actor_id"])
            if self.run.get("pending_dungeon_master_review"):
                probe = self._call_proxy(dm.health() if dm else self.proxy.models(), "dungeon_master")
            elif external:
                probe = self._call_proxy(ExternalAgentExecutor(external).health())
            else:
                probe = self._call_proxy(self.proxy.models())
            await asyncio.wait_for(probe, timeout=5)
        except (LLMUnavailable, asyncio.TimeoutError):
            LOGGER.info("LLM still unavailable; retrying in %.0f seconds", self._llm_retry_delay)
            self._llm_retry_at = time.monotonic() + self._llm_retry_delay
            self._llm_retry_delay = min(self._llm_retry_delay * 2, 60)
            return
        except (httpx.HTTPStatusError, ValueError, KeyError) as error:
            self._llm_retry_at = None
            self.run["reason"] = f"LLM availability check failed: {self.safe_error(error)} Resume manually after fixing the proxy."
            LOGGER.warning("LLM availability check failed: %s", self.safe_error(error))
            self.checkpoint()
            return
        self._llm_retry_at = None
        await self._command("resume", {})

    async def _instrument_model_request(self, request: Awaitable[ProxyResult], purpose: str,
                                        request_id: str) -> ProxyResult:
        started = time.monotonic()
        completed = False
        usage = None
        error_code = None
        if self.run:
            breakdown = self.run.setdefault("model_call_breakdown", {}).setdefault(
                purpose, {"started": 0, "completed": 0, "failed": 0, "elapsed_ms": 0})
            breakdown["started"] += 1
            self.emit("model_call_started", {"purpose": purpose, "request_id": request_id})
        else:
            breakdown = None
        try:
            result = await request
            lease_result = result
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
                usage = result[1].get("usage")
                lease_result = result[0]
            completed = not isinstance(lease_result, TurnLeaseResult) or lease_result.status == "completed"
            if isinstance(lease_result, TurnLeaseResult) and lease_result.error:
                error_code = lease_result.error.code
            return result
        finally:
            elapsed = round((time.monotonic() - started) * 1000)
            if breakdown is not None:
                breakdown["completed" if completed else "failed"] += 1
                breakdown["elapsed_ms"] += elapsed
                if isinstance(usage, dict):
                    reported = {key: value for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                                if isinstance((value := usage.get(key)), int)
                                and not isinstance(value, bool) and value >= 0}
                    if reported:
                        total_tokens = reported.get("total_tokens")
                        if total_tokens is None:
                            total_tokens = reported.get("prompt_tokens", 0) + reported.get(
                                "completion_tokens", 0)
                        if self.run and total_tokens:
                            self.run["tokens_used"] = int(self.run.get("tokens_used") or 0) + total_tokens
                        totals = breakdown.setdefault("reported_usage", {})
                        for key, value in reported.items():
                            totals[key] = totals.get(key, 0) + value
                        breakdown["usage_reported_requests"] = breakdown.get("usage_reported_requests", 0) + 1
                self.emit("model_call_finished", {
                    "purpose": purpose, "request_id": request_id,
                    "status": "completed" if completed else "failed", "elapsed_ms": elapsed,
                    "usage": usage, "provider_calls": None, "error_code": error_code,
                })

    async def _capture_local_model_identity(self, role: str, agent: Any) -> None:
        if not self.run or not agent or not agent.local_inference or not agent.local_inference.enabled:
            return
        identities = self.run.setdefault("model_identities", {})
        previous = identities.get(role)
        url = urlsplit(agent.llm.base_url)
        if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or not url.port:
            identities[role] = {"status": "unavailable", "reason": "Inference endpoint is not local HTTP."}
            if identities[role] != previous:
                self.emit("model_identity", {"role": role, **identities[role]})
            return
        origin = f"http://[{url.hostname}]:{url.port}" if ":" in url.hostname else f"http://{url.hostname}:{url.port}"
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                props, models, adapters = await asyncio.gather(
                    client.get(origin + "/props"), client.get(origin + "/v1/models"),
                    client.get(origin + "/lora-adapters"))
                for response in (props, models, adapters):
                    response.raise_for_status()
            properties, catalogue, loaded_adapters = props.json(), models.json(), adapters.json()
            if not isinstance(properties, dict) or not isinstance(catalogue, dict):
                raise ValueError("Inference identity response is not an object")
            alias = properties.get("model_alias")
            model_path = properties.get("model_path")
            if (not isinstance(model_path, str) or not isinstance(alias, str)
                    or not isinstance(loaded_adapters, list)
                    or not all(isinstance(item, dict) and isinstance(item.get("path"), str)
                               for item in loaded_adapters)
                    or not isinstance(catalogue.get("data"), list)):
                raise ValueError("Inference identity response is incomplete")
            entry = next((item for item in catalogue["data"]
                          if isinstance(item, dict) and item.get("id") == alias), None)
            if entry is None:
                raise ValueError("Inference model alias was absent from the model catalogue")
            identities[role] = {
                "status": "reported_by_inference", "alias": alias,
                "model_file": Path(model_path).name, "quantization": (entry.get("meta") or {}).get("ftype"),
                "adapters": [{"file": Path(item["path"]).name, "scale": item.get("scale")}
                             for item in loaded_adapters],
                "hash": None,
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            identities[role] = {"status": "unavailable", "reason": type(error).__name__}
        if identities[role] != previous:
            self.emit("model_identity", {"role": role, **identities[role]})

    async def _call_proxy(self, request: Awaitable[ProxyResult],
                          phase: Literal["decision", "dungeon_master"] = "decision",
                          *, purpose: str | None = None, request_id: str | None = None) -> ProxyResult:
        try:
            if purpose is not None:
                if request_id is None:
                    raise ValueError("Instrumented model calls require a request ID")
                return await self._instrument_model_request(request, purpose, request_id)
            return await request
        except (httpx.RequestError, httpx.HTTPStatusError) as error:
            if (isinstance(error, httpx.HTTPStatusError)
                    and error.response.status_code not in {408, 429}
                    and error.response.status_code < 500):
                raise
            raise LLMUnavailable(self.safe_error(error), phase) from error

    async def _cycle(self, *, advance_cycle: bool = True) -> None:
        if not self.run or not self.world or not self.events:
            raise ValueError("No active episode")
        if self.remaining() <= 0 or self._run_budget_exhausted():
            if not await self.verify(final=True):
                self.finish(
                    "budget_exceeded",
                    "Episode token or wall-time budget exhausted."
                    if self.run.get("decision_policy") in {"agency", "strict_agency"}
                    else "Episode action or wall-time budget exhausted.")
            return
        self.observation = observation(await self.world.operation(
            "observe", {}, min(15, max(0.1, self.remaining()))), self.world.session_id)
        clock = self.observation.get("clock")
        if (self.wait_until is not None and clock is not None and clock["seconds"] < self.wait_until
                and self.observation["observation_revision"] == self.wait_revision):
            await asyncio.sleep(0.25)
            return
        self.wait_until, self.wait_revision = None, None
        if clock is not None and clock.get("mode") == "decision_paused" and clock["running"]:
            await self._set_clock(False)
        if advance_cycle:
            self.run["cycles"] += 1
        self.emit("observation", self.observation)
        self.remember(self.observation)
        await self._describe_world_state()
        if await self.verify():
            return
        mode = self.run.get("decision_mode", "hybrid")
        if self.run.get("decision_policy") in {"agency", "strict_agency"}:
            await self._agency_cycle()
            return
        external = self.config.external_agents.get(self.run["actor_id"])
        dependency_decision = (
            await self._dependency_decision()
            if mode != "deterministic" and external is None else None
        )
        self._planning_guidance_only = external is not None
        try:
            planning_brief = ({
                "mode": "dependency_plan", "focus": dependency_decision.justification,
                "action_id": dependency_decision.action_id, "arguments": dependency_decision.arguments,
                "instruction": "Execute the revalidated dependency step, then check the world result.",
            } if dependency_decision is not None else self._objective_planning_brief())
        finally:
            self._planning_guidance_only = False
        if planning_brief is not None:
            planning_brief["observation_revision"] = self.observation.get("observation_revision")
            self.memory["objective_brief"] = planning_brief
            self.emit("objective_planning_brief", planning_brief)
        else:
            self.memory.pop("objective_brief", None)
        investigation_decision = dependency_decision or self._investigation_decision()
        decision = investigation_decision if investigation_decision is not None \
            else self._deterministic_decision() if self._uses_engine_dispatched_decision(mode) else None
        deterministic = decision is not None
        if mode == "deterministic" and decision is None:
            self.finish("blocked", "Deterministic-only decision policy has no valid engine decision for the current observation.")
            return
        if decision is None:
            self.memory.pop("active_typed_step", None)
        if not self.run["model"]:
            if decision is None:
                self.run["model"] = await self.require_task_model("decision")
        decision_model = self.task_model("decision") or self.run["model"]
        repair: str | None = None
        empty_attempts = 0
        memory_tiers: tuple[str | None, str | None] = (("short", "medium")
            if self.config.proxy.use_memory_tiers else (None, None))
        attempt_limit = 0 if decision is not None else 3 if self._mystery_accusation_ready() else 2
        for attempt in range(attempt_limit):
            if decision_model is None:
                decision_model = await self.require_task_model("decision")
                self.run["model"] = decision_model
            if (not self.run_until_complete and self.run["model_calls"] >= self.budgets.max_model_calls) or self.remaining() <= 0:
                if not await self.verify(final=True):
                    self.finish("budget_exceeded", "Model-call or wall-time budget exhausted.")
                return
            memory_tier = memory_tiers[min(attempt, len(memory_tiers) - 1)]
            messages = self.proxy.context(
                self._decision_goal_for_actor(), self.observation, self.memory, repair,
                memory_tier=memory_tier)
            self.emit("proxy_request", {"model": decision_model, "messages": public_proxy_messages(messages), "repair": bool(repair),
                                        "memory_tier": memory_tier if self.config.proxy.use_memory_tiers else "current",
                                        "compression": dict(getattr(self.proxy, "context_diagnostics", {}))})
            self.run["model_calls"] += 1
            self.checkpoint()
            try:
                started = time.monotonic()
                executor = self.agent_executor(self.run["actor_id"])
                external = self.config.external_agents.get(self.run["actor_id"])
                if external is not None:
                    await self._capture_local_model_identity(f"npc:{self.run['actor_id']}", external)
                if external is None:
                    request_id = f"{self.run['id']}:{self.run['cycles']}:{self.run['actor_id']}:{attempt}"
                    seed = self.run.get("decision_seed")
                    if seed is None:
                        decision_result = executor.choose(
                            decision_model, messages, request_id, max(0.1, self.remaining()))
                    else:
                        decision_result = executor.choose(
                            decision_model, messages, request_id, max(0.1, self.remaining()), seed=seed)
                    decision, metadata = await self._call_proxy(
                        decision_result, purpose="decision" if not attempt else "decision_repair",
                        request_id=request_id)
                else:
                    external_model = external.llm.model_for("decision") or decision_model
                    skill_path = self.events.directory / "scenario.json"
                    available_skills = learned_skills.matching(
                        self.data, self.run["scenario_id"], self.run["goal"]["type"],
                        learned_skills.scenario_hash(skill_path),
                        sorted(action["id"] for action in self.observation.get("actions", [])),
                    )
                    skill_payloads = [skill.model_dump(mode="json") for skill in available_skills]
                    if planning_brief and planning_brief.get("action_id"):
                        skill_payloads.insert(0, {
                            "id": "current-objective-guidance",
                            "scenario_id": self.run["scenario_id"],
                            "scenario_hash": learned_skills.scenario_hash(skill_path),
                            "goal_type": self.run["goal"]["type"],
                            "milestone": str(planning_brief.get("focus") or "Current objective"),
                            "trigger_actions": [
                                str(planning_brief["action_id"]),
                            ],
                            "steps": [{
                                "action_id": str(planning_brief["action_id"]),
                                "arguments": dict(planning_brief.get("arguments") or {}),
                                "expected_outcome": str(
                                    planning_brief.get("instruction")
                                    or planning_brief.get("focus")
                                    or "Advance the current objective."
                                ),
                            }],
                            "source_run_id": self.run["id"],
                            "successes": 1,
                            "failures": 0,
                            "status": "verified",
                        })
                    lease = create_turn_lease(
                        run=self.run, actor_id=self.run["actor_id"], messages=messages,
                        observation=self.observation, memory=self.memory, goal=self._decision_goal_for_actor(),
                        timeout_seconds=min(external.lease_timeout_seconds, max(0.1, self.remaining())),
                        model=external_model,
                        available_skills=skill_payloads,
                        cognitive_revision=self.agents.get(self.run["actor_id"], self.run).get("cognitive_revision", 0),
                        decision_seed=self.run.get("decision_seed"),
                    )
                    self.emit("agent_lease", {
                        "lease_id": lease.lease_id, "actor_id": lease.actor_id,
                        "model": external_model, "service_url": external.service_url,
                        "expires_at": lease.expires_at,
                        **({"decision_seed": lease.decision_seed} if lease.decision_seed is not None else {}),
                    })
                    async def choose_external():
                        try:
                            lease_result = await executor.choose_lease(lease)
                            return lease_result, {"usage": getattr(executor, "usage", None)}
                        finally:
                            attempts = getattr(executor, "transport_attempts", None)
                            if attempts is not None:
                                self.emit("agent_lease_transport", {
                                    "lease_id": lease.lease_id, "attempts": attempts,
                                    "retries": max(0, len(attempts) - 1)})

                    result, external_metadata = await self._call_proxy(
                        choose_external(), purpose="decision" if not attempt else "decision_repair",
                        request_id=lease.lease_id)
                    if result.status != "completed" or result.decision is None:
                        detail = result.error.message if result.error else f"Lease ended as {result.status}"
                        if result.error and result.error.code in {"actor_mismatch", "scenario_mismatch"}:
                            raise LLMUnavailable(detail, "decision")
                        if result.error and result.error.code == "model_unavailable":
                            if result.error.retryable:
                                raise LLMUnavailable(f"NPC model unavailable: {detail}", "decision")
                            raise ValueError(f"NPC model request was rejected: {detail}")
                        if result.error and result.error.code == "invalid_model_output":
                            raise ValueError(f"Invalid NPC model output: {detail}")
                        raise EmptyModelResponse(detail)
                    decision, metadata = result.decision, {"lease_id": result.lease_id,
                                                            "model_calls": result.model_calls,
                                                            "model": result.model,
                                                            "usage": external_metadata["usage"]}
                    if result.checkpoint is not None:
                        agent = self.agents.get(self.run["actor_id"], self.run)
                        agent["cognitive_revision"] = result.checkpoint.revision
                    self.run["active_agent_lease_id"] = result.lease_id
                self.emit("decision", {**decision.model_dump(mode="json"), **metadata,
                                       **({"decision_seed": self.run["decision_seed"]}
                                          if self.run.get("decision_seed") is not None else {}),
                                       "latency_ms": round((time.monotonic() - started) * 1000)})
                normalized, changed = self._normalize_decision(decision)
                if changed and external is None:
                    self.emit("loop_recovery", {
                        "rejected_action_id": decision.action_id,
                        "rejected_arguments": decision.arguments,
                        "replacement_action_id": normalized.action_id,
                        "replacement_arguments": normalized.arguments,
                    })
                    decision, deterministic = normalized, False
                if self._repeated_failed_mystery_accusation(decision):
                    raise ValueError(
                        "That exact accusation was already rejected. Change at least one of killer, room, "
                        "victim or weapon and justify the changed field from the four read clues. "
                        "Do not infer a murder room or weapon solely from where an object was found.")
                active_brief = self.memory.get("objective_brief") or {}
                following_brief = (active_brief.get("observation_revision")
                                   == self.observation.get("observation_revision")
                                   and active_brief.get("observation_revision") is not None
                                   and active_brief.get("action_id") == decision.action_id
                                   and (active_brief.get("arguments") or {}) == decision.arguments)
                prerequisite = None if external is not None else (self._jammed_tool_decision()
                                or self._unsafe_recipe_safety_decision(decision)
                                or self._lock_prerequisite_decision(include_unlocked=not following_brief)
                                or self._safe_recipe_decision()
                                or self._authoritative_game_decision(decision)
                                or self._blocking_need_decision() or self._treasure_return_decision()
                                or self._skill_prerequisite_decision(supplies_only=True)
                                or (self._objective_priority_decision()
                                    if decision.action_id == "go" and self.run.get("goal", {}).get("type") in {
                                        "actor_at_exit_location", "actor_outside_start_location"} else None)
                                or (((None if self.run.get("goal", {}).get("type")
                                       == "all_actors_at_exit_location" else self._objective_priority_decision())
                                      or self._skill_prerequisite_decision() or self._new_frontier_decision())
                                    if self._new_frontier_target() else None)
                                or (self._skill_prerequisite_decision() or self._unexplored_route_decision()
                                    if (self.memory.get("navigation_stagnation") or {}).get("replans") else None))
                if prerequisite is not None and (
                        prerequisite.action_id != decision.action_id
                        or prerequisite.arguments != decision.arguments):
                    self.emit("loop_recovery", {
                        "rejected_action_id": decision.action_id,
                        "rejected_arguments": decision.arguments,
                        "replacement_action_id": prerequisite.action_id,
                        "replacement_arguments": prerequisite.arguments,
                    })
                    decision, deterministic = prerequisite, True
                descriptor = next((a for a in self.observation["actions"] if a["id"] == decision.action_id), None)
                brief = self.memory.get("objective_brief") or {}
                if self._mystery_accusation_ready() and decision.action_id != "accuse":
                    raise ValueError(
                        "All required mystery evidence is read and the accusation action is available. "
                        "Do not move or inspect again; submit a complete accusation from the collected evidence.")
                if external is None and brief.get("mode") == "exit_route" and brief.get("action_id") == "go":
                    go = next((item for item in self.observation.get("actions", [])
                               if item.get("id") == "go"), None)
                    replacement = (self._validated_deterministic_action(
                        go, "go", brief.get("arguments") or {}, brief.get("focus", ""),
                        "exit-route") if go is not None else None)
                    if replacement is not None and (
                            decision.action_id != replacement.action_id
                            or decision.arguments != replacement.arguments):
                        self.emit("loop_recovery", {
                            "rejected_action_id": decision.action_id,
                            "rejected_arguments": decision.arguments,
                            "replacement_action_id": replacement.action_id,
                            "replacement_arguments": replacement.arguments,
                        })
                        decision, deterministic = replacement, True
                        descriptor = go
                if external is None and (descriptor is None or decision.action_id == "go"):
                    replacement = (self._skill_prerequisite_decision()
                                   if prerequisite is None and (
                                       descriptor is None and decision.action_id == "say"
                                       or decision.action_id == "go") else None)
                    if (replacement is None and brief.get("mode") == "exit_route"
                            and brief.get("action_id") == "go"):
                        go = next((item for item in self.observation.get("actions", [])
                                   if item.get("id") == "go"), None)
                        replacement = (self._validated_deterministic_action(
                            go, "go", brief.get("arguments") or {}, brief.get("focus", ""),
                            "exit-route") if go is not None else None)
                    if replacement is None:
                        if descriptor is None:
                            replacement = self._deterministic_decision()
                            if replacement is not None:
                                replacement_descriptor = next((a for a in self.observation["actions"]
                                    if a["id"] == replacement.action_id), None)
                                if replacement_descriptor is None:
                                    replacement = None
                            if (replacement is None and self.world.manifest.get("village_full_rules")
                                    and self.run.get("goal", {}).get("type") == "village_snapshot_completed"):
                                replacement = self._safe_invalid_action_fallback()
                            if replacement is None:
                                raise ValueError("Select an action from the current advertised action IDs.")
                    if replacement is not None and (
                            replacement.action_id != decision.action_id
                            or replacement.arguments != decision.arguments):
                        self.emit("loop_recovery", {
                            "rejected_action_id": decision.action_id,
                            "rejected_arguments": decision.arguments,
                            "replacement_action_id": replacement.action_id,
                            "replacement_arguments": replacement.arguments,
                        })
                        decision, deterministic = replacement, True
                        descriptor = next((a for a in self.observation["actions"]
                                           if a["id"] == decision.action_id), None)
                if self._repeats_confirmed_no_change(decision) or (
                        prerequisite is None and not following_brief
                        and self._repeats_travel_cycle(decision)):
                    replacement = self._loop_recovery_decision(decision)
                    if replacement is None:
                        raise ValueError(
                            "Do not repeat an action with arguments that already returned NO_CHANGE under the same conditions."
                        )
                    self.emit("loop_recovery", {
                        "rejected_action_id": decision.action_id,
                        "rejected_arguments": decision.arguments,
                        "replacement_action_id": replacement.action_id,
                        "replacement_arguments": replacement.arguments,
                    })
                    decision, deterministic = replacement, True
                    descriptor = next((a for a in self.observation["actions"]
                                       if a["id"] == decision.action_id), None)
                if self._inspection_is_redundant(decision):
                    target = decision.arguments.get("target")
                    raise ValueError(
                        f"{target} has already been inspected in its current state. "
                        "Only inspect it again after a successful action changes it."
                    )
                if descriptor is None:
                    raise ValueError("Select an action from the current advertised action IDs.")
                if (self.world.manifest.get("village_full_rules") and descriptor["availability"] == "blocked"
                        and decision.action_id in {"village_work", "village_cook_fish", "village_grow_hay",
                                                  "village_gather_herbs", "village_fell_logs"}):
                    raise ValueError(f"Do not attempt unavailable work: {descriptor['reason']}. Prefer a clear wait or resolve the prerequisite.")
                validate(decision.arguments, descriptor["arguments_schema"])
                self.emit("validation", {"valid": True, "action_id": decision.action_id})
                break
            except EmptyModelResponse as error:
                empty_attempts += 1
                self.emit("validation", {"valid": False, "error": str(error), "attempt": attempt + 1})
                if empty_attempts == 2:
                    raise LLMUnavailable("Two empty model decisions; no action was dispatched", "decision") from error
                repair = str(error)
                await asyncio.sleep(0.5)
            except (ValidationError, SchemaError, ValueError, KeyError, IndexError) as error:
                repair = self.safe_error(error)
                self.emit("validation", {"valid": False, "error": repair, "attempt": attempt + 1})
                self.dungeon_master_ruling("action", "rejected", repair, [self.events.events[-1]["id"]], "validation")
                if attempt == attempt_limit - 1:
                    replacement = self._loop_recovery_decision(decision) if decision is not None else None
                    if replacement is not None:
                        descriptor = next((action for action in self.observation["actions"]
                                           if action["id"] == replacement.action_id), None)
                        if descriptor is not None and descriptor.get("availability") != "blocked":
                            validate(replacement.arguments, descriptor["arguments_schema"])
                            self.emit("loop_recovery", {
                                "rejected_action_id": decision.action_id,
                                "rejected_arguments": decision.arguments,
                                "replacement_action_id": replacement.action_id,
                                "replacement_arguments": replacement.arguments,
                                "reason": "Model repair failed; use a validated current recovery step.",
                            })
                            decision, deterministic = replacement, True
                            self.emit("validation", {"valid": True, "action_id": decision.action_id})
                            break
                    repairs = "one repair" if attempt_limit == 2 else f"{attempt_limit - 1} repairs"
                    raise ValueError(f"Decision remained invalid after {repairs}: {repair}") from error
        if decision is None:
            raise ValueError("No valid model decision")
        long_memory = memory_context(self.memory, "long")
        known_entities = long_memory.get("known_entities") or {}
        known_locations = long_memory.get("visited_locations") or {}
        referenced = sorted({str(value) for value in decision.arguments.values()
                             if isinstance(value, (str, int, float, bool))})
        self.emit("decision_memory_validation", {
            "memory_tier": "long",
            "referenced_entities": [value for value in referenced if value in known_entities],
            "referenced_locations": [value for value in referenced if value in known_locations],
            "known_entities_checked": len(known_entities),
            "enduring_facts_checked": len(long_memory.get("enduring_facts") or []),
            "validated": True,
        })
        if self.remaining() <= 0:
            if not await self.verify(final=True):
                self.finish("budget_exceeded", "Wall-time budget exhausted before action dispatch.")
            return
        request = {"request_id": uuid4().hex,
                   "expected_observation_revision": self.observation["observation_revision"],
                   "action_id": decision.action_id, "arguments": decision.arguments}
        self.emit("action_request", request)
        goal_was_revealed = self.run["goal"].get("revealed", True)
        self.run["actions"] += 1
        self.checkpoint()
        result = None
        for attempt in range(3):
            try:
                result = action_result(await self.world.operation(
                    "act", request, min(15, max(0.1, self.remaining()))),
                    request["request_id"], self.world.session_id)
                break
            except TimeoutError:
                if attempt == 2 or not self.world.manifest.get("idempotent_actions") or self.remaining() <= 0:
                    raise
                self.emit("retry", {"request_id": request["request_id"], "attempt": attempt + 1})
        if result is None:
            raise ValueError("World returned no action result")
        self._accept_action_result(request, result, decision, goal_was_revealed)
        await self._describe_adjudication(request["request_id"])
        await self._describe_action_result(request, result)
        if await self.verify(final=self.remaining() <= 0):
            return
        if self._navigation_stagnation():
            await self._command("pause", {})
            self.run["reason"] = "Navigation paused after two windows without new knowledge or objective progress."
            self.emit("planning_stalled", {"reason": self.run["reason"]})
            self.checkpoint()
            return
        dm_config = DungeonMasterConfig.model_validate((self.run.get("dungeon_master") or {}).get("config") or {})
        if (not deterministic or dm_config.review_cadence != "rounds" or dm_config.review_interval_rounds != 1
                or self.run["actions"] - self.run.get("dungeon_master", {}).get("last_review_action", 0) >= 12):
            await self.review_team_progress()
        if self.run["status"] in TERMINAL:
            return
        pattern = json.dumps([decision.action_id, decision.arguments, result["outcome"], result["code"]], sort_keys=True)
        if (result["outcome"] == "APPLIED" and self.memory["recent"][-1].get("made_progress", True)
                or result["code"] in {"WAITING", "STALE_OBSERVATION"}):
            self.patterns = []
            if self.memory["recent"][-1].get("made_progress", False):
                self.replan_count = 0
        else:
            self.patterns.append(pattern)
        if Counter(self.patterns)[pattern] >= self.budgets.repetition_window:
            self.patterns = []
            self.replan_count += 1
            self.memory["replan_warning"] = "Repeated non-progress. Choose another way to advance or learn."
            self.emit("replan", {"reason": self.memory["replan_warning"]})
            if self.replan_count >= 2:
                self.finish("stalled", "Two repeated non-progress windows exhausted.")
        if self.run["status"] not in TERMINAL and (
                self.remaining() <= 0 or (not self.run_until_complete and self.run["actions"] >= self.budgets.max_actions)):
            self.finish("budget_exceeded", "Episode budget exhausted without verified completion.")
        if self.run["status"] == "running" and self.wait_until is not None and not self._continuous_clock():
            await self._set_clock(True)

    async def _describe_action_result(self, request: dict[str, Any], result: dict[str, Any]) -> None:
        if not self.run or not self.events or self.run.get("player_controlled"):
            return
        proxy_config = AppConfig.model_validate(self.run["config"]).proxy
        if proxy_config.action_context_mode == "structured":
            return
        if (not self.run_until_complete and self.run["model_calls"] >= self.budgets.max_model_calls) \
                or self.remaining() <= 0:
            self.emit("action_context_error", {
                "request_id": request["request_id"], "message": "Contextual description skipped: model budget exhausted."
            })
            return
        dm = self.dungeon_master_client()
        model = dm.model if dm else await self.require_task_model("text_generation")
        messages = self.proxy.action_context_context(
            actor=self.run["actor_id"], action=request, result=result, memory=self.memory)
        self.emit("action_context_request", {
            "request_id": request["request_id"], "model": model,
            "compression": dict(getattr(self.proxy, "context_diagnostics", {})),
        })
        self.run["model_calls"] += 1
        self.checkpoint()
        try:
            request_id = f"{self.run['id']}:action-context:{request['request_id']}"
            timeout = max(0.1, self.remaining())
            operation = (dm.describe("action_context", messages, request_id, timeout) if dm
                         else self.proxy.action_context(model, messages, request_id, timeout))
            context, metadata = await self._call_proxy(
                operation, purpose="action_context", request_id=request_id)
            recent = self.memory.get("recent")
            if recent:
                for item in reversed(recent):
                    if item.get("action_id") == request["action_id"]:
                        item["contextual_description"] = context.description
                        break
            self._save_agent()
            self.checkpoint()
            self.emit("action_context", {
                "request_id": request["request_id"], "description": context.description, **metadata,
            })
        except (LLMUnavailable, EmptyModelResponse, ValidationError, ValueError) as error:
            self.emit("action_context_error", {
                "request_id": request["request_id"], "message": self.safe_error(error),
            })

    async def _describe_adjudication(self, request_id: str) -> None:
        if not self.run or not self.events:
            return
        ruling = next((event for event in reversed(self.events.events)
                       if event["kind"] == "dungeon_master_ruling" and event["payload"].get("scope") == "action"), None)
        action_result_event = next((
            event for event in reversed(self.events.events)
            if event["kind"] == "action_result"
            and event["payload"].get("request_id") == request_id
        ), None)
        dm = self.dungeon_master_client()
        if ruling is None or (dm is None and not hasattr(self.proxy, "adjudication_context")):
            return
        dm_config = DungeonMasterConfig.model_validate(
            (self.run.get("dungeon_master") or {}).get("config") or {})
        result = action_result_event.get("payload") if action_result_event else {}
        narration = dm_config.action_narration
        milestone = result.get("outcome") == "APPLIED" and (
            result.get("code") in {
                "UNLOCKED", "BROKEN", "PREPARED", "COMPLETED", "DELIVERED",
                "INSPECTED", "ROUND_REVEALED", "MATCH_COMPLETE",
            }
            or bool((self.memory.get("recent") or [{}])[-1].get("made_progress")))
        if narration == "off" or (
                narration == "changed" and result.get("outcome") != "APPLIED"
                or narration == "milestones" and not milestone):
            self.emit("adjudication_context_skipped", {
                "request_id": request_id,
                "mode": narration,
                "outcome": result.get("outcome"),
                "code": result.get("code"),
            })
            return
        cache_key = json.dumps({
            "outcome": result.get("outcome"),
            "code": result.get("code"),
            "explanation": result.get("explanation"),
        }, sort_keys=True, separators=(",", ":"))
        cache = self.memory.setdefault("dm_narration_cache", {})
        if dm_config.cache_action_narration and cache_key in cache:
            self.emit("adjudication_context_cached", {
                "request_id": request_id,
                "ruling_event_id": ruling["id"],
                "description": cache[cache_key],
                "model": "cache",
            })
            return
        if (not self.run_until_complete and self.run["model_calls"] >= self.budgets.max_model_calls) \
                or self.remaining() <= 0:
            return
        model = dm_config.narration_model or (
            dm.model if dm else await self.require_task_model("text_generation"))
        messages = self.proxy.adjudication_context_context(ruling=ruling["payload"])
        self.run["model_calls"] += 1
        self.checkpoint()
        try:
            correlation_id = f"{self.run['id']}:adjudication-context:{request_id}"
            timeout = max(0.1, self.remaining())
            operation = (dm.describe(
                "adjudication", messages, correlation_id, timeout,
                model=dm_config.narration_model) if dm
                         else self.proxy.adjudication_context(model, messages, correlation_id, timeout))
            context, metadata = await self._call_proxy(
                operation, purpose="adjudication_context", request_id=correlation_id)
            self.emit("adjudication_context", {
                "request_id": request_id, "ruling_event_id": ruling["id"],
                "description": context.description, **metadata,
            })
            if dm_config.cache_action_narration:
                cache[cache_key] = context.description
                self.memory["dm_narration_cache"] = dict(list(cache.items())[-32:])
        except (LLMUnavailable, EmptyModelResponse, ValidationError, ValueError) as error:
            self.emit("adjudication_context_error", {
                "request_id": request_id, "message": self.safe_error(error),
            })

    async def _describe_world_state(self) -> None:
        if not self.run or not self.events or not self.observation or self.run.get("player_controlled"):
            return
        from npc_sim.prompt_context import authoritative_world_state_summary
        snapshot = self.status()["world"]
        if snapshot is not None:
            self.emit("world_state_context", {
                "source_observation_event_id": self.events.events[-1]["id"],
                "description": authoritative_world_state_summary(snapshot),
                "model": "engine",
                "details": self._world_state_context_details(snapshot),
            })
            return
        if (not self.run_until_complete and self.run["model_calls"] >= self.budgets.max_model_calls) \
                or self.remaining() <= 0:
            return
        dm = self.dungeon_master_client()
        if dm is None and not hasattr(self.proxy, "describe_world_state"):
            return
        model = dm.model if dm else await self.require_task_model("text_generation")
        messages = self.proxy.world_state_context(
            observation=self.observation, world_state=self.status()["world"])
        self.run["model_calls"] += 1
        self.checkpoint()
        try:
            request_id = f"{self.run['id']}:world-state-context"
            timeout = max(0.1, self.remaining())
            operation = (dm.describe("world_context", messages, request_id, timeout) if dm
                         else self.proxy.describe_world_state(model, messages, request_id, timeout))
            context, metadata = await self._call_proxy(
                operation, purpose="world_context", request_id=request_id)
            self.emit("world_state_context", {
                "source_observation_event_id": self.events.events[-1]["id"],
                "description": context.description, **metadata,
            })
        except (LLMUnavailable, EmptyModelResponse, ValidationError, ValueError) as error:
            self.emit("world_state_context_error", {"message": self.safe_error(error)})

    @staticmethod
    def _world_state_context_details(snapshot: dict[str, Any]) -> dict[str, Any]:
        actors = []
        for actor_id, actor in (snapshot.get("actors") or {}).items():
            if not isinstance(actor, dict):
                continue
            actors.append({
                "id": actor_id,
                "location": actor.get("location_id"),
                "inventory": copy.deepcopy(actor.get("inventory") or []),
            })
        entities = []
        retained = (
            "id", "name", "kind", "location", "destination", "open", "locked",
            "broken", "health", "max_health", "damage", "inventory_units",
        )
        for entity_id, entity in (snapshot.get("entities") or {}).items():
            if not isinstance(entity, dict):
                continue
            entities.append({
                "id": entity_id,
                **{field: entity[field] for field in retained if field != "id" and field in entity},
            })
        return {
            "revision": snapshot.get("revision"),
            "actors": sorted(actors, key=lambda item: str(item["id"])),
            "entities": sorted(entities, key=lambda item: str(item["id"])),
        }

    async def _agency_cycle(self) -> None:
        if not self.run or not self.observation or not self.world or not self.events:
            raise ValueError("No active agency episode")
        policy = AgencyConfig.model_validate(self.run.get("agency") or {})
        self._expire_agency_route_intent()
        strict = self.run.get("decision_policy") == "strict_agency"
        self._refresh_agency_dependency_tracks(phase="pre_action")
        seed = int(self.run.get("decision_seed", policy.seed))
        failed = set() if strict else self._agency_failed_signatures()
        self.memory.pop("objective_brief", None)
        solver_choice = self._agency_solver_choice() if policy.record_solver_choice else None
        expanded = False
        full_law_expansion = False
        blocked: dict[str, Any] | None = None
        vetoes = 0
        failures = 0
        safety_confirmations: set[str] = set()
        selected, queued_candidate = self._agency_queued_plan_decision(policy, failed)
        choice_details: dict[str, Any] | None = (
            {
                "situation": agency.situation(self.memory),
                "dependency_tracks": copy.deepcopy(
                    self.memory.get("dependency_tracks") or []),
                "shortlist": [],
                "probability_distribution": {},
                "temperature": policy.temperature,
                "seed": seed,
                "sampled_letter": None,
                "reason": "Execute the previously validated NPC plan step.",
                "usage": None,
                "npc_plan_step": True,
                "vetoes": 0,
            } if selected is not None else None)
        issued_by = "npc"
        while selected is None:
            candidates, _ = agency.shortlist(
                self.observation, self.memory, failed, seed + self.run["cycles"],
                policy.shortlist_min, policy.shortlist_max,
                expanded=expanded or strict,
                semantic_candidate_tags=policy.semantic_candidate_tags,
                law_only=strict or full_law_expansion)
            frontier = agency.frontier_summary(self.observation, self.memory)
            if frontier.exhausted_cycles and not strict:
                key = json.dumps(frontier.exhausted_cycles, sort_keys=True)
                if self.memory.get("last_frontier_cycle_event") != key:
                    self.memory["last_frontier_cycle_event"] = key
                    self.emit("agency_frontier_cycle", {
                        "cycles": [cycle for cycle in frontier.exhausted_cycles],
                    })
            options = agency.option_record(candidates, include_other=not expanded and not strict)
            if not candidates:
                active_intent = self.memory.pop("route_intent", None)
                if active_intent is not None:
                    self.emit("agency_route_intent_expired", {
                        "intent": active_intent,
                        "reason": (
                            "No advertised action currently advances the earned intent."
                        ),
                    })
                    continue
                if not expanded and not strict:
                    expanded = True
                    full_law_expansion = True
                    self.emit("agency_menu_expanded", {
                        "reason": "Filtered shortlist contained no candidates.",
                        "full_legal_menu": True,
                    })
                    continue
                break
            situation_block = agency.situation(self.memory, blocked=blocked)
            self.memory["situation"] = situation_block
            profile = self.memory.get("agent_profile") or {}
            profile_name = str(profile.get("name") or self.run["actor_id"])
            messages = agency.agency_messages(
                profile_name, profile, self._decision_goal_for_actor(),
                self.observation, self.memory, options, situation_block,
                prompt_guardrails=policy.prompt_guardrails,
                notebook_updates=policy.notebook_updates,
                plan_steps=policy.plan_steps and policy.plan_steps_max > 0,
                route_intents=policy.route_intents,
                strict=strict)
            letters = [option["letter"] for option in options]
            decision_model = self.task_model("decision") or self.run.get("model")
            external = self.config.external_agents.get(self.run["actor_id"])
            agency_proxy = Proxy(external.llm) if external is not None else self.proxy
            decision_model = external.llm.model_for("decision") if external is not None else decision_model
            if not decision_model:
                decision_model = await self.require_task_model("decision")
                self.run["model"] = decision_model
            attempt = failures + vetoes + len(safety_confirmations)
            request_id = f"{self.run['id']}:{self.run['cycles']}:{self.run['actor_id']}:{attempt}"
            self.emit("proxy_request", {
                "model": decision_model,
                "messages": public_proxy_messages(messages),
                "repair": blocked is not None,
                "memory_tier": "agency",
                "compression": {"effective_mode": "agency"},
            })
            self.run["model_calls"] += 1
            self.checkpoint()
            try:
                if external is not None:
                    await self._capture_local_model_identity(f"npc:{self.run['actor_id']}", external)
                choice, metadata = await self._call_proxy(
                    agency_proxy.choose_agency(
                        decision_model, messages, request_id, max(0.1, self.remaining()),
                        letters=letters, seed=seed, temperature=policy.temperature,
                        allow_notes=policy.notebook_updates,
                        plan_steps_max=policy.plan_steps_max if policy.plan_steps else 0,
                        require_route_intent=policy.route_intents,
                        require_notebook_entry=(
                            policy.notebook_updates
                            and any(
                                entry.get("action_id") == "read"
                                and entry.get("outcome") == "APPLIED"
                                for entry in (self.memory.get("recent") or [])[-1:]
                            )
                        )),
                    purpose="decision" if not failures and not vetoes else "decision_repair",
                    request_id=request_id)
                sampled_letter, distribution = agency.sampled_choice(
                    choice, letters, metadata.get("choice_logprobs"),
                    policy.temperature, seed + self.run["cycles"] * 10_000 + failures + vetoes)
                option = next(item for item in options if item["letter"] == sampled_letter)
                if option["action_id"] == "other":
                    if expanded:
                        raise ValueError("The expanded menu cannot contain an other option.")
                    expanded = True
                    blocked = None
                    self.emit("agency_menu_expanded", {
                        "source_letter": sampled_letter,
                        "probability_distribution": distribution,
                    })
                    continue
                candidate = next(
                    item for item in candidates
                    if item.action_id == option["action_id"] and item.arguments == option["arguments"])
                candidate_decision = agency.as_decision(candidate, choice)
                original_reflection_choice = choice
                original_reflection_candidate = candidate
                original_reflection_decision = candidate_decision
                original_reflection_option = option
                reflection_metadata = []
                for reflection_attempt in range(2):
                    reflection_reason = self._agency_reflection_reason(
                        candidate_decision, candidate)
                    if not policy.action_reflection or not reflection_reason:
                        break
                    try:
                        choice, candidate, candidate_decision, detail = (
                            await self._reflect_agency_choice(
                                agency_proxy, decision_model, letters, seed, policy,
                                options, candidates, option, choice, candidate,
                                reflection_reason, request_id,
                                failures + vetoes + reflection_attempt)
                        )
                        reflection_metadata.append(detail)
                        option = next(
                            item for item in options
                            if item["action_id"] == candidate.action_id
                            and item["arguments"] == candidate.arguments)
                    except (LLMUnavailable, EmptyModelResponse, ValidationError, ValueError) as error:
                        reflection_metadata.append({
                            "trigger": reflection_reason,
                            "skipped": True,
                            "reason": self.safe_error(error),
                        })
                        choice = original_reflection_choice
                        candidate = original_reflection_candidate
                        candidate_decision = original_reflection_decision
                        option = original_reflection_option
                        self.emit("agency_reflection_skipped", reflection_metadata[-1])
                        if (
                            isinstance(reflection_reason, str)
                            and reflection_reason.startswith("IRREVERSIBLE:")
                        ):
                            raise
                        if reflection_attempt == 0:
                            continue
                        break
                remaining_reflection_reason = self._agency_reflection_reason(
                    candidate_decision, candidate)
                if (
                    candidate is not original_reflection_candidate
                    and remaining_reflection_reason
                ):
                    reflection_metadata.append({
                        "trigger": remaining_reflection_reason,
                        "skipped": True,
                        "reason": "The reflected alternative remained suspicious.",
                    })
                    self.emit("agency_reflection_skipped", reflection_metadata[-1])
                    choice = original_reflection_choice
                    candidate = original_reflection_candidate
                    candidate_decision = original_reflection_decision
                    option = original_reflection_option
                veto_reason = self._agency_veto_reason(candidate_decision, candidate, policy)
                if veto_reason is not None:
                    failed.add(agency.failure_signature(
                        candidate_decision.action_id,
                        candidate_decision.arguments))
                    vetoes += 1
                    self.emit("agency_veto", {
                        "action_id": candidate_decision.action_id,
                        "arguments": candidate_decision.arguments,
                        "reason": veto_reason, "attempt": vetoes,
                    })
                    if vetoes >= policy.max_vetoes_per_turn:
                        break
                    blocked = {
                        "action": candidate_decision.action_id,
                        "target": candidate_decision.arguments.get("target"),
                        "reason": veto_reason,
                    }
                    continue
                safety_signature = agency.failure_signature(
                    candidate.action_id, candidate.arguments)
                if (
                    policy.destructive_action_confirmation
                    and candidate.requires_confirmation
                    and safety_signature not in safety_confirmations
                    and len(safety_confirmations) < policy.max_safety_confirmations
                ):
                    safety_confirmations.add(safety_signature)
                    blocked = {
                        "action": candidate.action_id,
                        "target": candidate.arguments.get("target"),
                        "reason": (
                            "Dungeon Master safety confirmation required: "
                            f"{candidate.safety_reason or candidate.warning} "
                            "Choose the same action only if you confirmed it is necessary and expendable."
                        ),
                    }
                    self.emit("agency_safety_confirmation", {
                        "action_id": candidate.action_id,
                        "arguments": candidate.arguments,
                        "warning": candidate.warning,
                        "attempt": len(safety_confirmations),
                    })
                    continue
                selected = candidate_decision
                self._update_agency_notebook(choice, policy)
                self._accept_agency_dependency_plans(choice.dependency_plans)
                if policy.route_intents and not self._update_agency_route_intent(
                        choice, None if strict else candidate):
                    if candidate is not original_reflection_candidate:
                        reflection_metadata.append({
                            "trigger": "reflected_route_intent",
                            "skipped": True,
                            "reason": (
                                "The reflected action did not have a valid earned route intent."
                            ),
                        })
                        self.emit(
                            "agency_reflection_skipped", reflection_metadata[-1])
                        choice = original_reflection_choice
                        candidate = original_reflection_candidate
                        candidate_decision = original_reflection_decision
                        option = original_reflection_option
                    if not self._update_agency_route_intent(choice, candidate):
                        raise ValueError(
                            "Route intent must cite an earned frontier, item, prerequisite, "
                            "or objective location."
                        )
                    selected = candidate_decision
                if policy.plan_steps and choice.plan_steps and self._agency_at_subgoal_boundary():
                    self.memory["agency_plan_steps"] = [
                        step.model_dump(mode="json") for step in choice.plan_steps[:policy.plan_steps_max]
                    ]
                choice_details = {
                    "situation": situation_block,
                    "dependency_tracks": copy.deepcopy(
                        self.memory.get("dependency_tracks") or []),
                    "shortlist": options,
                    "probability_distribution": distribution,
                    "temperature": policy.temperature,
                    "seed": seed,
                    "sampled_letter": sampled_letter,
                    "reason": choice.reason,
                    "usage": metadata.get("usage"),
                    "reflection": reflection_metadata,
                    "vetoes": vetoes,
                    "safety_confirmations": len(safety_confirmations),
                    "confirmed_destructive_action": safety_signature in safety_confirmations,
                    "npc_plan_steps": [
                        step.model_dump(mode="json") for step in choice.plan_steps
                    ],
                    "route_intent": (
                        choice.route_intent.model_dump(mode="json")
                        if choice.route_intent is not None else None
                    ),
                }
            except (LLMUnavailable, EmptyModelResponse, ValidationError, ValueError) as error:
                failures += 1
                self.emit("agency_model_failure", {
                    "attempt": failures, "reason": self.safe_error(error),
                })
                blocked = {
                    "action": "model_response",
                    "target": None,
                    "reason": self.safe_error(error),
                }
                if failures >= 2:
                    break
        if selected is None:
            if strict or solver_choice is None:
                self.finish("blocked", "Agency mode could not obtain a valid NPC or solver decision.")
                return
            selected = solver_choice
            issued_by = "controller"
            self._agency_mark_controller_action()
            choice_details = {
                "situation": agency.situation(self.memory, blocked=blocked),
                "dependency_tracks": copy.deepcopy(
                    self.memory.get("dependency_tracks") or []),
                "shortlist": [],
                "probability_distribution": {},
                "temperature": policy.temperature,
                "seed": seed,
                "sampled_letter": None,
                "reason": "Controller fallback after two failed model responses or the veto limit.",
                "usage": None,
                "fallback": {
                    "kind": "solver_choice",
                    "vetoes": vetoes,
                    "model_failures": failures,
                },
            }
        solver_record = (
            {"action_id": solver_choice.action_id, "arguments": solver_choice.arguments}
            if solver_choice is not None else None)
        matches = (
            solver_choice is not None
            and solver_choice.action_id == selected.action_id
            and solver_choice.arguments == selected.arguments)
        decision_event = {
            **selected.model_dump(mode="json"),
            **(choice_details or {}),
            "structured_notebook": copy.deepcopy(
                self.memory.get("notebook_entries") or []),
            "dependency_tracks": copy.deepcopy(
                self._display_agency_dependency_tracks()),
            "issued_by": issued_by,
            "solver_choice": solver_record,
            "matches_solver_choice": matches,
        }
        self.emit("decision", decision_event)
        request = {
            "request_id": uuid4().hex,
            "expected_observation_revision": self.observation["observation_revision"],
            "action_id": selected.action_id,
            "arguments": selected.arguments,
        }
        self.emit("action_request", {**request, "issued_by": issued_by})
        goal_was_revealed = self.run["goal"].get("revealed", True)
        self.run["actions"] += 1
        self.checkpoint()
        result = None
        for attempt in range(3):
            try:
                result = action_result(await self.world.operation(
                    "act", request, min(15, max(0.1, self.remaining()))),
                    request["request_id"], self.world.session_id)
                break
            except TimeoutError:
                if attempt == 2 or not self.world.manifest.get("idempotent_actions") or self.remaining() <= 0:
                    raise
                self.emit("retry", {"request_id": request["request_id"], "attempt": attempt + 1})
        if result is None:
            raise ValueError("World returned no action result")
        self._accept_action_result(request, result, selected, goal_was_revealed)
        await self._describe_action_result(request, result)
        if await self.verify(final=self.remaining() <= 0):
            return
        if self.remaining() <= 0 or self._run_budget_exhausted():
            self.finish(
                "budget_exceeded",
                "Episode token budget exhausted without verified completion."
                if self.run.get("decision_policy") in {"agency", "strict_agency"}
                else "Episode budget exhausted without verified completion.")

    def _run_budget_exhausted(self) -> bool:
        if not self.run or self.run_until_complete:
            return False
        if self.run.get("decision_policy") in {"agency", "strict_agency"}:
            config = AgencyConfig.model_validate(self.run.get("agency") or {})
            return int(self.run.get("tokens_used") or 0) >= config.token_budget
        return self.run["actions"] >= self.budgets.max_actions

    def _agency_solver_choice(self) -> Decision | None:
        self._planning_guidance_only = True
        try:
            return self._deterministic_decision()
        finally:
            self._planning_guidance_only = False

    def _update_agency_notebook(
            self, choice: AgencyChoice, policy: AgencyConfig) -> None:
        if not policy.notebook_updates:
            return
        earned = set(self.memory.get("known_entities") or {})
        earned.update((self.memory.get("visited_locations") or {}).keys())
        earned.update(
            entity.get("id")
            for entity in (self.observation or {}).get("visible_entities") or []
            if entity.get("id")
        )
        earned.update(
            item.get("id")
            for item in (self.observation or {}).get("self", {}).get("inventory") or []
            if item.get("id")
        )
        entries = [
            dict(entry) for entry in (self.memory.get("notebook_entries") or [])
            if isinstance(entry, dict)
        ]
        incoming = [
            entry.model_dump(mode="json")
            for entry in choice.notebook_entries[:3]
        ]
        for entry in incoming:
            unknown = {
                item for item in [
                    entry.get("source_id"), *entry.get("evidence_ids", [])
                ] if item and item not in earned
            }
            if unknown:
                self.emit("agency_notebook_entry_rejected", {
                    "entry": entry,
                    "reason": "Notebook evidence was not earned.",
                    "unknown_evidence_ids": sorted(unknown),
                })
                continue
            matching = [
                prior for prior in entries
                if prior.get("id") != entry["id"]
                and prior.get("status") == "active"
                and prior.get("kind") == entry["kind"]
                and prior.get("source_id") == entry.get("source_id")
            ]
            for prior in matching:
                prior["status"] = "superseded"
                prior["superseded_by"] = entry["id"]
            entries = [
                prior for prior in entries
                if prior.get("id") != entry["id"]
            ]
            entries.append(entry)
            self.emit("agency_notebook_entry", entry)
        active = [entry for entry in entries if entry.get("status") == "active"]
        inactive = [entry for entry in entries if entry.get("status") != "active"]
        self.memory["notebook_entries"] = (
            inactive[-policy.notebook_lines:]
            + active[-policy.notebook_lines:]
        )[-policy.notebook_lines * 2:]
        if not choice.notes:
            return
        discoveries = len(self.memory.get("discoveries") or [])
        eligible = (
            discoveries != int(self.memory.get("notebook_discovery_count") or 0)
            or self.run is not None and self.run["cycles"] % 5 == 0
        )
        if not eligible:
            return
        notes = self.memory.get("notebook") or []
        kept = [line for line in notes if isinstance(line, str) and line.startswith("keep:")]
        regular = [line for line in notes if isinstance(line, str) and not line.startswith("keep:")]
        incoming = [line.strip() for line in choice.notes if line.strip()][:3]
        self.memory["notebook"] = (kept + regular + incoming)[-policy.notebook_lines:]
        self.memory["notebook_discovery_count"] = discoveries

    def _update_agency_route_intent(
            self, choice: AgencyChoice,
            candidate: agency.AgencyCandidate | None = None) -> bool:
        if choice.route_intent is None:
            return False
        intent = choice.route_intent
        active = self.memory.get("route_intent")
        effective = active if isinstance(active, dict) else intent.model_dump(mode="json")
        if (
            candidate is not None
            and not agency._candidate_matches_route_intent(
                candidate.action_id, candidate.arguments,
                self.observation or {}, self.memory, effective)
        ):
            self.emit("agency_route_intent_rejected", {
                "intent": intent.model_dump(mode="json"),
                "active_target_id": active.get("target_id")
                    if isinstance(active, dict) else None,
                "action_id": candidate.action_id,
                "arguments": candidate.arguments,
                "reason": "The selected action did not advance the effective route intent.",
            })
            return False
        if isinstance(active, dict):
            self.emit("agency_route_intent_reused", {
                "active_target_id": active.get("target_id"),
                "proposed_target_id": intent.target_id,
            })
            return True
        known = set(self.memory.get("known_entities") or {})
        known.update(self.memory.get("visited_locations") or {})
        visible = {
            entity.get("id") for entity in (self.observation or {}).get(
                "visible_entities") or []
            if entity.get("id")
        }
        inventory = {
            item.get("id") for item in (self.observation or {}).get(
                "self", {}).get("inventory") or []
            if item.get("id")
        }
        advertised = {
            target
            for action in (self.observation or {}).get("actions") or []
            for target in action.get("targets") or []
        }
        if intent.target_id not in known | visible | inventory | advertised:
            self.emit("agency_route_intent_rejected", {
                "intent": intent.model_dump(mode="json"),
                "reason": "Target was not earned in current observations or advertised actions.",
            })
            return False
        location = (self.observation or {}).get("self", {}).get("location_id")
        if (
            intent.kind == "acquire_known_item" and intent.target_id in inventory
            or intent.kind in {
                "explore_frontier", "return_to_objective_location"
            } and intent.target_id == location
        ):
            self.emit("agency_route_intent_rejected", {
                "intent": intent.model_dump(mode="json"),
                "reason": "The proposed intent is already satisfied in current observation.",
            })
            return False
        if intent.kind == "explore_frontier":
            frontier = agency.frontier_summary(self.observation or {}, self.memory)
            allowed = {
                item.id for item in frontier.exits if item.state == "untried"
            } | set(frontier.new_frontier_locations)
            for missing in agency.missing_goal_frontiers(
                    self.observation or {}, self.memory, frontier):
                allowed.update(missing.candidate_frontier_location_ids)
            if intent.target_id not in allowed:
                self.emit("agency_route_intent_rejected", {
                    "intent": intent.model_dump(mode="json"),
                    "reason": "Explore intent did not cite the current earned frontier.",
                })
                return False
        record = intent.model_dump(mode="json")
        record.update(
            created_cycle=int((self.run or {}).get("cycles") or 0),
            discovery_count=len(self.memory.get("discoveries") or []),
            remaining_turns=intent.max_turns,
        )
        self.memory["route_intent"] = record
        self.emit("agency_route_intent", record)
        return True

    def _expire_agency_route_intent(self) -> None:
        intent = self.memory.get("route_intent")
        if not isinstance(intent, dict):
            return
        target = intent.get("target_id")
        kind = intent.get("kind")
        location = (self.observation or {}).get("self", {}).get("location_id")
        inventory = {
            item.get("id") for item in (self.observation or {}).get(
                "self", {}).get("inventory") or []
            if item.get("id")
        }
        recent = (self.memory.get("recent") or [])[-1:]
        expired_reason = None
        if kind == "acquire_known_item" and target in inventory:
            pending = set((self.memory.get("goal_progress") or {}).get("pending") or [])
            completed = list((self.memory.get("goal_progress") or {}).get("completed") or [])
            known = self.memory.get("known_entities") or {}
            objective_locations = {
                entity.get("last_seen_location") or entity.get("location")
                for item_id in completed
                if isinstance((entity := known.get(item_id)), dict)
                and (entity.get("last_seen_location") or entity.get("location"))
                in (self.memory.get("visited_locations") or {})
            }
            if target in pending and len(objective_locations) == 1:
                next_intent = {
                    "kind": "return_to_objective_location",
                    "target_id": next(iter(objective_locations)),
                    "evidence": (
                        f"{target} is now carried; completed goal items were last observed "
                        "at this visited destination."
                    ),
                    "reason": "Carry the acquired goal item to its observed delivery location.",
                    "max_turns": int(intent.get("max_turns") or 4),
                    "created_cycle": int((self.run or {}).get("cycles") or 0),
                    "discovery_count": len(self.memory.get("discoveries") or []),
                    "remaining_turns": int(intent.get("max_turns") or 4),
                }
                self.memory["route_intent"] = next_intent
                self.emit("agency_route_intent_advanced", {
                    "from": intent, "to": next_intent,
                    "reason": "The target item is now carried and must be delivered.",
                })
                return
            expired_reason = "The target item is now carried."
        elif kind == "explore_frontier" and target == location:
            expired_reason = "The intended location has been reached."
        elif kind == "return_to_objective_location" and target == location:
            pending = set((self.memory.get("goal_progress") or {}).get("pending") or [])
            carried_pending = bool(pending & inventory)
            if not carried_pending:
                expired_reason = (
                    "The intended location has been reached and no pending goal item remains carried."
                )
        elif len(self.memory.get("discoveries") or []) > int(
                intent.get("discovery_count") or 0):
            expired_reason = "A new discovery changed the route frontier."
        elif recent and recent[-1].get("outcome") in {"REJECTED", "NO_CHANGE"}:
            expired_reason = "The last action failed or changed nothing."
        remaining = int(intent.get("remaining_turns") or 0) - 1
        if expired_reason is None and remaining <= 0:
            expired_reason = "The bounded intent window elapsed."
        if expired_reason is not None:
            self.memory.pop("route_intent", None)
            self.emit("agency_route_intent_expired", {
                "intent": intent, "reason": expired_reason,
            })
        else:
            intent["remaining_turns"] = remaining

    def _sync_agency_objectives(
            self, tracks: list[dict[str, Any]]) -> None:
        if not self.memory or self.run is None:
            return
        previous = [
            objective for objective in (self.memory.get("objectives") or [])
            if isinstance(objective, dict)
        ]
        retained = [
            objective for objective in previous
            if objective.get("source") != "agency_dependency_track"
        ]
        progress = self.memory.get("goal_progress") or {}
        revision = (self.observation or {}).get("observation_revision")
        completed = set(progress.get("completed") or [])
        pending = set(progress.get("pending") or [])
        authored = self.memory.get("agency_dependency_plans") or {}
        synced: list[dict[str, Any]] = []
        for index, track in enumerate(tracks):
            track_id = str(track.get("id") or "")
            if not track_id:
                continue
            evidence = track.get("evidence") if isinstance(
                track.get("evidence"), dict) else {}
            plan = authored.get(track_id) if isinstance(
                authored.get(track_id), dict) else {}
            target = (
                evidence.get("pending_item")
                or evidence.get("document_id")
                or evidence.get("need_id")
                or evidence.get("door")
                or evidence.get("container")
                or track_id.partition(":")[2]
            )
            steps = plan.get("steps") or track.get("plan") or []
            next_dependency = (
                plan.get("next_dependency")
                or track.get("next_dependency")
            )
            old = next((
                objective for objective in previous
                if objective.get("id") == track_id
                and objective.get("source") == "agency_dependency_track"
            ), None)
            synced.append({
                "id": track_id,
                "kind": track_id.partition(":")[0] or "dependency",
                "target": target,
                "location": (
                    evidence.get("last_seen_location")
                    or evidence.get("objective_location_id")
                ),
                "status": "active",
                "priority": index,
                "prerequisites": list(steps[:-1]) if len(steps) > 1 else [],
                "next_dependency": next_dependency,
                "plan": list(steps),
                "evidence": copy.deepcopy(evidence),
                "source": "agency_dependency_track",
                "created_revision": (
                    old.get("created_revision") if old else revision
                ),
                "revision": revision,
            })
        active_goal_ids = {
            objective.get("target") for objective in synced
            if objective.get("kind") == "goal"
        }
        for item_id in sorted(completed | (pending - active_goal_ids)):
            objective_id = f"goal:{item_id}"
            if any(objective.get("id") == objective_id for objective in synced):
                continue
            old = next((
                objective for objective in previous
                if objective.get("id") == objective_id
                and objective.get("source") == "agency_dependency_track"
            ), None)
            status = "completed" if item_id in completed else "pending"
            synced.append({
                "id": objective_id,
                "kind": "goal",
                "target": item_id,
                "location": (
                    progress.get("objective_location_id")
                    if item_id != "returned_home" or status == "completed"
                    else progress.get("objective_location_id")
                ),
                "status": status,
                "priority": len(synced),
                "prerequisites": [],
                "next_dependency": (
                    "Completed by authoritative world verification."
                    if status == "completed"
                    else "Derive an earned path from current observations."
                ),
                "plan": [],
                "evidence": {"world_verified": status == "completed"},
                "source": "agency_dependency_track",
                "created_revision": (
                    old.get("created_revision") if old else revision
                ),
                "revision": revision,
            })
        objectives = retained + sorted(
            synced, key=lambda objective: (
                objective["status"] != "active",
                int(objective.get("priority") or 0),
                str(objective.get("id") or ""),
            )
        )
        if objectives != previous:
            self.memory["objectives"] = objectives
            self.emit("agency_objectives_updated", {
                "objectives": copy.deepcopy(objectives),
                "active_tracks": [track.get("id") for track in tracks],
                "observation_revision": revision,
            })

    def _agency_at_subgoal_boundary(self) -> bool:
        pending = list((self.memory.get("goal_progress") or {}).get("pending") or [])
        boundary = {
            "pending": pending,
            "location_id": (self.observation or {}).get("self", {}).get("location_id"),
        }
        previous = self.memory.get("agency_last_boundary")
        self.memory["agency_last_boundary"] = boundary
        return previous is not None and previous != boundary

    def _agency_queued_plan_decision(
            self, policy: AgencyConfig, failed: set[str]
    ) -> tuple[Decision | None, agency.AgencyCandidate | None]:
        queued = self.memory.get("agency_plan_steps") or []
        if not queued:
            return None, None
        try:
            step = VillagePlanStep.model_validate(queued[0])
        except ValidationError:
            self.memory.pop("agency_plan_steps", None)
            self.emit("agency_plan_interrupted", {"reason": "Queued plan step was malformed."})
            return None, None
        descriptor = next((
            item for item in self.observation.get("actions", [])
            if item.get("id") == step.action_id
        ), None)
        candidates = agency.decision_candidates(
            self.observation, self.memory, failed,
            semantic_candidate_tags=policy.semantic_candidate_tags,
            law_only=self.run.get("decision_policy") == "strict_agency")
        candidate = next((
            item for item in candidates
            if item.action_id == step.action_id and item.arguments == step.arguments
        ), None)
        if descriptor is None or candidate is None:
            self.memory.pop("agency_plan_steps", None)
            self.emit("agency_plan_interrupted", {
                "step": step.model_dump(mode="json"),
                "reason": "The advertised action, state, or argument schema no longer matches.",
            })
            return None, None
        try:
            validate(step.arguments, descriptor["arguments_schema"])
        except (SchemaError, ValidationError):
            self.memory.pop("agency_plan_steps", None)
            self.emit("agency_plan_interrupted", {
                "step": step.model_dump(mode="json"),
                "reason": "The queued plan arguments no longer validate.",
            })
            return None, None
        veto = self._agency_veto_reason(
            Decision(
                action_id=step.action_id, arguments=step.arguments,
                justification=step.intent, expected_outcome=step.intent),
            candidate, policy)
        if veto is not None:
            self.memory.pop("agency_plan_steps", None)
            self.emit("agency_plan_interrupted", {
                "step": step.model_dump(mode="json"), "reason": veto,
            })
            return None, None
        self.memory["agency_plan_steps"] = queued[1:]
        self.emit("agency_plan_step", {
            "step": step.model_dump(mode="json"),
            "remaining": max(0, len(queued) - 1),
        })
        return (
            Decision(
                action_id=step.action_id, arguments=step.arguments,
                justification="Execute the previously declared NPC plan step.",
                expected_outcome=step.intent,
                plan_steps=[],
            ),
            candidate,
        )

    def _agency_failed_signatures(self) -> set[str]:
        signatures: set[str] = set()
        fingerprint = self._interaction_fingerprint()
        for outcome in self.memory.get("interaction_outcomes") or []:
            if outcome.get("fingerprint") == fingerprint:
                signatures.add(agency.failure_signature(
                    str(outcome.get("action_id")), outcome.get("arguments") or {}))
        for recent in self.memory.get("recent") or []:
            if recent.get("fingerprint") == fingerprint and recent.get("outcome") in {"NO_CHANGE", "REJECTED"}:
                signatures.add(agency.failure_signature(
                    str(recent.get("action_id")), recent.get("arguments") or {}))
        return signatures

    def _refresh_agency_dependency_tracks(
            self,
            *,
            phase: str,
            request: dict[str, Any] | None = None,
            result: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if (
            not self.run
            or not self.observation
            or self.run.get("decision_policy") not in {"agency", "strict_agency"}
        ):
            return []
        tracks = agency.earned_dependency_tracks(
            self._decision_goal_for_actor(), self.observation, self.memory)
        if (
            phase == "post_action"
            and (request or {}).get("action_id") == "hit"
            and (result or {}).get("outcome") == "APPLIED"
        ):
            target = (request or {}).get("arguments", {}).get("target")
            target_track_id = f"obstacle:{target}"
            for track in tracks:
                if track.get("id") != target_track_id:
                    continue
                track["next_dependency"] = (
                    f"Continue the effective damage/unjamming action on {target}; "
                    "the previous hit changed the target state."
                )
                track["plan"] = [
                    track["next_dependency"],
                    f"Recheck {target} after the next hit or state change.",
                    f"Open or inspect {target} as soon as the jam is removed.",
                ]
                track["evidence"] = {
                    **(track.get("evidence") or {}),
                    "last_effective_action": "hit",
                    "last_outcome": result.get("outcome"),
                    "last_code": result.get("code"),
                    "continue_effective_action": True,
                }
        previous = [
            track for track in (self.memory.get("dependency_tracks") or [])
            if isinstance(track, dict)
        ]
        self.memory["dependency_tracks"] = tracks
        active_track_ids = {
            track.get("id") for track in tracks if isinstance(track.get("id"), str)
        }
        authored = self.memory.get("agency_dependency_plans") or {}
        self.memory["agency_dependency_plans"] = {
            track_id: plan for track_id, plan in authored.items()
            if track_id in active_track_ids
        }
        previous_by_id = {track.get("id"): track for track in previous}
        current_by_id = {track.get("id"): track for track in tracks}
        changes = []
        for track_id in sorted(
                set(previous_by_id) | set(current_by_id), key=str):
            before = previous_by_id.get(track_id)
            after = current_by_id.get(track_id)
            if before != after:
                changes.append({
                    "track_id": track_id,
                    "change": (
                        "created" if before is None
                        else "completed" if after is None
                        else "updated"
                    ),
                    "previous_next_dependency": (
                        before.get("next_dependency") if before else None),
                    "current_next_dependency": (
                        after.get("next_dependency") if after else None),
                })
        if phase == "post_action" and changes:
            changed_ids = {
                change["track_id"] for change in changes
                if (
                    change.get("track_id")
                    and (
                        change.get("change") == "completed"
                        or change.get("previous_next_dependency")
                        != change.get("current_next_dependency")
                    )
                )
            }
            self.memory["agency_dependency_plans"] = {
                track_id: plan
                for track_id, plan in (
                    self.memory.get("agency_dependency_plans") or {}).items()
                if track_id not in changed_ids
            }
        if tracks != previous:
            self.emit("agency_dependency_tracks_updated", {
                "tracks": tracks,
                "previous_track_ids": [
                    track.get("id") for track in previous
                    if isinstance(track, dict)
                ],
                "phase": phase,
                "changes": changes,
            })
        if phase == "post_action":
            self.emit("agency_post_action_reconciliation", {
                "action_id": (request or {}).get("action_id"),
                "arguments": copy.deepcopy((request or {}).get("arguments") or {}),
                "outcome": (result or {}).get("outcome"),
                "code": (result or {}).get("code"),
                "changed_tracks": changes,
                "tracks": tracks,
            })
        self._sync_agency_objectives(tracks)
        return tracks

    def _accept_agency_dependency_plans(
            self, plans: list[Any]) -> list[dict[str, Any]]:
        tracks = list(self.memory.get("dependency_tracks") or [])
        by_id = {
            track.get("id"): track for track in tracks
            if isinstance(track, dict) and isinstance(track.get("id"), str)
        }
        earned = set(self.memory.get("known_entities") or {})
        earned.update((self.memory.get("visited_locations") or {}).keys())
        earned.update(
            entity.get("id")
            for entity in (self.observation or {}).get("visible_entities") or []
            if entity.get("id")
        )
        earned.update(
            item.get("id")
            for item in (self.observation or {}).get("self", {}).get("inventory") or []
            if item.get("id")
        )
        earned.update(
            target
            for action in (self.observation or {}).get("actions") or []
            for target in action.get("targets") or []
        )
        progress = self.memory.get("goal_progress") or {}
        earned.update(progress.get("pending") or [])
        accepted: dict[str, dict[str, Any]] = dict(
            self.memory.get("agency_dependency_plans") or {})
        incoming = {
            plan.track_id for plan in plans
            if getattr(plan, "track_id", None)
        }
        missing_instruction_tracks = [
            track_id for track_id in by_id
            if track_id.startswith("instruction:")
            and track_id not in accepted
            and track_id not in incoming
        ]
        if missing_instruction_tracks:
            raise ValueError(
                "Read instructions require a concrete sequential NPC plan before "
                f"continuing: {', '.join(sorted(missing_instruction_tracks))}."
            )
        for plan in plans:
            record = plan.model_dump(mode="json")
            track = by_id.get(record["track_id"])
            if track is None:
                self.emit("agency_dependency_plan_rejected", {
                    "plan": record,
                    "reason": "The plan cited no active earned dependency track.",
                })
                continue
            unknown = sorted(set(record.get("evidence_ids") or []) - earned)
            if unknown:
                self.emit("agency_dependency_plan_rejected", {
                    "plan": record,
                    "reason": "The plan cited evidence that was not earned.",
                    "unknown_evidence_ids": unknown,
                })
                continue
            if record["track_id"].startswith("instruction:"):
                combined = " ".join([
                    record.get("next_dependency") or "",
                    *(record.get("steps") or []),
                ]).casefold()
                generic_terms = (
                    "author a concrete plan",
                    "execute only currently advertised actions",
                    "reconcile the plan after",
                    "derive the next concrete",
                    "explore the earned untried frontier",
                )
                if (
                    len(record.get("steps") or []) < 2
                    or any(term in combined for term in generic_terms)
                ):
                    raise ValueError(
                        "Instruction-derived plans must contain at least two concrete, "
                        "ordered steps grounded in the read text; placeholder planning "
                        "language is not sufficient."
                    )
            record["source"] = "npc"
            if record["track_id"].startswith("instruction:"):
                record["derived_from_read"] = True
            record["validated_track_snapshot"] = {
                "blocker": track.get("blocker"),
                "evidence": copy.deepcopy(track.get("evidence") or {}),
            }
            accepted[record["track_id"]] = record
        self.memory["agency_dependency_plans"] = accepted
        if plans:
            self.emit("agency_dependency_plans_updated", {
                "plans": list(accepted.values()),
                "active_track_ids": list(by_id),
            })
        self._sync_agency_objectives(tracks)
        return list(accepted.values())

    def _display_agency_dependency_tracks(self) -> list[dict[str, Any]]:
        authored = self.memory.get("agency_dependency_plans") or {}
        displayed = []
        for track in self.memory.get("dependency_tracks") or []:
            plan = authored.get(track.get("id"))
            displayed.append({
                **copy.deepcopy(track),
                **({
                    "agent_plan": copy.deepcopy(plan),
                    "plan": copy.deepcopy(plan.get("steps") or track.get("plan") or []),
                    "next_dependency": plan.get("next_dependency")
                        or track.get("next_dependency"),
                    "plan_source": "npc",
                } if plan else {
                    "plan_source": "earned_constraints",
                }),
            })
        return displayed

    def _agency_reflection_reason(
            self, decision: Decision, candidate: agency.AgencyCandidate) -> str | None:
        if self._repeats_confirmed_no_change(decision):
            return (
                f"{decision.action_id} {decision.arguments.get('target') or ''} has already "
                "produced no change under the same interaction state."
            )
        target_id = decision.arguments.get("target")
        if decision.action_id == "form_rotor":
            records = agency.earned_read_records(self.memory)
            tooling = next((
                record for record in records
                if "forming mandrel" in record.get("text", "").casefold()
                and "bond" in record.get("text", "").casefold()
            ), None)
            if tooling and decision.arguments.get("support") != "forming-mandrel":
                return (
                    "IRREVERSIBLE: The tooling record requires the bonded forming-mandrel "
                    f"for form_rotor; support {decision.arguments.get('support')} can "
                    "crush the only blank."
                )
        if decision.action_id == "discard_reference" and target_id:
            label = str(target_id).replace("-", " ").casefold()
            terminal_label = label.split()[-1]
            retained_by = [
                record for record in agency.earned_read_records(self.memory)
                if (
                    label in str(record.get("text") or "").replace("-", " ").casefold()
                    or terminal_label in str(record.get("text") or "")
                        .replace("-", " ").casefold()
                )
                and any(
                    term in str(record.get("text") or "").casefold()
                    for term in ("keep", "needed", "required", "must", "cannot be")
                )
            ]
            if retained_by:
                return (
                    f"IRREVERSIBLE: {target_id} is retained by earned instructions "
                    f"from {', '.join(record['id'] for record in retained_by)}; "
                    "discarding it would violate a documented future requirement."
                )
        known_target = (self.memory.get("known_entities") or {}).get(target_id) or {}
        if (
            decision.action_id == "look"
            and (
                known_target.get("readable") is True
                or any(
                    entity.get("id") == target_id and entity.get("readable") is True
                    for entity in (self.observation or {}).get("visible_entities") or []
                )
            )
            and int((known_target.get("inspection") or {}).get("read") or 0) == 0
        ):
            return (
                f"{target_id} is readable and unread; read it to obtain instructions "
                "instead of inspecting it without extracting the text."
            )
        specialized = agency.specialized_action_opportunities(
            self.observation or {})
        if decision.action_id == "take":
            mentioned_by = [
                record for record in agency.earned_read_records(self.memory)
                if (
                    target_id
                    and target_id.replace("-", " ").casefold()
                    in record.get("text", "").casefold()
                )
            ]
            used_now = any(
                target_id in opportunity.get("earned_related_ids") or
                target_id in {
                    value for values in
                    opportunity.get("known_argument_domains", {}).values()
                    for value in values
                }
                for opportunity in specialized
            )
            if mentioned_by and not used_now:
                return (
                    f"{target_id} is named in earned instructions, but no currently "
                    "advertised specialized operation consumes it. Defer acquisition "
                    "until that operation's prerequisites are ready."
                )
        if decision.action_id == "hit" and specialized:
            return (
                f"Generic hit on {target_id} is not a substitute for the advertised "
                f"specialized operation {specialized[0]['action_id']}."
            )
        inverse_power_action = {
            "plug": {"unplug"},
            "unplug": {"plug"},
            "turn_on": {"turn_off"},
            "turn_off": {"turn_on"},
        }.get(decision.action_id)
        if inverse_power_action:
            recent_power = [
                entry for entry in (self.memory.get("recent") or [])[-6:]
                if (
                    entry.get("action_id") in inverse_power_action
                    and (entry.get("arguments") or {}).get("target") == target_id
                )
            ]
            if recent_power:
                ready_operation = specialized[0]["action_id"] if specialized else None
                return (
                    f"{decision.action_id} reverses a recent power transition on "
                    f"{target_id} without executing the operation it enabled."
                    + (
                        f" The advertised {ready_operation} operation remains available."
                        if ready_operation else ""
                    )
                )
        incompatible = any(
            entry.get("action_id") == decision.action_id
            and entry.get("target") == target_id
            and entry.get("item") == decision.arguments.get("item")
            for entry in self.memory.get("incompatible_item_uses") or []
        )
        if incompatible:
            return (
                f"{decision.arguments.get('item')} has already been rejected for "
                f"{target_id}; do not repeat the incompatible unlock."
            )
        if decision.action_id == "hit":
            known = self.memory.get("known_entities") or {}
            target = {
                **(known.get(target_id) or {}),
                **next((
                    entity for entity in (self.observation or {}).get("visible_entities") or []
                    if entity.get("id") == target_id
                ), {}),
            }
            item = next((
                item for item in (self.observation or {}).get("self", {}).get("inventory") or []
                if item.get("id") == decision.arguments.get("item")
            ), {})
            health = target.get("health")
            damage = item.get("damage")
            if (
                target.get("kind") == "lock"
                and target.get("locked") is True
                and isinstance(health, int)
                and isinstance(damage, int)
                and damage > 0
            ):
                visible_containers = [
                    entity.get("id")
                    for entity in (self.observation or {}).get("visible_entities") or []
                    if entity.get("kind") == "container"
                    and entity.get("open") is not True
                ]
                risk = (
                    f"Another hit deals {damage}; the lock has {health} health and will "
                    "become permanently jammed if broken."
                )
                if visible_containers:
                    return (
                        f"{risk} Open the earned container {visible_containers[0]} instead "
                        "of escalating destructive damage."
                    )
                return risk
        recent = [
            entry for entry in (self.memory.get("recent") or [])[-6:]
            if isinstance(entry, dict)
            and (entry.get("arguments") or {}).get("target") == target_id
        ]
        opposite = {
            "take": {"drop", "give", "place"},
            "give": {"take"},
            "place": {"take"},
        }.get(decision.action_id, set())
        if opposite and any(entry.get("action_id") in opposite for entry in recent):
            return (
                f"{decision.action_id} {target_id} reverses a recent inventory change "
                "for the same item without an intervening successful use."
            )
        if decision.action_id == "drop":
            known = self.memory.get("known_entities") or {}
            unresolved_lock = any(
                isinstance(entity, dict)
                and entity.get("key_id") == target_id
                and entity.get("locked") is True
                for entity in known.values()
            )
            if unresolved_lock:
                opportunity = agency.direct_need_opportunities(
                    self.observation or {})
                if not any(
                    entry.get("action_id") == "take"
                    and not entry.get("carried")
                    for entry in opportunity
                ):
                    return (
                        f"{target_id} still matches an observed locked obstacle and no "
                        "currently available need item requires freeing capacity."
                    )
        direct_need_opportunities = agency.direct_need_opportunities(
            self.observation or {})
        direct_need_opportunity = next((
            entry for entry in direct_need_opportunities
            if entry.get("target_id") == target_id
        ), None)
        if (
            direct_need_opportunity is not None
            and decision.action_id in {"drop", "give", "place"}
        ):
            return (
                f"{target_id} can satisfy the active "
                f"{direct_need_opportunity['need_id']} need through "
                f"{direct_need_opportunity['action_id']}; discarding it now is inconsistent "
                "with the earned need state."
            )
        selected_need_opportunity = next((
            entry for entry in direct_need_opportunities
            if entry.get("action_id") == decision.action_id
            and entry.get("target_id") == target_id
        ), None)
        if direct_need_opportunities and selected_need_opportunity is None:
            capacity_setup = False
            if decision.action_id == "drop":
                self_state = (self.observation or {}).get("self") or {}
                inventory = {
                    item.get("id"): item for item in self_state.get("inventory") or []
                    if item.get("id")
                }
                carrying = (self_state.get("body") or {}).get("carrying") or {}
                limit = carrying.get("limit", self_state.get("capacity"))
                used = carrying.get("used")
                if not isinstance(used, int):
                    used = sum(
                        int(item.get("inventory_units") or 1)
                        for item in inventory.values()
                    )
                remaining = max(0, int(limit) - used) if isinstance(limit, int) else None
                freed = int((inventory.get(target_id) or {}).get("inventory_units") or 1)
                visible = {
                    entity.get("id"): entity
                    for entity in (self.observation or {}).get("visible_entities") or []
                    if entity.get("id")
                }
                capacity_setup = any(
                    entry.get("action_id") == "take"
                    and not entry.get("carried")
                    and remaining is not None
                    and remaining < int(
                        (visible.get(entry.get("target_id")) or {}).get(
                            "inventory_units") or 1)
                    <= remaining + freed
                    for entry in direct_need_opportunities
                )
            if not capacity_setup:
                opportunity = direct_need_opportunities[0]
                return (
                    f"The active {opportunity['need_id']} need has a direct earned action: "
                    f"{opportunity['action_id']} {opportunity['target_id']}. "
                    "The proposal does not advance that blocking-need sequence."
                )
        if decision.action_id in {"look", "read", "search"}:
            for entry in agency.inspection_ledger(self.observation or {}, self.memory):
                if (
                    entry.get("target_id") == target_id
                    and entry.get("action") == decision.action_id
                    and entry.get("state_unchanged")
                ):
                    return (
                        f"{decision.action_id} {target_id} has {entry['attempts']} earned attempt(s) "
                        "and its state remains unchanged."
                    )
        if agency._candidate_exhausted_travel(
                decision.action_id, decision.arguments, self.memory):
            return "The proposed route belongs to an earned exhausted travel cycle."
        if decision.action_id in {"go", "teleport", "sail"}:
            self_state = (self.observation or {}).get("self") or {}
            active_needs = [
                str(need.get("id") or "")
                for need in self_state.get("needs") or []
                if (
                    isinstance(need, dict)
                    and need.get("enabled")
                    and (
                        float(need.get("level") or 0) > 0
                        or bool(need.get("effects"))
                    )
                )
            ]
            if active_needs:
                known = self.memory.get("known_entities") or {}
                known_need_source = next((
                    entity_id for entity_id, entity in known.items()
                    if (
                        "food" in active_needs
                        and isinstance(entity, dict)
                        and entity.get("food") is True
                    )
                ), None)
                if known_need_source:
                    return (
                        f"Travel would leave an active {active_needs[0]} need unresolved "
                        f"while the earned source {known_need_source} remains available."
                    )
        if (
            decision.action_id in {"drop", "give", "place"}
            and target_id in set((self.memory.get("goal_progress") or {}).get("pending") or [])
            and (self.observation or {}).get("self", {}).get("location_id")
                != "entry-hall"
        ):
            return "The proposal drops a pending goal item away from its objective destination."
        return None

    async def _reflect_agency_choice(
            self,
            proxy: Proxy,
            model: str,
            letters: list[str],
            seed: int,
            policy: AgencyConfig,
            options: list[dict[str, Any]],
            candidates: list[agency.AgencyCandidate],
            proposed_option: dict[str, Any],
            proposed_choice: AgencyChoice,
            proposed_candidate: agency.AgencyCandidate,
            trigger_reason: str,
            request_id: str,
            attempt: int,
    ) -> tuple[AgencyChoice, agency.AgencyCandidate, Decision, dict[str, Any]]:
        messages = agency.reflection_messages(
            str((self.memory.get("agent_profile") or {}).get(
                "name") or (self.run or {}).get("actor_id") or "the NPC"),
            self._decision_goal_for_actor(),
            self.observation or {}, self.memory, options,
            {
                "letter": proposed_option["letter"],
                "candidate": proposed_option.get("candidate"),
                "action_id": proposed_candidate.action_id,
                "arguments": proposed_candidate.arguments,
                "reason": proposed_choice.reason,
            },
            trigger_reason, route_intents=policy.route_intents)
        reflection_id = f"{request_id}:reflection:{attempt}"
        self.emit("proxy_request", {
            "model": model,
            "messages": public_proxy_messages(messages),
            "repair": False,
            "memory_tier": "agency-reflection",
            "compression": {"effective_mode": "agency_reflection"},
        })
        self.run["model_calls"] += 1
        self.checkpoint()
        reflection, metadata = await self._call_proxy(
            proxy.reflect_agency(
                model, messages, reflection_id, max(0.1, self.remaining()),
                letters=letters, seed=seed + attempt + 1,
                temperature=policy.temperature,
                require_route_intent=policy.route_intents),
            purpose="decision_reflection", request_id=reflection_id)
        _, distribution = agency.sampled_choice(
            reflection, letters, metadata.get("choice_logprobs"),
            policy.temperature,
            seed + (self.run or {}).get("cycles", 0) * 10_000 + attempt + 5000)
        final_letter = reflection.choice
        effective_approved = final_letter == proposed_option["letter"]
        if not reflection.approved and effective_approved:
            raise ValueError("Rejected reflection must choose a different advertised option.")
        final_option = next(item for item in options if item["letter"] == final_letter)
        if final_option["action_id"] == "other":
            raise ValueError("Reflection cannot select an expansion placeholder.")
        final_candidate = next(
            item for item in candidates
            if item.action_id == final_option["action_id"]
            and item.arguments == final_option["arguments"])
        remaining_reason = self._agency_reflection_reason(
            agency.as_decision(final_candidate, proposed_choice), final_candidate)
        if effective_approved and remaining_reason:
            raise ValueError(
                f"Reflection approved a suspicious action: {remaining_reason}")
        final_choice = (
            proposed_choice.model_copy(update={
                "dependency_plans": reflection.dependency_plans
                or proposed_choice.dependency_plans,
            })
            if effective_approved
            else AgencyChoice(
                choice=final_letter,
                reason=reflection.reason,
                route_intent=reflection.route_intent,
                dependency_plans=reflection.dependency_plans,
            )
        )
        detail = {
            "trigger": trigger_reason,
            "approved": effective_approved,
            "reported_approved": reflection.approved,
            "proposed_action_id": proposed_candidate.action_id,
            "proposed_arguments": proposed_candidate.arguments,
            "final_action_id": final_candidate.action_id,
            "final_arguments": final_candidate.arguments,
            "reason": reflection.reason,
            "usage": metadata.get("usage"),
            "probability_distribution": distribution,
        }
        self.emit("agency_reflection", detail)
        return final_choice, final_candidate, agency.as_decision(
            final_candidate, final_choice), detail

    def _agency_veto_reason(
            self, decision: Decision, candidate: agency.AgencyCandidate | None = None,
            policy: AgencyConfig | None = None) -> str | None:
        descriptor = next((item for item in self.observation.get("actions", [])
                           if item.get("id") == decision.action_id), None)
        if descriptor is None:
            return "That action is not advertised in the current observation."
        if descriptor.get("availability") == "blocked":
            return str(descriptor.get("reason") or "That action is blocked in the current observation.")
        try:
            validate(decision.arguments, descriptor["arguments_schema"])
        except (SchemaError, KeyError, ValidationError) as error:
            return f"The arguments do not match the advertised action: {getattr(error, 'message', str(error))}"
        if (self.run or {}).get("decision_policy") == "strict_agency":
            return None
        if self._repeats_confirmed_no_change(decision):
            return "That exact action already changed nothing under unchanged conditions."
        if (policy is None or policy.protect_required_items) and candidate is not None \
                and candidate.irreversible:
            return candidate.safety_reason or (
                "This action would irreversibly damage a protected required item.")
        return None

    def _agency_mark_controller_action(self) -> None:
        result = self.run.setdefault("agency_result", {
            "label": "autonomous", "controller_issued_actions": 0,
        })
        result["controller_issued_actions"] = int(result.get("controller_issued_actions") or 0) + 1
        result["label"] = "assisted"
        self.emit("agency_result_label", copy.deepcopy(result))

    def _uses_engine_dispatched_decision(self, mode: str) -> bool:
        if self.run is None:
            return False
        if mode == "deterministic":
            return True
        return (
            mode == "hybrid"
            and self.config.external_agents.get(self.run["actor_id"]) is None
        )

    def _deterministic_decision(self) -> Decision | None:
        if not self.run or not self.observation:
            return None
        game_decision = self._competitive_game_decision()
        if game_decision is not None:
            return game_decision
        investigation_decision = self._investigation_decision()
        if investigation_decision is not None:
            return investigation_decision
        need_decision = self._blocking_need_decision()
        if need_decision is not None:
            return need_decision
        exit_decision = self._repeat_speech_exit_decision()
        if exit_decision is not None:
            return exit_decision
        treasure_decision = self._treasure_return_decision()
        if treasure_decision is not None:
            return treasure_decision
        lock_decision = self._lock_prerequisite_decision()
        if lock_decision is not None:
            return lock_decision
        voyage_decision = self._voyage_objective_decision()
        if voyage_decision is not None:
            return voyage_decision
        travel_decision = self._nonprogress_travel_decision()
        if travel_decision is not None:
            return travel_decision
        priority_decision = self._objective_priority_decision(include_needs=False)
        if priority_decision is not None:
            return priority_decision
        village = self.observation.get("village") or {}
        policy = village.get("day_policy") or {}
        if not policy.get("typed_execution", False):
            return None

        minute = village.get("minute", 0)
        advertised = {action["id"]: action for action in self.observation.get("actions", [])}
        typed = self.memory.get("typed_plan", [])
        if not typed:
            typed = list(((self.observation.get("village") or {}).get("fallback") or {}).get("executable_steps") or [])
        while typed:
            step = VillagePlanStep.model_validate(typed[0])
            if step.status == "blocked":
                typed.pop(0)
                continue
            if step.earliest_at is not None and minute < step.earliest_at:
                return None

            if step.latest_at is not None and minute > step.latest_at:
                typed.pop(0)
                self.emit("typed_plan_expired", step.model_dump(mode="json"))
                continue
            descriptor = advertised.get(step.action_id)
            if descriptor is not None and descriptor.get("availability") != "blocked":
                if (step.action_id == "village_eat" and not self._typed_meal_step_ready(village, step)):
                    typed.pop(0)
                    self.emit("typed_plan_unavailable", {
                        **step.model_dump(mode="json"),
                        "reason": "The authoritative meal state no longer permits this step.",
                    })
                    continue
                try:
                    validate(step.arguments, descriptor["arguments_schema"])
                except (SchemaError, ValidationError):
                    step.status, step.blocker = "blocked", "Typed plan arguments are no longer valid."
                    self.memory["typed_plan"] = typed[1:]
                    return None
                step.status = "active"
                self.memory["active_typed_step"] = step.model_dump(mode="json")
                self.emit("deterministic_plan_step", {
                    "step": step.model_dump(mode="json"), "source": "model_plan",
                    "context_revision": (village.get("fallback") or {}).get("context_revision"),
                })
                return Decision(action_id=step.action_id, arguments=step.arguments,
                                justification="Execute the previously validated typed plan step.",
                                expected_outcome=step.intent)
            typed.pop(0)
            self.emit("typed_plan_unavailable", step.model_dump(mode="json"))
        candidates = ((village.get("fallback") or {}).get("eligible_candidates") or [])
        for candidate in candidates:
            action = advertised.get(candidate.get("action_id"))
            if (not action or action.get("availability") == "blocked"
                    or candidate.get("requires_input") or candidate.get("action_id") in {
                        "say", "village_tell", "village_ask", "village_daily_plan",
                    }):
                continue
            arguments = candidate.get("arguments") or {}
            try:
                validate(arguments, action["arguments_schema"])
            except (SchemaError, ValidationError):
                continue
            step = VillagePlanStep(
                step_id=str(candidate.get("task_id") or uuid4().hex),
                intent="wait" if candidate["action_id"] in {
                    "village_wait", "village_wait_event", "wait_until_next_relevant_event"
                } else "travel" if candidate["action_id"] in {"go", "village_plan_walk"} else "other",
                action_id=candidate["action_id"], arguments=arguments,
                status="active", prerequisites=[str(candidate.get("reason") or "engine candidate")])
            self.memory["active_typed_step"] = step.model_dump(mode="json")
            self.emit("deterministic_plan_step", {
                "step": step.model_dump(mode="json"), "source": "eligible_candidate",
                "context_revision": (village.get("fallback") or {}).get("context_revision"),
            })
            return Decision(action_id=step.action_id, arguments=step.arguments,
                            justification="Execute the engine-validated deterministic candidate.",
                            expected_outcome=step.intent)
        return None

    def _competitive_game_decision(self) -> Decision | None:
        if not self.run or not self.observation:
            return None
        actions = self.observation.get("actions") or []
        goal_type = self.run.get("goal", {}).get("type")
        if goal_type == "rps_match_completed":
            descriptor = next((
                action for action in actions
                if action.get("id") == "play_rps"
                and action.get("availability") != "blocked"
            ), None)
            if descriptor is None:
                return None
            moves = (
                ((descriptor.get("arguments_schema") or {}).get("properties") or {})
                .get("move", {}).get("enum") or ["rock"]
            )
            move = str(moves[self.run.get("cycles", 0) % len(moves)])
            return self._validated_deterministic_action(
                descriptor, "play_rps", {"move": move},
                "Choose a deterministic legal move from the advertised game schema.",
                "deterministic-rps-move")
        if goal_type == "tic_tac_toe_completed":
            descriptor = next((
                action for action in actions
                if action.get("id") == "play_tic_tac_toe"
                and action.get("availability") != "blocked"
            ), None)
            available = (self.observation.get("tic_tac_toe") or {}).get(
                "available_cells") or []
            if descriptor is None or not available:
                return None
            return self._validated_deterministic_action(
                descriptor, "play_tic_tac_toe", {"cell": available[0]},
                "Choose the first currently available board cell.",
                "deterministic-tic-tac-toe-move")
        return None

    def _dependency_step_decision(self) -> Decision | None:
        state = self.memory.get("dependency_planner") or {}
        state.pop("retrieval_route", None)
        steps = state.get("steps") or []
        if not steps:
            return None
        step = DependencyStep.model_validate(steps[0])
        descriptor = next((item for item in self.observation.get("actions", [])
                           if item["id"] == step.action_id), None)
        prerequisite = self._dependency_prerequisite(step, descriptor)
        if prerequisite is not None:
            self.emit("dependency_prerequisite", {
                "step": step.model_dump(mode="json"), "action_id": prerequisite.action_id,
                "arguments": prerequisite.arguments,
            })
            return prerequisite
        if descriptor is None or descriptor.get("availability") == "blocked":
            raise ValueError("Dependency step is not currently advertised as available")
        validate(step.arguments, descriptor["arguments_schema"])
        if any((descriptor.get("target_requirements") or {}).get(value)
               for value in step.arguments.values() if isinstance(value, str)):
            raise ValueError("Dependency step has an unmet advertised target requirement")
        decision = Decision(
            action_id=step.action_id, arguments=step.arguments,
            justification=f"Follow dependency milestone: {state['milestone']}",
            expected_outcome=step.expected_outcome)
        if self._repeats_confirmed_no_change(decision):
            raise ValueError("Dependency step repeats a confirmed no-change interaction")
        recent = self.memory.get("recent") or []
        if decision.action_id == "go" and len(recent) >= 2:
            previous = recent[-1]
            door = next((entity for entity in self.observation.get("visible_entities", [])
                         if entity.get("id") == decision.arguments.get("target")), None)
            if (previous.get("action_id") == "go" and previous.get("outcome") == "APPLIED"
                    and not previous.get("made_progress", False)
                    and previous.get("arguments") == decision.arguments
                    and previous.get("location_id") == self.observation["self"]["location_id"]
                    and door and door.get("leads_to")
                    and door["leads_to"] == recent[-2].get("location_id")):
                raise ValueError("Dependency step immediately reverses a move with no observed progress")
        if decision.action_id == "go":
            known = self.memory.get("known_entities") or {}
            held = {item["id"] for item in self.observation["self"].get("inventory") or []}
            for pending in steps[1:]:
                target = pending.get("arguments", {}).get("target")
                if not isinstance(target, str):
                    continue
                item = known.get(target) or {}
                if (pending.get("action_id") != "take" or not item.get("takable")
                        or item.get("absent_after_preparation") or target in held):
                    continue
                route_target = self._observed_route_target(item.get("last_seen_location"))
                if route_target is None or decision.arguments != {"target": route_target}:
                    continue
                door = next((entity for entity in self.observation.get("visible_entities", [])
                             if entity.get("id") == decision.arguments.get("target")), None)
                if door and door.get("leads_to"):
                    state["retrieval_route"] = {
                        "action_number": self.run["actions"] + 1,
                        "arguments": copy.deepcopy(decision.arguments),
                        "next_location": door["leads_to"],
                    }
                break
        return decision

    def _dependency_prerequisite(self, step: DependencyStep,
                                descriptor: dict[str, Any] | None) -> Decision | None:
        known = dict(self.memory.get("known_entities") or {})
        known.update({item["id"]: {**item, "last_seen_location": self.observation["self"]["location_id"]}
                      for item in self.observation.get("visible_entities", [])})
        actions = {item["id"]: item for item in self.observation.get("actions", [])}
        inventory = self.observation["self"].get("inventory") or []
        held = {item["id"] for item in inventory}
        properties = (descriptor or {}).get("arguments_schema", {}).get("properties") or {}
        for field, value in sorted(step.arguments.items(), key=lambda item: item[0] == "target"):
            if not isinstance(value, str) or value not in known or value in held:
                continue
            rule = properties.get(field) or {}
            entity = known[value]
            if entity.get("absent_after_preparation"):
                continue
            take = actions.get("take")
            needs_collection = step.action_id == "take" or field != "target"
            if (value in (rule.get("enum") or []) and not (needs_collection and entity.get("takable")
                    and (step.action_id == "take" or (descriptor or {}).get("availability") == "blocked"))):
                continue
            location = entity.get("last_seen_location")
            if location != self.observation["self"]["location_id"]:
                route = self._observed_route_decision(
                    location, f"Retrieve the observed prerequisite {value}.", "dependency-fetch")
                if route is not None:
                    exit_entity = known.get(route.arguments.get("target")) or {}
                    self.memory["dependency_planner"]["retrieval_route"] = {
                        "action_number": self.run["actions"] + 1,
                        "arguments": copy.deepcopy(route.arguments),
                        "next_location": exit_entity.get("leads_to"),
                    }
                    return route
                continue
            if not entity.get("takable") or take is None or value not in (take.get("targets") or []):
                continue
            body = self.observation["self"].get("body") or {}
            units = sum(item.get("inventory_units", 1) for item in inventory)
            full = (units + entity.get("inventory_units", 1) > body.get("capacity", float("inf"))
                    or body.get("max_held_items") is not None and len(held) >= body["max_held_items"])
            if full or take.get("availability") == "blocked" or (take.get("target_requirements") or {}).get(value):
                protected = {argument for planned in (self.memory.get("dependency_planner") or {}).get("steps", [])
                             for argument in planned.get("arguments", {}).values() if isinstance(argument, str)}
                protected.update((self.memory.get("goal_progress") or {}).get("pending") or [])
                protected.update((self.memory.get("goal_progress") or {}).get("completed") or [])
                drop = actions.get("drop")
                if drop is not None and drop.get("availability") != "blocked":
                    for item in sorted(held - protected):
                        if item in (drop.get("targets") or []):
                            return self._validated_deterministic_action(
                                drop, "drop", {"target": item},
                                f"Free carrying capacity for the observed prerequisite {value}.", "dependency-capacity")
                continue
            return self._validated_deterministic_action(
                take, "take", {"target": value},
                f"Collect the observed prerequisite {value} before using it.", "dependency-collect")
        return None

    async def _dependency_decision(self, *, repairing: bool = False) -> Decision | None:
        config = AppConfig.model_validate(self.run["config"]).stall_planner
        if (config is None or self.observation.get("village") or self.run.get("player_controlled")
                or config.scenario_ids and self.run["scenario_id"] not in config.scenario_ids):
            return None
        priority = self._blocking_need_decision() or self._treasure_return_decision()
        if priority is not None:
            return priority
        state = self.memory.setdefault("dependency_planner", {
            "calls": 0, "last_call_action": -config.stall_window, "steps": [], "follow_up": False,
        })
        last_result = state.get("last_result") or {}
        if (not config.continue_after_progress and state["follow_up"] and not state["steps"]
                and not state.get("last_failure") and last_result.get("outcome") == "APPLIED"
                and last_result.get("state_changed")):
            state["follow_up"] = False
        if state["steps"]:
            try:
                decision = self._dependency_step_decision()
            except (ValidationError, SchemaError, ValueError, KeyError) as error:
                failure = {"reason": self.safe_error(error), "step": state["steps"][0]}
                self.emit("dependency_plan_invalidated", failure)
                state["last_failure"] = failure
                state.update(steps=[], follow_up=True)
            else:
                if decision is not None:
                    self.emit("dependency_plan_step", {
                        "milestone": state["milestone"], "action_id": decision.action_id,
                        "arguments": decision.arguments, "expected_outcome": decision.expected_outcome,
                    })
                    return decision
        recent = self.memory.get("recent") or []
        stalled = (len(recent) >= config.stall_window and all(
            not item.get("made_progress", False) and item.get("code") not in {"WAITING", "STALE_OBSERVATION"}
            for item in recent[-config.stall_window:]))
        if stalled and not state.get("skill_probe_signature"):
            scenario_path = self.events.directory / "scenario.json"
            advertised = sorted(
                action["id"] for action in self.observation.get("actions", [])
            )
            skill = next(iter(learned_skills.matching(
                self.data, self.run["scenario_id"], self.run["goal"]["type"],
                learned_skills.scenario_hash(scenario_path), advertised,
            )), None)
            if skill is not None:
                if self.config.external_agents.get(self.run["actor_id"]) is not None:
                    self.emit("learned_skill_offered_to_agent", {
                        "skill_id": skill.id, "milestone": skill.milestone,
                        "actor_id": self.run["actor_id"],
                    })
                    return None
                state.update(
                    milestone=skill.milestone,
                    steps=[step.model_dump(mode="json") for step in skill.steps],
                    active_skill_id=skill.id,
                    skill_steps=[step.model_dump(mode="json") for step in skill.steps],
                    skill_trigger_actions=advertised,
                    skill_probe_signature=self._interaction_fingerprint(),
                )
                try:
                    decision = self._dependency_step_decision()
                except (ValidationError, SchemaError, ValueError, KeyError) as error:
                    learned_skills.record_failure(
                        self.data, self.run["scenario_id"], skill.id)
                    state.update(steps=[], active_skill_id=None, skill_steps=[])
                    state.pop("skill_probe_signature", None)
                    self.emit("learned_skill_rejected", {
                        "skill_id": skill.id, "reason": self.safe_error(error),
                    })
                else:
                    self.emit("learned_skill_applied", {
                        "skill_id": skill.id, "milestone": skill.milestone,
                        "action_id": decision.action_id, "arguments": decision.arguments,
                    })
                    return decision
        if (state["calls"] >= config.max_calls
                or not (stalled or state["follow_up"])
                or not state["follow_up"] and self.run["actions"] - state["last_call_action"] < config.stall_window
                or self.remaining() <= 0
                or not self.run_until_complete and self.run["model_calls"] >= self.budgets.max_model_calls):
            return None
        planner = Proxy(config.llm, max_tokens=config.max_tokens)
        messages = planner.dependency_context(self._decision_goal_for_actor(), self.observation, self.memory)
        state.update(calls=state["calls"] + 1, last_call_action=self.run["actions"], follow_up=False)
        request_id = f"{self.run['id']}:{self.run['actor_id']}:dependency:{state['calls']}"
        self.emit("dependency_plan_requested", {
            "request_id": request_id, "model": config.llm.model_for("reasoning"),
            "reason": "dependency continuation" if not stalled else "progress stall",
            "messages": public_proxy_messages(messages),
        })
        self.run["model_calls"] += 1
        self.checkpoint()
        plan = None
        try:
            plan, metadata = await self._call_proxy(planner.dependency_plan(
                config.llm.model_for("reasoning"), messages, request_id, max(0.1, self.remaining()),
                actions=self.observation.get("actions") or []),
                purpose="dependency_planning", request_id=request_id)
            state.update(milestone=plan.milestone, steps=[step.model_dump(mode="json") for step in plan.steps])
            state.update(
                skill_steps=[step.model_dump(mode="json") for step in plan.steps],
                skill_trigger_actions=sorted(
                    action["id"] for action in self.observation.get("actions", [])),
                active_skill_id=None,
                skill_probe_signature=None,
            )
            decision = self._dependency_step_decision()
        except (ValidationError, SchemaError, ValueError, KeyError) as error:
            state.update(steps=[], follow_up=False)
            failure = {"request_id": request_id, "reason": self.safe_error(error),
                       "plan": plan.model_dump(mode="json") if plan is not None else None}
            state["last_failure"] = failure
            self.emit("dependency_plan_rejected", failure)
            if not repairing:
                state["follow_up"] = True
                return await self._dependency_decision(repairing=True)
            return None
        state.pop("last_failure", None)
        self.emit("dependency_plan_accepted", {
            "request_id": request_id, **plan.model_dump(mode="json"), **metadata,
        })
        self.emit("dependency_plan_step", {
            "milestone": plan.milestone, "action_id": decision.action_id,
            "arguments": decision.arguments, "expected_outcome": decision.expected_outcome,
        })
        return decision

    def _dependency_result(self, request: dict[str, Any], result: dict[str, Any],
                           before_fingerprint: str) -> None:
        state = self.memory.get("dependency_planner") or {}
        steps = state.get("steps") or []
        if not steps or (steps[0]["action_id"], steps[0]["arguments"]) != (
                request["action_id"], request["arguments"]):
            return
        changed = before_fingerprint != self._interaction_fingerprint()
        advanced = result["outcome"] == "APPLIED" and changed
        state["last_result"] = {
            "action_id": request["action_id"], "arguments": request["arguments"],
            "outcome": result["outcome"], "code": result["code"],
            "explanation": result["explanation"], "expected_outcome": steps[0]["expected_outcome"],
            "state_changed": changed,
        }
        self.emit("dependency_step_result", {
            "request_id": request["request_id"], "milestone": state["milestone"],
            "expected_outcome": steps[0]["expected_outcome"], "outcome": result["outcome"],
            "code": result["code"], "state_changed": changed,
            "status": "advanced" if advanced else "invalidated",
            "note": "State change is evidence of execution, not proof of the predicted outcome or goal completion.",
        })
        if advanced:
            steps.pop(0)
            config = AppConfig.model_validate(self.run["config"]).stall_planner
            continue_after_progress = config is not None and config.continue_after_progress
            if result["code"] == "PREPARED":
                self.emit("dependency_plan_interrupted", {
                    "reason": "A produced output must be inspected in the new observation before continuing.",
                    "remaining_steps": list(steps),
                })
                state.update(steps=[], follow_up=continue_after_progress)
            else:
                state["follow_up"] = not steps and continue_after_progress
        else:
            state["last_failure"] = state["last_result"]
            state.update(steps=[], follow_up=True)
            active_skill_id = state.get("active_skill_id")
            if active_skill_id:
                learned_skills.record_failure(self.data, self.run["scenario_id"], active_skill_id)
                state["active_skill_id"] = None
                self.emit("learned_skill_failed", {
                    "skill_id": active_skill_id, "milestone": state["milestone"],
                    "reason": result["explanation"],
                })
        if advanced and result["code"] != "PREPARED" and not steps and state.get("skill_steps"):
            scenario_path = self.events.directory / "scenario.json"
            promoted = learned_skills.promote(
                self.data, self.run["scenario_id"], self.run["goal"]["type"],
                learned_skills.scenario_hash(scenario_path), state["milestone"],
                state.get("skill_trigger_actions") or [],
                state["skill_steps"], self.run["id"],
            )
            self.emit("learned_skill_verified", {
                "skill_id": promoted.id, "milestone": promoted.milestone,
                "confidence": promoted.confidence, "source_run_id": self.run["id"],
            })
            state.pop("skill_steps", None)
            state.pop("skill_trigger_actions", None)
            state.pop("active_skill_id", None)
            state.pop("skill_probe_signature", None)
        self.checkpoint()

    def _authoritative_game_decision(self, rejected: Decision) -> Decision | None:
        if not self.run or not self.observation or self.run["goal"]["type"] != "tic_tac_toe_completed":
            return None
        if rejected.action_id != "play_tic_tac_toe":
            return None
        available = (self.observation.get("tic_tac_toe") or {}).get("available_cells") or []
        if rejected.arguments.get("cell") in available or not available:
            return None
        descriptor = next((action for action in self.observation.get("actions", [])
                           if action.get("id") == rejected.action_id
                           and action.get("availability") != "blocked"), None)
        if descriptor is None:
            return None
        arguments = {**rejected.arguments, "cell": available[0]}
        return self._validated_deterministic_action(
            descriptor, rejected.action_id, arguments,
            "Use a cell from the authoritative list of currently available moves.",
            "authoritative-game-state",
        )

    def _unsafe_recipe_safety_decision(self, rejected: Decision) -> Decision | None:
        if (not self.run or not self.observation or not self.events
                or self.run.get("goal", {}).get("type") != "entity_prepared"):
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        failures = set(scenario.failure_outputs or [])
        unsafe = any(
            recipe.action_id == rejected.action_id and recipe.arguments == rejected.arguments
            and set((recipe.outputs or {}).keys()) & failures
            for recipe in scenario.recipes
        )
        if not unsafe:
            return None
        known = self.memory.get("known_entities") or {}
        actions = {item["id"]: item for item in self.observation.get("actions") or []}
        for entity_id, entity in scenario.entities.items():
            if not entity.readable_text or (known.get(entity_id) or {}).get("text"):
                continue
            if entity_id in {item["id"] for item in self.observation.get("visible_entities") or []}:
                read = actions.get("read")
                if read is not None and read.get("availability") != "blocked" \
                        and entity_id in (read.get("targets") or []):
                    return self._validated_deterministic_action(
                        read, "read", {"target": entity_id},
                        "Read the remaining authored safety record before an irreversible recipe action.",
                        "recipe-safety-record")
            location = entity.location
            while location in scenario.entities and scenario.entities[location].kind != "location":
                location = scenario.entities[location].location
            route = self._observed_route_decision(
                location, "Travel to the remaining safety record before irreversible work.",
                "recipe-safety-route")
            if route is not None:
                return retrieval_route(route)
        return self._safe_recipe_decision()

    def _jammed_tool_decision(self) -> Decision | None:
        if not self.run or not self.observation or not self.events:
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        visible = {item["id"]: item for item in self.observation.get("visible_entities") or []}
        actions = {item["id"]: item for item in self.observation.get("actions") or []}
        hit = actions.get("hit")
        take = actions.get("take")
        known = {**(self.memory.get("known_entities") or {}), **visible}
        jammed = next((entity_id for entity_id, entity in known.items()
                       if getattr(scenario.entities.get(entity_id), "jammed", False)
                       and entity.get("status") != "broken"), None)
        if jammed is None:
            return None
        inventory = {item["id"]: item for item in self.observation["self"].get("inventory") or []}
        carried_tool = next((item_id for item_id, item in inventory.items()
                             if (item.get("damage") or known.get(item_id, {}).get("damage") or 0) > 0), None)
        if (carried_tool and hit is not None
                and hit.get("availability") != "blocked"
                and jammed in (hit.get("targets") or [])):
            return self._validated_deterministic_action(
                hit, "hit", {"target": jammed, "item": carried_tool},
                f"Use carried {carried_tool} to open the observed jammed {jammed}.",
                "jammed-container-tool")
        known_tool = next((item_id for item_id, entity in known.items()
                           if entity.get("kind") == "item"
                           and (entity.get("damage") or 0) > 0
                           and entity.get("status") != "broken"), None)
        if known_tool is None:
            return None
        location = self.observation["self"]["location_id"]
        known_location = known[known_tool].get("last_seen_location")
        if known_location and known_location != location:
            return (self._scenario_route_decision(
                scenario, known_location,
                f"Retrieve {known_tool} for the jammed {jammed}.",
                "jammed-container-tool")
                or self._observed_route_decision(
                    known_location, f"Retrieve {known_tool} for the jammed {jammed}.",
                    "jammed-container-tool"))
        if take is not None and take.get("availability") != "blocked" \
                and known_tool in (take.get("targets") or []):
            return self._validated_deterministic_action(
                take, "take", {"target": known_tool},
                f"Take {known_tool} for the jammed {jammed}.",
                "jammed-container-tool")
        if take is not None and take.get("availability") == "blocked" \
                and known_tool in (take.get("targets") or []):
            drop = actions.get("drop")
            if drop is not None and drop.get("availability") != "blocked":
                produced = {
                    output for recipe in scenario.recipes
                    for output in recipe.outputs
                    if (known.get(output) or {}) and not (known[output].get("absent_after_preparation"))
                }
                pending_inputs = set()
                for recipe in scenario.recipes:
                    if set(recipe.outputs) <= produced:
                        continue
                    pending_inputs.update(recipe.arguments.values())
                    pending_inputs.update(recipe.carried)
                configured_keys = {
                    key for entity in scenario.entities.values()
                    for key in (entity.key_id, scenario.entities.get(entity.lock_id).key_id
                                if entity.lock_id and scenario.entities.get(entity.lock_id) else None)
                    if key
                }
                disposable = next((
                    item_id for item_id in sorted(inventory)
                    if item_id not in pending_inputs
                    and item_id not in configured_keys
                    and item_id in (drop.get("targets") or [])
                ), None)
                if disposable is not None:
                    return self._validated_deterministic_action(
                        drop, "drop", {"target": disposable},
                        f"Free capacity for required jam-breaking tool {known_tool}.",
                        "jammed-container-capacity")
        return None

    def _safe_recipe_decision(self) -> Decision | None:
        if (not self.run or not self.observation or not self.events
                or self.run.get("goal", {}).get("type") != "entity_prepared"):
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        if not scenario.recipes or not self.run.get("goal", {}).get("revealed"):
            return None
        known = dict(self.memory.get("known_entities") or {})
        for entity in self.observation.get("visible_entities") or []:
            known[entity["id"]] = {**known.get(entity["id"], {}), **entity,
                                    "last_seen_location": self.observation["self"]["location_id"]}
        actions = {item["id"]: item for item in self.observation.get("actions") or []}
        for entity_id, entity in known.items():
            if not entity.get("readable") or entity.get("text"):
                continue
            read = actions.get("read")
            if read is not None and read.get("availability") != "blocked" \
                    and entity_id in (read.get("targets") or []):
                return self._validated_deterministic_action(
                    read, "read", {"target": entity_id},
                    "Read the discovered preparation record before continuing recipe work.",
                    "recipe-record")
            route = self._observed_route_decision(
                entity.get("last_seen_location"),
                "Return to a discovered preparation record before continuing recipe work.",
                "recipe-record")
            if route is not None:
                return retrieval_route(route)
        readable_ids = {
            entity_id for entity_id, entity in scenario.entities.items()
            if entity.readable_text and entity.readable_text.strip()
        }
        read_ids = {entity_id for entity_id in readable_ids
                    if (known.get(entity_id) or {}).get("text")}
        if (not read_ids or scenario.id == "glassworks-relay" and read_ids != readable_ids):
            return None

        def entity_location(entity_id: str) -> str | None:
            entity = known.get(entity_id)
            if entity is None:
                entity = scenario.entities.get(entity_id)
            if entity is None:
                return None
            location = entity.get("location") if isinstance(entity, dict) else entity.location
            seen: set[str] = set()
            while location in scenario.entities and location not in seen:
                seen.add(location)
                parent = scenario.entities[location]
                if parent.kind != "location":
                    location = parent.location
                    continue
                break
            return location

        def available(entity_id: str) -> bool:
            value = known.get(entity_id) or {}
            return bool(value) and not value.get("absent_after_preparation")

        failures = set(scenario.failure_outputs or {})
        safe_recipes = [
            recipe for recipe in scenario.recipes
            if not (set((recipe.outputs or {}).keys()) & failures)
        ]
        inventory = self.observation["self"].get("inventory") or []
        held = {item["id"] for item in inventory}
        current = self.observation["self"]["location_id"]

        for recipe in safe_recipes:
            outputs = set((recipe.outputs or {}).keys())
            if outputs and any(available(output) for output in outputs):
                continue
            updates_complete = bool(recipe.updates) and all(
                (known.get(entity_id) or {}).get("preparation", {}).get(field) == value
                for entity_id, fields in recipe.updates.items()
                for field, value in fields.items())
            if updates_complete:
                continue
            if not all(item in known and available(item) for item in recipe.consumes):
                continue

            arguments = dict(recipe.arguments)
            work_location = None
            for output in (recipe.outputs or {}).values():
                location = output.location
                seen: set[str] = set()
                while location in scenario.entities and location not in seen:
                    seen.add(location)
                    parent = scenario.entities[location]
                    if parent.kind != "location":
                        location = parent.location
                        continue
                    break
                work_location = location
                if work_location:
                    break
            if work_location is None:
                for field, updates in (recipe.updates or {}).items():
                    work_location = entity_location(field)
                    if work_location:
                        break
            if work_location is None:
                target = recipe.arguments.get("target")
                if isinstance(target, str):
                    work_location = entity_location(target)
            work_location = work_location or current

            portable_remote = []
            for value in arguments.values():
                if not isinstance(value, str) or value not in known:
                    continue
                entity = known.get(value) or {}
                if entity.get("takable") and entity_location(value) != work_location:
                    portable_remote.append(value)
            if current == work_location and portable_remote:
                for item in portable_remote:
                    if item in held:
                        if item not in recipe.carried:
                            drop = actions.get("drop")
                            if drop is not None and drop.get("availability") != "blocked" \
                                    and item in (drop.get("targets") or []):
                                return self._validated_deterministic_action(
                                    drop, "drop", {"target": item},
                                    f"Place {item} at the authoritative recipe work site.",
                                    "recipe-placement")
                        continue
                    drop = actions.get("drop")
                    if drop is not None and drop.get("availability") != "blocked":
                        body = self.observation["self"].get("body", {})
                        capacity = body.get("capacity",
                                             (body.get("carrying") or {}).get("limit", float("inf")))
                        units = sum(thing.get("inventory_units", 1) for thing in inventory)
                        item_units = (known.get(item) or {}).get("inventory_units", 1)
                        if units + item_units > capacity:
                            protected = set(recipe.carried)
                            for carried in held - protected:
                                if carried in (drop.get("targets") or []):
                                    return self._validated_deterministic_action(
                                        drop, "drop", {"target": carried},
                                        f"Free capacity at the work site before moving {item}.",
                                        "recipe-capacity")
                            for carried in held & protected:
                                if carried in (drop.get("targets") or []):
                                    return self._validated_deterministic_action(
                                        drop, "drop", {"target": carried},
                                        f"Leave {carried} safely at the work site while moving {item}.",
                                        "recipe-capacity")
                    route = (self._scenario_route_decision(
                            scenario, entity_location(item),
                            f"Collect {item} for the next safe recipe step.",
                            "recipe-transport")
                        or self._observed_route_decision(
                            entity_location(item),
                            f"Collect {item} for the next safe recipe step.",
                            "recipe-transport"))
                    if route is not None:
                        return route

            if current != work_location:
                for value in arguments.values():
                    if isinstance(value, str) and value in held and value not in recipe.carried:
                        route = self._observed_route_decision(
                            work_location,
                            f"Carry {value} to the next safe recipe work site before collecting tools.",
                            "recipe-worksite")
                        if route is not None:
                            return route
                for value in arguments.values():
                    if not isinstance(value, str):
                        continue
                    entity = known.get(value) or {}
                    if entity.get("takable") and entity_location(value) != work_location and value not in held:
                        if entity_location(value) == current:
                            take = actions.get("take")
                            body = self.observation["self"].get("body", {})
                            capacity = body.get("capacity",
                                                 (body.get("carrying") or {}).get("limit", float("inf")))
                            units = sum(thing.get("inventory_units", 1) for thing in inventory)
                            item_units = entity.get("inventory_units", 1)
                            if units + item_units > capacity:
                                drop = actions.get("drop")
                                if drop is not None and drop.get("availability") != "blocked":
                                    protected = set(recipe.carried)
                                    for carried in sorted(held - protected):
                                        if carried in (drop.get("targets") or []):
                                            return self._validated_deterministic_action(
                                                drop, "drop", {"target": carried},
                                                f"Free capacity before carrying {value} to the safe recipe work site.",
                                                "recipe-transport-capacity")
                            if take is not None and take.get("availability") != "blocked" \
                                    and value in (take.get("targets") or []):
                                return self._validated_deterministic_action(
                                    take, "take", {"target": value},
                                    f"Carry {value} to the next safe recipe work site.",
                                    "recipe-transport")
                        route = (self._scenario_route_decision(
                                scenario, entity_location(value),
                                f"Retrieve {value} for the next safe recipe step.",
                                "recipe-transport")
                            or self._observed_route_decision(
                                entity_location(value),
                                f"Retrieve {value} for the next safe recipe step.",
                                "recipe-transport"))
                        if route is not None:
                            return route
                route = (self._scenario_route_decision(
                        scenario, work_location,
                        "Return to the next safe recipe work site.", "recipe-worksite")
                    or self._observed_route_decision(
                        work_location, "Return to the next safe recipe work site.", "recipe-worksite"))
                if route is not None:
                    return route
                continue

            for carried in recipe.carried:
                if carried in held:
                    continue
                take = actions.get("take")
                if take is not None and take.get("availability") != "blocked" \
                        and carried in (take.get("targets") or []):
                    return self._validated_deterministic_action(
                        take, "take", {"target": carried},
                        f"Carry required tool {carried} for the next safe recipe step.",
                        "recipe-required-tool")
                route = self._observed_route_decision(
                    entity_location(carried), f"Retrieve required tool {carried}.", "recipe-required-tool")
                if route is not None:
                    return route

            for machine_id in recipe.powered:
                machine = known.get(machine_id) or {}
                if machine.get("power") == "on":
                    continue
                if machine.get("plugged_into"):
                    turn_on = actions.get("turn_on")
                    if turn_on is not None and turn_on.get("availability") != "blocked":
                        return self._validated_deterministic_action(
                            turn_on, "turn_on", {"target": machine_id},
                            f"Power {machine_id} for the next safe recipe step.",
                            "recipe-power")
                outlet = next((entity for entity in known.values()
                               if entity.get("kind") == "outlet"
                               and entity_location(entity.get("id", "")) == current), None)
                if outlet and outlet.get("occupied"):
                    occupant = next((entity for entity in known.values()
                                     if entity.get("kind") == "machine"
                                     and entity.get("plugged_into") == outlet.get("id")), None)
                    if occupant and occupant.get("power") == "on":
                        turn_off = actions.get("turn_off")
                        if turn_off is not None and turn_off.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                turn_off, "turn_off", {"target": occupant["id"]},
                                "Switch off the occupying machine before changing the shared socket.",
                                "recipe-power")
                    if occupant:
                        unplug = actions.get("unplug")
                        if unplug is not None and unplug.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                unplug, "unplug", {"target": occupant["id"]},
                                "Unplug the occupying machine from the shared socket.",
                                "recipe-power")
                plug = actions.get("plug")
                if (outlet and plug is not None and plug.get("availability") != "blocked"
                        and machine_id in (plug.get("targets") or [])
                        and outlet["id"] in (plug.get("arguments_schema", {})
                                               .get("properties", {}).get("outlet", {}).get("enum") or [])):
                    return self._validated_deterministic_action(
                        plug, "plug", {"target": machine_id, "outlet": outlet["id"]},
                        f"Plug {machine_id} into the local outlet for the next safe recipe step.",
                        "recipe-power")

            descriptor = actions.get(recipe.action_id)
            if descriptor is not None and descriptor.get("availability") != "blocked":
                return self._validated_deterministic_action(
                    descriptor, recipe.action_id, arguments,
                    "Execute the next irreversible recipe branch only after its authoritative prerequisites are satisfied.",
                    "safe-recipe")
        return None

    def _blocking_need_decision(self) -> Decision | None:
        if not self.run or not self.observation or not self.events:
            return None
        actions = {action.get("id"): action for action in self.observation.get("actions", [])}
        visible = {entity.get("id"): entity for entity in self.observation.get("visible_entities", [])}
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))

        for need in self.observation.get("self", {}).get("needs", []):
            if not need.get("enabled") or not need.get("effects"):
                continue
            recovery = scenario.recovery.get(need.get("id"))
            recover = actions.get(recovery.action_id) if recovery else None
            if recover is not None and recover.get("availability") != "blocked":
                targets = recover.get("targets") or []
                arguments = {"target": targets[0]} if targets else {}
                duration = recover.get("arguments_schema", {}).get("properties", {}).get("duration", {})
                if "duration" in (recover.get("arguments_schema", {}).get("required") or []) \
                        and duration.get("type") == "integer" and isinstance(duration.get("minimum"), int):
                    arguments["duration"] = duration["minimum"]
                decision = self._validated_deterministic_action(
                    recover, recovery.action_id, arguments,
                    f"Recover the active {need.get('id')} need before continuing the objective.",
                    f"priority-need-recover:{need.get('id')}",
                )
                if decision is not None:
                    return decision
            food_containers = [] if need.get("id") != "food" else [
                entity_id for entity_id, entity in scenario.entities.items()
                if entity.food and entity.location in visible
                and visible[entity.location].get("kind") == "container"
                and visible[entity.location].get("open") is False
            ]
            if need.get("id") == "food":
                food_id = next((entity_id for entity_id, entity in visible.items()
                                if entity.get("food")), None)
                take = actions.get("take")
                if food_id is not None and take is not None and take.get("availability") != "blocked" \
                        and food_id in set(take.get("targets") or []):
                    decision = self._validated_deterministic_action(
                        take, "take", {"target": food_id},
                        "Take the exposed food needed to recover the blocking hunger need.",
                        "priority-need-food-take",
                    )
                    if decision is not None:
                        return decision
            open_action = actions.get("open")
            if open_action is not None and open_action.get("availability") != "blocked":
                target = next((scenario.entities[item_id].location for item_id in food_containers
                               if scenario.entities[item_id].location in set(open_action.get("targets") or [])
                               and not scenario.entities[scenario.entities[item_id].location].jammed), None)
                if target is not None:
                    decision = self._validated_deterministic_action(
                        open_action, "open", {"target": target},
                        "Open the visible unlocked container that can recover the blocking need.",
                        f"priority-need-source:{need.get('id')}",
                    )
                    if decision is not None:
                        return decision
        return None

    def _objective_priority_decision(self, *, include_needs: bool = True) -> Decision | None:
        if not self.run or not self.observation or not self.events:
            return None
        if include_needs:
            need_decision = self._blocking_need_decision()
            if need_decision is not None:
                return need_decision
        actions = {action.get("id"): action for action in self.observation.get("actions", [])}
        visible = {entity.get("id"): entity for entity in self.observation.get("visible_entities", [])}
        inventory = {item.get("id"): item for item in self.observation.get("self", {}).get("inventory", [])}
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))

        goal_type = self.run.get("goal", {}).get("type")
        if goal_type not in {
                "actor_at_exit_location", "actor_outside_start_location",
                "all_actors_at_exit_location"}:
            return None
        exit_location = self.run.get("exit_location") or scenario.exit_location
        if not exit_location:
            return None
        if goal_type == "all_actors_at_exit_location":
            cooperative = (self.run.get("verification", {}).get("evidence", {})
                           .get("cooperative_work") or {})
            required = {challenge.id for challenge in scenario.skill_challenges}
            if not required or any(not cooperative.get(challenge_id) for challenge_id in required):
                return None
        key_step = self._exit_key_prerequisite_decision(scenario, actions, visible, inventory)
        if key_step is not None:
            return key_step
        location = self.observation.get("self", {}).get("location_id")
        go = actions.get("go")
        if go is not None and go.get("availability") != "blocked":
            distances = self._scenario_distances_to(scenario, exit_location)
            current_distance = distances.get(location)
            candidates = []
            requirements = go.get("target_requirements") or {}
            for target in go.get("targets") or []:
                if requirements.get(target):
                    continue
                door = scenario.entities.get(target)
                destination = next((endpoint for endpoint in (door.location, door.destination)
                                    if endpoint and endpoint != location), None) if door else None
                if destination in distances and (current_distance is None
                                                  or distances[destination] < current_distance):
                    candidates.append((distances[destination], target))
            if candidates:
                target = min(candidates)[1]
                decision = self._validated_deterministic_action(
                    go, "go", {"target": target},
                    "Take the available shortest route that advances toward the exit.",
                    "priority-exit-route",
                )
                if decision is not None:
                    return decision

        open_action = actions.get("open")
        if open_action is not None and open_action.get("availability") != "blocked":
            for target in open_action.get("targets") or []:
                entity = scenario.entities.get(target)
                observed = visible.get(target)
                if (entity is not None and observed is not None and entity.kind == "door"
                        and observed.get("open") is False
                        and (entity.locked is False or observed.get("locked") is False)):
                    decision = self._validated_deterministic_action(
                        open_action, "open", {"target": target},
                        "Open the unlocked exit before taking the next route step.",
                        "priority-exit-open",
                    )
                    if decision is not None:
                        return decision

        unlock = actions.get("unlock")
        hit = actions.get("hit")
        take = actions.get("take")
        drop = actions.get("drop")
        for door_id, door in scenario.entities.items():
            if door.kind != "door" or door.location != location or door.open:
                continue
            lock = scenario.entities.get(door.lock_id) if door.lock_id else door
            if lock is None or not lock.locked or not visible.get(door_id):
                continue
            matching_keys = {lock.key_id, *lock.alternative_key_ids} - {None}
            carried_key = next(iter(matching_keys & inventory.keys()), None)
            unlock_target = next((target for target in (door_id, door.lock_id)
                                  if target in set((unlock or {}).get("targets") or [])), None)
            if (carried_key and unlock is not None and unlock_target is not None
                    and unlock.get("availability") != "blocked"):
                decision = self._validated_deterministic_action(
                    unlock, "unlock", {"target": unlock_target, "item": carried_key},
                    "Use the carried matching key on the objective-blocking lock.",
                    "priority-exit-unlock",
                )
                if decision is not None:
                    return decision
            exposed_key = next((key for key in matching_keys if key in visible), None)
            if exposed_key and take is not None:
                if take.get("availability") == "blocked" and drop is not None \
                        and drop.get("availability") != "blocked":
                    disposable = next((item_id for item_id in inventory
                                       if item_id in set(drop.get("targets") or [])
                                       and item_id not in matching_keys), None)
                    decision = self._validated_deterministic_action(
                        drop, "drop", {"target": disposable},
                        "Free carrying capacity for the visible matching key.",
                        "priority-key-capacity",
                    ) if disposable else None
                    if decision is not None:
                        return decision
                if take.get("availability") != "blocked" and exposed_key in set(take.get("targets") or []):
                    decision = self._validated_deterministic_action(
                        take, "take", {"target": exposed_key},
                        "Take the exposed key that matches the objective-blocking lock.",
                        "priority-key-take",
                    )
                    if decision is not None:
                        return decision
            hidden_key = next((scenario.entities[key] for key in matching_keys
                               if key in scenario.entities and key not in visible), None)
            parent_id = hidden_key.location if hidden_key else None
            parent = scenario.entities.get(parent_id) if parent_id else None
            if parent is not None and parent.location == location and parent_id in visible:
                if parent.jammed and visible[parent_id].get("status") != "broken":
                    usable = next((item_id for item_id in inventory
                                   if scenario.entities.get(item_id)
                                   and scenario.entities[item_id].damage > 0), None)
                    if usable and hit is not None and hit.get("availability") != "blocked":
                        decision = self._validated_deterministic_action(
                            hit, "hit", {"target": parent_id, "item": usable},
                            "Use the carried tool to expose the key inside the jammed container.",
                            "priority-container-break",
                        )
                        if decision is not None:
                            return decision
                    if not inventory and take is not None and take.get("availability") != "blocked":
                        tool = next((item_id for item_id in visible
                                     if scenario.entities.get(item_id)
                                     and scenario.entities[item_id].kind == "item"
                                     and scenario.entities[item_id].damage > 0
                                     and item_id in set(take.get("targets") or [])), None)
                        if tool is not None:
                            decision = self._validated_deterministic_action(
                                take, "take", {"target": tool},
                                "Acquire the visible tool needed to expose the objective key.",
                                "priority-tool-take",
                            )
                            if decision is not None:
                                return decision
        containers = [(entity_id, entity) for entity_id, entity in visible.items()
                      if entity.get("kind") == "container" and entity.get("open") is False]
        if open_action is not None and open_action.get("availability") != "blocked":
            target = next((entity_id for entity_id, entity in containers
                           if not scenario.entities[entity_id].jammed
                           and entity_id in set(open_action.get("targets") or [])), None)
            if target is not None:
                decision = self._validated_deterministic_action(
                    open_action, "open", {"target": target},
                    "Complete the available quick win of opening a visible unexplored container.",
                    "priority-container-open",
                )
                if decision is not None:
                    return decision
        if hit is not None:
            jammed = next((entity_id for entity_id, entity in containers
                           if scenario.entities[entity_id].jammed and entity.get("status") != "broken"
                           and entity_id in set(hit.get("targets") or [])), None)
            tool = None
            if jammed and hit.get("availability") != "blocked":
                tool = next((item_id for item_id in inventory
                             if scenario.entities.get(item_id) and scenario.entities[item_id].damage > 0), None)
                if tool is not None:
                    decision = self._validated_deterministic_action(
                        hit, "hit", {"target": jammed, "item": tool},
                        "Use the carried tool to finish the known jammed-container prerequisite.",
                        "priority-container-break",
                    )
                    if decision is not None:
                        return decision
            if jammed and tool is None:
                known = {**(self.memory.get("known_entities") or {}), **visible}
                known_tool = next((item_id for item_id, entity in known.items()
                                   if entity.get("kind") == "item"
                                   and (entity.get("damage") or 0) > 0
                                   and entity.get("status") != "broken"), None)
                if known_tool is not None:
                    known_location = known[known_tool].get("last_seen_location")
                    if known_location and known_location != location:
                        return self._observed_route_decision(
                            known_location,
                            f"Retrieve the known {known_tool} needed to break the jammed {jammed}.",
                            "priority-tool-retrieval")
                    if (take is not None and take.get("availability") != "blocked"
                            and known_tool in (take.get("targets") or [])):
                        return self._validated_deterministic_action(
                            take, "take", {"target": known_tool},
                            f"Take the known {known_tool} needed for the jammed {jammed}.",
                            "priority-tool-take")
            elif jammed and not inventory and take is not None and take.get("availability") != "blocked":
                tool = next((entity_id for entity_id, entity in visible.items()
                             if scenario.entities.get(entity_id)
                             and scenario.entities[entity_id].kind == "item"
                             and scenario.entities[entity_id].damage > 0
                             and entity_id in set(take.get("targets") or [])), None)
                if tool is not None:
                    decision = self._validated_deterministic_action(
                        take, "take", {"target": tool},
                        "Acquire the visible tool needed for the known jammed-container prerequisite.",
                        "priority-tool-take",
                    )
                    if decision is not None:
                        return decision
        return None

    def _exit_key_prerequisite_decision(self, scenario: Scenario, actions: dict[str, Any],
                                        visible: dict[str, Any], inventory: dict[str, Any]) -> Decision | None:
        location = self.observation["self"]["location_id"]
        known = {**(self.memory.get("known_entities") or {}), **visible}
        for door_id, observed in known.items():
            door = scenario.entities.get(door_id)
            if door is None or door.kind != "door":
                continue
            lock = scenario.entities.get(door.lock_id) if door.lock_id else door
            if lock is None:
                continue
            matching = {lock.key_id, *lock.alternative_key_ids} - {None}
            if (door_id in visible and observed.get("open") is False and "locked" not in observed
                    and matching & known.keys()):
                inspect = actions.get("look")
                candidate = Decision(action_id="look", arguments={"target": door_id},
                                     justification="Inspect the closed exit before backtracking.",
                                     expected_outcome="Identify the observed exit's prerequisite.")
                if (inspect is not None and inspect.get("availability") != "blocked"
                        and door_id in (inspect.get("targets") or [])
                        and not self._repeats_confirmed_no_change(candidate)):
                    return self._validated_deterministic_action(
                        inspect, "look", candidate.arguments, candidate.justification, "observed-exit-inspect")
            if observed.get("locked") is not True:
                continue
            if matching & inventory.keys():
                continue
            for key in sorted(matching & known.keys()):
                take, drop = actions.get("take"), actions.get("drop")
                if take is not None and key in (take.get("targets") or []):
                    if take.get("availability") == "blocked":
                        disposable = next((item for item in sorted(inventory)
                                           if item not in matching and drop is not None
                                           and drop.get("availability") != "blocked"
                                           and item in (drop.get("targets") or [])), None)
                        if disposable:
                            return self._validated_deterministic_action(
                                drop, "drop", {"target": disposable},
                                "Free capacity for a personally observed key needed by an observed locked door.",
                                "observed-key-capacity")
                    else:
                        return self._validated_deterministic_action(
                            take, "take", {"target": key},
                            "Collect the personally observed key for the observed locked door.",
                            "observed-key-take")
                key_location = known[key].get("last_seen_location")
                if key_location and key_location != location:
                    route = self._observed_route_decision(
                        key_location, "Retrieve a personally observed key for the observed locked door.",
                        "observed-key-fetch")
                    if route is not None:
                        return route
        return None

    def _skill_prerequisite_decision(self, *, supplies_only: bool = False) -> Decision | None:
        if (not self.run or not self.events or not self.observation
                or not self.run.get("goal", {}).get("revealed", True)):
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        capabilities = set(self.observation.get("self", {}).get("body", {}).get("capabilities") or [])
        actions = {action.get("id"): action for action in self.observation.get("actions", [])}
        cooperative = self.run.get("verification", {}).get("evidence", {}).get("cooperative_work") or {}
        completed = {challenge_id for challenge_id, owner in cooperative.items() if owner}
        completed.update(self.memory.get("completed_challenges") or [])
        completed.update(challenge.get("id") for challenge in self.observation.get("skill_challenges", [])
                         if challenge.get("completed_by"))
        inventory = {item.get("id") for item in self.observation.get("self", {}).get("inventory", [])}
        visible = {item.get("id") for item in self.observation.get("visible_entities", [])}
        nearby = {actor.get("actor_id"): set(actor.get("capabilities") or [])
                  for actor in self.observation.get("visible_actors", [])}
        actor_id = self.observation.get("self", {}).get("actor_id")
        location = self.observation.get("self", {}).get("location_id")

        for challenge in scenario.skill_challenges:
            if challenge.id in completed:
                continue
            missing = [item for item in challenge.carried if item not in inventory and item in visible]
            if challenge.capability in capabilities and missing:
                take = actions.get("take")
                target = next((item for item in challenge.carried if item in missing
                               and item in set(take.get("targets") or [])), None) if take else None
                if target and take.get("availability") != "blocked":
                    return self._validated_deterministic_action(
                        take, "take", {"target": target},
                        f"Take the visible required supply for {challenge.id}; this challenge is unfinished.",
                        f"skill-prerequisite-take:{challenge.id}",
                    )
            prerequisites_complete = all(required in completed for required in challenge.requires)
            capable_teammate = any(
                agent.id != actor_id and challenge.capability in agent.body.capabilities
                for agent in scenario.agents
            )
            if (challenge.capability not in capabilities and capable_teammate
                    and prerequisites_complete and missing):
                take = actions.get("take")
                target = next((item for item in challenge.carried if item in missing
                               and item in set(take.get("targets") or [])), None) if take else None
                if target and take.get("availability") != "blocked":
                    return self._validated_deterministic_action(
                        take, "take", {"target": target},
                        f"Take the visible {target} so a teammate can complete {challenge.id}.",
                        f"skill-handoff-take:{challenge.id}",
                    )
            if supplies_only:
                continue
            if any(required not in completed for required in challenge.requires):
                continue
            if challenge.capability in capabilities:
                recoverable = (self.run.get("verification", {}).get("evidence", {})
                               .get("recoverable_requirements") or [])
                required_elsewhere = next((item for requirement in recoverable
                                           if requirement.get("challenge_id") == challenge.id
                                           for item in requirement.get("missing_items", [])
                                           if item.get("reachable_by")
                                           and actor_id in item.get("reachable_by", [])), None)
                go = actions.get("go")
                if required_elsewhere and go and go.get("availability") != "blocked":
                    required_location = required_elsewhere.get("location_id")
                    route = next((target for target in go.get("targets") or []
                                  if scenario.entities.get(target)
                                  and required_location in {scenario.entities[target].location,
                                                            scenario.entities[target].destination}
                                  and not (go.get("target_requirements") or {}).get(target)), None)
                    if route:
                        return self._validated_deterministic_action(
                            go, "go", {"target": route},
                            f"Travel to {required_location} to collect the required supply for {challenge.id}.",
                            f"skill-prerequisite-return:{challenge.id}",
                        )
            if challenge.capability not in capabilities:
                carried = next((item for item in challenge.carried if item in inventory), None)
                recipient = next((recipient_id for recipient_id, skills in nearby.items()
                                  if challenge.capability in skills), None)
                give = actions.get("give")
                if carried and recipient and give and give.get("availability") != "blocked":
                    decision = self._validated_deterministic_action(
                        give, "give", {"target": carried, "recipient": recipient},
                        f"Give {carried} to the nearby actor who can complete {challenge.id}.",
                        f"skill-prerequisite-give:{challenge.id}",
                    )
                    if decision is not None:
                        return decision
            ready = actions.get(challenge.id)
            if (challenge.capability in capabilities and ready is not None
                    and ready.get("availability") != "blocked"
                    and not any(item not in inventory for item in challenge.carried)):
                return self._validated_deterministic_action(
                    ready, challenge.id, {"target": challenge.target},
                    f"The required supplies are carried; complete {challenge.id} now.",
                    f"skill-prerequisite-complete:{challenge.id}",
                )
            target_entity = scenario.entities.get(challenge.target)
            go = actions.get("go")
            if (target_entity is not None and target_entity.location != location
                    and go is not None and go.get("availability") != "blocked"
                    and all(item in inventory for item in challenge.carried)
                    and (challenge.capability in capabilities
                         or any(item in inventory for item in challenge.carried))):
                route = self._observed_route_decision(
                    target_entity.location,
                    f"Advance toward the observed work site for {challenge.id}.",
                    f"skill-prerequisite-route:{challenge.id}")
                if route is not None:
                    return route
        return None

    def _objective_planning_brief(self) -> dict[str, Any] | None:
        if not self.run or not self.observation:
            return None
        if self._mystery_accusation_ready():
            previous = self.memory.get("accusation_attempts", [])
            known_entities = self.memory.get("known_entities") or {}
            verification = (self.run.get("verification") or {}).get("evidence") or {}
            clue_text = " | ".join(
                f"{entity_id}: {(known_entities.get(entity_id) or {}).get('text', '')}"
                for entity_id in verification.get("required_evidence") or []
                if (known_entities.get(entity_id) or {}).get("text"))
            return {
                "mode": "final_accusation",
                "focus": (f"All required evidence is read at the accusation location. {clue_text} "
                          "Derive each field only from direct clue statements."),
                "action_id": "accuse",
                "arguments": {},
                "instruction": (
                    "Choose accuse now. Use only direct statements in the four read clues and the candidate "
                    "values in the current observation. Do not infer the crime room or weapon merely because "
                    "an object was found in a room. "
                    + ("The exact prior accusation(s) are recorded as rejected; change at least one field."
                       if previous else "Do not travel or repeat inspection.")),
            }
        shared_team_goal = self.run.get("goal", {}).get("type") == "all_actors_at_exit_location"
        progress = self.memory.get("goal_progress") or {}
        delivered = set(progress.get("completed") or [])
        at_delivery = (self.run.get("goal", {}).get("type") == "treasures_returned"
                       and self.run.get("goal", {}).get("revealed", True)
                       and any(entity.get("id") in delivered for entity in
                               self.observation.get("visible_entities", [])))
        action = self._treasure_return_decision() \
            or self._skill_prerequisite_decision(supplies_only=True) \
            or self._lock_prerequisite_decision() \
            or self._voyage_objective_decision() \
            or (None if shared_team_goal else self._objective_priority_decision()) \
            or self._skill_prerequisite_decision() or self._new_frontier_decision() \
            or (self._unexplored_route_decision() if at_delivery else None) \
            or self._local_exploration_decision() \
            or self._unexplored_route_decision()
        if action is not None:
            return {
                "mode": "objective_step",
                "focus": action.justification,
                "action_id": action.action_id,
                "arguments": action.arguments,
                "instruction": ("Prefer this authoritative next objective step over stale requests, dialogue, "
                                "or unrelated travel. Choose an advertised alternative only if the listed step "
                                "is no longer available in the current observation."),
            }
        verification = self.run.get("verification", {}).get("evidence", {})
        cooperative = verification.get("cooperative_work") or {}
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        required = {challenge.id for challenge in scenario.skill_challenges}
        if required and all(cooperative.get(challenge_id) for challenge_id in required):
            exit_location = self.run.get("exit_location")
            location = self.observation.get("self", {}).get("location_id")
            if exit_location and location != exit_location and self.events:
                go = next((item for item in self.observation.get("actions", [])
                           if item.get("id") == "go" and item.get("availability") != "blocked"), None)
                if go:
                    distances = self._scenario_distances_to(scenario, exit_location)
                    candidates = []
                    for target in go.get("targets") or []:
                        if (go.get("target_requirements") or {}).get(target):
                            continue
                        door = scenario.entities.get(target)
                        if door is None:
                            continue
                        destination = next((endpoint for endpoint in (door.location, door.destination)
                                            if endpoint and endpoint != location), None)
                        if destination in distances:
                            candidates.append((distances[destination], target))
                    if candidates:
                        target = min(candidates)[1]
                        return {
                            "mode": "exit_route",
                            "focus": f"All cooperative work is complete. Travel through {target} toward the exit.",
                            "action_id": "go",
                            "arguments": {"target": target},
                            "instruction": "Prioritize the shortest newly progressing route to the shared exit; do not backtrack or inspect completed work.",
                        }
        return {
            "mode": "current_observation",
            "focus": "Choose the next advertised action using the authoritative current observation only.",
            "action_id": None,
            "arguments": {},
            "instruction": "Completed challenges and old messages are not pending work.",
        }

    def _repeat_speech_exit_decision(self) -> Decision | None:
        if (not self.run or not self.events or not self.observation
                or self.run.get("goal", {}).get("type") != "all_actors_at_exit_location"):
            return None
        recent = self.memory.get("recent") or []
        if len(recent) < 2 or any(item.get("action_id") != "say" for item in recent[-2:]):
            return None
        exit_location = self.run.get("exit_location")
        if not exit_location:
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        go = next((action for action in self.observation.get("actions", [])
                   if action.get("id") == "go" and action.get("availability") != "blocked"), None)
        if go is None:
            return None
        location = self.observation.get("self", {}).get("location_id")
        for target in set(go.get("targets") or []):
            exit_entity = scenario.entities.get(target)
            if exit_entity is None:
                continue
            if exit_location not in {exit_entity.location, exit_entity.destination} \
                    or location not in {exit_entity.location, exit_entity.destination}:
                continue
            arguments = {"target": target}
            try:
                validate(arguments, go["arguments_schema"])
            except (SchemaError, ValidationError):
                continue
            step = VillagePlanStep(
                step_id=f"exit-after-speech:{target}", intent="travel",
                action_id="go", arguments=arguments, status="active",
                prerequisites=["Final exit is available after repeated speech without progress."],
            )
            self.memory["active_typed_step"] = step.model_dump(mode="json")
            self.memory["replan_warning"] = (
                "Repeated speech did not advance the objective. Use the authoritative open exit now."
            )
            self.emit("deterministic_plan_step", {
                "step": step.model_dump(mode="json"), "source": "repeat_speech_exit_guard",
            })
            return Decision(
                action_id="go", arguments=arguments,
                justification="The authoritative final exit is open; stop repeating messages and enter it.",
                expected_outcome="Reach the exit required by the shared objective.",
            )
        return None

    def _interaction_fingerprint(self, observation: dict[str, Any] | None = None) -> str:
        observation = (self.observation or {}) if observation is None else observation
        state = json.dumps({
            "location": observation.get("self", {}).get("location_id"),
            "inventory": observation.get("self", {}).get("inventory"),
            "visible_entities": observation.get("visible_entities"),
            "skill_challenges": observation.get("skill_challenges"),
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    def _repeats_travel_cycle(self, decision: Decision) -> bool:
        if decision.action_id != "go":
            return False
        travel = []
        for item in reversed(self.memory.get("recent") or []):
            if item.get("made_progress", False):
                break
            if item.get("action_id") == "go":
                travel.append(item)
        locations = [item.get("location_id") for item in travel]
        return (len(travel) >= 4 and all(locations)
                and len(set(locations)) < len(locations))

    def _navigation_stagnation(self) -> bool:
        if not self.run or self.run.get("goal", {}).get("type") not in {
                "treasures_returned", "actor_at_exit_location", "actor_outside_start_location",
                "all_actors_at_exit_location", "entity_prepared"}:
            return False
        recent = self.memory.get("recent") or []
        if not recent or recent[-1].get("code") in {"WAITING", "STALE_OBSERVATION"}:
            return False
        if recent[-1].get("made_progress", False):
            self.memory.pop("navigation_stagnation", None)
            self.memory.pop("replan_warning", None)
            return False
        retrievals = [
            (self.memory.get("dependency_planner") or {}).get("retrieval_route") or {},
            self.memory.get("voyage_retrieval_route") or {},
        ]
        for retrieval in retrievals:
            if (retrieval.get("action_number") == self.run["actions"]
                    and recent[-1].get("action_id") == "go" and recent[-1].get("outcome") == "APPLIED"
                    and recent[-1].get("arguments") == retrieval.get("arguments")
                    and retrieval.get("next_location") == self.observation["self"]["location_id"]):
                self.memory.pop("navigation_stagnation", None)
                self.memory.pop("replan_warning", None)
                self.memory.pop("voyage_retrieval_route", None)
                return False
        state = self.memory.setdefault("navigation_stagnation", {"actions": 0, "replans": 0})
        state["actions"] += 1
        if state["actions"] < max(4, min(12, self.budgets.repetition_window)):
            return False
        state["actions"] = 0
        state["replans"] += 1
        self.memory["plan"], self.memory["subgoal"] = [], ""
        for key in ("typed_plan", "active_typed_step", "objective_brief"):
            self.memory.pop(key, None)
        self.memory["replan_warning"] = (
            "Movement and repeated inspection have not advanced the objective. "
            "Resolve an observed prerequisite or collect and deliver an available objective item.")
        self.emit("replan", {"reason": self.memory["replan_warning"], **state})
        return state["replans"] >= 2

    def _repeats_confirmed_no_change(self, decision: Decision) -> bool:
        signature = (decision.action_id, json.dumps(decision.arguments, sort_keys=True))
        current_location = self.observation.get("self", {}).get("location_id") if self.observation else None
        fingerprint = self._interaction_fingerprint()
        for item in reversed(self.memory.get("interaction_outcomes") or []):
            if (item["location_id"] == current_location and item["fingerprint"] == fingerprint
                    and (item["action_id"], json.dumps(item["arguments"], sort_keys=True)) == signature):
                return True
        for item in reversed(self.memory.get("recent") or []):
            if item.get("location_id") != current_location and item.get("location_id") is not None:
                continue
            if (item.get("action_id"), json.dumps(item.get("arguments") or {}, sort_keys=True)) == signature:
                return (item.get("outcome") in {"NO_CHANGE", "REJECTED"}
                        and item.get("fingerprint", fingerprint) == fingerprint)
        return False

    def _inspection_is_redundant(self, decision: Decision) -> bool:
        if decision.action_id not in {"look", "read", "search"}:
            return False
        target = decision.arguments.get("target")
        if not isinstance(target, str):
            return False
        inspection = ((self.memory.get("known_entities") or {}).get(target) or {}).get(
            "inspection") or {}
        entity = (self.memory.get("known_entities") or {}).get(target) or {}
        fingerprint = inspection.get("state_fingerprint")
        if fingerprint:
            return (
                inspection.get("count", 0) > 0
                and fingerprint == agency.inspection_state_fingerprint(entity)
                and (
                    not inspection.get("needs_reinspection", False)
                    or inspection.get("invalidated_by") == "world_change"
                )
            )
        return inspection.get("count", 0) > 0 and not inspection.get(
            "needs_reinspection", False)

    def _local_exploration_decision(self, rejected: Decision | None = None) -> Decision | None:
        if not self.observation:
            return None
        rejected_signature = ((rejected.action_id, json.dumps(rejected.arguments, sort_keys=True))
                              if rejected is not None else None)
        actions = self.observation.get("actions") or []
        visible = {entity["id"]: entity for entity in self.observation.get("visible_entities", [])}
        inventory = {item["id"] for item in self.observation.get("self", {}).get("inventory", [])}
        delivered = (set((self.memory.get("goal_progress") or {}).get("completed") or [])
                     if self.run and self.run.get("goal", {}).get("type") == "treasures_returned" else set())
        for action_id in ("open", "read", "search"):
            action = next((item for item in actions if item.get("id") == action_id
                           and item.get("availability") != "blocked"), None)
            if action is None:
                continue
            targets = sorted(action.get("targets") or [], key=lambda target: target not in visible)
            for target in targets:
                entity = visible.get(target) or {}
                if action_id == "open" and (entity.get("open") is not False or entity.get("locked")):
                    continue
                if action_id == "read" and entity.get("text") is not None:
                    continue
                if action_id == "search" and (
                        entity.get("kind") in {"door", "lock"} or target in inventory or target in delivered):
                    continue
                arguments = {"target": target}
                if ((action_id, json.dumps(arguments, sort_keys=True)) == rejected_signature
                        or (action.get("target_requirements") or {}).get(target)):
                    continue
                candidate = Decision(
                    action_id=action_id, arguments=arguments,
                    justification="Try an available local interaction before backtracking.",
                    expected_outcome="Discover new information or expose a prerequisite.",
                )
                if self._repeats_confirmed_no_change(candidate):
                    continue
                replacement = self._validated_deterministic_action(
                    action, action_id, arguments, candidate.justification, "local-loop-recovery")
                if replacement is not None:
                    return replacement
        return None

    def _loop_recovery_decision(self, rejected: Decision) -> Decision | None:
        if not self.observation:
            return None
        prerequisite = (self._authoritative_game_decision(rejected)
                        or self._blocking_need_decision() or self._treasure_return_decision()
                        or self._skill_prerequisite_decision(supplies_only=True)
                        or self._lock_prerequisite_decision(include_unlocked=False))
        if prerequisite is not None:
            return prerequisite
        brief = self.memory.get("objective_brief") or {}
        if (brief.get("action_id") and brief.get("observation_revision")
                and brief["observation_revision"] == self.observation.get("observation_revision")):
            descriptor = next((item for item in self.observation.get("actions", [])
                               if item["id"] == brief["action_id"]
                               and item.get("availability") != "blocked"), None)
            candidate = Decision(action_id=brief["action_id"], arguments=brief.get("arguments") or {},
                                 justification=brief.get("focus") or "Advance the current objective.",
                                 expected_outcome="Resolve the current observed prerequisite.")
            if (descriptor is not None and not self._repeats_confirmed_no_change(candidate)
                    and not self._repeats_travel_cycle(candidate)
                    and (not candidate.arguments.get("target")
                         or candidate.arguments["target"] in (descriptor.get("targets") or []))
                    and not (descriptor.get("target_requirements") or {}).get(candidate.arguments.get("target"))
                    and (candidate.action_id != rejected.action_id or candidate.arguments != rejected.arguments)):
                replacement = self._validated_deterministic_action(
                    descriptor, candidate.action_id, candidate.arguments, candidate.justification, "objective-recovery")
                if replacement is not None:
                    return replacement
        replacement = (self._lock_prerequisite_decision() or self._new_frontier_decision()
                       or self._local_exploration_decision(rejected))
        if replacement is not None:
            return replacement
        replacement = self._nonprogress_travel_decision(
            force=True, avoid_target=rejected.arguments.get("target") if rejected.action_id == "go" else None)
        if replacement is not None:
            return replacement
        rejected_signature = (rejected.action_id, json.dumps(rejected.arguments, sort_keys=True))
        actions = self.observation.get("actions") or []
        for action in actions:
            if action.get("availability") == "blocked" or action.get("id") in {
                    "look", "open", "read", "search", "go", "say", "wait"}:
                continue
            for target in action.get("targets") or []:
                arguments = {"target": target}
                signature = (action["id"], json.dumps(arguments, sort_keys=True))
                if signature == rejected_signature or (action.get("target_requirements") or {}).get(target):
                    continue
                replacement = self._validated_deterministic_action(
                    action, action["id"], arguments,
                    "Choose an available alternative after a repeated no-change action.",
                    "loop-recovery",
                )
                if replacement is not None:
                    return replacement
            required = action.get("arguments_schema", {}).get("required") or []
            properties = action.get("arguments_schema", {}).get("properties") or {}
            options = []
            for field in required:
                values = properties.get(field, {}).get("enum")
                if (not isinstance(values, list) and field == "cell"
                        and isinstance(self.observation.get("tic_tac_toe"), dict)):
                    values = self.observation["tic_tac_toe"].get("available_cells")
                if not isinstance(values, list) or not values:
                    options = []
                    break
                options.append(values)
            if len(options) == len(required):
                for values in product(*options):
                    arguments = dict(zip(required, values))
                    signature = (action["id"], json.dumps(arguments, sort_keys=True))
                    candidate = Decision(
                        action_id=action["id"], arguments=arguments,
                        justification="Choose another validated legal argument after a repeated failed decision.",
                        expected_outcome="Advance the current world state.",
                    )
                    if signature == rejected_signature or self._repeats_confirmed_no_change(candidate):
                        continue
                    replacement = self._validated_deterministic_action(
                        action, action["id"], arguments, candidate.justification, "loop-recovery-enum",
                    )
                    if replacement is not None:
                        return replacement
            if not required:
                replacement = self._validated_deterministic_action(
                    action, action["id"], {},
                    "Choose an available alternative after a repeated no-change action.",
                    "loop-recovery",
                )
                if replacement is not None:
                    return replacement
        return None

    def _nonprogress_travel_decision(self, *, force: bool = False,
                                    avoid_target: str | None = None) -> Decision | None:
        if not self.observation:
            return None
        recent = self.memory.get("recent") or []
        if not force and (len(recent) < 2 or any(item.get("action_id") not in {"look", "search"}
                                                or item.get("outcome") != "NO_CHANGE"
                                                for item in recent[-2:])):
            return None
        unexplored = self._unexplored_route_decision()
        if unexplored is not None and unexplored.arguments.get("target") != avoid_target:
            return unexplored
        go = next((action for action in self.observation.get("actions", [])
                   if action.get("id") == "go" and action.get("availability") != "blocked"), None)
        if go is None:
            return None
        requirements = go.get("target_requirements") or {}
        targets = [target for target in go.get("targets") or [] if not requirements.get(target)]
        alternatives = [target for target in targets if target != avoid_target]
        if alternatives:
            targets = alternatives
        if not targets:
            return None
        visited = set(self.memory.get("visited_locations") or {})
        visited.update(self.observation.get("self", {}).get("visited_locations") or [])
        visible = {entity.get("id"): entity for entity in self.observation.get("visible_entities", [])}
        ranked = []
        capabilities = set(self.observation.get("self", {}).get("body", {}).get("capabilities") or [])
        for target in targets:
            entity = visible.get(target) or {}
            destination = entity.get("leads_to") or entity.get("destination")
            required_capabilities = set(entity.get("traversal_capabilities") or [])
            ranked.append((destination in visited if destination else True,
                           sum(item.get("action_id") == "go" and item.get("location_id") == destination
                               for item in recent) if destination else len(recent),
                           -len(required_capabilities & capabilities), target))
        target = min(ranked)[3]
        return self._validated_deterministic_action(
            go, "go", {"target": target},
            "Repeated inspection produced no new information; use an available route instead of looping.",
            "nonprogress-inspection-travel",
        )

    def _new_frontier_target(self) -> tuple[dict[str, Any], str] | None:
        if (not self.observation or not self.run or not self.run.get("goal", {}).get("revealed", True)
                or self.run.get("goal", {}).get("type") not in {
                    "treasures_returned", "actor_at_exit_location", "actor_outside_start_location",
                    "all_actors_at_exit_location", "entity_prepared"}):
            return None
        frontier = self.memory.get("new_frontier") or {}
        if frontier.get("observation_revision") != self.observation.get("observation_revision"):
            return None
        go = next((item for item in self.observation.get("actions", [])
                   if item.get("id") == "go" and item.get("availability") != "blocked"), None)
        if go is None:
            return None
        visible = {entity.get("id"): entity for entity in self.observation.get("visible_entities", [])}
        visited = set(self.memory.get("visited_locations") or {})
        for target in frontier.get("targets", []):
            entity = visible.get(target) or {}
            if (target not in (go.get("targets") or []) or (go.get("target_requirements") or {}).get(target)
                    or entity.get("kind") != "door" or not entity.get("open") or entity.get("locked")
                    or entity.get("required_work") or entity.get("leads_to") in visited):
                continue
            try:
                validate({"target": target}, go["arguments_schema"])
            except (SchemaError, ValidationError, KeyError):
                continue
            return go, target
        return None

    def _new_frontier_decision(self) -> Decision | None:
        frontier = self._new_frontier_target()
        if frontier is None:
            return None
        go, target = frontier
        return self._validated_deterministic_action(
            go, "go", {"target": target}, "Explore the newly opened observed passage.",
            "newly-opened-frontier")

    def _unexplored_route_decision(self) -> Decision | None:
        if not self.observation:
            return None
        go = next((action for action in self.observation.get("actions", [])
                   if action.get("id") == "go" and action.get("availability") != "blocked"), None)
        if go is None:
            return None
        location = self.observation["self"]["location_id"]
        known = dict(self.memory.get("known_entities") or {})
        for entity in self.observation.get("visible_entities", []):
            known[entity["id"]] = {**entity, "last_seen_location": location}
        graph: dict[str, set[str]] = {}
        unexplored_doors = {}
        for entity_id, entity in known.items():
            origin = entity.get("last_seen_location")
            destination = entity.get("leads_to")
            if (entity.get("kind") != "door" or not origin or entity.get("locked")
                    or entity.get("open") is False or entity.get("required_work")):
                continue
            graph.setdefault(origin, set())
            if not destination:
                if entity.get("open") and not entity.get("locked"):
                    unexplored_doors[entity_id] = origin
                continue
            graph.setdefault(origin, set()).add(destination)
            graph.setdefault(destination, set()).add(origin)
        visited = set(self.memory.get("visited_locations") or {})
        visited.update(self.observation["self"].get("visited_locations") or [])
        distances = {destination: 0 for destination in graph if destination not in visited | {location}}
        distances.update({origin: 0 for origin in unexplored_doors.values()})
        pending = list(distances)
        for destination in pending:
            for adjacent in graph[destination]:
                if adjacent not in distances:
                    distances[adjacent] = distances[destination] + 1
                    pending.append(adjacent)
        candidates = []
        for target in go.get("targets") or []:
            if (go.get("target_requirements") or {}).get(target):
                continue
            if unexplored_doors.get(target) == location:
                candidates.append((-1, target))
                continue
            destination = (known.get(target) or {}).get("leads_to")
            if destination in distances and distances[destination] < distances.get(location, float("inf")):
                candidates.append((distances[destination], target))
        if not candidates:
            return None
        return self._validated_deterministic_action(
            go, "go", {"target": min(candidates)[1]},
            "Follow personally observed routes toward an unvisited location or an untried open doorway.",
            "unexplored-route",
        )

    def _observed_route_target(self, destination: str | None) -> str | None:
        if not self.observation or not destination:
            return None
        location = self.observation["self"]["location_id"]
        go = next((item for item in self.observation.get("actions", [])
                   if item["id"] == "go" and item.get("availability") != "blocked"), None)
        if go is None or location == destination:
            return None
        known = dict(self.memory.get("known_entities") or {})
        for entity in self.observation.get("visible_entities", []):
            previous = known.get(entity["id"]) or {}
            known[entity["id"]] = {**previous, **entity, "last_seen_location": location}
        graph: dict[str, set[str]] = {}
        for entity in known.values():
            origin, endpoint = entity.get("last_seen_location"), entity.get("leads_to")
            if (entity.get("kind") != "door" or not origin or not endpoint
                    or entity.get("locked") or entity.get("open") is False or entity.get("required_work")):
                continue
            graph.setdefault(origin, set()).add(endpoint)
            graph.setdefault(endpoint, set()).add(origin)
        distances = {destination: 0}
        pending = [destination]
        for endpoint in pending:
            for adjacent in graph.get(endpoint, set()):
                if adjacent not in distances:
                    distances[adjacent] = distances[endpoint] + 1
                    pending.append(adjacent)
        candidates = [
            (distances[known[target]["leads_to"]], target)
            for target in go.get("targets") or []
            if target in known and not (go.get("target_requirements") or {}).get(target)
            and known[target].get("leads_to") in distances
            and distances[known[target]["leads_to"]] < distances.get(location, float("inf"))
        ]
        if not candidates:
            return None
        return min(candidates)[1]

    def _observed_route_decision(self, destination: str | None, reason: str, source: str) -> Decision | None:
        target = self._observed_route_target(destination)
        if target is None:
            return None
        go = next(item for item in self.observation["actions"]
                  if item["id"] == "go" and item.get("availability") != "blocked")
        return self._validated_deterministic_action(
            go, "go", {"target": target}, reason, source)

    def _remembered_route_decision(self, destination: str, reason: str) -> Decision | None:
        if not self.observation or not self.memory or not self.run:
            return None
        origin = self.observation["self"].get("location_id")
        actions = {item["id"]: item for item in self.observation.get("actions", [])}
        edges: list[dict[str, Any]] = list(
            (self.memory.get("route_memory") or {}).get("edges", {}).values()
        )
        for route_id, entity in (self.memory.get("known_entities") or {}).items():
            endpoint = entity.get("leads_to")
            start = entity.get("last_seen_location")
            if entity.get("kind") == "door" and start and endpoint:
                edges.extend([
                    {"origin": start, "destination": endpoint, "action_id": "go",
                     "arguments": {"target": route_id}, "route_id": route_id},
                    {"origin": endpoint, "destination": start, "action_id": "go",
                     "arguments": {"target": route_id}, "route_id": route_id},
                ])
        graph: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for edge in edges:
            start, endpoint = edge.get("origin"), edge.get("destination")
            if not isinstance(start, str) or not isinstance(endpoint, str):
                continue
            graph.setdefault(start, []).append((endpoint, edge))
            if edge.get("action_id") == "go":
                graph.setdefault(endpoint, []).append((start, {
                    **edge, "origin": endpoint, "destination": start,
                }))
        queue = [(origin, [])]
        visited = {origin}
        path: list[dict[str, Any]] | None = None
        while queue:
            location, candidate = queue.pop(0)
            if location == destination:
                path = candidate
                break
            for adjacent, edge in graph.get(location, []):
                if adjacent not in visited:
                    visited.add(adjacent)
                    queue.append((adjacent, [*candidate, edge]))
        if not path:
            return None
        edge = path[0]
        if edge.get("origin") != origin:
            return None
        action_id = edge.get("action_id")
        descriptor = actions.get(action_id)
        arguments = edge.get("arguments") or {}
        if descriptor is None or descriptor.get("availability") == "blocked":
            return None
        try:
            validate(arguments, descriptor["arguments_schema"])
        except (SchemaError, ValidationError, KeyError):
            return None
        target = arguments.get("target")
        if target and (descriptor.get("target_requirements") or {}).get(target):
            return None
        return self._validated_deterministic_action(
            descriptor, action_id, arguments,
            f"{reason} Next remembered transition: {origin} to {edge['destination']}.",
            "remembered-return-route",
        )

    def _scenario_route_decision(self, scenario: Scenario, destination: str | None,
                                  reason: str, source: str, carried_units: int = 0) -> Decision | None:
        if not destination or not self.observation:
            return None
        location = self.observation["self"]["location_id"]
        if location == destination:
            return None
        go = next((item for item in self.observation.get("actions", [])
                   if item["id"] == "go" and item.get("availability") != "blocked"), None)
        if go is None:
            return None
        graph: dict[str, set[str]] = {}
        for entity in scenario.entities.values():
            if entity.kind != "door" or not entity.location or not entity.destination:
                continue
            rule = scenario.voyage.passage_rules.get(
                next((entity_id for entity_id, candidate in scenario.entities.items()
                      if candidate is entity), "")
            ) if scenario.voyage else None
            if carried_units and rule and rule.max_item_units is not None \
                    and carried_units > rule.max_item_units:
                continue
            graph.setdefault(entity.location, set()).add(entity.destination)
            graph.setdefault(entity.destination, set()).add(entity.location)
        distances = {destination: 0}
        pending = [destination]
        for current in pending:
            for adjacent in graph.get(current, set()):
                if adjacent not in distances:
                    distances[adjacent] = distances[current] + 1
                    pending.append(adjacent)
        current_distance = distances.get(location, float("inf"))
        candidates = []
        for target in go.get("targets") or []:
            if (go.get("target_requirements") or {}).get(target):
                continue
            door = scenario.entities.get(target)
            if door is None or door.kind != "door":
                continue
            target_rule = scenario.voyage.passage_rules.get(target) if scenario.voyage else None
            if carried_units and target_rule and target_rule.max_item_units is not None \
                    and carried_units > target_rule.max_item_units:
                continue
            endpoints = {door.location, door.destination} - {None, location}
            for endpoint in endpoints:
                if distances.get(endpoint, float("inf")) < current_distance:
                    candidates.append((distances[endpoint], target))
        if not candidates:
            return None
        return self._validated_deterministic_action(
            go, "go", {"target": min(candidates)[1]}, reason, source)

    def _lock_prerequisite_decision(self, *, include_unlocked: bool = True) -> Decision | None:
        if (not self.run or not self.observation or not self.events
                or self.run.get("goal", {}).get("type") not in {"treasures_returned", "entity_prepared"}
                or not self.run.get("goal", {}).get("revealed", True)):
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        location = self.observation["self"]["location_id"]
        actions = {item["id"]: item for item in self.observation.get("actions", [])}
        visible = {item["id"]: item for item in self.observation.get("visible_entities", [])}
        def mark_retrieval(decision: Decision | None) -> Decision | None:
            if decision is None or decision.action_id != "go":
                return decision
            target = decision.arguments.get("target")
            exit_entity = visible.get(target) or (
                self.memory.get("known_entities") or {}).get(target) or {}
            if exit_entity.get("leads_to"):
                self.memory.setdefault("dependency_planner", {})["retrieval_route"] = {
                    "action_number": self.run["actions"] + 1,
                    "arguments": copy.deepcopy(decision.arguments),
                    "next_location": exit_entity["leads_to"],
                }
            return decision
        known = {**(self.memory.get("known_entities") or {}),
                 **{key: {**value, "last_seen_location": location} for key, value in visible.items()}}
        for entity_id, observed in list(known.items()):
            definition = scenario.entities.get(entity_id)
            if definition is not None:
                known[entity_id] = {
                    **observed,
                    "kind": definition.kind,
                    "locked": observed.get(
                        "locked", False if observed.get("open") is True else definition.locked),
                    "key_id": definition.key_id,
                }
        for entity_id, observed in list(known.items()):
            definition = scenario.entities.get(entity_id)
            if definition is not None and definition.kind == "lock":
                parent = known.get(definition.location) or {}
                if parent.get("open") is True:
                    known[entity_id] = {**observed, "locked": False}
        inventory = {item["id"]: item for item in self.observation["self"].get("inventory", [])}
        configured_keys = set()
        for entity in scenario.entities.values():
            if entity.key_id:
                configured_keys.add(entity.key_id)
            if entity.lock_id and scenario.entities.get(entity.lock_id):
                configured_keys.add(scenario.entities[entity.lock_id].key_id)
        keys = {
            key: entity for key, entity in {**known, **inventory}.items()
            if entity.get("kind", "item") == "item"
            and (key in configured_keys
                 or "key" in (entity.get("name", "") + " " + key.replace("-", " ")).lower().split())
        }
        unlock = actions.get("unlock")
        for target in (unlock or {}).get("targets") or []:
            if unlock.get("availability") == "blocked":
                break
            target_definition = scenario.entities.get(target)
            lock_definition = (
                scenario.entities.get(target_definition.lock_id)
                if target_definition and target_definition.lock_id else target_definition)
            matching = ({target_definition.key_id if target_definition else None,
                         lock_definition.key_id if lock_definition else None} - {None})
            candidates = set(keys) & set(inventory) & matching if matching else set(keys) & set(inventory)
            for key in sorted(candidates):
                candidate = Decision(action_id="unlock", arguments={"target": target, "item": key},
                                     justification="Try an observed carried key on the visible lock.",
                                     expected_outcome="Resolve the observed locked passage or container.")
                if not self._repeats_confirmed_no_change(candidate):
                    decision = self._validated_deterministic_action(
                        unlock, "unlock", candidate.arguments, candidate.justification, "lock-prerequisite-unlock")
                    if decision is not None:
                        return decision
        inspect = actions.get("look")
        if inspect is not None and inspect.get("availability") != "blocked":
            target = next((key for key, entity in visible.items()
                           if entity.get("kind") in {"door", "container"} and entity.get("open") is False
                           and key in set(inspect.get("targets") or [])
                           and (entity.get("kind") == "container" and (
                                   entity.get("locked") is True
                                   or bool(getattr(scenario.entities.get(key), "lock_id", None))
                                   or bool(getattr(scenario.entities.get(key), "key_id", None)))
                                or "locked" not in entity and key in set((unlock or {}).get("targets") or []))
                           and not self._repeats_confirmed_no_change(Decision(
                               action_id="look", arguments={"target": key},
                               justification="Inspect the barrier.", expected_outcome="Identify its lock."))), None)
            if target:
                return self._validated_deterministic_action(
                    inspect, "look", {"target": target}, "Inspect the closed barrier before planning its prerequisites.",
                    "lock-prerequisite-inspect")
        locked = sorted(
            (entity for entity in known.values() if entity.get("locked") is True
             and entity.get("kind") in {"door", "container", "lock"}),
            key=lambda entity: (
                entity.get("kind") != "door",
                entity.get("last_seen_location") != location))
        for barrier in locked:
            barrier_definition = scenario.entities.get(barrier.get("id"))
            lock_definition = (
                scenario.entities.get(barrier_definition.lock_id)
                if barrier_definition and barrier_definition.lock_id else barrier_definition)
            matching = ({barrier_definition.key_id if barrier_definition else None,
                         lock_definition.key_id if lock_definition else None} - {None})
            for key, entity in sorted(keys.items()):
                if matching and key not in matching:
                    continue
                if key in inventory:
                    route = (self._scenario_route_decision(
                        scenario, barrier.get("last_seen_location"),
                        "Bring an observed key to the known locked passage or container.",
                        "lock-prerequisite-return")
                        or self._observed_route_decision(
                            barrier.get("last_seen_location"),
                            "Bring an observed key to the known locked passage or container.",
                            "lock-prerequisite-return"))
                elif key in set((actions.get("take") or {}).get("targets") or []):
                    take = actions["take"]
                    if take.get("availability") == "blocked":
                        drop = actions.get("drop")
                        route = None
                        if drop is not None and drop.get("availability") != "blocked":
                            known_jammed = {
                                entity_id for entity_id, entity in known.items()
                                if getattr(scenario.entities.get(entity_id), "jammed", False)
                                and entity.get("status") != "broken"
                            }
                            spent_tools = [
                                item_id for item_id, item in inventory.items()
                                if (item.get("damage") or known.get(item_id, {}).get("damage") or 0) > 0
                                and not known_jammed
                                and item_id in (drop.get("targets") or [])
                            ]
                            disposable = next(iter(spent_tools), None)
                            if disposable is not None:
                                route = self._validated_deterministic_action(
                                    drop, "drop", {"target": disposable},
                                    f"Free capacity for required access tool {key}.",
                                    "lock-prerequisite-capacity")
                    else:
                        route = self._validated_deterministic_action(
                            take, "take", {"target": key}, "Collect an observed key for the known lock.",
                            "lock-prerequisite-take")
                else:
                    route = (self._scenario_route_decision(
                        scenario, entity.get("last_seen_location"),
                        "Retrieve a previously observed key before retrying the locked route.",
                        "lock-prerequisite-fetch")
                        or self._observed_route_decision(
                            entity.get("last_seen_location"),
                            "Retrieve a previously observed key before retrying the locked route.",
                            "lock-prerequisite-fetch"))
                if route is not None:
                    return mark_retrieval(route)
        open_action = actions.get("open")
        if include_unlocked and open_action is not None and open_action.get("availability") != "blocked":
            target = next((key for key, entity in visible.items()
                           if entity.get("kind") in {"door", "container"} and entity.get("open") is False
                           and entity.get("status") != "broken"
                           and not getattr(scenario.entities.get(key), "jammed", False)
                           and entity.get("locked") is not True
                           and key in set(open_action.get("targets") or [])
                           and not (open_action.get("target_requirements") or {}).get(key)
                           and not entity.get("required_work")), None)
            if target:
                return self._validated_deterministic_action(
                    open_action, "open", {"target": target}, "Open the available unlocked passage or container.",
                    "lock-prerequisite-open")
        locked = sorted(
            (entity for entity in known.values() if entity.get("locked") is True
             and entity.get("kind") in {"door", "container", "lock"}),
            key=lambda entity: (
                entity.get("kind") != "door",
                entity.get("last_seen_location") != location))
        for barrier in locked:
            barrier_definition = scenario.entities.get(barrier.get("id"))
            lock_definition = (
                scenario.entities.get(barrier_definition.lock_id)
                if barrier_definition and barrier_definition.lock_id else barrier_definition)
            matching = ({barrier_definition.key_id if barrier_definition else None,
                         lock_definition.key_id if lock_definition else None} - {None})
            for key, entity in sorted(keys.items()):
                if matching and key not in matching:
                    continue
                if key in inventory:
                    route = (self._scenario_route_decision(
                        scenario, barrier.get("last_seen_location"),
                        "Bring an observed key to the known locked passage or container.",
                        "lock-prerequisite-return")
                        or self._observed_route_decision(
                            barrier.get("last_seen_location"),
                            "Bring an observed key to the known locked passage or container.",
                            "lock-prerequisite-return"))
                elif key in set((actions.get("take") or {}).get("targets") or []):
                    take = actions["take"]
                    route = (self._validated_deterministic_action(
                        take, "take", {"target": key}, "Collect an observed key for the known lock.",
                        "lock-prerequisite-take") if take.get("availability") != "blocked" else None)
                else:
                    route = (self._scenario_route_decision(
                        scenario, entity.get("last_seen_location"),
                        "Retrieve a previously observed key before retrying the locked route.",
                        "lock-prerequisite-fetch")
                        or self._observed_route_decision(
                            entity.get("last_seen_location"),
                            "Retrieve a previously observed key before retrying the locked route.",
                            "lock-prerequisite-fetch"))
                if route is not None:
                    return mark_retrieval(route)
        return None

    def _treasure_return_decision(self) -> Decision | None:
        if (not self.run or not self.events or not self.observation
                or self.run.get("goal", {}).get("type") != "treasures_returned"
                or not self.run.get("goal", {}).get("revealed", True)):
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        treasure_ids = set(
            scenario.voyage.treasures if scenario.voyage is not None else scenario.treasure_ids
        )
        if not treasure_ids:
            return None
        actions = {action["id"]: action for action in self.observation.get("actions", [])}
        inventory = {
            item.get("id"): item for item in self.observation.get("self", {}).get("inventory", [])
            if isinstance(item, dict) and item.get("id")
        }
        carried_treasures = treasure_ids & set(inventory)
        exit_location = scenario.exit_location
        location = self.observation.get("self", {}).get("location_id")
        if location == exit_location and carried_treasures:
            drop = actions.get("drop")
            if drop is not None and drop.get("availability") != "blocked":
                target = next((item for item in sorted(carried_treasures)
                               if item in set(drop.get("targets") or [])), None)
                decision = self._validated_deterministic_action(
                    drop, "drop", {"target": target} if target is not None else {},
                    "Drop a required treasure at its return location.",
                    "treasure-return-drop",
                )
                if decision is not None:
                    return decision
        visible_treasures = {
            entity.get("id") for entity in self.observation.get("visible_entities", [])
            if location != exit_location and entity.get("id") in treasure_ids - set(inventory)
            and entity.get("takable")
        }
        take = actions.get("take")
        if take is not None and take.get("availability") != "blocked" and visible_treasures:
            target = next((item for item in sorted(visible_treasures)
                           if item not in inventory and item in set(take.get("targets") or [])), None)
            decision = self._validated_deterministic_action(
                take, "take", {"target": target} if target is not None else {},
                "Take the visible required treasure.", "treasure-take")
            if decision is not None:
                return decision
        if visible_treasures and treasure_ids - set(inventory):
            drop = actions.get("drop")
            if drop is not None and drop.get("availability") != "blocked":
                completed = set(self.memory.get("completed_challenges") or [])
                supplies = {item for challenge in scenario.skill_challenges if challenge.id not in completed
                            for item in challenge.carried}
                target = next((item for item in sorted(inventory)
                               if item not in treasure_ids | supplies
                               and "key" not in (inventory[item].get("name", "") + " " + item.replace("-", " ")).lower().split()
                               and item in set(drop.get("targets") or [])), None)
                decision = self._validated_deterministic_action(
                    drop, "drop", {"target": target} if target is not None else {},
                    "Free carrying capacity for a visible required treasure.",
                    "treasure-capacity",
                )
                if decision is not None:
                    return decision
        if carried_treasures and location != exit_location:
            return self._observed_route_decision(
                exit_location, "Return carried treasures along observed traversable passages.",
                "treasure-return-route")
        return None

    def _voyage_objective_decision(self, *, supplies_only: bool = False) -> Decision | None:
        if not self.run or not self.events or not self.observation:
            return None
        scenario = Scenario.model_validate(read_json(self.events.directory / "scenario.json"))
        if scenario.voyage is None:
            return None
        actions = {action["id"]: action for action in self.observation.get("actions", [])}
        visible = {
            entity["id"]: entity for entity in self.observation.get("visible_entities", [])
            if isinstance(entity, dict) and entity.get("id")
        }
        inventory = {
            item.get("id") for item in self.observation.get("self", {}).get("inventory", [])
            if isinstance(item, dict) and item.get("id")
        }
        location = self.observation.get("self", {}).get("location_id")
        treasure_ids = set(scenario.voyage.treasures)
        treasure_complete = treasure_ids.issubset(inventory)
        voyage_progress = set(self.memory.get("completed_voyage_actions") or [])
        needs_crew_offer = (
            "recruit" not in voyage_progress and scenario.voyage.crew_offer not in inventory
        )
        needs_home_work = (
            "pull_nails" not in voyage_progress and "claw-mallet" in inventory
        )
        known_entities = self.memory.get("known_entities") or {}
        pending_lock_keys: set[str] = set()
        for item_id, observed in known_entities.items():
            definition = scenario.entities.get(item_id)
            if (observed.get("locked") is not True or definition is None
                    or definition.key_id is None or definition.key_id in inventory):
                continue
            key_id = definition.key_id
            pending_lock_keys.add(key_id)
        required_home_keys: set[str] = set()
        for key_id in pending_lock_keys:
            key = known_entities.get(key_id) or scenario.entities.get(key_id)
            key_location = (
                key.get("last_seen_location") or key.get("location")
                if isinstance(key, dict)
                else key.location if key is not None else None
            )
            if key_location is None and "pull_nails" in voyage_progress:
                producer = next((
                    recipe for recipe in scenario.recipes if key_id in recipe.outputs
                ), None)
                source = scenario.entities.get(next(iter(producer.arguments.values()))) \
                    if producer is not None else None
                key_location = source.location if source is not None else None
            if key_location == "harbor-home":
                required_home_keys.add(key_id)
        needs_nails_trip = (
            "feed_crabs" in voyage_progress
            and "build_cutter" not in voyage_progress
            and (known_entities.get("recovered-nails") or {}).get(
                "location") != "crescent-beach"
            and "recovered-nails" not in inventory
        )
        needs_resonance = (
            needs_crew_offer or needs_home_work or bool(required_home_keys)
            or needs_nails_trip
        )

        def retrieval_route(decision: Decision | None) -> Decision | None:
            if decision is None:
                return None
            target = decision.arguments.get("target")
            exit_entity = visible.get(target) or {}
            if exit_entity.get("leads_to"):
                self.memory["voyage_retrieval_route"] = {
                    "action_number": self.run["actions"] + 1,
                    "arguments": copy.deepcopy(decision.arguments),
                    "next_location": exit_entity["leads_to"],
                }
            return decision

        def can_stage_supply(item_id: str) -> bool:
            item = scenario.entities.get(item_id)
            if item is None or item.inventory_units <= 1:
                return True
            if "feed_crabs" not in voyage_progress:
                return False
            known = self.memory.get("known_entities") or {}
            graph: dict[str, set[str]] = {}
            for exit_id, exit_entity in scenario.entities.items():
                if exit_entity.kind != "door" or not exit_entity.location or not exit_entity.destination:
                    continue
                observed = known.get(exit_id) or (
                    visible.get(exit_id) if exit_id in visible else {}
                )
                if observed.get("open") is False or observed.get("locked") is True:
                    continue
                if observed == {} and (exit_entity.open is False or exit_entity.locked is True):
                    continue
                rule = scenario.voyage.passage_rules.get(exit_id)
                if rule and rule.max_item_units is not None \
                        and item.inventory_units > rule.max_item_units:
                    continue
                graph.setdefault(exit_entity.location, set()).add(exit_entity.destination)
                graph.setdefault(exit_entity.destination, set()).add(exit_entity.location)
            reachable = {location}
            pending = [location]
            for origin in pending:
                for destination in graph.get(origin, set()):
                    if destination not in reachable:
                        reachable.add(destination)
                        pending.append(destination)
            return return_site in reachable

        journal = scenario.voyage.teleport_item
        return_site = scenario.voyage.teleport_locations[1]
        if (location == return_site and journal in inventory and not treasure_complete
                and not needs_resonance):
            drop = actions.get("drop")
            if drop is not None and drop.get("availability") != "blocked" \
                    and not (drop.get("target_requirements") or {}).get(journal):
                return self._validated_deterministic_action(
                    drop, "drop", {"target": journal},
                    "Leave the resonant journal ashore before continuing the voyage.",
                    "voyage-drop-journal",
                )
        supply_ids = {
            journal, scenario.voyage.crew_offer,
            scenario.voyage.chart_id, scenario.voyage.flotation_id,
        }
        supply_ids.update(required_home_keys)
        supply_ids.update(site.tool_id for site in scenario.voyage.dig_sites.values())
        for recipe in scenario.recipes:
            supply_ids.update(recipe.carried)
            supply_ids.update(recipe.consumes)
            supply_ids.update(recipe.arguments.values())
            supply_ids.update(recipe.outputs)
        configured_keys = {
            definition.key_id for definition in scenario.entities.values()
            if definition.key_id is not None
        }
        supply_ids.difference_update(configured_keys - pending_lock_keys)
        supply_ids.update(pending_lock_keys)
        supply_ids.difference_update(treasure_ids)

        if not supplies_only:
            if "collect_fish" not in voyage_progress and "spade" in inventory:
                drop = actions.get("drop")
                if drop is not None and "spade" in (drop.get("targets") or []):
                    self.memory.setdefault("staged_voyage_supplies", {})["spade"] = location
                    return self._validated_deterministic_action(
                        drop, "drop", {"target": "spade"},
                        "Stage the bulky spade until the narrow fish route is complete.",
                        "voyage-stage-spade",
                    )
            if needs_resonance:
                known_offer = (self.memory.get("known_entities") or {}).get(
                    scenario.voyage.crew_offer) or {}
                destination = (
                    known_offer.get("last_seen_location") if needs_crew_offer
                    else "harbor-home" if needs_nails_trip
                    else next(iter(
                        (
                            (known_entities.get(key_id) or {}).get("last_seen_location")
                            or getattr(scenario.entities.get(key_id), "location", None)
                        )
                        for key_id in required_home_keys
                        if (known_entities.get(key_id) or {}).get("last_seen_location")
                        or getattr(scenario.entities.get(key_id), "location", None)
                    ), scenario.entities["rug-fastening"].location)
                )
                route = self._observed_route_decision(
                    destination,
                    "Return to the known home prerequisite needed for the voyage.",
                    "voyage-prerequisite-home",
                )
                if route is None and location != return_site:
                    route = self._observed_route_decision(
                        return_site,
                        "Return to the resonant beach so the journal can reach the known navigator supplies.",
                        "voyage-prerequisite-resonance",
                    )
                if route is not None:
                    return retrieval_route(route)
                if location == return_site and journal not in inventory:
                    take = actions.get("take")
                    if (take is not None and journal in (take.get("targets") or [])
                            and take.get("availability") != "blocked"):
                        return self._validated_deterministic_action(
                            take, "take", {"target": journal},
                            "Take the resonant journal to reach the pending home-side voyage work.",
                            "voyage-resonance-journal",
                        )
            elif ("pull_nails" in voyage_progress and journal in inventory
                  and location not in {
                      return_site, scenario.voyage.teleport_locations[0]}):
                route = self._scenario_route_decision(
                    scenario, scenario.voyage.teleport_locations[0],
                    "Return to the resonant roof route before continuing the voyage.",
                    "voyage-resonance-return",
                )
                if route is not None:
                    return retrieval_route(route)

            if "pull_nails" in voyage_progress and "collect_fish" not in voyage_progress:
                for item_id in ("cork-belt", "empty-jar"):
                    if item_id in inventory:
                        continue
                    known_item = (self.memory.get("known_entities") or {}).get(item_id) or {}
                    destination = known_item.get("last_seen_location")
                    if destination and destination != location:
                        route = self._observed_route_decision(
                            destination,
                            f"Retrieve the known {item_id} needed for the tidal fish route.",
                            "voyage-prerequisite-tidal-supply",
                        )
                        if route is not None:
                            return retrieval_route(route)

            if "collect_fish" not in voyage_progress and "empty-jar" in inventory:
                route = self._scenario_route_decision(
                    scenario, "rock-pools",
                    "Travel to the known fish pools with the empty jar.",
                    "voyage-prerequisite-fish",
                )
                if route is not None:
                    return retrieval_route(route)
            if "feed_crabs" not in voyage_progress and "fish-jar" in inventory:
                route = self._scenario_route_decision(
                    scenario, scenario.entities["crab-colony"].location,
                    "Carry the living fish to the crab crossing.",
                    "voyage-prerequisite-crabs",
                )
                if route is not None:
                    return retrieval_route(route)

            if {"feed_crabs", "recruit"}.issubset(voyage_progress) \
                    and "build_cutter" not in voyage_progress:
                anchor = known_entities.get("iron-anchor")
                anchor_ready = bool(anchor and (
                    anchor.get("location") == "crescent-beach"
                    or "iron-anchor" in inventory
                ))
                build_materials = {
                    "iron-anchor", "precut-planks", "sailcloth", "recovered-nails",
                }
                build_at_beach = set()
                for material in build_materials:
                    known_material = known_entities.get(material) or {}
                    if known_material.get("location") == "crescent-beach":
                        build_at_beach.add(material)
                if anchor_ready:
                    current_items = {
                        item.get("id"): item for item in self.observation["self"].get("inventory") or []
                    }
                    max_units = max((
                        current_items[item_id].get("inventory_units") or
                        (known_entities.get(item_id) or {}).get("inventory_units") or 1
                        for item_id in inventory if item_id in build_materials | {"spade"}
                    ), default=0)
                    if location == "crescent-beach":
                        to_stage = next((
                            item_id for item_id in (
                                "iron-anchor", "sailcloth", "precut-planks",
                                "recovered-nails", "spade",
                            )
                            if item_id in inventory
                            and item_id in (actions.get("drop", {}).get("targets") or [])
                        ), None)
                        if to_stage:
                            self.memory.setdefault("staged_voyage_supplies", {})[
                                to_stage] = "crescent-beach"
                            return self._validated_deterministic_action(
                                actions["drop"], "drop", {"target": to_stage},
                                f"Stage {to_stage} at the cutter build site.",
                                f"voyage-build-stage:{to_stage}",
                            )
                    elif inventory & (build_materials | {"spade"}):
                        teleport = actions.get("teleport")
                        if (journal in inventory and location == scenario.voyage.teleport_locations[0]
                                and teleport is not None and teleport.get("availability") != "blocked"):
                            return self._validated_deterministic_action(
                                teleport, "teleport", {"word": scenario.voyage.teleport_word},
                                "Return carried cutter materials to the resonant beach.",
                                "voyage-build-materials-teleport",
                            )
                        route = self._scenario_route_decision(
                            scenario, "crescent-beach",
                            "Carry staged cutter materials to the beach.",
                            "voyage-build-materials-route",
                            carried_units=max_units,
                        )
                        if route is not None:
                            return retrieval_route(route)
                    missing = [material for material in (
                        "precut-planks", "sailcloth", "recovered-nails",
                    ) if material not in build_at_beach]
                    if missing:
                        material = missing[0]
                        known_material = known_entities.get(material) or {}
                        source = known_material.get("last_seen_location") \
                            or known_material.get("location")
                        if material == "recovered-nails" and source == "harbor-home":
                            journal_take = actions.get("take")
                            if (location == "crescent-beach" and journal not in inventory
                                    and journal_take is not None
                                    and journal in (journal_take.get("targets") or [])):
                                return self._validated_deterministic_action(
                                    journal_take, "take", {"target": journal},
                                    "Take the journal to retrieve the recovered cutter nails at home.",
                                    "voyage-build-nails-journal",
                                )
                            teleport = actions.get("teleport")
                            if (journal in inventory and location == "crescent-beach"
                                    and teleport is not None
                                    and teleport.get("availability") != "blocked"):
                                return self._validated_deterministic_action(
                                    teleport, "teleport", {"word": scenario.voyage.teleport_word},
                                    "Travel home for the recovered cutter nails.",
                                    "voyage-build-nails-teleport",
                                )
                        if source:
                            take = actions.get("take")
                            if (location == source and take is not None
                                    and material in (take.get("targets") or [])):
                                if take.get("availability") != "blocked":
                                    return self._validated_deterministic_action(
                                        take, "take", {"target": material},
                                        f"Collect {material} for the cutter build.",
                                        f"voyage-build-material:{material}",
                                    )
                            route = self._scenario_route_decision(
                                scenario, source,
                                f"Travel to the remembered {material} at {source}.",
                                f"voyage-build-material-route:{material}",
                                carried_units=scenario.entities[material].inventory_units
                                if material in scenario.entities else 0,
                            )
                            if route is not None:
                                return retrieval_route(route)
                if not anchor_ready:
                    dig = actions.get("dig")
                    wait = actions.get("wait_tide")
                    if (location == "tidal-lagoon" and "spade" in inventory):
                        if dig is not None and dig.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                dig, "dig", {"target": "anchor-bank", "item": "spade"},
                                "The spade is at the anchor bank; excavate it now.",
                                "voyage-anchor-dig",
                            )
                        if (wait is not None and wait.get("availability") != "blocked"
                                and dig is not None
                                and "low tide" in str(dig.get("reason") or "").lower()):
                            return self._validated_deterministic_action(
                                wait, "wait_tide", {},
                                "Wait safely for low tide before excavating the anchor.",
                                "voyage-anchor-tide",
                            )
                    spade = known_entities.get("spade") or {}
                    if "spade" not in inventory:
                        units = sum((item.get("inventory_units") or 1)
                                    for item in self.observation["self"].get("inventory") or [])
                        disposable = next((
                            item_id for item_id in (
                                "iron-key", "storm-lantern", "cork-belt", "empty-jar",
                            )
                            if item_id in inventory and item_id in (actions.get("drop", {}).get("targets") or [])
                        ), None)
                        if units + 2 > 8 and disposable and actions.get("drop", {}).get(
                                "availability") != "blocked":
                            return self._validated_deterministic_action(
                                actions["drop"], "drop", {"target": disposable},
                                f"Make room for the staged spade; {disposable} is not needed for this route.",
                                "voyage-anchor-capacity",
                            )
                        take = actions.get("take")
                        if (location == spade.get("last_seen_location")
                                and take is not None and take.get("availability") != "blocked"
                                and "spade" in (take.get("targets") or [])):
                            return self._validated_deterministic_action(
                                take, "take", {"target": "spade"},
                                "Take the staged spade at its remembered location.",
                                "voyage-anchor-spade-take",
                            )
                        route = self._scenario_route_decision(
                            scenario, spade.get("last_seen_location"),
                            "Retrieve the staged spade to excavate the cutter anchor.",
                            "voyage-anchor-spade",
                            carried_units=2,
                        )
                        if route is not None:
                            return retrieval_route(route)
                    route = self._scenario_route_decision(
                        scenario, "tidal-lagoon",
                        "Take the spade to the tidal anchor bank.",
                        "voyage-anchor-route",
                        carried_units=2,
                    )
                    if route is not None:
                        return retrieval_route(route)

            if treasure_complete:
                last_sail_destination = self.memory.get("last_sail_destination")
                chart_id = scenario.voyage.chart_id
                if chart_id not in inventory:
                    known_chart = known_entities.get(chart_id) or {}
                    chart_location = known_chart.get(
                        "last_seen_location") or known_chart.get("location")
                    take = actions.get("take")
                    if (location == chart_location and take is not None
                            and chart_id in (take.get("targets") or [])):
                        if take.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                take, "take", {"target": chart_id},
                                "Retrieve the bearing chart required for the return voyage.",
                                "voyage-return-chart-take",
                            )
                        drop = actions.get("drop")
                        disposable = next((
                            item_id for item_id in (
                                "spade", "kite-bird", "cork-belt", "claw-mallet",
                            )
                            if item_id in inventory
                            and item_id in (drop.get("targets") or [])
                        ), None) if drop else None
                        if disposable and drop.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                drop, "drop", {"target": disposable},
                                f"Stage {disposable} to recover the chart needed for the return sail.",
                                "voyage-return-chart-capacity",
                            )
                    if chart_location:
                        route = self._scenario_route_decision(
                            scenario, chart_location,
                            "Retrieve the bearing chart required to sail home.",
                            "voyage-return-chart-route",
                            carried_units=1,
                        )
                        if route is not None:
                            return retrieval_route(route)
                if location not in {"far-shore", "cutter-deck", "crescent-beach"}:
                    remembered = self._remembered_route_decision(
                        "cutter-deck", "Follow the personally observed route back to the cutter.")
                    if remembered is not None:
                        return remembered
                if location == "far-shore":
                    route = self._scenario_route_decision(
                        scenario, "cutter-deck",
                        "Board the cutter with both recovered treasures.",
                        "voyage-return-board",
                    )
                    if route is not None:
                        return retrieval_route(route)
                elif location == "cutter-deck":
                    if last_sail_destination == "far-shore":
                        sail = actions.get("sail")
                        wait = actions.get("wait_tide")
                        if sail is not None and sail.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                sail, "sail", {},
                                "Sail home with both recovered treasures.",
                                "voyage-return-sail",
                            )
                        if (wait is not None and wait.get("availability") != "blocked"
                                and "high tide" in str(sail.get("reason") or "").lower()):
                            return self._validated_deterministic_action(
                                wait, "wait_tide", {},
                                "Wait safely for high tide before sailing home.",
                                "voyage-return-tide",
                            )
                    else:
                        route = self._scenario_route_decision(
                            scenario, "crescent-beach",
                            "Leave the cutter at the home beach with both treasures.",
                            "voyage-return-disembark",
                        )
                        if route is not None:
                            return retrieval_route(route)
                elif location == "crescent-beach":
                    if journal not in inventory:
                        take = actions.get("take")
                        if take is not None and journal in (take.get("targets") or []):
                            if take.get("availability") == "blocked":
                                drop = actions.get("drop")
                                disposable = next((
                                    item_id for item_id in (
                                        "spade", "cork-belt", "claw-mallet",
                                        "bearing-chart", "kite-bird",
                                    )
                                    if item_id in inventory
                                    and item_id in (drop.get("targets") or [])
                                ), None) if drop else None
                                if disposable and drop.get("availability") != "blocked":
                                    return self._validated_deterministic_action(
                                        drop, "drop", {"target": disposable},
                                        f"Stage {disposable} to carry the resonant journal home.",
                                        "voyage-return-capacity",
                                    )
                            else:
                                return self._validated_deterministic_action(
                                    take, "take", {"target": journal},
                                    "Take the journal for the final teleport home.",
                                    "voyage-return-journal",
                                )
                    teleport = actions.get("teleport")
                    if (journal in inventory and teleport is not None
                            and teleport.get("availability") != "blocked"):
                        return self._validated_deterministic_action(
                            teleport, "teleport", {"word": scenario.voyage.teleport_word},
                            "Teleport from the beach to the roof terrace for the final return.",
                            "voyage-return-teleport",
                        )
                else:
                    route = self._scenario_route_decision(
                        scenario, scenario.exit_location,
                        "Return both carried treasures to the harbor home.",
                        "voyage-return-home",
                    )
                    if route is not None:
                        return retrieval_route(route)
            far_shore_reached = (
                "far-shore" in (self.memory.get("visited_locations") or {})
                or self.memory.get("last_sail_destination") == "far-shore"
            )
            if "build_cutter" in voyage_progress and not far_shore_reached:
                far_kit = {"spade", "bearing-chart", "kite-bird", "seed-lure"}
                if far_kit.issubset(inventory):
                    if location == "cutter-deck":
                        sail = actions.get("sail")
                        wait = actions.get("wait_tide")
                        if sail is not None and sail.get("availability") != "blocked":
                            return self._validated_deterministic_action(
                                sail, "sail", {},
                                "The cutter and far-island kit are ready; sail to the far shore.",
                                "voyage-sail-out",
                            )
                        if (wait is not None and wait.get("availability") != "blocked"
                                and "high tide" in str(sail.get("reason") or "").lower()):
                            return self._validated_deterministic_action(
                                wait, "wait_tide", {},
                                "Wait safely for high tide before sailing to the far shore.",
                                "voyage-sail-out-tide",
                            )
                    if location != "cutter-deck":
                        route = self._scenario_route_decision(
                            scenario, "cutter-deck",
                            "Board the completed cutter with the far-island kit.",
                            "voyage-board-cutter",
                        )
                        if route is not None:
                            return retrieval_route(route)
                else:
                    drop = actions.get("drop")
                    obsolete = next((
                        item_id for item_id in ("storm-lantern", "claw-mallet", "cork-belt", "iron-key")
                        if item_id in inventory and item_id in (drop.get("targets") or [])
                    ), None) if drop else None
                    needed_units = sum(
                        (scenario.entities[item_id].inventory_units
                         if item_id in scenario.entities else 1)
                        for item_id in far_kit - inventory
                    )
                    used_units = sum(
                        item.get("inventory_units") or 1
                        for item in self.observation["self"].get("inventory") or []
                    )
                    if (obsolete and used_units + needed_units > 8
                            and drop.get("availability") != "blocked"):
                        return self._validated_deterministic_action(
                            drop, "drop", {"target": obsolete},
                            f"Stage {obsolete}; it is no longer needed for the far-island kit.",
                            "voyage-far-kit-capacity",
                        )
                    missing = next(iter(far_kit - inventory))
                    known_item = known_entities.get(missing) or {}
                    source = known_item.get("last_seen_location") or known_item.get("location")
                    take = actions.get("take")
                    if (location == source and take is not None
                            and take.get("availability") != "blocked"
                            and missing in (take.get("targets") or [])):
                        return self._validated_deterministic_action(
                            take, "take", {"target": missing},
                            f"Collect {missing} for the far-island kit.",
                            f"voyage-far-kit-take:{missing}",
                        )
                    route = self._scenario_route_decision(
                        scenario, source,
                        f"Retrieve {missing} for the far-island kit.",
                        f"voyage-far-kit-route:{missing}",
                    )
                    if route is not None:
                        return retrieval_route(route)

            recipe_ids = set(scenario.recipe_actions)
            pace_sites = [
                (target, site)
                for target, site in scenario.voyage.dig_sites.items()
                if site.paces is not None and target in visible
            ]
            if pace_sites:
                chart = known_entities.get(scenario.voyage.chart_id) or {}
                read = actions.get("read")
                if (not chart.get("text") and read is not None
                        and read.get("availability") != "blocked"
                        and scenario.voyage.chart_id in (read.get("targets") or [])):
                    return self._validated_deterministic_action(
                        read, "read", {"target": scenario.voyage.chart_id},
                        "Read the bearing chart to learn the pace count before digging.",
                        "voyage-bearing-chart",
                    )
            objective_actions = [
                "teleport", "light_lantern", "pull_nails", "recruit", "collect_fish",
                "feed_crabs", "build_cutter", "fly_bird", "pace", "dig", "sail",
            ]
            for action_id in objective_actions:
                if (action_id == "sail" and "sail_out" in voyage_progress
                        and ("far-shore" in (self.memory.get("visited_locations") or {})
                             or self.memory.get("last_sail_destination") == "far-shore")):
                    continue
                if (action_id == "teleport" and location == return_site
                        and not treasure_complete and not needs_resonance):
                    continue
                action = actions.get(action_id)
                if action is None or action.get("availability") == "blocked":
                    continue
                arguments = None
                if action_id == "pace":
                    known_chart = (self.memory.get("known_entities") or {}).get(
                        scenario.voyage.chart_id) or {}
                    if scenario.voyage.chart_id not in inventory or not known_chart.get("text"):
                        continue
                    site_id = next((target for target, site in scenario.voyage.dig_sites.items()
                                    if site.paces is not None and target in visible), None)
                    if (site_id in (self.memory.get("paced_dig_sites") or {})
                            or site_id is None):
                        continue
                    if site_id:
                        arguments = {
                            "target": site_id,
                            "count": scenario.voyage.dig_sites[site_id].paces,
                        }
                elif action_id in recipe_ids:
                    arguments = next((
                        candidate.arguments for candidate in scenario.recipes
                        if candidate.action_id == action_id
                        and all(candidate.arguments[key] in action.get("arguments_schema", {})
                                .get("properties", {}).get(key, {}).get("enum", [])
                                for key in candidate.arguments)
                    ), None)
                if arguments is None:
                    properties = action.get("arguments_schema", {}).get("properties") or {}
                    options = [property_.get("enum") for property_ in properties.values()]
                    if any(not isinstance(values, list) or not values for values in options):
                        if properties:
                            continue
                        options = []
                    for values in product(*options) if options else [()]:
                        candidate = dict(zip(properties, values))
                        try:
                            validate(candidate, action["arguments_schema"])
                        except (SchemaError, ValidationError, KeyError):
                            continue
                        arguments = candidate
                        break
                if arguments is None:
                    continue
                candidate = Decision(
                    action_id=action_id, arguments=arguments,
                    justification=f"Complete the available voyage objective action {action_id}.",
                    expected_outcome="Advance the voyage prerequisite.",
                )
                if action_id == "pace" and self._repeats_confirmed_no_change(candidate):
                    continue
                decision = self._validated_deterministic_action(
                    action, action_id, arguments,
                    f"Complete the available voyage objective action {action_id}.",
                    f"voyage-objective:{action_id}",
                )
                if decision is not None:
                    return decision

            for action_id, required in [
                ("teleport", [journal]),
                ("recruit", [scenario.voyage.crew_offer]),
                ("pace", [scenario.voyage.chart_id]),
                *[
                    (recipe.action_id, list(dict.fromkeys([
                        *recipe.carried,
                        *recipe.arguments.values(),
                    ])))
                    for recipe in scenario.recipes
                ],
                *[
                    ("dig", [site.tool_id])
                    for site in scenario.voyage.dig_sites.values()
                ],
            ]:
                action = actions.get(action_id)
                if action is None or action.get("availability") != "blocked":
                    continue
                for item_id in required:
                    item = scenario.entities.get(item_id)
                    if item_id in inventory:
                        continue
                    if item is not None and item.takable:
                        known_item = (self.memory.get("known_entities") or {}).get(item_id) or {}
                        destination = known_item.get("last_seen_location")
                        if destination and destination != location:
                            route = self._observed_route_decision(
                                destination,
                                f"Retrieve the known {item_id} required for {action_id}.",
                                f"voyage-prerequisite-return:{action_id}",
                            )
                            if route is not None:
                                return retrieval_route(route)

                    source_location = None
                    if item is not None:
                        source_location = item.location
                        parent = scenario.entities.get(source_location)
                        if parent is not None and parent.location:
                            source_location = parent.location
                    producer = next((
                        candidate for candidate in scenario.recipes if item_id in candidate.outputs
                    ), None)
                    if producer is not None:
                        for source_id in [*producer.arguments.values(), *producer.carried]:
                            source = scenario.entities.get(source_id)
                            if source is not None and source.location:
                                source_location = source.location
                                break
                    if source_location and source_location != location:
                        route = self._scenario_route_decision(
                            scenario, source_location,
                            f"Travel toward the known source for {item_id}, required by {action_id}.",
                            f"voyage-prerequisite-source:{action_id}",
                        )
                        if route is not None:
                            return route

        take = actions.get("take")
        if take is not None and take.get("availability") == "blocked":
            required_visible = next((
                item_id for item_id in visible
                if item_id in supply_ids and item_id not in inventory
                and visible[item_id].get("takable")
                and item_id in (take.get("targets") or [])
            ), None)
            pending_keys = {
                definition.key_id
                for item_id, observed in known_entities.items()
                if observed.get("locked") is True
                and (definition := scenario.entities.get(item_id)) is not None
                and definition.key_id is not None
            }
            drop = actions.get("drop")
            disposable_key = next((
                item_id for item_id in inventory
                if item_id not in pending_keys
                and "key" in item_id.lower().replace("_", "-").split("-")
                and item_id in ((drop or {}).get("targets") or [])
            ), None)
            disposable_supply = disposable_key or next((
                item_id for item_id in (
                    "sailcloth", "resonant-journal", "storm-lantern",
                )
                if item_id in inventory and item_id != required_visible
                and item_id in ((drop or {}).get("targets") or [])
            ), None)
            if (required_visible and disposable_supply and drop is not None
                    and drop.get("availability") != "blocked"):
                staged = self.memory.setdefault("staged_voyage_supplies", {})
                staged[disposable_supply] = location
                return self._validated_deterministic_action(
                    drop, "drop", {"target": disposable_supply},
                    f"Stage {disposable_supply} here to carry {required_visible}.",
                    f"voyage-capacity:{required_visible}",
                )
        if take is None or take.get("availability") == "blocked":
            return None if supplies_only else self._unexplored_route_decision()
        requirements = take.get("target_requirements") or {}
        target = next((
            item_id for item_id in visible
            if item_id in supply_ids and item_id not in inventory
            and item_id not in self.memory.get("staged_voyage_supplies", {})
            and not (item_id == journal and location == return_site
                     and not treasure_complete and not needs_resonance)
            and can_stage_supply(item_id)
            and visible[item_id].get("takable")
            and item_id in (take.get("targets") or [])
            and not requirements.get(item_id)
        ), None)
        if target is None:
            if supplies_only:
                return None
            route = self._unexplored_route_decision()
            if route is not None:
                return route
            wait = actions.get("wait_tide")
            go = actions.get("go")
            tide_blocked = any(
                "tide" in reason.lower() or "flooded" in reason.lower()
                for reason in (go.get("target_requirements") or {}).values()
                if isinstance(reason, str)
            ) if go else False
            tide_blocked = tide_blocked or any(
                action.get("availability") == "blocked"
                and any(word in str(action.get("reason") or "").lower()
                        for word in ("high tide", "low tide"))
                for action_id in ("dig", "sail")
                if (action := actions.get(action_id)) is not None
            )
            if tide_blocked and wait is not None and wait.get("availability") != "blocked":
                return self._validated_deterministic_action(
                    wait, "wait_tide", {},
                    "Wait safely for the tide so the remaining voyage route or work becomes available.",
                    "voyage-tide-wait",
                )
            return None
        return self._validated_deterministic_action(
            take, "take", {"target": target},
            f"Take the visible {target} required for the voyage.",
            f"voyage-supply:{target}",
        )

    @staticmethod
    def _scenario_distances_to(scenario: Scenario, destination: str) -> dict[str, int]:
        graph: dict[str, set[str]] = {}
        for entity in scenario.entities.values():
            if entity.kind != "door" or not entity.location or not entity.destination:
                continue
            graph.setdefault(entity.location, set()).add(entity.destination)
            graph.setdefault(entity.destination, set()).add(entity.location)
        distances = {destination: 0}
        pending = [destination]
        while pending:
            current = pending.pop(0)
            for adjacent in graph.get(current, set()):
                if adjacent not in distances:
                    distances[adjacent] = distances[current] + 1
                    pending.append(adjacent)
        return distances

    def _validated_deterministic_action(self, descriptor: dict[str, Any], action_id: str,
                                        arguments: dict[str, Any], justification: str,
                                        source: str) -> Decision | None:
        try:
            validate(arguments, descriptor["arguments_schema"])
        except (SchemaError, ValidationError, KeyError):
            return None
        step = VillagePlanStep(
            step_id=f"{source}:{arguments.get('target', action_id)}", intent=(
                "travel" if action_id == "go" else "deliver" if action_id == "drop" else "acquire"),
            action_id=action_id, arguments=arguments, status="active",
            prerequisites=[justification],
        )
        if not getattr(self, "_planning_guidance_only", False):
            self.memory["active_typed_step"] = step.model_dump(mode="json")
            self.emit("deterministic_plan_step", {
                "step": step.model_dump(mode="json"), "source": source,
            })
        return Decision(action_id=action_id, arguments=arguments,
                        justification=justification,
                        expected_outcome="Advance the next authoritative objective prerequisite.")

    @staticmethod
    def _typed_meal_step_ready(village: dict[str, Any], step: VillagePlanStep) -> bool:
        policy = village.get("day_policy") or {}
        personal = village.get("personal") or {}
        life = personal.get("life") or {}
        meal_items = life.get("meals") or {}
        minute = village.get("minute") or 0
        pending = [meal for meal in meal_items.values() if isinstance(meal, dict)
                   and meal.get("status") == "pending" and meal.get("due", 0) <= minute]
        if not pending:
            return False
        meal = min(pending, key=lambda item: item.get("due", 0))
        if meal.get("kind") == "breakfast":
            return bool(policy.get("breakfast")) and minute <= meal.get("due", 0) + \
                int(policy.get("meal_window", 0))
        return step.action_id == "village_eat"

    def _accept_action_result(self, request: dict[str, Any], result: dict[str, Any],
                              decision: Decision | None, goal_was_revealed: bool) -> None:
        if not self.run or not self.events:
            raise ValueError("No current adventure to accept an action result.")
        before_fingerprint = self._interaction_fingerprint()
        origin_before = (self.observation or {}).get("self", {}).get("location_id")
        self.emit("action_result", result)
        self.dungeon_master_ruling(
            "action", "rejected" if result["outcome"] == "REJECTED" else "allowed",
            result["explanation"], [self.events.events[-1]["id"]], "world")
        observed_after = result["observation"]
        location_after = observed_after["self"]["location_id"]
        before = {item["id"]: item for item in (self.observation or {}).get("visible_entities", [])}
        self.memory.pop("new_frontier", None)
        if (result["outcome"] == "APPLIED" and request["action_id"] != "go"
                and location_after == (self.observation or {}).get("self", {}).get("location_id")):
            opened = [item["id"] for item in observed_after.get("visible_entities", [])
                      if item.get("kind") == "door" and item.get("open") and not item.get("locked")
                      and not before.get(item["id"], {}).get("open")]
            if opened:
                self.memory["new_frontier"] = {
                    "observation_revision": observed_after.get("observation_revision"), "targets": opened}
        known = self.memory.get("known_entities") or {}
        made_progress = (request["action_id"] not in {"go", "look", "search", "read"}
                         or observed_after["self"].get("inventory") != (self.observation or {}).get("self", {}).get("inventory")
                         or location_after not in (self.memory.get("visited_locations") or {})
                         or any(entity["id"] not in known or any(
                             entity.get(key) != known[entity["id"]].get(key)
                             for key in ("open", "locked", "hidden", "status", "text", "required_work"))
                                for entity in observed_after.get("visible_entities", [])))
        dependency = self.memory.get("dependency_planner")
        if (dependency is not None and result["outcome"] == "APPLIED"
                and request["action_id"] not in {"go", "look", "search", "read"}):
            after = {item["id"] for item in observed_after.get("visible_entities", [])}
            disappeared = sorted(before.keys() - after) if location_after == self.observation["self"]["location_id"] else []
            if result["code"] == "PREPARED":
                for entity_id in disappeared:
                    if entity_id in known:
                        known[entity_id]["absent_after_preparation"] = {
                            "action_id": request["action_id"],
                            "observation_revision": observed_after["observation_revision"],
                        }
            changes = dependency.setdefault("verified_changes", [])
            changes.append({
                "action_id": request["action_id"], "arguments": copy.deepcopy(request["arguments"]),
                "code": result["code"], "explanation": result["explanation"],
                "location_id": location_after,
                "appeared": sorted(after - before.keys()), "disappeared": disappeared,
            })
            dependency["verified_changes"] = changes[-32:]
        self.observation = observed_after
        if any(entity.get("id") not in known for entity in observed_after.get("visible_entities", [])):
            self.memory.pop("agency_plan_steps", None)
        if result["outcome"] == "APPLIED" and self.memory.get("required_later"):
            satisfied_terms = {
                "unlock": ("lock", "unlock"),
                "sail": ("sail", "return", "voyage"),
                "deliver": ("deliver", "delivery", "return"),
                "drop": ("deliver", "delivery") if result.get("code") == "DELIVERED" else (),
            }.get(request["action_id"], ())
            if satisfied_terms:
                self.memory["required_later"] = [
                    entry for entry in self.memory["required_later"]
                    if not any(term in str(entry.get("why") or "").casefold()
                               for term in satisfied_terms)
                ]
        self.remember(self.observation)
        if (
            request["action_id"] == "unlock"
            and result["code"] == "WRONG_ITEM"
        ):
            incompatible = self.memory.setdefault("incompatible_item_uses", [])
            entry = {
                "action_id": "unlock",
                "target": request.get("arguments", {}).get("target"),
                "item": request.get("arguments", {}).get("item"),
                "location_id": location_after,
                "outcome": result["outcome"],
                "code": result["code"],
                "observation_revision": observed_after.get("observation_revision"),
            }
            if entry not in incompatible:
                incompatible.append(entry)
                self.memory["incompatible_item_uses"] = incompatible[-16:]
            self.emit("agency_incompatible_item_use", entry)
        if (
            request["action_id"] == "unlock"
            and result["outcome"] == "APPLIED"
            and isinstance(request.get("arguments", {}).get("item"), str)
        ):
            exhausted = set(self.memory.get("exhausted_item_uses") or [])
            exhausted.add(request["arguments"]["item"])
            self.memory["exhausted_item_uses"] = sorted(exhausted)
        if request["action_id"] in {"look", "read", "search"}:
            target = request.get("arguments", {}).get("target")
            target_id = target if isinstance(target, str) else None
            if target_id:
                remembered = self.memory.setdefault("known_entities", {}).setdefault(
                    target_id, {"id": target_id})
                inspection = remembered.setdefault("inspection", {
                    "count": 0,
                    "look": 0, "read": 0, "search": 0,
                })
                inspection["count"] += 1
                inspection[request["action_id"]] = inspection.get(
                    request["action_id"], 0) + 1
                inspection["last_action"] = request["action_id"]
                inspection["last_outcome"] = result["outcome"]
                inspection["last_code"] = result["code"]
                inspection["last_revision"] = observed_after.get("observation_revision")
                inspection["last_location"] = location_after
                inspection["state_fingerprint"] = agency.inspection_state_fingerprint(
                    remembered)
                inspection["needs_reinspection"] = False
        elif result["outcome"] == "APPLIED":
            target = request.get("arguments", {}).get("target")
            if isinstance(target, str):
                remembered = self.memory.setdefault("known_entities", {}).get(target)
                inspection = (remembered or {}).get("inspection")
                if inspection is not None:
                    inspection["needs_reinspection"] = True
                    inspection["invalidated_by"] = request["action_id"]
                    inspection["invalidated_at_revision"] = observed_after.get(
                        "observation_revision")
        prior_location = origin_before or self.memory.get("previous_location_id")
        if result["outcome"] == "APPLIED" and request["action_id"] in {"go", "teleport", "sail"}:
            origin = prior_location or self.memory.get("route_memory", {}).get("current_location")
            route_memory = self.memory.setdefault("route_memory", {"edges": {}})
            route_memory["current_location"] = location_after
            if origin and origin != location_after:
                route_id = request["arguments"].get("target") or request["action_id"]
                key = f"{origin}:{route_id}:{location_after}"
                route_memory["edges"][key] = {
                    "origin": origin, "destination": location_after,
                    "action_id": request["action_id"],
                    "arguments": copy.deepcopy(request["arguments"]),
                    "route_id": route_id,
                    "observation_revision": observed_after.get("observation_revision"),
                }
        if (request["action_id"] == "take"
                and request["arguments"].get("target") in
                (self.memory.get("staged_voyage_supplies") or {})):
            self.memory["staged_voyage_supplies"].pop(request["arguments"]["target"], None)
        if request["action_id"] == "recruit" and result["outcome"] == "APPLIED":
            completed_voyage = self.memory.setdefault("completed_voyage_actions", [])
            if "recruit" not in completed_voyage:
                completed_voyage.append("recruit")
        elif request["action_id"] == "sail" and result["outcome"] == "APPLIED":
            completed_voyage = self.memory.setdefault("completed_voyage_actions", [])
            if "sail_out" not in completed_voyage:
                completed_voyage.append("sail_out")
            gangway = next((
                entity for entity in result["observation"].get("visible_entities", [])
                if entity.get("id") == "gangway"
            ), None)
            if gangway and gangway.get("leads_to"):
                self.memory["last_sail_destination"] = gangway["leads_to"]
            elif "far shore" in result.get("explanation", "").lower():
                self.memory["last_sail_destination"] = "far-shore"
            elif "crescent beach" in result.get("explanation", "").lower():
                self.memory["last_sail_destination"] = "crescent-beach"
        elif request["action_id"] in {
                "light_lantern", "pull_nails", "collect_fish", "feed_crabs",
                "build_cutter", "fly_bird",
        } and result["outcome"] == "APPLIED":
            completed_voyage = self.memory.setdefault("completed_voyage_actions", [])
            if request["action_id"] not in completed_voyage:
                completed_voyage.append(request["action_id"])
        if request["action_id"] == "pace" and result["outcome"] == "APPLIED":
            target = request["arguments"].get("target")
            if isinstance(target, str):
                self.memory.setdefault("paced_dig_sites", {})[target] = {
                    "count": request["arguments"].get("count"),
                    "observation_revision": observed_after.get("observation_revision"),
                }
        self.memory["previous_location_id"] = location_after
        fingerprint = self._interaction_fingerprint()
        if (result["outcome"] == "NO_CHANGE" and request["action_id"] in {"look", "read", "open", "search"}
                or result["outcome"] == "REJECTED" and request["action_id"] == "unlock"):
            outcome = {
                "action_id": request["action_id"], "arguments": copy.deepcopy(request["arguments"]),
                "location_id": location_after, "fingerprint": fingerprint,
            }
            outcomes = self.memory.setdefault("interaction_outcomes", [])
            if outcome not in outcomes:
                outcomes.append(outcome)
                self.memory["interaction_outcomes"] = outcomes[-64:]
        completed_kind = {"read": "read", "look": "inspect", "say": "question"}.get(request["action_id"])
        if completed_kind:
            target = request.get("arguments", {}).get("target")
            for objective in self.memory.get("objectives", []):
                expected_kinds = {completed_kind}
                if completed_kind == "inspect":
                    expected_kinds.add("inspect_exit")
                if objective["status"] not in {"active", "pending"} \
                        or objective["kind"] not in expected_kinds:
                    continue
                question_matches = (completed_kind == "question"
                                    and (objective["status"] == "active"
                                         or objective["target"] == request.get("arguments", {}).get("recipient")))
                if question_matches or objective["target"] == target:
                    objective["status"] = ("blocked" if result["outcome"] == "REJECTED" else "completed")
                    objective["revision"] = self.observation["observation_revision"]
                    objective["evidence"].append({
                        "action": request["action_id"], "result": result["code"],
                        "explanation": result["explanation"],
                        "fingerprint": fingerprint,
                        "made_progress": made_progress and result["outcome"] == "APPLIED",
                    })
            self._refresh_scenario_objectives(self.observation)
        if result["code"] == "WAITING" and self.observation.get("clock") is not None:
            now = self.observation["clock"]["seconds"]
            wakeups = [now + request["arguments"]["seconds"]]
            for batch in self.observation["bread_batches"].values():
                wakeups.extend(value for value in (batch["ready_at"], batch["deadline"])
                               if value is not None and value > now and batch["stage"] not in {"served", "ruined"})
            self.wait_until = min(wakeups)
            self.wait_revision = self.observation["observation_revision"]
        if request["action_id"] == "accuse" and result["code"] == "ACCUSATION_RECORDED":
            attempts = self.memory.setdefault("accusation_attempts", [])
            attempts.append({
                "arguments": copy.deepcopy(request["arguments"]),
                "outcome": result["outcome"], "code": result["code"],
                "explanation": result["explanation"],
                "observation_revision": self.observation["observation_revision"],
            })
            self.memory["accusation_attempts"] = attempts[-8:]
        self.memory["recent"] = (self.memory["recent"] + [{
            "action_id": request["action_id"], "arguments": request["arguments"],
            "outcome": result["outcome"], "code": result["code"],
            "location_id": (result.get("observation") or {}).get("self", {}).get("location_id"),
            "explanation": result["explanation"],
            "fingerprint": fingerprint,
            "made_progress": made_progress and result["outcome"] == "APPLIED",
        }])[-12:]
        summaries = self.memory.setdefault("event_summaries", [])
        item = {
            "action_id": request["action_id"], "outcome": result["outcome"],
            "code": result["code"], "minute": (result.get("observation") or {}).get("village", {}).get("minute"),
            "count": 1, "first_minute": (result.get("observation") or {}).get("village", {}).get("minute"),
            "source_events": [self.events.events[-1]["id"] if self.events and self.events.events else None],
        }
        signature = (item["action_id"], item["outcome"], item["code"])
        previous = summaries[-1] if summaries else None
        if previous and (previous["action_id"], previous["outcome"], previous["code"]) == signature:
            previous["count"] += 1
            previous["minute"] = item["minute"]
            previous["source_events"] = (previous.get("source_events", []) + item["source_events"])[-12:]
        else:
            summaries.append(item)
        self.memory["event_summaries"] = summaries[-24:]
        self.memory["last_observation"] = copy.deepcopy(self.observation)
        if decision is not None and (goal_was_revealed or not self.run["goal"].get("revealed", True)):
            self.memory["plan"], self.memory["subgoal"] = decision.plan, decision.subgoal
            if decision.plan_steps:
                self.memory["typed_plan"] = [step.model_dump(mode="json") for step in decision.plan_steps]
        active = self.memory.get("active_typed_step")
        if active and active.get("action_id") == request["action_id"] and active.get("arguments") == request["arguments"]:
            active["attempts"] = active.get("attempts", 0) + 1
            active["status"] = "succeeded" if result["outcome"] == "APPLIED" else "blocked"
            active["blocker"] = result["explanation"] if result["outcome"] != "APPLIED" else None
            self.memory.pop("active_typed_step", None)
            typed = self.memory.get("typed_plan", [])
            if typed and typed[0].get("step_id") == active.get("step_id"):
                typed.pop(0)

        self._dependency_result(request, result, before_fingerprint)
        if self.run.get("decision_policy") in {"agency", "strict_agency"}:
            self._refresh_agency_dependency_tracks(
                phase="post_action", request=request, result=result)
        self._maybe_emit_independent_progress_summary()
        self._capture_rollback_snapshot()
        external = self.config.external_agents.get(self.run["actor_id"])
        lease_id = self.run.get("active_agent_lease_id")
        if external is not None and lease_id:
            acknowledgement = {
                "outcome": result["outcome"], "code": result["code"],
                "explanation": result["explanation"],
                "observation": result["observation"],
                "memory": self.memory,
            }
            task = asyncio.create_task(ExternalAgentExecutor(external).acknowledge(lease_id, acknowledgement))
            self._external_acknowledgements.add(task)
            task.add_done_callback(self._external_acknowledgements.discard)
            self.run.pop("active_agent_lease_id", None)
        elif external is not None:
            agent = self.agents.get(self.run["actor_id"], self.run)
            revision = agent.get("cognitive_revision", 0) + 1
            checkpoint = CognitiveCheckpoint(
                run_id=self.run["id"], world_id=self.run["world_id"],
                actor_id=self.run["actor_id"], session_id=self.run["session_id"],
                revision=revision, predecessor_revision=revision - 1,
                observation_revision=self.observation["observation_revision"],
                last_action_request_id=request["request_id"], memory=self.memory,
                patterns=self.patterns, replan_count=self.replan_count,
                wait_until=self.wait_until, wait_revision=self.wait_revision,
                goal=self.run["goal"],
            )
            agent["cognitive_revision"] = revision
            task = asyncio.create_task(ExternalAgentExecutor(external).load_checkpoint(checkpoint))
            self._external_acknowledgements.add(task)
            task.add_done_callback(self._external_acknowledgements.discard)

    def dungeon_master_ruling(self, scope: str, verdict: str, reason: str,
                              evidence_ids: list[str], source: str,
                              diagnostics: dict[str, Any] | None = None,
                              findings: list[dict[str, Any]] | None = None) -> None:
        if not self.run or not self.run.get("dungeon_master"):
            return
        config = DungeonMasterConfig.model_validate(self.run["dungeon_master"]["config"])
        if not config.enabled or (scope == "action" and "adjudicate_actions" not in config.capabilities):
            return
        self.emit("dungeon_master_ruling", {
            "name": config.name, "scope": scope, "verdict": verdict,
            "reason": reason, "evidence_ids": evidence_ids, "source": source,
            **({"findings": findings} if findings is not None else {}),
            **(diagnostics if diagnostics else {"model": "engine"})})

    async def review_team_progress(self, *, force: bool = False) -> None:
        if not self.run or not self.events or not self.run.get("dungeon_master"):
            return
        supervisor = self.run["dungeon_master"]
        config = DungeonMasterConfig.model_validate(supervisor["config"])
        if not config.enabled or "review_progress" not in config.capabilities:
            return
        interval = max(1, len(self.agents)) * config.review_interval_rounds
        recent = self.memory.get("recent") or []
        event_due = bool(recent and (
            recent[-1].get("outcome") == "REJECTED"
            or len(recent) >= 3 and all(not item.get("made_progress", False) for item in recent[-3:])))
        due = (self.run["actions"] - supervisor["last_review_action"] >= interval
               if config.review_cadence == "rounds" else event_due
               and self.run["actions"] > supervisor["last_review_action"])
        if ((not force and not due)
                or not self.run["goal"].get("revealed", True)
                or any(not agent["goal"].get("revealed", True) for agent in self.agents.values())):
            return
        self._save_agent()
        evidence = [event for event in self.events.events
                    if event["kind"] in {"observation", "action_result", "verification"}][-REVIEW_EVENTS:]
        team = ({actor_id: {"observation": agent["observation"], "role": agent["role"],
                            "memory": agent["memory"]}
                 for actor_id, agent in self.agents.items()} if self.agents else {
                     self.run["actor_id"]: {"observation": self.observation, "memory": self.memory}})
        payload = {"config": config.model_dump(mode="json", exclude={"agent"}), "goal": self.run["goal"],
                   "team": team, "evidence": evidence}
        if "configure_village" in config.capabilities and self.world and self.world.manifest.get("village_configuration"):
            from npc_sim.models import VillageConfigurationPatch
            payload["village_configuration_schema"] = VillageConfigurationPatch.model_json_schema()
            payload["configuration_authority"] = (
                "You may propose validated village configuration through village_configuration. "
                "Use only supported effects; never alter actors, teleport, grant success, or bypass accounting.")
        dm = self.dungeon_master_client()
        if dm:
            await self._capture_local_model_identity("dungeon_master", dm.config)
        reasoning_model = dm.model if dm else await self.require_task_model("reasoning")
        repair = None
        review: DungeonMasterReview | None = None
        metadata: dict[str, Any] = {}
        for attempt in range(2):
            if self.remaining() <= 0:
                self.run["pending_dungeon_master_review"] = True
                self.finish("budget_exceeded", "Episode wall-time budget exhausted before Dungeon Master review.")
                return
            messages = self.proxy.dungeon_master_context(payload, repair)
            self.emit("dungeon_master_request", {"model": reasoning_model, "messages": messages,
                                                 "compression": dict(getattr(self.proxy, "context_diagnostics", {}))})
            supervisor["model_calls"] += 1
            self.checkpoint()
            try:
                request_id = f"{self.run['id']}:dungeon-master:{self.run['actions']}:{attempt}"
                timeout = max(0.1, self.remaining())
                operation = (dm.review(messages, request_id, timeout, config, evidence) if dm
                             else self.proxy.review_progress(reasoning_model, messages, request_id, timeout))
                review, metadata = await self._call_proxy(
                    operation, "dungeon_master", purpose="dm_review" if not attempt else "dm_review_repair",
                    request_id=request_id)
                validate_review(review, evidence, config)
                if review.village_configuration is not None:
                    if not self.world or not self.world.manifest.get("village_configuration"):
                        raise ValueError("This world does not support village configuration")
                    observed = await self.world.operation("observe", {})
                    configured = await self.world.call(self.world.manifest["village_configuration"], {
                        "request_id": f"{self.run['id']}:dm-config:{self.run['actions']}:{attempt}",
                        "expected_revision": observed["observation_revision"],
                        "configuration": review.village_configuration.model_dump(mode="json", exclude_none=True),
                    })
                    self.observation = observation(await self.world.operation("observe", {}), self.world.session_id)
                    self.emit("village_configuration", configured)
                break
            except (ValidationError, ValueError) as error:
                repair = self.safe_error(error)
                self.emit("dungeon_master_validation", {"valid": False, "error": repair, "attempt": attempt + 1})
                if attempt == 1:
                    raise ValueError(f"Dungeon Master ruling remained invalid after one repair: {repair}") from error
        if review is None:
            raise ValueError("Dungeon Master returned no valid progress ruling")
        supervisor["last_review_action"] = self.run["actions"]
        self.emit("dungeon_master_review", {**review.model_dump(mode="json"), **metadata})
        if review.verdict == "defeat":
            if await self.verify(final=self.remaining() <= 0):
                return
            if self._investigation_step_available():
                reason = ("The detective still has a valid, authoritative investigation step in scenario "
                          "memory; defer defeat until that objective is completed or becomes blocked.")
                verification_id = self.events.events[-1]["id"]
                self.emit("dungeon_master_defeat_deferred", {
                    "reason": reason, "verification_id": verification_id,
                })
                self.dungeon_master_ruling("episode", "continue", reason, [verification_id], "world")
                return
            if self._daily_requirements_recoverable(self.run["verification"]):
                reason = ("The world confirms recoverable daily-village requirements, not an irreversible defeat. "
                          "Breakfast is optional for completion; missed meals and unfinished daily work do not "
                          "end the living cycle. Continue without rewriting meal history or creating supplies.")
                verification_id = self.events.events[-1]["id"]
                self.emit("dungeon_master_defeat_deferred", {
                    "reason": reason, "verification_id": verification_id})
                self.dungeon_master_ruling("episode", "continue", reason, [verification_id], "world")
                return
            if self._skill_requirements_recoverable(self.run["verification"]):
                recoverable = self.run["verification"]["evidence"]["recoverable_requirements"]
                reason = ("The world confirms that unfinished required work is still recoverable; required items "
                          "remain exposed in reachable locations: "
                          + ", ".join(item["challenge_id"] for item in recoverable) + ".")
                verification_id = self.events.events[-1]["id"]
                self.emit("dungeon_master_defeat_deferred", {
                    "reason": reason, "verification_id": verification_id,
                    "recoverable_requirements": recoverable,
                })
                self.dungeon_master_ruling("episode", "continue", reason, [verification_id], "world")
                return
            next_step = (self._investigation_decision() or self._treasure_return_decision()
                         or self._objective_priority_decision()
                         or self._skill_prerequisite_decision() or self._local_exploration_decision()
                         or self._unexplored_route_decision())
            if self.run["verification"].get("status") == "active" and next_step is not None:
                reason = ("The world remains active and the engine has a valid next objective step: "
                          f"{next_step.action_id} {json.dumps(next_step.arguments, sort_keys=True)}. "
                          "Defer defeat until that step is executed or becomes unavailable.")
                verification_id = self.events.events[-1]["id"]
                self.emit("dungeon_master_defeat_deferred", {
                    "reason": reason, "verification_id": verification_id,
                    "next_step": {"action_id": next_step.action_id, "arguments": next_step.arguments},
                })
                self.dungeon_master_ruling("episode", "continue", reason, [verification_id], "world")
                return
            if (self.config.external_agents.get(self.run["actor_id"]) is not None
                    and self.run["verification"].get("status") == "active"):
                available = [
                    action for action in self.observation.get("actions", [])
                    if action.get("availability") != "blocked"
                ]
                if available:
                    reason = (
                        "The independent NPC still has an active authoritative world and currently "
                        f"advertised actions ({', '.join(action['id'] for action in available)}). "
                        "Continue with stronger skill guidance and let the NPC replan; do not declare "
                        "defeat merely because recent model choices made no progress."
                    )
                    verification_id = self.events.events[-1]["id"]
                    self.emit("dungeon_master_defeat_deferred", {
                        "reason": reason, "verification_id": verification_id,
                        "available_actions": [action["id"] for action in available],
                    })
                    self.dungeon_master_ruling("episode", "continue", reason, [verification_id], "world")
                    return
        reason = " ".join(finding.reason for finding in review.findings)
        self.dungeon_master_ruling("episode", review.verdict, reason,
                                  list(dict.fromkeys(eid for finding in review.findings for eid in finding.evidence_ids)),
                                  "ai", metadata,
                                  [finding.model_dump(mode="json") for finding in review.findings])
        if review.verdict == "defeat":
            self.finish("blocked", f"{config.name} rules that the team must admit defeat. {reason}")

    def safe_error(self, error: Exception) -> str:
        if isinstance(error, httpx.HTTPStatusError):
            return f"LLM proxy returned HTTP {error.response.status_code}; no direct-provider fallback."
        if isinstance(error, httpx.RequestError):
            return (f"LLM endpoint at {error.request.url.host}:{error.request.url.port} is unreachable "
                    f"or timed out ({type(error).__name__}).")
        text = str(error)
        if self.config.proxy.token_environment:
            import os
            token = os.environ.get(self.config.proxy.token_environment)
            if token:
                text = text.replace(token, "[REDACTED]")
        return text[:2000] or type(error).__name__

    def emit(self, kind: str, payload: Any, actor_id: str | None = None) -> None:
        if self.events and self.run:
            actor_id = actor_id or self.run["actor_id"]
            session_id = self.agents.get(actor_id, {}).get("session_id", self.run["session_id"])
            metadata = {}
            if "village_minute" in self.run:
                observed = payload.get("observation") if isinstance(payload, dict) else None
                observed = (payload if kind == "observation" else observed) or self.observation or {}
                if "village" in observed:
                    self.run["village_minute"] = observed["village"]["minute"]
                if "village_minute" in self.run:
                    metadata = {"village_minute": self.run["village_minute"]}
                    profile = self.run.get("agent_profiles", {}).get(actor_id)
                    if profile:
                        metadata["actor_name"] = profile["name"]
                    if self.world and self.world.manifest.get("village_full_rules"):
                        free_actions = {"look", "read", "village_plan_walk",
                                        "village_assign_shipment", "village_accept_shipment"}
                        if kind == "action_request":
                            metadata["free_action"] = payload["action_id"] in free_actions
                        elif kind == "action_result":
                            request = next((event["payload"] for event in reversed(self.events.events)
                                            if event["kind"] == "action_request" and event["actor_id"] == actor_id
                                            and event["payload"]["request_id"] == payload["request_id"]), None)
                            if request is not None:
                                metadata["free_action"] = request["action_id"] in free_actions
            recorded = self.events.append({"kind": kind, "timestamp": utc_now(), **metadata,
                                "cycle": self.run["cycles"],
                                "round": self.run["cycles"] if "round_pending_actor_ids" in self.run else None,
                                "round_action_index": self.run.get("round_action_index", 0),
                                "session_id": session_id,
                                "actor_id": actor_id, "payload": payload})
            story = self.story
            if story and story.position() == recorded["sequence"] - 1:
                try:
                    story.append(recorded)
                except Exception:
                    LOGGER.exception("Story checkpoint deferred; events remain authoritative")
            elif story and story.position() < recorded["sequence"] - 1:
                from npc_sim.app import _schedule_story
                _schedule_story(story, self.events.directory, self.events.count)

    def finish(self, status: str, reason: str) -> None:
        if not self.run:
            return
        self._write_clock(False)
        if self.started_clock is not None:
            self.run["elapsed_seconds"] = round(time.monotonic() - self.started_clock, 3)
            self.started_clock = None
        self.run["status"], self.run["reason"] = status, reason
        self.run["completion_analysis"] = CompletionAnalysis().model_dump(mode="json")
        self.run["successful"] = None
        if self.run.get("decision_policy") in {"agency", "strict_agency"}:
            agency_result = self.run.setdefault("agency_result", {
                "label": "autonomous", "controller_issued_actions": 0,
            })
            agency_result["failure"] = status != "succeeded"
        if status == "succeeded":
            self.run["goal"]["status"] = "achieved"
        elif status in {"blocked", "stalled", "error", "budget_exceeded"}:
            self.run["goal"]["status"] = "blocked" if status in {"blocked", "stalled"} else "failed"
        self.emit("finished", {"status": status, "reason": reason})
        self.checkpoint()
        self._summary()

    async def _connect_saved_world(self, *, require_frozen: bool = False) -> None:
        if not self.run or not self.events:
            raise ValueError("No saved adventure is available.")
        state_path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        if not state_path.exists():
            raise ValueError("The saved world is missing.")
        scenario_path = self.events.directory / "scenario.json"
        if not scenario_path.exists():
            if require_frozen:
                raise ValueError("The frozen scenario is missing; this adventure cannot safely continue.")
            scenario_path = self.data / "scenarios" / f"{self.run['scenario_id']}.json"
            self.emit("assessment_warning", {
                "reason": "Legacy attempt has no frozen scenario; its existing final world will be checked against the current scenario definition."})
        world_config = AppConfig.model_validate(self.run["config"]).world
        world = WorldClient(world_config, self.root, scenario_path, state_path,
                            self.run["world_id"], self.run["actor_id"], self.run["session_id"])
        try:
            await world.connect()
        except Exception:
            await world.close()
            raise
        self.world = world

    async def assess_completion(self) -> None:
        if not self.run or not self.events or self.run["status"] not in TERMINAL:
            raise ValueError("Only ended attempts can be assessed")
        analysis = CompletionAnalysis(status="running")
        self.run["completion_analysis"] = analysis.model_dump(mode="json")
        self.run["successful"] = None
        self.in_flight = True
        started = time.monotonic()
        self.emit("assessment_started", {"status": "running"})
        self.checkpoint()
        try:
            if self.world is None:
                await self._connect_saved_world()
            final_observation = observation(await self.world.operation("observe", {}, 5), self.world.session_id)
            self.observation = final_observation
            self.remember(final_observation)
            self.emit("observation", final_observation)
            verification = goal_result(await self.world.operation(
                "evaluate_goal", {"goal_type": self.run["goal"]["type"]}, 5))
            self.emit("completion_verification", verification)
            verification_id = self.events.events[-1]["id"]
            analysis.final_verification = verification
            if self.agents:
                analysis.story = build_narrative(
                    self.events.events, actor_names={actor: profile["name"]
                    for actor, profile in self.run.get("agent_profiles", {}).items()})
            else:
                analysis.story = build_narrative(
                    self.events.events, self.run["actor_id"], actor_names={
                        actor: profile["name"]
                        for actor, profile in self.run.get("agent_profiles", {}).items()})
            dm = self.dungeon_master_client()
            model = dm.model if dm else await self.require_task_model("evaluation")
            analysis.model = model
            messages = self.proxy.completion_context({
                "objective": self.run["goal"]["objective"],
                "attempt_outcome": {"status": self.run["status"], "reason": self.run["reason"]},
                "story": [paragraph.model_dump() for paragraph in analysis.story],
                "final_observation": {key: final_observation[key] for key in ("self", "location", "visible_entities")},
                "final_verification": {"event_id": verification_id, "result": verification},
            })
            self.emit("assessment_request", {"model": model, "messages": messages})
            analysis.model_calls = 1
            self.run["completion_analysis"] = analysis.model_dump(mode="json")
            self.checkpoint()
            request_id = f"{self.run['id']}:assessment:{verification_id}"
            diagnostics = getattr(self.proxy, "message_diagnostics", {}).get(id(messages), {})
            evidence_ids = diagnostics.get("completion_evidence_ids")
            if evidence_ids is None:
                evidence_ids = [paragraph.id for paragraph in analysis.story] + [verification_id]
            operation = (dm.assess(
                messages, request_id, self.config.proxy.timeout_seconds,
                evidence_ids) if dm
                else self.proxy.assess(model, messages, request_id, self.config.proxy.timeout_seconds))
            review, metadata = await self._instrument_model_request(operation, "completion_assessment", request_id)
            analysis.story_review = review
            supplied_ids = set(evidence_ids)
            supplied_story = [paragraph for paragraph in analysis.story if paragraph.id in supplied_ids]
            analysis.verdict, analysis.findings = grade(review, verification, verification_id, supplied_story)
            analysis.status = "completed"
            analysis.completed_at = utc_now()
            record_feedback(self.data, self.run["scenario_id"], self.run["id"], self.run["goal"]["objective"], analysis)
            self.memory["completion_feedback"] = {
                "verdict": analysis.verdict, "findings": [finding.model_dump() for finding in analysis.findings],
                "source_run_id": self.run["id"],
            }
            self.run["successful"] = analysis.verdict == "pass"
            self.emit("assessment_result", {**analysis.model_dump(mode="json"), **metadata})
        except Exception as error:
            LOGGER.exception("Completion assessment failed")
            analysis.status = "error"
            analysis.verdict = None
            analysis.error = self.safe_error(error)
            self.emit("assessment_error", {"message": analysis.error})
        finally:
            analysis.elapsed_seconds = round(time.monotonic() - started, 3)
            self.run["completion_analysis"] = analysis.model_dump(mode="json")
            self.in_flight = False
            self.checkpoint()
            self._summary()

    def _summary(self) -> None:
        if self.run and self.events:
            self._refresh_agency_metrics()
            write_json(self.events.directory / "summary.json", self.run)

    def _refresh_agency_metrics(self) -> None:
        if not self.run or not self.events or self.run.get("decision_policy") not in {
                "agency", "strict_agency"}:
            return
        decisions = [event["payload"] for event in self.events.events
                     if event["kind"] == "decision" and event["payload"].get("seed") is not None]
        scored = [event for event in decisions if event.get("solver_choice") is not None]
        agreement = (
            sum(event.get("matches_solver_choice") is True for event in scored) / len(scored)
            if scored else None)
        entropies = []
        prompt_tokens = []
        for event in decisions:
            distribution = event.get("probability_distribution") or {}
            entropy = -sum(value * math.log2(value) for value in distribution.values()
                           if isinstance(value, (int, float)) and value > 0)
            entropies.append(entropy)
            usage = event.get("usage") or {}
            if isinstance(usage.get("prompt_tokens"), int):
                prompt_tokens.append(usage["prompt_tokens"])
        vetoes = sum(1 for event in self.events.events if event["kind"] == "agency_veto")
        controller_actions = int(
            (self.run.get("agency_result") or {}).get("controller_issued_actions") or 0)
        self.run["agency_metrics"] = {
            "solver_agreement": agreement,
            "mean_choice_entropy": (
                sum(entropies) / len(entropies) if entropies else None),
            "actions_to_finish": self.run.get("actions", 0),
            "invalid_and_vetoed_choices": vetoes,
            "controller_issued_actions": controller_actions,
            "prompt_tokens_mean": (
                sum(prompt_tokens) / len(prompt_tokens) if prompt_tokens else None),
            "prompt_tokens_max": max(prompt_tokens) if prompt_tokens else None,
            "decision_count": len(decisions),
        }

    def checkpoint(self) -> None:
        if self.run and self.events:
            snapshot = self.status()["world"]
            if snapshot is not None:
                announced = {event["payload"]["goal_id"]
                             for event in self.events.matching(kinds={"secondary_goal_achieved"})}
                for gid, goal in snapshot["secondary_goals"].items():
                    if goal["status"] == "achieved" and gid not in announced:
                        self.emit("secondary_goal_achieved", {
                            "goal_id": gid, "title": goal["title"],
                            "reason": "The world verified every completion condition.",
                            "conditions": goal["conditions"], "condition_met": goal["condition_met"],
                            "verification_revision": goal["completed_revision"]})
            self._save_agent()
            if not self.agents:
                self.run["turn_state"] = {
                    "patterns": self.patterns, "replan_count": self.replan_count,
                    "wait_until": self.wait_until, "wait_revision": self.wait_revision,
                }
            if self.agents:
                self.run["agents"] = self.agents
            if self.started_clock is not None and self.run["status"] not in TERMINAL:
                self.run["elapsed_seconds"] = round(time.monotonic() - self.started_clock, 3)
            self.run["observation"] = self.observation
            write_json(self.events.directory / "run.json", self.run)
            write_json(self.events.directory / "goal.json", {
                "schema_version": "1.0", "run_id": self.run["id"], **self.run["goal"]})
            write_json(self.events.directory / "npc-memory.json", self.memory)

    def town_supply(self) -> dict[str, Any] | None:
        from npc_sim import town_supply

        if not self.run:
            return None
        path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        scenario_path = self.events.directory / "scenario.json" if self.events else None
        if scenario_path is None or not scenario_path.exists():
            scenario_path = self.data / "scenarios" / f"{self.run['scenario_id']}.json"
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        key = (path, stat.st_mtime_ns, stat.st_size, scenario_path)
        if key != self._supply_key:
            world = WorldState.model_validate(read_json(path))
            config = Scenario.model_validate(read_json(scenario_path)).village if world.village and scenario_path.exists() else None
            snapshot = town_supply.report(world, config)
            self._supply_snapshot = {"title": self.run["title"], **snapshot} if snapshot is not None else None
            self._supply_key = key
        return self._supply_snapshot

    def town_supply_playback(self, sequence: int) -> dict[str, Any] | None:
        from npc_sim import town_supply
        from npc_sim.world_storage import WorldStorage

        if not self.run:
            raise ValueError("No active adventure is available for playback.")
        if sequence < 1:
            raise ValueError("Invalid playback checkpoint.")
        world_path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        scenario_path = self.events.directory / "scenario.json" if self.events else None
        if scenario_path is None or not scenario_path.exists():
            scenario_path = self.data / "scenarios" / f"{self.run['scenario_id']}.json"
        world = WorldStorage(world_path).snapshot(sequence)
        config = Scenario.model_validate(read_json(scenario_path)).village
        report = town_supply.report(world, config)
        return {"title": self.run["title"], **report} if report is not None else None

    def town_supply_playback_checkpoints(self) -> list[dict[str, int | None]]:
        from npc_sim.world_storage import WorldStorage

        if not self.run:
            return []
        path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        return WorldStorage(path).snapshots()

    def world_playback(self, sequence: int) -> dict[str, Any]:
        from npc_sim.world_storage import WorldStorage

        if not self.run:
            raise ValueError("No active adventure is available for playback.")
        if sequence < 1:
            raise ValueError("Invalid playback checkpoint.")
        path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
        typed = WorldStorage(path).snapshot(sequence)
        world = typed.model_dump(
            mode="json", exclude={"requests", "admin_requests", "request_history_id"})
        village = world.get("village")
        if village and village.get("dashboard"):
            from npc_sim import village_events
            village["dashboard"]["trades"] = village_events.completed_trades(typed.village)
        snapshot = self.status()
        event_count = 0
        if self.events:
            for event in self.events.events:
                if event["kind"] != "action_result":
                    continue
                observed = event.get("payload", {}).get("observation", {})
                revision = observed.get("observation_revision")
                prefix = "obs-"
                if isinstance(revision, str) and revision.startswith(prefix) and revision[len(prefix):].isdigit():
                    if int(revision[len(prefix):]) <= typed.revision:
                        event_count = event["sequence"]
                elif event.get("village_minute") is not None and typed.village is not None:
                    if event["village_minute"] <= typed.village.minute:
                        event_count = event["sequence"]
        snapshot.update(world=world, observation=None, memory={}, in_flight=False, event_count=event_count)
        return snapshot

    @staticmethod
    def public_value(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: Controller.public_value(item) for key, item in value.items()
                    if key not in {"scenario_details", "private_details"}}
        if isinstance(value, list):
            return [Controller.public_value(item) for item in value]
        return value

    def status(self) -> dict[str, Any]:
        snapshot = None
        if self.run:
            path = self.data / "worlds" / self.run["world_id"] / "world-state.json"
            if path.exists():
                stat = path.stat()
                key = (path, stat.st_mtime_ns, stat.st_size)
                if key != self._snapshot_key:
                    saved = read_json(path)
                    saved.pop("requests", None)
                    saved.pop("admin_requests", None)
                    typed = WorldState.model_validate(saved)
                    self._world_snapshot = typed.model_dump(
                        mode="json", exclude={"requests", "admin_requests", "request_history_id"})
                    village = self._world_snapshot.get("village")
                    if village and village.get("dashboard"):
                        from npc_sim import village_events
                        village["dashboard"]["trades"] = village_events.completed_trades(typed.village)
                    self._snapshot_key = key
                snapshot = copy.deepcopy(self._world_snapshot)
        return {"run": self.public_value(self.run), "observation": self.observation,
                "world": snapshot, "memory": self.public_value(self.memory), "in_flight": self.in_flight,
                "event_count": self.events.count if self.events else 0,
                "config": self.config.model_dump(mode="json")}
