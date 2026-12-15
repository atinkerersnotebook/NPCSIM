import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import uuid4

import httpx

from npc_sim.models import CognitiveCheckpoint, Decision, ExternalAgentConfig, TurnLease, TurnLeaseResult
from npc_sim.proxy import Proxy


class AgentExecutor(Protocol):
    async def choose(self, model: str, messages: list[dict[str, str]], request_id: str,
                     timeout: float, *, seed: int | None = None) -> tuple[Decision, dict[str, object]]:
        ...


class InProcessAgentExecutor:
    def __init__(self, proxy: Proxy):
        self.proxy = proxy

    async def choose(self, model: str, messages: list[dict[str, str]], request_id: str,
                     timeout: float, *, seed: int | None = None) -> tuple[Decision, dict[str, object]]:
        if seed is None:
            return await self.proxy.choose(model, messages, request_id, timeout)
        return await self.proxy.choose(model, messages, request_id, timeout, seed=seed)


class ExternalAgentExecutor:
    def __init__(self, config: ExternalAgentConfig):
        self.config = config
        self.transport_attempts: list[dict[str, object]] = []
        self.usage: dict[str, int] | None = None

    def headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.config.service_token_environment:
            token = os.environ.get(self.config.service_token_environment)
            if not token:
                raise ValueError(
                    f"Missing service token environment variable {self.config.service_token_environment}")
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def choose_lease(self, lease: TurnLease) -> TurnLeaseResult:
        self.transport_attempts = []
        self.usage = None
        timeout = max(self.config.lease_timeout_seconds, 1)
        scoped = self.config.local_inference and self.config.local_inference.scenario_lora_paths
        excluded = set() if scoped else {"scenario_id"}
        if lease.decision_seed is None:
            excluded.add("decision_seed")
        payload = lease.model_dump(mode="json", exclude=excluded)
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            for attempt in range(self.config.max_model_retries + 1):
                try:
                    response = await client.post(
                        self.config.service_url + f"/leases/{lease.lease_id}/execute",
                        json=payload, headers=self.headers())
                    response.raise_for_status()
                    self.transport_attempts.append({"attempt": attempt + 1, "status": "completed",
                                                    "http_status": response.status_code})
                    break
                except (httpx.RequestError, httpx.HTTPStatusError) as error:
                    self.transport_attempts.append({
                        "attempt": attempt + 1, "status": "failed",
                        "http_status": error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None,
                        "error_type": type(error).__name__,
                    })
                    if (lease.decision_seed is not None and isinstance(error, httpx.HTTPStatusError)
                            and error.response.status_code == 422):
                        raise ValueError(
                            "NPC service rejected the seeded lease (HTTP 422); verify the protocol "
                            "and upgrade the service for decision-seed support.") from error
                    if (attempt == self.config.max_model_retries or isinstance(error, httpx.HTTPStatusError)
                            and error.response.status_code not in {408, 429}
                            and error.response.status_code < 500):
                        raise
                    logging.getLogger(__name__).warning(
                        "Retrying NPC decision lease %s after transport failure: %s", lease.lease_id, error)
                    await asyncio.sleep(0.25 * (attempt + 1))
            result = TurnLeaseResult.model_validate(response.json())
            usage_header = response.headers.get("X-NPCSIM-Usage")
            if usage_header:
                try:
                    usage = json.loads(usage_header)
                except json.JSONDecodeError:
                    logging.getLogger(__name__).warning("NPC service returned invalid usage metadata")
                else:
                    if (isinstance(usage, dict) and usage
                            and all(key in {"prompt_tokens", "completion_tokens", "total_tokens"}
                                    and isinstance(value, int) and not isinstance(value, bool) and value >= 0
                                    for key, value in usage.items())):
                        self.usage = usage
                    else:
                        logging.getLogger(__name__).warning("NPC service returned invalid usage metadata")
        if result.lease_id != lease.lease_id or result.run_id != lease.run_id \
                or result.world_id != lease.world_id or result.actor_id != lease.actor_id:
            raise ValueError("NPC service returned a result for a different lease")
        return result

    async def health(self) -> dict[str, object]:
        async with httpx.AsyncClient(timeout=self.config.health_timeout_seconds, trust_env=False) as client:
            response = await client.get(self.config.service_url + "/health", headers=self.headers())
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict) or payload.get("status") != "ready":
            raise ValueError("NPC service is not ready")
        return payload

    async def recover(self, lease_id: str) -> TurnLeaseResult:
        async with httpx.AsyncClient(timeout=self.config.lease_timeout_seconds, trust_env=False) as client:
            response = await client.get(
                self.config.service_url + f"/leases/{lease_id}", headers=self.headers())
            response.raise_for_status()
            return TurnLeaseResult.model_validate(response.json())

    async def acknowledge(self, lease_id: str, result: dict[str, object]) -> None:
        async with httpx.AsyncClient(timeout=self.config.health_timeout_seconds, trust_env=False) as client:
            response = await client.post(
                self.config.service_url + f"/leases/{lease_id}/acknowledge",
                json=result, headers=self.headers())
            response.raise_for_status()

    async def load_checkpoint(self, checkpoint: CognitiveCheckpoint) -> None:
        async with httpx.AsyncClient(timeout=self.config.health_timeout_seconds, trust_env=False) as client:
            response = await client.post(
                self.config.service_url + "/checkpoint/load",
                json=checkpoint.model_dump(mode="json"), headers=self.headers())
            response.raise_for_status()


def create_turn_lease(*, run: dict[str, object], actor_id: str, messages: list[dict[str, str]],
                      observation: dict[str, object], memory: dict[str, object], goal: dict[str, object],
                      timeout_seconds: float, model: str | None, typed_plan: list[dict[str, object]] | None = None,
                      available_skills: list[dict[str, object]] | None = None,
                      cognitive_revision: int = 0, decision_seed: int | None = None) -> TurnLease:
    return TurnLease(
        lease_id=uuid4().hex,
        run_id=str(run["id"]), world_id=str(run["world_id"]), actor_id=actor_id,
        session_id=str(run["session_id"]),
        scenario_id=str(run["scenario_id"]) if run.get("scenario_id") is not None else None,
        expires_at=(datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)).isoformat(),
        observation_revision=str(observation["observation_revision"]),
        cognitive_revision=cognitive_revision, goal=goal, observation=observation,
        memory=memory, typed_plan=typed_plan or [], available_skills=available_skills or [],
        messages=messages, model=model, decision_seed=decision_seed,
    )
