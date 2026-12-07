import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from moodle_mcp.config import Config
from moodle_mcp.connection import Connections
from moodle_mcp.server import build_server


async def test_project_mode_rejects_missing_context_without_using_saved_folder(system, tmp_path):
    site, cfg, auth, *_ = system
    cfg.workspace_mode = "project"
    cfg.workspace_root = tmp_path / "old-global"
    server = build_server(cfg, auth)
    result = await server.call_tool("moodle_prepare_workspace", {"course_id": 23039, "cmid": 701})
    assert result.isError and result.structuredContent["error"]["code"] == "PROJECT_REQUIRED"
    assert not cfg.workspace_root.exists()
    listing = await server.call_tool("moodle_list_work", {"course_id": 23039, "include_state": False})
    assert not listing.isError
    status = await server.call_tool("moodle_status", {})
    assert status.structuredContent["requires_project_root"] is True


async def test_concurrent_projects_keep_folders_handles_and_progress_separate(system, tmp_path):
    site, cfg, auth, *_ = system
    cfg.workspace_mode = "project"
    server = build_server(cfg, auth)
    roots = [tmp_path / "project A", tmp_path / "project B"]
    for root in roots:
        root.mkdir()
    results = await asyncio.gather(
        *(
            server.call_tool(
                "moodle_prepare_workspace", {"course_id": 23039, "cmid": 701, "project_root": str(root)}
            )
            for root in roots
        )
    )
    assert all(not result.isError for result in results), [
        result.structuredContent.get("error") for result in results
    ]
    first, second = [result.structuredContent for result in results]
    assert first["workspace_id"] != second["workspace_id"]
    for data, root in zip((first, second), roots):
        assert Path(data["workspace_path"]).is_relative_to(root)
        assert data["project_root"] == str(root.resolve())
    update = {
        "workspace_id": first["workspace_id"],
        "expected_state_revision": first["state_revision"],
        "status": "blocked",
        "reviewed_source_revision": first["source_revision"],
        "missing_inputs": ["Need variant"],
        "project_root": str(roots[0]),
    }
    saved = await server.call_tool("moodle_update_work", update)
    assert not saved.isError
    wrong_project = await server.call_tool("moodle_update_work", {**update, "project_root": str(roots[1])})
    assert wrong_project.isError and wrong_project.structuredContent["error"]["code"] == "PROJECT_MISMATCH"
    rows = [
        await server.call_tool("moodle_list_work", {"course_id": 23039, "project_root": str(root)})
        for root in roots
    ]
    assert rows[0].structuredContent["work_items"][0]["local"]["status"] == "blocked"
    assert rows[1].structuredContent["work_items"][0]["local"]["status"] == "not_started"
    again = await server.call_tool(
        "moodle_prepare_workspace", {"course_id": 23039, "cmid": 701, "project_root": str(roots[0])}
    )
    assert again.structuredContent["workspace_id"] == first["workspace_id"]
    assert again.structuredContent["local"]["status"] == "blocked"


@pytest.mark.parametrize("value", [".", "relative/path"])
async def test_project_folder_must_be_absolute(system, value):
    site, cfg, auth, *_ = system
    cfg.workspace_mode = "project"
    result = await build_server(cfg, auth).call_tool(
        "moodle_prepare_workspace", {"course_id": 23039, "cmid": 701, "project_root": value}
    )
    assert result.structuredContent["error"]["code"] == "PATH_REJECTED"


def test_login_preserves_project_mode_without_saving_a_global_folder(system, monkeypatch):
    site, cfg, auth, service, ws, vault = system
    cfg.workspace_mode, cfg.auth_mode, cfg.explicit_fields = "project", "keyring", set()
    auth.login("fixture", "fake-password", remember=True)
    assert auth.profile()["workspace_mode"] == "project"
    assert auth.profile()["workspace_root"] is None
    for name in list(os.environ):
        if name.startswith("MOODLE_"):
            monkeypatch.delenv(name)
    loaded = Config.load(profile="sfu", data_dir=str(cfg.data_dir))
    assert loaded.workspace_mode == "project"
    explicit = Config.load(profile="sfu", data_dir=str(cfg.data_dir), workspace_root=str(cfg.workspace_root))
    assert explicit.workspace_mode == "fixed"
    monkeypatch.setenv("MOODLE_WORKSPACE_ROOT", str(cfg.workspace_root))
    assert Config.load(profile="sfu", data_dir=str(cfg.data_dir)).workspace_mode == "fixed"
    monkeypatch.delenv("MOODLE_WORKSPACE_ROOT")
    auth.logout()
    assert Config.load(profile="sfu", data_dir=str(cfg.data_dir)).workspace_mode == "project"


def test_reconnection_terminal_does_not_pin_a_project_globally(system):
    if sys.platform != "win32":
        pytest.skip("Windows terminal")
    site, cfg, auth, *_ = system
    cfg.workspace_mode = "project"
    with patch("moodle_mcp.connection.subprocess.Popen") as launch:
        Connections(auth).launch("attempt", "login")
    assert "--workspace-root" not in launch.call_args.args[0]
