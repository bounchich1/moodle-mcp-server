"""One-command installer orchestration. Standard library only, until runtime is prepared."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

ROOT_FILES = (
    "README.md",
    "requirements.lock",
    "install.ps1",
)
MARKETPLACE = "moodle-labs-local"
PLUGIN_ID = "moodle-labs@" + MARKETPLACE


class InstallError(Exception):
    pass


def run(command, *, capture=False, env=None, cwd=None):
    environment = dict(os.environ if env is None else env)
    if capture:
        # Windows Python otherwise writes redirected stdout with the active ANSI code page.
        # Set the child's protocol encoding explicitly, independently of the parent console.
        environment.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    result = subprocess.run([str(x) for x in command], capture_output=capture, env=environment, cwd=cwd)
    if result.returncode:
        # Do not dump captured CLI/config output; it could describe another server's secret environment.
        raise InstallError(f"Command failed ({result.returncode}): {Path(str(command[0])).name} {command[1]}")
    if capture:
        return parse_json_output(result.stdout)
    return None


def parse_json_output(output):
    # Capture raw bytes so a decoder error cannot crash a Windows subprocess reader thread.
    # Never include the raw payload in an error: another MCP entry may contain credentials.
    if not isinstance(output, (str, bytes, bytearray)) or not output:
        raise InstallError("An installation command returned no JSON result. Rerun setup to retry.")
    try:
        text = bytes(output).decode("utf-8-sig") if isinstance(output, (bytes, bytearray)) else output
        return json.loads(text)
    except (UnicodeError, ValueError):
        raise InstallError(
            "An installation command returned invalid UTF-8 JSON. Rerun setup to retry."
        ) from None


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".pending")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def plugin_fingerprint(path):
    value = hashlib.sha256()
    for file in sorted(path.rglob("*")):
        if file.is_file() and file.name != ".moodle-source.sha256" and "__pycache__" not in file.parts:
            value.update(file.relative_to(path).as_posix().encode("utf-8"))
            value.update(b"\0")
            value.update(file.read_bytes())
    return value.hexdigest()


def claim_install_directory(path, source):
    path = path.resolve()
    if path == path.parent or path == source.resolve():
        raise InstallError("Choose a dedicated installation directory, separate from the clone.")
    marker = path / ".moodle-installer.json"
    if path.exists() and any(path.iterdir()) and not marker.exists():
        raise InstallError(
            "Installation directory is populated and not owned by this installer; choose another."
        )
    path.mkdir(parents=True, exist_ok=True)
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("owner") != "moodle-labs":
                raise InstallError("Installation ownership marker does not match Moodle Labs.")
        except ValueError:
            raise InstallError("Installation ownership marker is invalid.") from None
    else:
        write_json(marker, {"owner": "moodle-labs", "schema_version": 1})
    return path


def prepare_runtime(source, runtime):
    runtime = runtime.resolve()
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.exists():
        if runtime.exists() and any(runtime.iterdir()):
            raise InstallError("Runtime directory is populated but has no virtual-environment Python.")
        print("Preparing an isolated Python runtime...", flush=True)
        venv.EnvBuilder(with_pip=True).create(runtime)
    fingerprint = hashlib.sha256((source / "requirements.lock").read_bytes()).hexdigest()
    marker = runtime / ".moodle-requirements.sha256"
    if not marker.exists() or marker.read_text().strip() != fingerprint:
        print("Installing pinned runtime dependencies...", flush=True)
        run(
            [
                python,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-r",
                source / "requirements.lock",
            ]
        )
        marker.write_text(fingerprint, encoding="ascii")
    run([python, "-m", "pip", "check"])
    run([python, "-c", "import mcp, httpx, keyring, bs4, markdownify, filelock"])
    return python


def stage_plugin(source, install_dir, python, profile, data_dir):
    marketplace = install_dir / "marketplace"
    marketplace.mkdir(exist_ok=True)
    target = marketplace / "plugin"
    temporary = Path(tempfile.mkdtemp(prefix=".plugin-pending-", dir=install_dir))
    backup = install_dir / ".plugin-previous"
    if backup.exists():
        if not target.exists():
            os.replace(backup, target)
        else:
            # Only an owned, exact backup path under the managed directory is removed.
            if backup.resolve().parent != install_dir.resolve() or backup.is_symlink():
                raise InstallError("Unsafe previous plugin path.")
            shutil.rmtree(backup)
    try:
        for name in ROOT_FILES:
            if (source / name).is_file():
                shutil.copy2(source / name, temporary / name)
        for directory in ("src", "skills", "scripts"):
            for path in (source / directory).rglob("*"):
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and "__pycache__" not in path.parts
                    and path.suffix in {".py", ".ps1", ".md", ".yaml"}
                ):
                    destination = temporary / path.relative_to(source)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, destination)
        portable = json.loads((source / "plugin.json").read_text(encoding="utf-8"))
        extension = portable["extensions"]["com.openai"]
        # The supported Codex compatibility format permits a pinned absolute runtime executable.
        # This avoids relying on the GUI's stale PATH after Python has just been installed.
        manifest = {k: portable[k] for k in ("name", "version", "description")}
        manifest.update(extension, skills="./skills/", mcpServers="./.mcp.json")
        write_json(temporary / ".codex-plugin/plugin.json", manifest)
        write_json(
            temporary / ".mcp.json",
            {
                "mcpServers": {
                    "moodle": {
                        "command": str(python),
                        "args": [
                            "scripts/run_installed.py",
                            "serve",
                            "--profile",
                            profile,
                            "--data-dir",
                            str(data_dir),
                        ],
                        "cwd": ".",
                    }
                }
            },
        )
        readme = temporary / "README.md"
        readme.write_text(
            readme.read_text(encoding="utf-8")
            .replace("](plugin.json)", "](.codex-plugin/plugin.json)")
            .replace("](mcp.json)", "](.mcp.json)"),
            encoding="utf-8",
        )
        (temporary / ".moodle-source.sha256").write_text(plugin_fingerprint(temporary), encoding="ascii")
        if target.exists():
            if target.is_symlink() or target.resolve().parent != marketplace.resolve():
                raise InstallError("Unsafe installed plugin path.")
            os.replace(target, backup)
        os.replace(temporary, target)
        if backup.exists():
            if backup.resolve().parent != install_dir.resolve() or backup.is_symlink():
                raise InstallError("Unsafe previous plugin path.")
            shutil.rmtree(backup)
    finally:
        if temporary.exists() and temporary.resolve().parent == install_dir.resolve():
            shutil.rmtree(temporary)
    write_json(
        marketplace / ".agents/plugins/marketplace.json",
        {
            "name": MARKETPLACE,
            "interface": {"displayName": "Moodle Labs"},
            "plugins": [
                {
                    "name": "moodle-labs",
                    "source": {"source": "local", "path": "./plugin"},
                    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                    "category": "Productivity",
                }
            ],
        },
    )
    return marketplace, target


def register_plugin(codex, marketplace, profile):
    # Read before enabling the plugin: plugin MCP entries can shadow a direct entry with the same name.
    previous = subprocess.run([str(codex), "mcp", "get", "moodle", "--json"], capture_output=True)
    run([codex, "plugin", "marketplace", "add", marketplace, "--json"], capture=True)
    listing = run([codex, "plugin", "list", "--marketplace", MARKETPLACE, "--json"], capture=True)
    current = next((p for p in listing.get("installed", []) if p.get("pluginId") == PLUGIN_ID), None)
    if current:
        print("Updating the existing Moodle Labs plugin; account data stays outside its cache.", flush=True)
    receipt_path = marketplace.parent / ".codex-installed.json"
    fingerprint = (marketplace / "plugin/.moodle-source.sha256").read_text(encoding="ascii")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.exists() else {}
    cached = Path(receipt.get("installedPath", marketplace / ".not-installed"))
    reuse = (
        current
        and current.get("installed")
        and current.get("enabled")
        and receipt.get("source_hash") == fingerprint
        and receipt.get("version") == current.get("version")
        and (cached / ".moodle-source.sha256").is_file()
        and (cached / ".moodle-source.sha256").read_text(encoding="ascii") == fingerprint
        and plugin_fingerprint(cached) == fingerprint
    )
    # Native add updates the versioned cache. Removing first fails on Windows while
    # the current MCP process holds the old plugin directory as its working directory.
    if reuse:
        print("Plugin files are current; reusing the verified installation.", flush=True)
        installed = receipt
    else:
        try:
            installed = run([codex, "plugin", "add", PLUGIN_ID, "--json"], capture=True)
        except InstallError:
            raise InstallError(
                "Codex could not refresh its plugin cache. Close Codex, rerun setup in PowerShell, then reopen Codex."
            ) from None
        write_json(receipt_path, {**installed, "source_hash": fingerprint})
    listing = run([codex, "plugin", "list", "--marketplace", MARKETPLACE, "--json"], capture=True)
    if not any(
        p.get("pluginId") == PLUGIN_ID and p.get("installed") and p.get("enabled")
        for p in listing.get("installed", [])
    ):
        raise InstallError("Codex did not report the Moodle plugin as installed and enabled.")
    # Migrate only the direct registration matching this package and the selected profile.
    if previous.returncode == 0:
        try:
            data = parse_json_output(previous.stdout)
            args = data.get("transport", {}).get("args", [])
            old_profile = args[args.index("--profile") + 1] if "--profile" in args else "sfu"
            if "moodle_mcp" in args and old_profile == profile:
                print(
                    "Replacing the earlier direct Moodle MCP entry with the plugin registration.", flush=True
                )
                run([codex, "mcp", "remove", "moodle"], capture=False)
        except (InstallError, ValueError, IndexError, TypeError):
            pass
    path = Path(installed["installedPath"])
    if (
        not (path / ".codex-plugin/plugin.json").is_file()
        or not (path / "skills/moodle-mcp/SKILL.md").is_file()
    ):
        raise InstallError("Codex's installed plugin is missing its manifest or unified skill.")
    return path


def execute(args, source=None):
    source = source or Path(__file__).resolve().parents[1]
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "moodle-mcp"
    install_dir = claim_install_directory(Path(args.install_dir or base / "installation"), source)
    runtime = Path(args.runtime_dir or install_dir / "runtime").resolve()
    data_dir = Path(args.data_dir or base).resolve()
    codex = str(Path(args.codex).resolve())
    preflight = subprocess.run([codex, "plugin", "add", "--help"], capture_output=True)
    if preflight.returncode:
        raise InstallError("Update Codex: this installer requires the plugin add command.")
    python = prepare_runtime(source, runtime)
    marketplace, staged = stage_plugin(source, install_dir, python, args.profile, data_dir)
    environment = {k: v for k, v in os.environ.items() if not k.startswith("MOODLE_")}
    configure = [
        python,
        staged / "scripts/finalize_install.py",
        "--profile",
        args.profile,
        "--url",
        args.url,
        "--service",
        args.service,
        "--data-dir",
        data_dir,
        "--install-dir",
        install_dir,
    ]
    if args.workspace_root:
        configure += ["--workspace-root", args.workspace_root]
    run(configure, env=environment)
    print("Installing Moodle Labs and its unified skill in Codex...", flush=True)
    installed = register_plugin(codex, marketplace, args.profile)
    if not args.no_login:
        account_command = [python, installed / "scripts/run_installed.py", "auth"]
        account_options = ["--profile", args.profile, "--data-dir", data_dir]
        status = run(
            [*account_command, "status", *account_options], capture=True, env=environment, cwd=installed
        )
        if status.get("auth_state") != "ready":
            # Inherit the user's own console; never capture or pipe credential input.
            run([*account_command, "login", *account_options], env=environment, cwd=installed)
            status = run(
                [*account_command, "status", *account_options], capture=True, env=environment, cwd=installed
            )
        if status.get("auth_state") != "ready":
            raise InstallError(
                "Plugin installed, but the saved login could not be validated. Rerun to reconnect."
            )
        print("Validated Moodle account: " + str(status.get("fullname") or status.get("userid")), flush=True)
        print(
            "Automatic token reconnection: "
            + ("enabled" if status.get("auto_reauth_enabled") else "disabled"),
            flush=True,
        )
    print("\nMoodle Labs plugin and skill are installed and enabled.", flush=True)
    print(
        "Login skipped; run this script without -NoLogin to connect."
        if args.no_login
        else "Login validated. Account credentials stay in your own Windows credential store.",
        flush=True,
    )
    print("Restart Codex, then ask: ТАД, практическая 3", flush=True)
    return installed


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install the Moodle plugin and privately log in.")
    parser.add_argument("--codex", required=True)
    parser.add_argument("--profile", default="sfu")
    parser.add_argument("--url", default="https://e.sfu-kras.ru")
    parser.add_argument("--service", default="moodle_mobile_app")
    for name in ("workspace-root", "install-dir", "runtime-dir", "data-dir"):
        parser.add_argument("--" + name)
    parser.add_argument("--no-login", action="store_true")
    args = parser.parse_args(argv)
    try:
        execute(args)
        return 0
    except InstallError as error:
        print(
            f"Setup did not complete: {error}. Rerun the same script to retry. "
            "Account credentials are never written into the clone.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError):
        print(
            "Setup could not access a required path or configuration. Check installation locations and rerun.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("Setup cancelled. Rerun the same script to continue.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
