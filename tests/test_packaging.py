import json
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def test_packaged_plugin_launcher_and_archive_contents(tmp_path):
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(root / "scripts/package.py")], check=True, capture_output=True)
    archive_path = root / "dist/moodle-labs-0.3.2.zip"
    destination = tmp_path / "plugin with spaces"
    with ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert "plugin.json" in names and "mcp.json" in names
        assert "install.ps1" in names and "scripts/install.py" in names
        assert not any(n.endswith((".env", "available-methods.txt")) for n in names)
        assert not any(n.startswith((".venv/", "tests/", ".state/", ".test-")) for n in names)
        assert not any(n.endswith((".env", ".pyc")) for n in names)
        archive.extractall(destination)
    manifest = json.loads((destination / "plugin.json").read_text(encoding="utf-8"))
    assert (destination / manifest["extensions"]["com.openai"]["onboardingSkill"]).is_file()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOODLE_")}
    env["MOODLE_RUNTIME_DIRECTORY"] = str(Path(sys.executable).parents[1])
    env["MOODLE_DATA_DIR"] = str(tmp_path / "private")
    env["MOODLE_WORKSPACE_ROOT"] = str(tmp_path / "work")
    command = StdioServerParameters(
        command=sys.executable,
        args=[str(destination / "scripts/launch.py"), "serve"],
        env=env,
        cwd=str(destination),
    )
    async with stdio_client(command) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert len((await session.list_tools()).tools) == 9
            assert (await session.call_tool("moodle_status", {})).structuredContent["auth_state"] == "missing"
