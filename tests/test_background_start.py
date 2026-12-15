import json
import os
import socket
import subprocess
from pathlib import Path

import httpx
import pytest


ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(os.name != "nt", reason="Background PowerShell launcher is Windows-specific")
def test_background_backend_starts_and_stops_cleanly(tmp_path):
    data = tmp_path / "test data"
    data.mkdir()
    (data / "config.json").write_bytes((ROOT / "data" / "config.json").read_bytes())
    (data / "dungeon-master.json").write_text('{"enabled": false}', encoding="utf-8")
    env = {**os.environ, "NPCSIM_DATA": str(data)}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
    try:
        started = subprocess.run(
            [*command, str(ROOT / "start.ps1"), "-Background", "-Port", str(port)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=110)
        state_files = list(data.glob("npcsim-background-*.json"))
        assert started.returncode == 0, started.stdout + started.stderr
        assert len(state_files) == 1
        state = json.loads(state_files[0].read_text(encoding="utf-8-sig"))
        assert httpx.get(f"http://127.0.0.1:{port}/api/health", trust_env=False).json()["status"] == "ok"
        visibility_check = """
import ctypes, sys
k = ctypes.WinDLL('kernel32', use_last_error=True)
k.FreeConsole()
if not k.AttachConsole(int(sys.argv[1])):
    raise ctypes.WinError(ctypes.get_last_error())
k.GetConsoleWindow.restype = ctypes.c_void_p
handle = k.GetConsoleWindow()
if not handle:
    raise RuntimeError('No backend console')
ctypes.windll.user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
print(ctypes.windll.user32.IsWindowVisible(handle))
k.FreeConsole()
"""
        visible = subprocess.run(
            [os.sys.executable, "-c", visibility_check, str(state["pid"])],
            capture_output=True, text=True, timeout=10)
        assert visible.returncode == 0, visible.stderr
        assert visible.stdout.strip() == "0"
        stopped = subprocess.run(
            [*command, str(ROOT / "stop.ps1"), "-ProcessId", str(state["pid"])],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert not state_files[0].exists()
        assert "Application shutdown complete" in Path(state["stderr"]).read_text(encoding="utf-8")
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{port}/api/health", trust_env=False)
    finally:
        for state_file in data.glob("npcsim-background-*.json"):
            state = json.loads(state_file.read_text(encoding="utf-8-sig"))
            subprocess.run(
                [*command, str(ROOT / "stop.ps1"), "-ProcessId", str(state["pid"])],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)


@pytest.mark.skipif(os.name != "nt", reason="Background PowerShell launcher is Windows-specific")
def test_stop_refuses_unmatched_process_identity(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    state = data / f"npcsim-background-{os.getpid()}.json"
    state.write_text(json.dumps({"pid": os.getpid(), "start_ticks": "0"}), encoding="utf-8")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "stop.ps1"), "-ProcessId", str(os.getpid())],
        cwd=ROOT, env={**os.environ, "NPCSIM_DATA": str(data)},
        capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert "identity does not match" in result.stderr
    assert state.exists()


@pytest.mark.skipif(os.name != "nt", reason="Background PowerShell launcher is Windows-specific")
def test_background_start_does_not_replace_an_existing_listener(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ROOT / "start.ps1"), "-Background", "-Port", str(port)],
            cwd=ROOT, env={**os.environ, "NPCSIM_DATA": str(tmp_path)},
            capture_output=True, text=True, timeout=15)
        assert result.returncode != 0
        assert "already has a listener" in result.stderr
        assert listener.getsockname()[1] == port
        assert not list(tmp_path.glob("npcsim-background-*.json"))
