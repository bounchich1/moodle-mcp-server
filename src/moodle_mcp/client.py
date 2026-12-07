from __future__ import annotations

import hashlib
import time
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from .config import Config
from .errors import MoodleError
from .util import SENSITIVE

READ_FUNCTIONS = frozenset(
    {
        "core_webservice_get_site_info",
        "core_enrol_get_users_courses",
        "core_course_get_contents",
        "mod_assign_get_assignments",
        "mod_assign_get_submission_status",
        "mod_page_get_pages_by_courses",
        "mod_resource_get_resources_by_courses",
        "mod_folder_get_folders_by_courses",
        "mod_url_get_urls_by_courses",
        "core_completion_get_activities_completion_status",
    }
)


def form(values, prefix="") -> dict[str, str]:
    result = {}
    if isinstance(values, dict):
        for key, value in values.items():
            result.update(form(value, f"{prefix}[{key}]" if prefix else str(key)))
    elif isinstance(values, (list, tuple)):
        for index, value in enumerate(values):
            result.update(form(value, f"{prefix}[{index}]"))
    elif values is not None:
        result[prefix] = str(int(values)) if isinstance(values, bool) else str(values)
    return result


class MoodleClient:
    def __init__(self, config: Config, http: httpx.Client | None = None):
        self.cfg = config
        self.http = http or httpx.Client(
            timeout=httpx.Timeout(30, connect=10),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=3, max_keepalive_connections=3),
        )

    def close(self):
        self.http.close()

    def _json(self, endpoint: str, values: dict, retries: int = 0):
        for attempt in range(retries + 1):
            try:
                response = self.http.post(self.cfg.url + endpoint, data=form(values))
            except httpx.RequestError:
                if attempt < retries:
                    time.sleep(0.25 * 2**attempt)
                    continue
                raise MoodleError(
                    "NETWORK_ERROR", "Moodle could not be reached.", True, "Retry when connectivity returns."
                ) from None
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < retries:
                    delay = response.headers.get("Retry-After", "")
                    time.sleep(min(float(delay), 5) if delay.isdigit() else 0.25 * 2**attempt)
                    continue
                raise MoodleError(
                    "RATE_LIMITED" if response.status_code == 429 else "NETWORK_ERROR",
                    "Moodle temporarily rejected the request.",
                    True,
                )
            if response.status_code in {401, 403}:
                raise MoodleError("FORBIDDEN", "Moodle denied this request; check account/service access.")
            if response.status_code != 200 or len(response.content) > 20 * 1024**2:
                raise MoodleError("MOODLE_ERROR", "Moodle returned an unexpected HTTP response.")
            try:
                data = response.json()
            except ValueError:
                raise MoodleError(
                    "UNEXPECTED_CONTENT", "Expected JSON; Moodle returned a login page or other content."
                ) from None
            if isinstance(data, dict) and (
                data.get("exception") or data.get("error") or data.get("errorcode")
            ):
                code = str(data.get("errorcode", ""))
                if code in {"invalidtoken", "expiredtoken", "invalidlogin"}:
                    raise MoodleError(
                        "AUTH_REQUIRED",
                        "Moodle rejected the token or login credentials.",
                        next_action="Reconnect the account or correct the configured credentials.",
                    )
                if code in {"servicenotavailable", "wsfunctionnotavailable", "invalidfunction"}:
                    raise MoodleError(
                        "FUNCTION_UNAVAILABLE",
                        "The configured Moodle service does not provide this function.",
                    )
                if code in {
                    "accessexception",
                    "nopermissions",
                    "requireloginerror",
                    "notingroup",
                    "restrictedcontextexception",
                }:
                    raise MoodleError(
                        "FORBIDDEN", "This activity or function is not accessible to the current account."
                    )
                if code in {
                    "requirecorrectaccess",
                    "usernotfullysetup",
                    "forcepasswordchangenotice",
                    "mfa_required",
                }:
                    raise MoodleError(
                        "AUTH_UNSUPPORTED",
                        "Moodle requires an interactive account action.",
                        next_action="Sign in through the university site, then reconnect or import a token.",
                    )
                raise MoodleError(
                    "MOODLE_ERROR", "Moodle rejected the request; check parameters and site configuration."
                )
            return data

    def login(self, username: str, password: str) -> str:
        data = self._json(
            "/login/token.php", {"username": username, "password": password, "service": self.cfg.service}
        )
        if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not data["token"]:
            raise MoodleError(
                "AUTH_UNSUPPORTED",
                "Moodle did not return a web-service token.",
                next_action="Use token import if the site requires browser/SSO login.",
            )
        return data["token"]

    def call(self, function: str, token: str, **params):
        if function not in READ_FUNCTIONS:
            raise MoodleError("FORBIDDEN", "This function is outside the read-only coursework allowlist.")
        return self._json(
            "/webservice/rest/server.php",
            {"wstoken": token, "wsfunction": function, "moodlewsrestformat": "json", **params},
            retries=2,
        )

    def file_url(self, url: str) -> str:
        source, base = urlsplit(url), urlsplit(self.cfg.url)
        if (source.scheme, source.hostname, source.port) != (base.scheme, base.hostname, base.port):
            raise MoodleError("PATH_REJECTED", "File URL must belong to the configured HTTPS Moodle origin.")
        if source.username or source.password:
            raise MoodleError("PATH_REJECTED", "Credentials are not allowed in file URLs.")
        install = base.path.rstrip("/")
        path = source.path
        if any(part in {".", ".."} for part in unquote(path).replace("\\", "/").split("/")):
            raise MoodleError("PATH_REJECTED", "File URL cannot traverse paths.")
        if path.startswith(install + "/pluginfile.php/"):
            path = install + "/webservice" + path[len(install) :]
        if not path.startswith(install + "/webservice/pluginfile.php/"):
            raise MoodleError(
                "PATH_REJECTED", "Only Moodle web-service file endpoints can receive the token."
            )
        return urlunsplit(
            (
                source.scheme,
                source.netloc,
                path,
                urlencode([(k, v) for k, v in parse_qsl(source.query) if k.lower() not in SENSITIVE]),
                "",
            )
        )

    def download(self, url: str, token: str, target: Path, limit: int, expected_mime: str = "") -> dict:
        url = self.file_url(url)
        try:
            for _ in range(4):
                # Token is constructed here only, never persisted in source descriptors or errors.
                u = urlsplit(url)
                request_url = urlunsplit(
                    (u.scheme, u.netloc, u.path, urlencode(parse_qsl(u.query) + [("token", token)]), "")
                )
                with self.http.stream("GET", request_url) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        url = self.file_url(urljoin(url, response.headers.get("Location", "")))
                        continue
                    if response.status_code in {401, 403}:
                        raise MoodleError("FORBIDDEN", "Moodle denied the file download.")
                    if response.status_code != 200:
                        raise MoodleError(
                            "DOWNLOAD_FAILED", "Moodle returned an unsuccessful file response.", True
                        )
                    mime = response.headers.get("content-type", "").split(";")[0]
                    length = response.headers.get("content-length", "")
                    if length.isdigit() and int(length) > limit:
                        raise MoodleError("DOWNLOAD_LIMIT", "File exceeds the configured byte budget.")
                    sha = hashlib.sha256()
                    size = 0
                    prefix = b""
                    with target.open("wb") as f:
                        for chunk in response.iter_bytes(65536):
                            size += len(chunk)
                            if size > limit:
                                raise MoodleError(
                                    "DOWNLOAD_LIMIT", "File exceeds the configured byte budget."
                                )
                            prefix = (prefix + chunk)[:1024]
                            sha.update(chunk)
                            f.write(chunk)
                    head = prefix.lstrip().lower()
                    if (
                        "html" in mime or head.startswith((b"<!doctype html", b"<html"))
                    ) and expected_mime != "text/html":
                        raise MoodleError(
                            "UNEXPECTED_CONTENT", "Expected a file; received an HTML login/error page."
                        )
                    if expected_mime == "application/pdf" and not prefix.startswith(b"%PDF-"):
                        raise MoodleError("UNEXPECTED_CONTENT", "Downloaded content is not a PDF.")
                    if not size:
                        raise MoodleError("UNEXPECTED_CONTENT", "Downloaded file is empty.")
                    return {"bytes": size, "sha256": sha.hexdigest(), "mime_type": mime}
            raise MoodleError("DOWNLOAD_FAILED", "Too many file redirects.")
        except httpx.RequestError:
            raise MoodleError("NETWORK_ERROR", "File download could not reach Moodle.", True) from None
