import os
import sys
from pathlib import Path


def service_python(root: Path) -> str:
    if os.name == "nt":
        venv = root / ".venv" / "Scripts"
        candidate = (venv / "pythonw.exe" if (venv / "python.exe").is_file()
                     else Path(sys.executable).with_name("pythonw.exe"))
        if candidate.is_file():
            return str(candidate)
        raise RuntimeError("Cannot start a windowless service: pythonw.exe was not found.")
    candidate = root / ".venv" / "Scripts" / "python.exe"
    return str(candidate) if candidate.exists() else sys.executable
