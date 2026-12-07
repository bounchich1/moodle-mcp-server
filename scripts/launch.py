"""Portable plugin launcher. No downloads or interactive login at MCP startup."""

import os
import subprocess
import sys
from pathlib import Path

if sys.version_info < (3, 12):
    print("Moodle MCP requires Python 3.12 or newer.", file=sys.stderr)
    sys.exit(1)

root = Path(__file__).resolve().parents[1]
private = (
    Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "moodle-mcp/installation/runtime"
)
candidates = (
    [Path(os.environ["MOODLE_RUNTIME_DIRECTORY"])] if os.environ.get("MOODLE_RUNTIME_DIRECTORY") else []
)
candidates += [root / ".venv", private]
interpreters = [d / ("Scripts/python.exe" if os.name == "nt" else "bin/python") for d in candidates]
python = next((p for p in interpreters if p.is_file()), None)
if python is None:
    print(
        "Moodle MCP runtime is missing. Run install.ps1 from your clone in your own PowerShell terminal.",
        file=sys.stderr,
    )
    sys.exit(1)
environment = dict(os.environ)
environment["PYTHONPATH"] = str(root / "src")
sys.exit(subprocess.call([str(python), "-m", "moodle_mcp", *sys.argv[1:]], env=environment))
