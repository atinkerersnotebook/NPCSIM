import argparse
import asyncio
import json
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, BinaryIO, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import Field

from npc_sim.assessment import StoryReview
from npc_sim.dungeon_master import DungeonMasterConfig, DungeonMasterReview, validate_review
from npc_sim.local_inference import LocalInferenceManager
from npc_sim.process_utils import service_python
from npc_sim.models import ActionContext, ExternalAgentConfig, ProxyConfig, StrictModel
from npc_sim.proxy import Proxy


LOGGER = logging.getLogger(__name__)
Task = Literal["review", "adjudication", "assessment", "action_context", "world_context"]


class DungeonMasterTask(StrictModel):
    task: Task
    request_id: str = Field(min_length=1, max_length=256)
    messages: list[dict[str, str]] = Field(min_length=1)
    timeout_seconds: float = Field(gt=0, le=300)
    config: DungeonMasterConfig | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    model: str | None = None


class DungeonMasterResult(StrictModel):
    request_id: str
    result: dict[str, Any]
    metadata: dict[str, Any]


def create_app(*, proxy_config: ProxyConfig, service_token: str | None = None) -> FastAPI:
    app = FastAPI(title="NPCSIM independent Dungeon Master")
    app.state.proxy = Proxy(proxy_config, max_tokens=512, max_findings=2, max_evidence_ids=2)
    app.state.activity = []
    gate = asyncio.Semaphore(1)
    model = proxy_config.model_for("reasoning")
    if not model:
        raise ValueError("The DM service requires an explicit model")

    def authorize(authorization: str | None) -> None:
        if service_token and authorization != f"Bearer {service_token}":
            raise HTTPException(401, "Invalid DM service token")

    @app.get("/health")
    async def health(authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            models = await app.state.proxy.models()
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(503, f"DM inference unavailable: {error}") from error
        if model not in models:
            raise HTTPException(503, f"DM model is not loaded: {model}")
        return {"status": "ready", "protocol": "dm-service/0.1",
                "model": model, "base_url": proxy_config.base_url}

    @app.get("/api/status")
    async def status(authorization: str | None = Header(default=None)):
        authorize(authorization)
        return {"model": model, "base_url": proxy_config.base_url,
                "activity": app.state.activity}

    @app.post("/tasks", response_model=DungeonMasterResult)
    async def execute(task: DungeonMasterTask, authorization: str | None = Header(default=None)):
        authorize(authorization)
        started = time.monotonic()
        try:
            async with gate:
                proxy = app.state.proxy
                arguments = (
                    task.model or model, task.messages, task.request_id, task.timeout_seconds)
                if task.task == "review":
                    if task.config is None or not task.evidence_ids:
                        raise ValueError("DM reviews require configuration and citation IDs")
                    result, metadata = await proxy.review_progress(*arguments)
                    validate_review(result, [{"id": eid} for eid in task.evidence_ids], task.config)
                elif task.task == "assessment":
                    result, metadata = await proxy.assess(*arguments, evidence_ids=task.evidence_ids)
                    if not task.evidence_ids or any(
                            eid not in task.evidence_ids for finding in result.findings for eid in finding.evidence_ids):
                        raise ValueError("DM assessment cited evidence outside the supplied story")
                elif task.task == "adjudication":
                    result, metadata = await proxy.adjudication_context(*arguments)
                elif task.task == "action_context":
                    result, metadata = await proxy.action_context(*arguments)
                else:
                    result, metadata = await proxy.describe_world_state(*arguments)
            app.state.activity.append({
                "task": task.task, "request_id": task.request_id, "status": "completed",
                "latency_ms": round((time.monotonic() - started) * 1000),
                "result": result.model_dump(mode="json"),
            })
            del app.state.activity[:-100]
            return DungeonMasterResult(request_id=task.request_id,
                                       result=result.model_dump(mode="json"), metadata=metadata)
        except (httpx.HTTPError, ValueError) as error:
            LOGGER.warning("DM task %s failed: %s", task.request_id, error)
            app.state.activity.append({
                "task": task.task, "request_id": task.request_id, "status": "failed",
                "error": str(error), "latency_ms": round((time.monotonic() - started) * 1000),
            })
            del app.state.activity[:-100]
            raise HTTPException(502 if isinstance(error, httpx.HTTPError) else 422, str(error)) from error

    return app


class DungeonMasterClient:
    def __init__(self, config: ExternalAgentConfig):
        self.config = config

    @property
    def model(self) -> str:
        inference = self.config.local_inference
        selected = (inference.model_alias if inference and inference.enabled
                    else self.config.llm.model_for("reasoning"))
        if not selected:
            raise ValueError("Configure an explicit model for the independent DM")
        return selected

    def headers(self) -> dict[str, str]:
        headers = {}
        if self.config.service_token_environment:
            token = os.environ.get(self.config.service_token_environment)
            if not token:
                raise ValueError(f"Missing DM token environment variable {self.config.service_token_environment}")
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def health(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.config.health_timeout_seconds, trust_env=False) as client:
            response = await client.get(self.config.service_url + "/health", headers=self.headers())
            response.raise_for_status()
            payload = response.json()
        if payload.get("protocol") != "dm-service/0.1" or payload.get("status") != "ready" \
                or payload.get("model") != self.model:
            raise ValueError("Independent DM health does not match the configured model")
        return payload

    async def _request(self, task: Task, messages: list[dict[str, str]], request_id: str,
                       timeout: float, *, config: DungeonMasterConfig | None = None,
                       evidence_ids: list[str] | None = None,
                       model: str | None = None) -> DungeonMasterResult:
        seconds = min(timeout, self.config.llm.timeout_seconds, 300)
        request = DungeonMasterTask(task=task, request_id=request_id, messages=messages,
                                    timeout_seconds=seconds, config=config, evidence_ids=evidence_ids or [],
                                    model=model)
        async with httpx.AsyncClient(timeout=seconds + 5, trust_env=False) as client:
            response = await client.post(
                self.config.service_url + "/tasks", json=request.model_dump(mode="json"),
                headers=self.headers())
            if response.status_code == 422:
                raise ValueError(f"Independent DM rejected its output: {response.text[:2000]}")
            response.raise_for_status()
            result = DungeonMasterResult.model_validate(response.json())
        if result.request_id != request_id:
            raise ValueError("Independent DM returned a result for another request")
        result.metadata.update(model=model or self.model, service_url=self.config.service_url)
        return result

    async def review(self, messages: list[dict[str, str]], request_id: str, timeout: float,
                     config: DungeonMasterConfig,
                     evidence: list[dict[str, Any]]) -> tuple[DungeonMasterReview, dict[str, Any]]:
        result = await self._request("review", messages, request_id, timeout, config=config,
                                     evidence_ids=[event["id"] for event in evidence])
        return DungeonMasterReview.model_validate(result.result), result.metadata

    async def assess(self, messages: list[dict[str, str]], request_id: str,
                     timeout: float, evidence_ids: list[str]) -> tuple[StoryReview, dict[str, Any]]:
        result = await self._request("assessment", messages, request_id, timeout, evidence_ids=evidence_ids)
        review = StoryReview.model_validate(result.result)
        metadata = dict(result.metadata)
        try:
            final_verification = json.loads(messages[-1]["content"]).get("final_verification", {}).get("result", {})
        except (json.JSONDecodeError, AttributeError):
            final_verification = {}
        if review.verdict == "fail" and final_verification.get("status") == "achieved":
            repair_messages = messages + [{
                "role": "user",
                "content": json.dumps({
                    "validation_error": (
                        "Your fail verdict contradicts authoritative final_verification.status=achieved. "
                        "Reconcile the final evidence. Return fail only for a concrete, separately confirmed "
                        "objective violation, or pass when the required goal conditions are complete."
                    ),
                }),
            }]
            repaired = await self._request(
                "assessment", repair_messages, request_id + ":repair", timeout, evidence_ids=evidence_ids)
            review = StoryReview.model_validate(repaired.result)
            metadata = {**metadata, **repaired.metadata, "model_calls": 2}
        return review, metadata

    async def describe(self, task: Literal["adjudication", "action_context", "world_context"],
                       messages: list[dict[str, str]], request_id: str,
                       timeout: float, *,
                       model: str | None = None) -> tuple[ActionContext, dict[str, Any]]:
        result = await self._request(task, messages, request_id, timeout, model=model)
        return ActionContext.model_validate(result.result), result.metadata


class ManagedDungeonMaster:
    def __init__(self, root: Path):
        self.root = root
        self.inference = LocalInferenceManager()
        self.process: subprocess.Popen[bytes] | None = None
        self.log: BinaryIO | None = None

    async def start(self, config: DungeonMasterConfig) -> None:
        agent = config.agent
        if agent is None or not agent.local_inference or not agent.local_inference.enabled:
            return
        address = urlsplit(agent.service_url)
        if (address.scheme != "http" or address.hostname not in {"127.0.0.1", "localhost"}
                or address.path not in {"", "/"}):
            raise ValueError("An engine-managed DM service must use a loopback URL without a path")
        port = address.port
        if port is None or port == agent.local_inference.port_start:
            raise ValueError("Configure distinct explicit DM service and inference ports")
        await asyncio.to_thread(self._stop_orphaned_service_processes, port)
        DungeonMasterClient(agent).headers()
        try:
            url = await self.inference.start(
                "dungeon-master", agent.local_inference, agent.local_inference.port_start)
            python = service_python(self.root)
            command = [
                python, "-m", "npc_sim.dungeon_master_service",
                "--port", str(port), "--llm-url", url, "--model", agent.local_inference.model_alias,
                "--timeout", str(agent.llm.timeout_seconds),
            ]
            if agent.service_token_environment:
                command.extend(["--service-token-environment", agent.service_token_environment])
            if agent.llm.token_environment:
                command.extend(["--llm-token-environment", agent.llm.token_environment])
            self.log = tempfile.TemporaryFile(mode="w+b")
            flags = (
                subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
                if os.name == "nt" else 0
            )
            self.process = subprocess.Popen(
                command, cwd=self.root, stdin=subprocess.DEVNULL,
                stdout=self.log, stderr=subprocess.STDOUT, creationflags=flags)
            deadline = time.monotonic() + 30
            last_error = "No health response"
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    self.log.seek(0)
                    raise RuntimeError("Independent DM exited: " + self.log.read().decode(errors="replace")[-4000:])
                try:
                    await DungeonMasterClient(agent).health()
                    return
                except (httpx.HTTPError, ValueError) as error:
                    last_error = str(error)
                    await asyncio.sleep(.25)
            raise RuntimeError(f"Independent DM service did not become ready within 30 seconds: {last_error}")
        except BaseException:
            await self.stop()
            raise

    @staticmethod
    def _stop_orphaned_service_processes(port: int) -> None:
        if os.name != "nt":
            return
        command = ("Get-CimInstance Win32_Process | Where-Object { "
                   f"$_.CommandLine -match 'npc_sim[.]dungeon_master_service' "
                   f"-and $_.CommandLine -match '--port {port}' "
                   "} | Select-Object -ExpandProperty ProcessId -Unique")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                                capture_output=True, text=True, check=False)
        if result.returncode != 0 and result.stderr.strip():
            raise RuntimeError(result.stderr.strip() or f"Could not inspect DM service port {port}")
        for line in result.stdout.splitlines():
            value = line.strip()
            if not value.isdigit():
                continue
            stop = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                                   f"Stop-Process -Id {int(value)} -ErrorAction Stop"],
                                  capture_output=True, text=True, check=False)
            if stop.returncode != 0 and "Cannot find a process" not in stop.stderr:
                raise RuntimeError(stop.stderr.strip() or f"Could not stop DM service PID {value}")

    async def stop(self) -> None:
        try:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    await asyncio.wait_for(asyncio.to_thread(self.process.wait), timeout=5)
                except asyncio.TimeoutError:
                    self.process.kill()
                    await asyncio.to_thread(self.process.wait)
        finally:
            self.process = None
            if self.log:
                self.log.close()
                self.log = None
            await self.inference.stop_all()


def main() -> None:
    parser = argparse.ArgumentParser(description="Independent evidence-bound Dungeon Master agent")
    parser.add_argument("--port", type=int, default=9104)
    parser.add_argument("--llm-url", default="http://127.0.0.1:9204/v1")
    parser.add_argument("--model", default="dm-qwen3-4b")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--service-token-environment")
    parser.add_argument("--llm-token-environment")
    args = parser.parse_args()
    token = None
    if args.service_token_environment:
        token = os.environ.get(args.service_token_environment)
        if not token:
            parser.error("DM service token environment variable is missing")
    proxy = ProxyConfig(
        base_url=args.llm_url, model=args.model, reasoning_model=args.model,
        text_generation_model=args.model, evaluation_model=args.model,
        token_environment=args.llm_token_environment, timeout_seconds=args.timeout)
    import uvicorn
    uvicorn.run(create_app(proxy_config=proxy, service_token=token), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
