"""Choose and save nonsecret installation preferences in the user's own terminal."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moodle_mcp.auth import Auth  # noqa: E402
from moodle_mcp.client import MoodleClient  # noqa: E402
from moodle_mcp.config import Config  # noqa: E402
from moodle_mcp.errors import MoodleError  # noqa: E402
from moodle_mcp.util import Store  # noqa: E402


def configure(args):
    store = Store(Path(args.data_dir))
    chosen = args.workspace_root
    workspace = Path(os.path.expandvars(chosen)).expanduser().resolve() if chosen else None
    if workspace and workspace.is_relative_to(Path(args.install_dir).resolve()):
        raise MoodleError(
            "PATH_REJECTED", "Choose a lab folder outside the managed application installation."
        )
    cfg = Config(
        url=args.url,
        service=args.service,
        profile=args.profile,
        workspace_root=workspace or Path.home() / "moodle-labs",
        workspace_mode="fixed" if workspace else "project",
        data_dir=Path(args.data_dir),
    )
    auth = Auth(cfg, store, MoodleClient(cfg))
    try:
        with store.lock(cfg.profile_key):
            previous = auth.profile()
            mode = previous.get("auth_mode", "keyring")
            if mode not in {"keyring", "keyring_credentials"}:
                mode = "keyring"
            store.put(
                cfg.profile_key,
                {
                    **previous,
                    "url": cfg.url,
                    "service": cfg.service,
                    "workspace_root": str(workspace) if workspace else None,
                    "workspace_mode": "fixed" if workspace else "project",
                    "env_file": None,
                    "auth_mode": mode,
                    "auto_reauth": bool(previous.get("auto_reauth"))
                    if mode == "keyring_credentials"
                    else False,
                },
            )
        if workspace:
            workspace.mkdir(parents=True, exist_ok=True)
            print(f"Fixed lab folder saved: {workspace}")
        else:
            print(
                "Labs will use the current project folder from each Codex chat; no global lab folder is saved."
            )
        print("Account credentials will be entered privately and kept in Windows Credential Manager.")
    finally:
        auth.client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--service", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--install-dir", required=True)
    parser.add_argument("--workspace-root")
    try:
        configure(parser.parse_args())
        return 0
    except MoodleError as error:
        print(f"{error.code}: {error.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
