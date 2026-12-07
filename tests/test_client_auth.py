import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from moodle_mcp.auth import Auth
from moodle_mcp.client import MoodleClient, form
from moodle_mcp.errors import MoodleError


def test_form_php_nested_arrays():
    assert form({"courseids": [23], "options": [{"name": "a", "value": True}]}) == {
        "courseids[0]": "23",
        "options[0][name]": "a",
        "options[0][value]": "1",
    }


def test_login_is_post_and_no_secrets_in_metadata(renewable):
    site, cfg, auth, service, ws, vault = renewable
    assert site.login_count == 1
    status = auth.status()
    assert status["auth_state"] == "ready"
    for path in cfg.data_dir.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        for secret in ("fake-password", "new-secret-1", "discard-this"):
            assert secret not in text
    request = next(r for r in site.requests if r.url.path.endswith("token.php"))
    assert request.method == "POST" and not request.url.query


def test_automatic_expiry_is_one_renewal_across_threads(renewable):
    site, cfg, auth, service, ws, vault = renewable
    old = auth._token
    site.valid.remove(old)
    peers = [Auth(cfg, auth.store, auth.client, vault) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda peer: peer.call("core_enrol_get_users_courses", userid=42), peers))
    assert all(result for result in results)
    assert site.login_count == 2


def test_failed_password_blocks_retries_across_restart(renewable):
    site, cfg, auth, service, ws, vault = renewable
    site.valid.clear()
    site.password_valid = False
    for peer in (auth, Auth(cfg, auth.store, auth.client, vault)):
        with pytest.raises(MoodleError):
            peer.call("core_enrol_get_users_courses", userid=42)
    assert site.login_count == 2
    assert auth.profile()["reauth_blocked"] is True


def test_logout_does_not_relogin_from_env(renewable):
    site, cfg, auth, service, ws, vault = renewable
    auth.logout()
    assert auth.status()["auth_state"] == "missing"
    assert not vault.data
    assert site.login_count == 1


def test_allowlist_denies_writes(system):
    _, _, auth, *_ = system
    with pytest.raises(MoodleError, match="allowlist"):
        auth.client.call("mod_assign_save_submission", "old-secret")


def test_http_200_error_is_sanitized(system):
    site, cfg, *_ = system
    client = MoodleClient(
        cfg,
        httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={
                        "exception": "error",
                        "errorcode": "nopermissions",
                        "message": "fake-password token=secret",
                    },
                )
            )
        ),
    )
    with pytest.raises(MoodleError) as error:
        client.call("core_course_get_contents", "secret", courseid=1)
    assert error.value.code == "FORBIDDEN"
    assert "secret" not in json.dumps(error.value.public())


def test_token_only_expired_does_not_login(system):
    site, _, auth, *_ = system
    site.valid.clear()
    with pytest.raises(MoodleError):
        auth.ensure()
    assert site.login_count == 0


def test_cross_account_change_rejected(system):
    site, _, auth, *_ = system
    auth.ensure()
    site.userid = 43
    with pytest.raises(MoodleError, match="Account changed"):
        auth.ensure(refresh=True)
