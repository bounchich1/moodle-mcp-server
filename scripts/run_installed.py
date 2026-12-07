"""Run the managed install from its saved profile, independent of global Moodle env overrides."""

import os
import sys
from pathlib import Path

for key in list(os.environ):
    if key.startswith("MOODLE_"):
        del os.environ[key]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moodle_mcp.cli import main  # noqa: E402

sys.exit(main())
