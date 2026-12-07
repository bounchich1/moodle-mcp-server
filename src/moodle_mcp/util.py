from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from filelock import FileLock

from .errors import MoodleError

SENSITIVE = {"token", "wstoken", "privatetoken", "password", "access_token", "sesskey", "key"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def clean_url(value: str) -> str:
    try:
        u = urlsplit(value)
        host = u.hostname or ""
        if u.port:
            host += f":{u.port}"
        return urlunsplit(
            (
                u.scheme,
                host,
                u.path,
                urlencode([(k, v) for k, v in parse_qsl(u.query) if k.lower() not in SENSITIVE]),
                "",
            )
        )
    except ValueError:
        return "[invalid URL]"


def sanitize(value, secrets=()):
    if isinstance(value, dict):
        return {k: sanitize(v, secrets) for k, v in value.items() if k.lower() not in SENSITIVE}
    if isinstance(value, (list, tuple)):
        return [sanitize(v, secrets) for v in value]
    if not isinstance(value, str):
        return value
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[REDACTED]")
    value = re.sub(r'https?://[^\s<>"\']+', lambda m: clean_url(m[0]), value)
    return re.sub(
        r"(?i)((?:ws|private|access_)?token|password|sesskey)(\s*[=:]\s*)[^\s&<>\"']+",
        r"\1\2[REDACTED]",
        value,
    )


def private_directory(path: Path) -> None:
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created and os.name == "nt":
        # A protected DACL inherited by files/children; no plaintext credential fallback.
        import ntsecuritycon
        import win32api
        import win32con
        import win32security

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        acl = win32security.ACL()
        acl.AddAccessAllowedAceEx(
            win32security.ACL_REVISION,
            win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE,
            ntsecuritycon.FILE_ALL_ACCESS,
            sid,
        )
        win32security.SetNamedSecurityInfo(
            str(path),
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            acl,
            None,
        )


def atomic_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(7):
            try:
                os.replace(temporary, path)
                break
            except PermissionError as error:
                # Windows readers/indexers may briefly deny replacement of an otherwise writable file.
                # Keep the old record intact; bound retries so actual permission failures still surface.
                if os.name != "nt" or error.winerror not in {5, 32, 33} or attempt == 6:
                    raise
                time.sleep(0.01 * 2**attempt)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_json(path: Path, default=None):
    for attempt in range(7):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except PermissionError as error:
            # Replacement can also briefly deny new readers on Windows.
            if os.name == "nt" and error.winerror in {5, 32, 33} and attempt < 6:
                time.sleep(0.01 * 2**attempt)
                continue
        except (ValueError, OSError):
            pass
        raise MoodleError(
            "STATE_CORRUPT", "A local state record cannot be read; restore it or rebuild its index."
        ) from None


def safe_name(name: str, max_length: int = 100) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name or name.split(".")[0].upper() in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }:
        name = "_" + (name or "material")
    return name[:max_length].rstrip(" .")


def confined(root: Path, relative: str | Path) -> Path:
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts or ":" in str(relative):
        raise MoodleError("PATH_REJECTED", "A workspace path must be relative and cannot traverse parents.")
    base = root.resolve()
    target = root / relative
    current = target
    while current != root and current != current.parent:
        if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
            raise MoodleError("PATH_REJECTED", "Workspace symlinks and junctions are not allowed.")
        current = current.parent
    if root.is_symlink() or (hasattr(root, "is_junction") and root.is_junction()):
        raise MoodleError("PATH_REJECTED", "The workspace root cannot be a symlink or junction.")
    if not target.resolve().is_relative_to(base):
        raise MoodleError("PATH_REJECTED", "Resolved path leaves the configured workspace root.")
    return target


class Store:
    """Private atomic JSON records. Never store passwords or bearer tokens here."""

    def __init__(self, root: Path):
        self.root = root
        private_directory(root)

    def path(self, key: str) -> Path:
        return self.root / (digest(key) + ".json")

    def get(self, key: str, default=None):
        # A separate record lock serializes short cache reads/replacements on Windows.
        # Transaction locks (profile/workspace) use another namespace and can contain these operations.
        with self.lock("record:" + key):
            return read_json(self.path(key), default)

    def put(self, key: str, value):
        with self.lock("record:" + key):
            atomic_json(self.path(key), value)

    def lock(self, key: str):
        return FileLock(str(self.root / (digest(key) + ".lock")), timeout=120)
