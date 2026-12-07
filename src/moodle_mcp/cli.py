from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys

from .auth import Auth
from .client import MoodleClient
from .config import Config
from .connection import Connections
from .errors import MoodleError
from .util import Store


def make_auth(cfg):
    return Auth(cfg, Store(cfg.data_dir), MoodleClient(cfg))


def interactive(auth, *, mode="login", connection_id=None, supplied_env=False):
    if not supplied_env and not sys.stdin.isatty():
        raise MoodleError(
            "AUTH_INTERACTION_UNAVAILABLE", "Open your own interactive terminal for credential entry."
        )
    print(f"Moodle account setup: {auth.cfg.url} (profile {auth.cfg.profile})")
    if connection_id:
        print("Credentials stay in this terminal. Close it or press Ctrl+C to cancel.")
    if mode == "import_token":
        token = getpass.getpass("Web-service token (hidden): ")
        info = auth.validate(token)
        username = password = ""
        remember = False
    else:
        username = auth.cfg.username.get_secret_value() if supplied_env else input("Username: ").strip()
        password = (
            auth.cfg.password.get_secret_value() if supplied_env else getpass.getpass("Password (hidden): ")
        )
        if not username or not password:
            raise MoodleError("AUTH_REQUIRED", "Username and password must both be provided.")
        token = auth.client.login(username, password)
        info = auth.validate(token)
        remember = (
            False
            if supplied_env
            else input("Remember login in the OS vault for automatic reconnection? [y/N]: ").lower() == "y"
        )
    previous = auth.profile()
    switching = previous.get("userid") not in (None, info["userid"])
    allow_switch = False
    if switching:
        if supplied_env:
            raise MoodleError(
                "ACCOUNT_MISMATCH",
                "Configured credentials belong to another account; switch in an interactive terminal.",
            )
        allow_switch = (
            input(f"Switch this profile to {info.get('fullname', info['userid'])}? [y/N]: ").lower() == "y"
        )
    with auth.store.lock(auth.cfg.profile_key):
        auth.persist(
            token,
            info,
            remember=remember,
            username=username,
            password=password,
            allow_switch=allow_switch,
            connection_id=connection_id,
        )
    result = auth.probe()
    print(
        f"Connected: {result['fullname'] or result['userid']}"
        + (" (limited course access)" if result["limited"] else "")
    )
    if remember and (auth.setting("auth_mode") != "keyring_credentials" or not auth.setting("auto_reauth")):
        print(
            "Explicit environment settings override Remember login. Check MOODLE_AUTH_MODE / MOODLE_AUTO_REAUTH."
        )
    return result


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--profile")
    common.add_argument("--workspace-root")
    common.add_argument("--data-dir")
    common.add_argument("--env-file", help="Explicit absolute private env file; never printed")
    top = argparse.ArgumentParser(prog="moodle-mcp")
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", parents=[common])
    auth = commands.add_parser("auth")
    actions = auth.add_subparsers(dest="action", required=True)
    for action in ("configure", "login", "import-token", "status", "logout"):
        actions.add_parser(action, parents=[common])
    helper = actions.add_parser("helper", parents=[common], help="Internal interactive connection helper")
    helper.add_argument("--connection-id", required=True)
    helper.add_argument("--mode", choices=["login", "import_token"], default="login")
    return top


def main(argv=None):
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    for name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    args = parser().parse_args(argv)
    auth = None
    connections = None
    connection_id = getattr(args, "connection_id", None)
    try:
        cfg = Config.load(
            profile=args.profile,
            workspace_root=args.workspace_root,
            data_dir=args.data_dir,
            env_file=args.env_file,
        )
        if args.command == "serve":
            from .server import build_server

            build_server(cfg).run(transport="stdio")
            return 0
        auth = make_auth(cfg)
        if args.action == "configure":
            with auth.store.lock(cfg.profile_key):
                previous = auth.profile()
                auth.store.put(
                    cfg.profile_key,
                    {
                        **previous,
                        "url": cfg.url,
                        "service": cfg.service,
                        "workspace_root": str(cfg.workspace_root) if cfg.workspace_mode == "fixed" else None,
                        "workspace_mode": cfg.workspace_mode,
                        "auth_mode": cfg.auth_mode,
                        "auto_reauth": cfg.auto_reauth,
                        "aliases": cfg.aliases,
                        "env_file": str(cfg.env_file) if cfg.env_file else None,
                    },
                )
            print("Nonsecret profile settings saved. Credentials remain only in the selected provider.")
        elif args.action == "status":
            # This is a machine-readable subprocess boundary. ASCII JSON preserves all
            # Unicode values while remaining valid UTF-8 under Windows legacy code pages.
            print(json.dumps(auth.status(refresh=True), ensure_ascii=True, indent=2))
        elif args.action == "logout":
            auth.logout()
            print(
                "Local credentials removed and automatic login disabled. Remote token revocation is separate."
            )
        else:
            if connection_id:
                connections = Connections(auth)
                state = connections.get(connection_id)
                if state["connection_state"] != "connecting":
                    raise MoodleError("AUTH_REQUIRED", "This connection attempt is no longer active.")
            result = interactive(
                auth,
                mode="import_token" if args.action == "import-token" else getattr(args, "mode", "login"),
                connection_id=connection_id,
                supplied_env=bool(args.env_file) and not connection_id and args.action == "login",
            )
            if connections:
                connections.finish(connection_id, "limited" if result["limited"] else "connected")
    except (KeyboardInterrupt, EOFError):
        if connections:
            connections.finish(connection_id, "cancelled")
        print("Login cancelled.", file=sys.stderr)
        return 130
    except MoodleError as e:
        if connections:
            connections.finish(connection_id, "failed", e.public())
        print(f"{e.code}: {e.message}", file=sys.stderr)
        return 1
    except Exception:
        if connections:
            connections.finish(
                connection_id, "failed", {"code": "INTERNAL_ERROR", "message": "Local login helper failed."}
            )
        print(
            "Local operation failed; verify configuration, OS vault, and file permissions.", file=sys.stderr
        )
        return 1
    finally:
        if auth:
            auth.client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
