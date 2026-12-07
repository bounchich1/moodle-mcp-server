import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from moodle_mcp.connection import Connections
from moodle_mcp.errors import MoodleError
from moodle_mcp.server import build_server


def test_connection_reuses_one_attempt_and_expires(system):
    site, cfg, auth, *_ = system
    launches = []
    connections = Connections(auth, lambda *args: launches.append(args))
    first = connections.connect(force=True)
    second = connections.connect(force=True)
    assert first["connection_id"] == second["connection_id"]
    assert len(launches) == 1
    data = auth.store.get("connection:" + first["connection_id"])
    data["deadline"] = time.time() - 1
    auth.store.put("connection:" + first["connection_id"], data)
    assert connections.get(first["connection_id"])["connection_state"] == "expired"


def test_cancelled_helper_cannot_store_late_token(system):
    site, cfg, auth, service, ws, vault = system
    connections = Connections(auth, lambda *args: None)
    attempt = connections.connect(force=True)
    connections.finish(attempt["connection_id"], "cancelled")
    cfg.explicit_fields = set()
    cfg.auth_mode = "keyring"
    with pytest.raises(MoodleError, match="cancelled"):
        auth.import_token("old-secret", connection_id=attempt["connection_id"])
    assert not vault.data


def test_logout_cancels_pending_connection_and_disables_auto_login(renewable):
    site, cfg, auth, *_ = renewable
    connections = Connections(auth, lambda *args: None)
    attempt = connections.connect(force=True)
    auth.logout()
    assert connections.get(attempt["connection_id"])["connection_state"] == "cancelled"
    assert auth.status()["auto_reauth_enabled"] is False


def test_terminal_launch_has_separate_console_and_no_pipe_capture(system):
    if os.name != "nt":
        pytest.skip("Windows launcher")
    site, cfg, auth, *_ = system
    cfg.workspace_root.mkdir()
    with patch("moodle_mcp.connection.subprocess.Popen") as popen:
        Connections(auth).launch("attempt", "login")
    args, kwargs = popen.call_args
    assert kwargs["creationflags"] == subprocess.CREATE_NEW_CONSOLE
    assert kwargs["close_fds"] is True
    assert "stdout" not in kwargs and "stdin" not in kwargs and "stderr" not in kwargs
    assert "old-secret" not in str(args) and "fake-password" not in str(args)


async def test_all_nine_tools_and_real_workflow_in_process(system):
    site, cfg, auth, *_ = system
    server = build_server(cfg, auth)
    tools = await server.list_tools()
    assert len(tools) == 9
    assert all(t.outputSchema for t in tools)
    prepared = await server.call_tool("moodle_prepare_workspace", {"course_id": 23039, "cmid": 701})
    assert prepared.isError is False, prepared
    data = prepared.structuredContent
    assert json.loads(prepared.content[0].text) == data
    assert Path(data["instructions_path"]).exists()
    saved = await server.call_tool(
        "moodle_update_work",
        {
            "workspace_id": data["workspace_id"],
            "expected_state_revision": data["state_revision"],
            "status": "blocked",
            "reviewed_source_revision": data["source_revision"],
            "missing_inputs": ["Need student variant"],
        },
    )
    assert saved.isError is False, saved
    listing = await server.call_tool("moodle_list_work", {"course_id": 23039})
    assert listing.structuredContent["work_items"][0]["local"]["status"] == "blocked"
    bad = await server.call_tool("moodle_read_material", {"material_id": "missing"})
    assert bad.isError is True
    assert bad.structuredContent["error"]["code"] == "NOT_FOUND"


async def test_actual_stdio_subprocess_initializes_without_credentials(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOODLE_")}
    parameters = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "moodle_mcp",
            "serve",
            "--workspace-root",
            str(tmp_path / "work"),
            "--data-dir",
            str(tmp_path / "private"),
        ],
        env=env,
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert len((await session.list_tools()).tools) == 9
            status = await session.call_tool("moodle_status", {})
            assert not status.isError, status
            assert status.structuredContent["auth_state"] == "missing"
            assert json.loads(status.content[0].text) == status.structuredContent


def test_cli_returns_failure_status_without_printing_secrets(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOODLE_")}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "moodle_mcp",
            "auth",
            "login",
            "--data-dir",
            str(tmp_path / "private"),
            "--workspace-root",
            str(tmp_path / "work"),
        ],
        capture_output=True,
        text=True,
        env=env,
        input="",
        timeout=20,
    )
    assert result.returncode == 1
    assert "interactive terminal" in result.stderr
