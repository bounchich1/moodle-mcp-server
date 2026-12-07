from __future__ import annotations

import json

from .client import READ_FUNCTIONS, MoodleClient
from .config import Config
from .errors import MoodleError
from .util import Store, digest, now, sanitize


class Vault:
    def __init__(self, service: str):
        self.service = service

    def backend(self):
        import keyring

        backend = keyring.get_keyring()
        module = type(backend).__module__
        if not any(
            module.startswith(x)
            for x in (
                "keyring.backends.Windows",
                "keyring.backends.macOS",
                "keyring.backends.SecretService",
                "keyring.backends.kwallet",
            )
        ):
            raise MoodleError(
                "VAULT_UNAVAILABLE",
                "A supported OS credential store is unavailable; no plaintext fallback is used.",
            )
        return backend

    def get(self, name):
        try:
            return self.backend().get_password(self.service, name)
        except MoodleError:
            raise
        except Exception:
            raise MoodleError("VAULT_UNAVAILABLE", "The OS credential store could not be read.") from None

    def set(self, name, value):
        try:
            self.backend().set_password(self.service, name, value)
        except MoodleError:
            raise
        except Exception:
            raise MoodleError("VAULT_UNAVAILABLE", "The OS credential store could not be updated.") from None

    def delete(self, name):
        if self.get(name) is not None:
            try:
                self.backend().delete_password(self.service, name)
            except Exception:
                raise MoodleError(
                    "VAULT_UNAVAILABLE", "The OS credential store could not be cleared."
                ) from None


