import asyncio
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

import httpx

from npc_sim.models import LocalInferenceConfig


class LocalInferenceManager:
    def __init__(self) -> None:
        self._servers: dict[str, tuple[subprocess.Popen[bytes], BinaryIO]] = {}

    @staticmethod
    def command(config: LocalInferenceConfig, port: int,
                environ: dict[str, str] | None = None) -> list[str]:
        values = os.environ if environ is None else environ
        executable_path = Path(config.executable)
        if executable_path.is_file():
            executable = str(executable_path.resolve())
        else:
            executable = shutil.which(config.executable)
        if not executable:
            if config.executable == "llama-server":
                executable = shutil.which("llama")
        if not executable:
            raise RuntimeError(
                f"Cannot find llama.cpp server executable {config.executable!r}. "
                "Add llama-server or llama to PATH, or configure its executable path.")

        model_value = values.get(config.model_path_environment) or config.model_path
        if not model_value:
            raise RuntimeError(
                f"Set {config.model_path_environment} to the full path of a compatible GGUF model file.")
        model_path = Path(model_value).expanduser()
        if not model_path.is_file() or model_path.suffix.lower() != ".gguf":
            raise RuntimeError(
                f"{config.model_path_environment} must point to a GGUF model file, not a directory.")

        command = [executable]
        if Path(executable).stem.lower() == "llama":
            command.append("serve")
        command.extend([
            "--model", str(model_path.resolve()),
            "--host", "127.0.0.1", "--port", str(port),
            "--alias", config.model_alias,
            "--ctx-size", "16384", "--parallel", "1",
        ])
        adapter_values = []
        if config.global_lora_path:
            adapter_values.append(config.global_lora_path)
        if config.lora_path_environment or config.lora_path:
            lora_value = (values.get(config.lora_path_environment)
                          if config.lora_path_environment else None) or config.lora_path
            if not lora_value:
                raise RuntimeError(
                    f"Set {config.lora_path_environment} to the full path of a compatible LoRA GGUF file.")
            adapter_values.append(lora_value)
        for lora_value in dict.fromkeys(adapter_values):
            lora_path = Path(lora_value).expanduser()
            if not lora_path.is_file() or lora_path.suffix.lower() != ".gguf":
                raise RuntimeError(
                    f"LoRA adapter must point to a GGUF file: {lora_value}")
            command.extend(["--lora", str(lora_path.resolve())])
        return command

    async def start(self, actor_id: str, config: LocalInferenceConfig, port: int) -> str:
        await self.stop(actor_id)
        await asyncio.to_thread(self._stop_orphaned_port_processes, port)
        command = self.command(config, port)
        log_file = tempfile.TemporaryFile(mode="w+b")
        flags = (
            subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0)
            if os.name == "nt" else 0
        )
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except OSError:
            log_file.close()
            raise
        self._servers[actor_id] = (process, log_file)
        url = f"http://127.0.0.1:{port}/v1"
        try:
            await self._wait_ready(actor_id, process, config, url)
        except BaseException:
            await self.stop(actor_id)
            raise
        return url

    @staticmethod
    def _stop_orphaned_port_processes(port: int) -> None:
        if os.name != "nt":
            return
        command = ("Get-CimInstance Win32_Process | Where-Object { "
                   f"$_.CommandLine -match '(^|[\\\\/ ])(llama-server|llama)([.]exe)?([ ]|$)' "
                   f"-and $_.CommandLine -match '--port {port}' "
                   "} | Select-Object -ExpandProperty ProcessId -Unique")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                                capture_output=True, text=True, check=False)
        if result.returncode != 0 and result.stderr.strip():
            raise RuntimeError(result.stderr.strip() or f"Could not inspect inference port {port}")
        for line in result.stdout.splitlines():
            value = line.strip()
            if not value.isdigit():
                continue
            stop = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                                   f"Stop-Process -Id {int(value)} -ErrorAction Stop"],
                                  capture_output=True, text=True, check=False)
            if stop.returncode != 0 and "Cannot find a process" not in stop.stderr:
                raise RuntimeError(stop.stderr.strip() or f"Could not stop inference PID {value}")

    async def _wait_ready(self, actor_id: str, process: subprocess.Popen[bytes],
                          config: LocalInferenceConfig, base_url: str) -> None:
        deadline = time.monotonic() + config.startup_timeout_seconds
        async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
            while time.monotonic() < deadline:
                exit_code = process.poll()
                if exit_code is not None:
                    raise RuntimeError(
                        f"llama-server for {actor_id} exited with code {exit_code}: {self._log_tail(actor_id)}")
                try:
                    response = await client.get(base_url + "/models")
                    if response.is_success:
                        model_ids = [
                            entry.get("id") for entry in response.json().get("data", [])
                            if isinstance(entry, dict)
                        ]
                        if config.model_alias not in model_ids:
                            await asyncio.sleep(0.25)
                            continue
                        origin = base_url[:-3] if base_url.endswith("/v1") else base_url
                        adapters = await client.get(origin + "/lora-adapters")
                        if adapters.is_success:
                            loaded = [
                                str(Path(item["path"]).resolve())
                                for item in adapters.json()
                                if isinstance(item, dict) and isinstance(item.get("path"), str)
                            ]
                            expected = []
                            values = os.environ
                            if config.global_lora_path:
                                expected.append(str(Path(config.global_lora_path).resolve()))
                            if config.lora_path_environment or config.lora_path:
                                value = (values.get(config.lora_path_environment)
                                         if config.lora_path_environment else None) or config.lora_path
                                if value:
                                    expected.append(str(Path(value).resolve()))
                            if sorted(loaded) == sorted(set(expected)):
                                return
                except (httpx.RequestError, ValueError):
                    pass
                await asyncio.sleep(0.25)
        raise RuntimeError(
            f"llama-server for {actor_id} did not expose model {config.model_alias!r} "
            f"within {config.startup_timeout_seconds:g} seconds: {self._log_tail(actor_id)}")

    def _log_tail(self, actor_id: str) -> str:
        server = self._servers.get(actor_id)
        if server is None:
            return ""
        log_file = server[1]
        log_file.flush()
        log_file.seek(0, os.SEEK_END)
        size = log_file.tell()
        log_file.seek(max(0, size - 4000))
        return log_file.read().decode("utf-8", errors="replace").strip()

    async def stop(self, actor_id: str) -> None:
        server = self._servers.pop(actor_id, None)
        if server is None:
            return
        process, log_file = server
        try:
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
        finally:
            log_file.close()

    async def stop_all(self) -> None:
        for actor_id in list(self._servers):
            await self.stop(actor_id)
