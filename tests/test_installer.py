import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location("moodle_" + name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_staging_excludes_runtime_secrets_and_uses_absolute_interpreter(tmp_path):
    installer = load_script("install")
    source = tmp_path / "clone"
    source.mkdir()
    shutil.copy2(ROOT / "plugin.json", source / "plugin.json")
    shutil.copy2(ROOT / "README.md", source / "README.md")
    for folder in ("src", "skills", "scripts"):
        (source / folder).mkdir()
    (source / ".env").write_text("MOODLE_PASSWORD=do-not-export", encoding="utf-8")
    (source / ".venv").mkdir()
    (source / ".venv/private.txt").write_text("do-not-export", encoding="utf-8")
    install = installer.claim_install_directory(tmp_path / "owned", source)
    marketplace, staged = installer.stage_plugin(
        source, install, Path(sys.executable), "sfu", tmp_path / "state"
    )
    assert not (staged / ".env").exists() and not (staged / ".venv").exists()
    manifest = json.loads((staged / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert manifest["skills"] == "./skills/"
    config = json.loads((staged / ".mcp.json").read_text(encoding="utf-8"))
    assert config["mcpServers"]["moodle"]["command"] == sys.executable
    assert (marketplace / ".agents/plugins/marketplace.json").exists()
    (staged / "old-file").write_text("old", encoding="utf-8")
    installer.stage_plugin(source, install, Path(sys.executable), "sfu", tmp_path / "state")
    assert not (staged / "old-file").exists()


def test_installer_refuses_unowned_populated_directory(tmp_path):
    installer = load_script("install")
    target = tmp_path / "existing"
    target.mkdir()
    (target / "user-file").write_text("keep", encoding="utf-8")
    with pytest.raises(installer.InstallError, match="not owned"):
        installer.claim_install_directory(target, ROOT)
    assert (target / "user-file").read_text(encoding="utf-8") == "keep"


def test_finalize_uses_saved_profile_without_env_credentials(tmp_path, monkeypatch):
    from moodle_mcp.util import Store

    finalizer = load_script("finalize_install")
    directory = tmp_path / "state"
    store = Store(directory)
    store.put(
        "profile:sfu",
        {
            "url": "https://e.sfu-kras.ru",
            "service": "moodle_mobile_app",
            "env_file": str(tmp_path / "not-present.env"),
            "auth_mode": "env_credentials",
            "auto_reauth": True,
        },
    )
    monkeypatch.setenv("MOODLE_PASSWORD", "do-not-use")
    finalizer.configure(
        argparse.Namespace(
            data_dir=str(directory),
            profile="sfu",
            url="https://e.sfu-kras.ru",
            service="moodle_mobile_app",
            workspace_root=str(tmp_path / "labs"),
            install_dir=str(tmp_path / "managed"),
        )
    )
    saved = store.get("profile:sfu")
    assert saved["env_file"] is None and saved["auth_mode"] == "keyring"
    assert "do-not-use" not in json.dumps(saved)


def test_login_process_is_not_captured(tmp_path):
    installer = load_script("install")
    with patch.object(installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        installer.run(["python", "scripts/run_installed.py", "auth", "login"])
    assert run.call_args.kwargs["capture_output"] is False
    assert "input" not in run.call_args.kwargs


@pytest.mark.parametrize("already_connected", [False, True])
def test_installation_validates_login_and_reuses_existing_account(tmp_path, already_connected):
    installer = load_script("install")
    args = argparse.Namespace(
        codex=sys.executable,
        profile="sfu",
        url="https://e.sfu-kras.ru",
        service="moodle_mobile_app",
        workspace_root=str(tmp_path / "labs"),
        install_dir=str(tmp_path / "managed"),
        runtime_dir=None,
        data_dir=str(tmp_path / "data"),
        no_login=False,
    )
    calls = []
    statuses = iter((["ready"] if already_connected else ["missing", "ready"]))

    def fake_run(command, **kwargs):
        calls.append((list(map(str, command)), kwargs))
        if "status" in command:
            return {"auth_state": next(statuses), "fullname": "Fixture User", "auto_reauth_enabled": True}

    with (
        patch.object(installer, "prepare_runtime", return_value=Path(sys.executable)),
        patch.object(installer, "register_plugin", side_effect=lambda c, m, p: m / "plugin"),
        patch.object(installer, "run", side_effect=fake_run),
        patch.object(installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),
    ):
        installer.execute(args, ROOT)
    logins = [(command, kwargs) for command, kwargs in calls if "login" in command]
    assert len(logins) == (0 if already_connected else 1)
    assert all(not kwargs.get("capture", False) for _, kwargs in logins)
    assert not any("password" in str(command).lower() for command, _ in calls)


@pytest.mark.skipif(os.name != "nt" or not shutil.which("codex"), reason="Windows Codex integration")
async def test_one_script_installs_plugin_in_isolated_codex_home_and_reinstalls(tmp_path):
    codex = shutil.which("codex")
    directory = tmp_path / "one installer тест with spaces"
    codex_home = directory / "codex"
    codex_home.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOODLE_")}
    env.update(CODEX_HOME=str(codex_home), PIP_NO_INDEX="1", PYTHONIOENCODING="utf-8")
    subprocess.run(
        [
            codex,
            "mcp",
            "add",
            "moodle",
            "--",
            sys.executable,
            "-m",
            "moodle_mcp",
            "serve",
            "--profile",
            "sfu",
        ],
        env=env,
        capture_output=True,
        check=True,
        timeout=30,
    )
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(ROOT / "install.ps1"),
        "-NoLogin",
        "-NoPythonInstall",
        "-InstallDirectory",
        str(directory / "managed"),
        "-RuntimeDirectory",
        str(Path(sys.executable).parents[1]),
        "-DataDirectory",
        str(directory / "data"),
        "-CodexPath",
        codex,
    ]
    first = subprocess.run(
        command, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120
    )
    assert first.returncode == 0, (first.stdout, first.stderr)
    listing = subprocess.run(
        [codex, "plugin", "list", "--marketplace", "moodle-labs-local", "--json"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    plugin = json.loads(listing.stdout)["installed"][0]
    assert plugin["installed"] and plugin["enabled"]
    raw_config = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert "moodle" not in raw_config.get("mcp_servers", {})
    installed = next((codex_home / "plugins/cache/moodle-labs-local/moodle-labs").iterdir())
    configuration = json.loads((installed / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["moodle"]
    assert (installed / "skills/moodle-mcp/SKILL.md").is_file()
    env["MOODLE_TOKEN"] = "global-token-must-be-ignored"
    env["MOODLE_AUTH_MODE"] = "env_token"
    parameters = StdioServerParameters(
        command=configuration["command"], args=configuration["args"], cwd=str(installed), env=env
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert len((await session.list_tools()).tools) == 9
            status = await session.call_tool("moodle_status", {})
            assert status.structuredContent["auth_state"] == "missing"
            assert status.structuredContent["workspace_mode"] == "project"
            assert status.structuredContent["requires_project_root"] is True
            assert "global-token" not in json.dumps(status.structuredContent)
    subprocess.run(
        [codex, "mcp", "add", "moodle", "--", sys.executable, "-c", "pass"],
        env=env,
        capture_output=True,
        check=True,
        timeout=30,
    )
    # A running MCP process holds its plugin cwd on Windows. An identical reinstall
    # must reuse verified files rather than attempting to remove that active directory.
    helper = subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read(1)"],
        cwd=installed,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert helper.stdout.readline().strip() == b"ready"
        second = subprocess.run(
            command, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120
        )
    finally:
        helper.communicate(b"x", timeout=10)
    assert second.returncode == 0, (second.stdout, second.stderr)
    assert "Updating the existing" in second.stdout
    assert "reusing the verified installation" in second.stdout
    assert "Folder for your labs" not in first.stdout
    raw_config = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert raw_config["mcp_servers"]["moodle"]["args"] == ["-c", "pass"]
