import json

import pytest
from pydantic import SecretStr

from moodle_mcp.auth import Auth
from moodle_mcp.config import Config
from moodle_mcp.errors import MoodleError


def test_explicit_env_file_precedence_and_no_parent_search(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(__import__("os").environ):
        if key.startswith("MOODLE_"):
            monkeypatch.delenv(key)
    (tmp_path / ".env").write_text("MOODLE_URL=https://do-not-load.test\n", encoding="utf-8")
    file = tmp_path / "private.env"
    file.write_text(
        "MOODLE_URL=https://selected.test\nMOODLE_AUTH_MODE=env_credentials\n"
        "MOODLE_USERNAME=fixture\nMOODLE_PASSWORD=fake-password\nMOODLE_AUTO_REAUTH=true\n",
        encoding="utf-8",
    )
    default = Config.load(data_dir=str(tmp_path / "state"))
    assert default.url == "https://e.sfu-kras.ru"
    monkeypatch.setenv("MOODLE_URL", "https://override.test")
    cfg = Config.load(data_dir=str(tmp_path / "state"), env_file=str(file))
    assert cfg.url == "https://override.test"
    assert cfg.auto_reauth and cfg.auth_mode == "env_credentials"
    assert "fake-password" not in repr(cfg)
    assert "password" not in cfg.model_dump()


def test_relative_private_env_file_is_rejected():
    with pytest.raises(MoodleError):
        Config.load(env_file="relative.env")


def test_saved_explicit_env_file_works_on_next_server_start(tmp_path, monkeypatch):
    from moodle_mcp.util import Store

    for key in list(__import__("os").environ):
        if key.startswith("MOODLE_"):
            monkeypatch.delenv(key)
    selected = tmp_path / "private.env"
    selected.write_text(
        "MOODLE_AUTH_MODE=env_credentials\nMOODLE_USERNAME=fixture\n"
        "MOODLE_PASSWORD=fake-password\nMOODLE_AUTO_REAUTH=true\n"
        'MOODLE_ALIASES={"TAD":23039}\n',
        encoding="utf-8",
    )
    directory = tmp_path / "state"
    Store(directory).put("profile:sfu", {"env_file": str(selected), "workspace_root": str(tmp_path / "labs")})
    cfg = Config.load(data_dir=str(directory))
    assert cfg.auto_reauth and cfg.auth_mode == "env_credentials"
    assert cfg.password.get_secret_value() == "fake-password"
    assert cfg.aliases["TAD"] == 23039


def test_remember_login_and_reconnect_from_vault(system):
    site, cfg, auth, service, ws, vault = system
    cfg.auth_mode, cfg.explicit_fields = "keyring", set()
    auth.login("fixture", "fake-password", remember=True)
    assert auth.setting("auth_mode") == "keyring_credentials"
    assert auth.status()["auto_reauth_enabled"] is True
    peer = Auth(cfg, auth.store, auth.client, vault)
    site.valid.clear()
    peer.call("core_enrol_get_users_courses", userid=42)
    assert site.login_count == 2
    assert any(k.startswith("login:") for k in vault.data)
    peer.logout()
    assert not vault.data


def test_token_import_does_not_store_password(system):
    site, cfg, auth, service, ws, vault = system
    cfg.auth_mode, cfg.explicit_fields = "keyring", set()
    auth.import_token("old-secret")
    assert list(vault.data) == ["token:" + auth.identity(auth.ensure())]
    assert auth.status()["remember_login"] is False


def test_download_renews_expired_token_once(renewable, tmp_path):
    site, cfg, auth, service, ws, vault = renewable
    site.valid.clear()
    result = auth.download(
        site.url + "/webservice/pluginfile.php/7/file", tmp_path / "file", 1000, "application/pdf"
    )
    assert result["bytes"] > 0
    assert site.login_count == 2


def test_permission_and_network_errors_do_not_relogin(renewable):
    import httpx

    site, cfg, auth, service, ws, vault = renewable
    original = site.handle

    def denied(request):
        if request.url.path.endswith("server.php") and b"core_course_get_contents" in request.content:
            return httpx.Response(200, json={"exception": "x", "errorcode": "nopermissions"})
        return original(request)

    auth.client.http = httpx.Client(transport=httpx.MockTransport(denied))
    with pytest.raises(MoodleError):
        auth.call("core_course_get_contents", courseid=23039)
    assert site.login_count == 1


def test_public_malformed_credentials_error_does_not_leak(system):
    site, cfg, auth, *_ = system
    cfg.password = SecretStr("fake-password")
    clean = auth.redact(
        {"url": site.url + "/file?token=leaky-secret", "description": "fake-password", "password": "hidden"}
    )
    assert "fake-password" not in json.dumps(clean)
    assert "leaky-secret" not in json.dumps(clean)
