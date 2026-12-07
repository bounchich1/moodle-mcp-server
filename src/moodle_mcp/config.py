from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from .errors import MoodleError
from .util import Store


class Config(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    url: str = "https://e.sfu-kras.ru"
    service: str = "moodle_mobile_app"
    profile: str = "sfu"
    workspace_root: Path
    workspace_mode: Literal["fixed", "project"] = "fixed"
    data_dir: Path
    auth_mode: str = "keyring"
    auto_reauth: bool = False
    keyring_service: str = "moodle-mcp"
    username: SecretStr = Field(default=SecretStr(""), exclude=True)
    password: SecretStr = Field(default=SecretStr(""), exclude=True)
    token: SecretStr = Field(default=SecretStr(""), exclude=True)
    env_file: Path | None = None
    max_file_mb: int = Field(default=100, ge=1, le=2048)
    max_prepare_mb: int = Field(default=500, ge=1, le=10240)
    max_prepare_files: int = Field(default=100, ge=1, le=1000)
    aliases: dict[str, int] = Field(default_factory=dict)
    explicit_fields: set[str] = Field(default_factory=set, exclude=True)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        u = urlsplit(value)
        if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("Moodle URL must be an HTTPS installation URL without credentials or query")
        return value.rstrip("/")

    @field_validator("profile", "service")
    @classmethod
    def validate_identifier(cls, value):
        if not re.fullmatch(r"[\w.-]{1,80}", value):
            raise ValueError("Invalid profile or service identifier")
        return value

    @field_validator("auth_mode")
    @classmethod
    def validate_mode(cls, value):
        if value not in {"keyring", "keyring_credentials", "env_token", "env_credentials"}:
            raise ValueError("Unknown authentication mode")
        return value

    @field_validator("workspace_root", "data_dir", "env_file")
    @classmethod
    def absolute_path(cls, value):
        if value is not None and not value.is_absolute():
            raise ValueError("Paths must be absolute")
        return value

    @property
    def profile_key(self):
        return f"profile:{self.profile}"

    @classmethod
    def load(cls, *, profile=None, workspace_root=None, data_dir=None, env_file=None):
        selected = env_file or os.environ.get("MOODLE_ENV_FILE")
        if selected and not Path(selected).is_absolute():
            raise MoodleError("CONFIG_ERROR", "The explicitly selected env file must use an absolute path.")
        if selected and not Path(selected).is_file():
            raise MoodleError("CONFIG_ERROR", "The explicitly selected env file does not exist.")
        values = {**(dotenv_values(selected) if selected else {}), **os.environ}
        chosen = profile or values.get("MOODLE_PROFILE", "sfu")
        directory = Path(
            data_dir
            or values.get("MOODLE_DATA_DIR")
            or Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "moodle-mcp"
        )
        if not directory.is_absolute():
            raise MoodleError("CONFIG_ERROR", "The private data directory must use an absolute path.")
        saved = Store(directory).get(f"profile:{chosen}", {})
        # A previously configured file was explicitly selected by the user; never search for .env files.
        if not selected and saved.get("env_file"):
            selected = saved["env_file"]
            if not Path(selected).is_absolute() or not Path(selected).is_file():
                raise MoodleError("CONFIG_ERROR", "The saved private env-file location is unavailable.")
            values = {**dotenv_values(selected), **os.environ}
        fields = {}
        for field in cls.model_fields:
            key = "MOODLE_" + field.upper()
            if key in values and values[key] is not None:
                fields[field] = values[key]
        fields["explicit_fields"] = set(fields)
        fields.update(
            profile=chosen,
            data_dir=directory,
            workspace_root=workspace_root
            or fields.get("workspace_root")
            or saved.get("workspace_root")
            or str(Path.home() / "moodle-labs"),
            env_file=selected,
        )
        if workspace_root or (
            "workspace_root" in fields["explicit_fields"]
            and "workspace_mode" not in fields["explicit_fields"]
        ):
            fields["workspace_mode"] = "fixed"
        for field in ("auth_mode", "auto_reauth", "url", "service", "aliases", "workspace_mode"):
            if field not in fields and field in saved:
                fields[field] = saved[field]
        if isinstance(fields.get("aliases"), str):
            try:
                fields["aliases"] = json.loads(fields["aliases"])
            except ValueError:
                raise MoodleError(
                    "CONFIG_ERROR", "MOODLE_ALIASES must be a JSON object mapping names to course IDs."
                ) from None
        try:
            return cls(**fields)
        except ValueError:
            raise MoodleError(
                "CONFIG_ERROR", "Invalid configuration; check HTTPS URL, absolute paths, modes, and limits."
            ) from None