class Auth:
    def __init__(self, cfg: Config, store: Store, client: MoodleClient, vault=None):
        self.cfg, self.store, self.client = cfg, store, client
        self.vault = vault or Vault(cfg.keyring_service)
        self._token = ""
        self._info = None

    def profile(self):
        data = self.store.get(self.cfg.profile_key, {})
        if (
            data.get("url", self.cfg.url) != self.cfg.url
            or data.get("service", self.cfg.service) != self.cfg.service
        ):
            raise MoodleError(
                "ACCOUNT_MISMATCH",
                "This profile belongs to a different Moodle installation/service; choose a new profile.",
            )
        return data

    def setting(self, name):
        return (
            getattr(self.cfg, name)
            if name in self.cfg.explicit_fields
            else self.profile().get(name, getattr(self.cfg, name))
        )

    def token(self):
        if self.setting("auth_mode") == "env_token":
            return self.cfg.token.get_secret_value()
        name = self.profile().get("credential_id")
        return (self.vault.get("token:" + name) or "") if name else ""

    def credentials(self):
        mode = self.setting("auth_mode")
        if mode == "env_credentials":
            return self.cfg.username.get_secret_value(), self.cfg.password.get_secret_value()
        if mode == "keyring_credentials":
            name = self.profile().get("credential_id")
            value = self.vault.get("login:" + name) if name else None
            if value:
                try:
                    data = json.loads(value)
                    return data["username"], data["password"]
                except (ValueError, KeyError):
                    raise MoodleError(
                        "VAULT_UNAVAILABLE", "The remembered login record is invalid."
                    ) from None
        return "", ""

    def validate(self, token: str):
        info = self.client.call("core_webservice_get_site_info", token)
        if not isinstance(info, dict) or not isinstance(info.get("userid"), int) or info["userid"] <= 0:
            raise MoodleError("UNEXPECTED_CONTENT", "Site info did not include a valid account identity.")
        if info.get("siteurl", self.cfg.url).rstrip("/") != self.cfg.url:
            raise MoodleError("ACCOUNT_MISMATCH", "The token identifies a different Moodle installation.")
        return info

    def identity(self, info):
        return digest([self.cfg.url, self.cfg.service, info["userid"]])

    def persist(
        self,
        token,
        info,
        *,
        remember=False,
        username="",
        password="",
        allow_switch=False,
        mode=None,
        connection_id=None,
    ):
        # Caller holds profile lock; connection completion also checks generation under that lock.
        previous = self.profile()
        if connection_id:
            attempt = self.store.get("connection:" + connection_id, {})
            if attempt.get("state") != "connecting" or attempt.get("generation") != previous.get(
                "generation", 0
            ):
                raise MoodleError("AUTH_REQUIRED", "The login attempt was cancelled or superseded.")
            import time

            if time.time() >= attempt.get("deadline", 0):
                raise MoodleError("AUTH_REQUIRED", "The login attempt has expired.")
        if previous.get("userid") not in (None, info["userid"]) and not allow_switch:
            raise MoodleError(
                "ACCOUNT_MISMATCH",
                "This token belongs to another account; confirm the switch in the login terminal.",
            )
        credential_id = self.identity(info)
        if mode != "env_token":
            self.vault.set("token:" + credential_id, token)
        if remember:
            self.vault.set("login:" + credential_id, json.dumps({"username": username, "password": password}))
        elif mode not in {"env_credentials", "keyring_credentials"}:
            self.vault.delete("login:" + credential_id)
        metadata = {k: info.get(k) for k in ("userid", "fullname", "username", "release", "downloadfiles")}
        metadata["functions"] = [
            f["name"] for f in info.get("functions", []) if isinstance(f, dict) and "name" in f
        ]
        self.store.put(
            self.cfg.profile_key,
            {
                **previous,
                **metadata,
                "url": self.cfg.url,
                "service": self.cfg.service,
                "credential_id": credential_id,
                "logged_out": False,
                "workspace_root": str(self.cfg.workspace_root)
                if self.cfg.workspace_mode == "fixed"
                else None,
                "workspace_mode": self.cfg.workspace_mode,
                "auth_mode": mode or ("keyring_credentials" if remember else "keyring"),
                "auto_reauth": remember if mode is None else bool(self.setting("auto_reauth")),
                "reauth_blocked": False,
                "last_validated_at": now(),
            },
        )
        self._token, self._info = token, info

    def login(self, username, password, remember=False, allow_switch=False, connection_id=None):
        token = self.client.login(username, password)
        info = self.validate(token)
        with self.store.lock(self.cfg.profile_key):
            self.persist(
                token,
                info,
                remember=remember,
                username=username,
                password=password,
                allow_switch=allow_switch,
                connection_id=connection_id,
            )
        return self.probe()

    def import_token(self, token, allow_switch=False, connection_id=None):
        info = self.validate(token)
        with self.store.lock(self.cfg.profile_key):
            self.persist(token, info, allow_switch=allow_switch, connection_id=connection_id)
        return self.probe()

    def renew(self, failed_token=""):
        with self.store.lock(self.cfg.profile_key):
            profile = self.profile()
            if profile.get("logged_out") or profile.get("reauth_blocked"):
                raise MoodleError("AUTH_REQUIRED", "Automatic login is disabled until explicit reconnection.")
            current = self.token()
            if current and current != failed_token:
                self._info = self.validate(current)
                self._token = current
                return current
            if failed_token and not self.setting("auto_reauth"):
                raise MoodleError(
                    "AUTH_REQUIRED", "The token expired; automatic reconnection is not enabled."
                )
            username, password = self.credentials()
            if not username or not password:
                raise MoodleError(
                    "AUTH_REQUIRED",
                    "No renewable credentials are configured.",
                    next_action="Run plugin setup or moodle-mcp auth login.",
                )
            try:
                token = self.client.login(username, password)
                info = self.validate(token)
                self.persist(token, info, mode=self.setting("auth_mode"))
            except MoodleError:
                self.store.put(self.cfg.profile_key, {**profile, "reauth_blocked": True})
                raise
            return token

    def ensure(self, refresh=False):
        profile = self.profile()
        if profile.get("logged_out"):
            raise MoodleError("AUTH_REQUIRED", "This profile is logged out; explicitly reconnect it.")
        token = self.token()
        if not token:
            token = self.renew()
        if refresh or self._info is None or token != self._token:
            try:
                info = self.validate(token)
            except MoodleError as e:
                if e.code != "AUTH_REQUIRED":
                    raise
                token = self.renew(token)
                info = self.validate(token)
            if profile.get("userid") not in (None, info["userid"]):
                raise MoodleError(
                    "ACCOUNT_MISMATCH", "Account changed; reconnect explicitly before accessing cached work."
                )
            self._token, self._info = token, info
            with self.store.lock(self.cfg.profile_key):
                meta = self.profile()
                self.store.put(
                    self.cfg.profile_key,
                    {
                        **meta,
                        "url": self.cfg.url,
                        "service": self.cfg.service,
                        "userid": info["userid"],
                        "fullname": info.get("fullname"),
                        "last_validated_at": now(),
                    },
                )
        return self._info

    @property
    def account(self):
        # Coursework identity is site/user; service remains part of the credential key only.
        return digest([self.cfg.url, self.ensure()["userid"]])

    def call(self, function, **params):
        info = self.ensure()
        available = {x["name"] for x in info.get("functions", [])}
        if function not in available:
            raise MoodleError(
                "FUNCTION_UNAVAILABLE", "This Moodle service does not advertise the required function."
            )
        try:
            return self.client.call(function, self._token, **params)
        except MoodleError as e:
            if e.code != "AUTH_REQUIRED":
                raise
            token = self.renew(self._token)
            try:
                return self.client.call(function, token, **params)
            except MoodleError as replacement_error:
                if replacement_error.code == "AUTH_REQUIRED":
                    with self.store.lock(self.cfg.profile_key):
                        self.store.put(self.cfg.profile_key, {**self.profile(), "reauth_blocked": True})
                raise

    def download(self, url, target, limit, mime):
        self.ensure()
        failed_token = self._token
        try:
            return self.client.download(url, failed_token, target, limit, mime)
        except MoodleError as e:
            if e.code not in {"FORBIDDEN", "AUTH_REQUIRED", "UNEXPECTED_CONTENT"}:
                raise
            # File endpoints may encode an expired token as an HTML/403 response.
            # Verify identity before deciding to relogin; a file permission error is not expiry.
            try:
                self.validate(failed_token)
            except MoodleError as validation_error:
                if validation_error.code != "AUTH_REQUIRED":
                    raise
                token = self.renew(failed_token)
                return self.client.download(url, token, target, limit, mime)
            raise e

    def probe(self):
        info = self.ensure()
        features = {
            name: any(x.get("name") == name for x in info.get("functions", [])) for name in READ_FUNCTIONS
        }
        limited = not all(features[x] for x in ("core_enrol_get_users_courses", "core_course_get_contents"))
        if features["core_enrol_get_users_courses"]:
            try:
                self.call("core_enrol_get_users_courses", userid=info["userid"])
            except MoodleError as e:
                if e.code not in {"FORBIDDEN", "FUNCTION_UNAVAILABLE"}:
                    raise
                limited = True
        return {
            "userid": info["userid"],
            "fullname": info.get("fullname", ""),
            "release": info.get("release"),
            "features": features,
            "downloadfiles": bool(info.get("downloadfiles")),
            "limited": limited,
        }

    def status(self, refresh=False):
        result = {"profile": self.cfg.profile, "site_url": self.cfg.url, "token_expires_at": None}
        try:
            self.ensure(refresh)
            result.update(
                auth_state="ready", **self.probe(), last_validated_at=self.profile().get("last_validated_at")
            )
        except MoodleError as e:
            result.update(
                auth_state="unverified" if e.retryable else "missing",
                error=e.public(),
                login_action="Run plugin setup or moodle-mcp auth login.",
            )
        result.update(
            remember_login=self.setting("auth_mode") == "keyring_credentials",
            auto_reauth_enabled=bool(self.setting("auto_reauth"))
            and not self.profile().get("logged_out", False),
            reauth_blocked=bool(self.profile().get("reauth_blocked")),
        )
        return result

    def redact(self, value):
        return sanitize(
            value, [self._token, self.cfg.password.get_secret_value(), self.cfg.token.get_secret_value()]
        )

    def logout(self):
        with self.store.lock(self.cfg.profile_key):
            profile = self.profile()
            name = profile.get("credential_id")
            if name:
                self.vault.delete("token:" + name)
                self.vault.delete("login:" + name)
            self.store.put(
                self.cfg.profile_key,
                {
                    "url": self.cfg.url,
                    "service": self.cfg.service,
                    "logged_out": True,
                    "auto_reauth": False,
                    "workspace_mode": self.cfg.workspace_mode,
                    "workspace_root": str(self.cfg.workspace_root)
                    if self.cfg.workspace_mode == "fixed"
                    else None,
                    "generation": profile.get("generation", 0) + 1,
                },
            )
            self._token, self._info = "", None
