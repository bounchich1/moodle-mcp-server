from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .errors import MoodleError
from .util import now


class Connections:
    def __init__(self, auth, launcher=None):
        self.auth, self.store, self.cfg = auth, auth.store, auth.cfg
        self.launcher = launcher or self.launch

    def launch(self, connection_id, mode):
        if os.name != "nt":
            raise MoodleError(
                "AUTH_INTERACTION_UNAVAILABLE",
                "Automatic terminal launch currently requires Windows.",
                next_action="Run moodle-mcp auth login in your own terminal.",
            )
        args = [
            sys.executable,
            "-m",
            "moodle_mcp",
            "auth",
            "helper",
            "--profile",
            self.cfg.profile,
            "--data-dir",
            str(self.cfg.data_dir),
            "--connection-id",
            connection_id,
            "--mode",
            mode,
        ]
        if self.cfg.workspace_mode == "fixed":
            args += ["--workspace-root", str(self.cfg.workspace_root)]
        if self.cfg.env_file:
            args += ["--env-file", str(self.cfg.env_file)]
        # The child has its own console. No PIPE or inherited MCP stdio handles.
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        environment["MOODLE_URL"], environment["MOODLE_SERVICE"] = self.cfg.url, self.cfg.service
        process = subprocess.Popen(
            args,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            close_fds=True,
            env=environment,
            cwd=str(Path(__file__).resolve().parents[2]),
        )
        return process.pid

    @staticmethod
    def alive(pid):
        if os.name != "nt" or not pid:
            return True
        import win32api
        import win32process

        try:
            process = win32api.OpenProcess(0x1000, False, pid)
            try:
                return win32process.GetExitCodeProcess(process) == 259
            finally:
                process.Close()
        except Exception:
            # A missing process is gone; access denied is inconclusive, so leave it to expiry.
            import ctypes

            return ctypes.windll.kernel32.GetLastError() == 5

    def key(self):
        return "active_connection:" + self.cfg.profile

    def get(self, connection_id):
        data = self.store.get("connection:" + connection_id)
        if not data or data["profile"] != self.cfg.profile:
            raise MoodleError("NOT_FOUND", "Unknown connection attempt for this profile.")
        ended = not self.alive(data.get("pid"))
        superseded = data.get("generation") != self.auth.profile().get("generation", 0)
        if data["state"] == "connecting" and (time.time() >= data["deadline"] or ended or superseded):
            with self.store.lock(self.cfg.profile_key):
                data = self.store.get("connection:" + connection_id)
                if data["state"] == "connecting":
                    data["state"] = (
                        "cancelled"
                        if superseded
                        else ("expired" if time.time() >= data["deadline"] else "cancelled")
                    )
                    self.store.put("connection:" + connection_id, data)
        return {
            "connection_id": connection_id,
            "connection_state": data["state"],
            "started_at": data["started_at"],
            "expires_at": datetime.fromtimestamp(data["deadline"], timezone.utc).isoformat(),
            "next_poll_after_ms": 2000 if data["state"] == "connecting" else None,
            "error": data.get("error"),
        }

    def connect(self, mode="login", force=False):
        if mode not in {"login", "import_token"}:
            raise MoodleError("INVALID_ARGUMENT", "Connection mode must be login or import_token.")
        if not force:
            status = self.auth.status()
            if status["auth_state"] == "ready":
                return {"connection_state": "limited" if status["limited"] else "connected", **status}
        with self.store.lock("connection_launcher:" + self.cfg.profile):
            active = self.store.get(self.key())
            if active:
                previous = self.get(active)
                if previous["connection_state"] == "connecting":
                    return previous
            connection_id = uuid.uuid4().hex
            with self.store.lock(self.cfg.profile_key):
                profile = self.auth.profile()
                generation = profile.get("generation", 0) + 1
                self.store.put(self.cfg.profile_key, {**profile, "generation": generation})
                self.store.put(
                    "connection:" + connection_id,
                    {
                        "profile": self.cfg.profile,
                        "generation": generation,
                        "state": "connecting",
                        "started_at": now(),
                        "deadline": time.time() + 900,
                    },
                )
                self.store.put(self.key(), connection_id)
            try:
                pid = self.launcher(connection_id, mode)
                if isinstance(pid, int):
                    with self.store.lock(self.cfg.profile_key):
                        attempt = self.store.get("connection:" + connection_id)
                        self.store.put("connection:" + connection_id, {**attempt, "pid": pid})
            except (OSError, MoodleError):
                self.finish(
                    connection_id,
                    "failed",
                    {
                        "code": "AUTH_INTERACTION_UNAVAILABLE",
                        "message": "Could not open the login terminal; run moodle-mcp auth login manually.",
                    },
                )
            return self.get(connection_id)

    def finish(self, connection_id, state, error=None):
        with self.store.lock(self.cfg.profile_key):
            data = self.store.get("connection:" + connection_id)
            if not data or data["state"] != "connecting":
                return
            if time.time() >= data["deadline"]:
                state = "expired"
            if data["generation"] != self.auth.profile().get("generation", 0):
                state = "cancelled"
            self.store.put("connection:" + connection_id, {**data, "state": state, "error": error})
