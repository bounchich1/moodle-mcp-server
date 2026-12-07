import json
import os
import subprocess
import sys

import pytest
from test_installer import ROOT, load_script


def test_captured_python_status_uses_utf8_despite_legacy_parent_environment():
    installer = load_script("install")
    expected = {"fullname": "Василий Тестовый", "workspace": "C:/Учёба/Лабораторные"}
    environment = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1251"}
    code = "import json; print(json.dumps(" + repr(expected) + ", ensure_ascii=False))"
    result = installer.run([sys.executable, "-c", code], capture=True, env=environment)
    assert result == expected
    assert environment["PYTHONUTF8"] == "0" and environment["PYTHONIOENCODING"] == "cp1251"


def test_non_utf8_stderr_does_not_break_valid_json_stdout():
    installer = load_script("install")
    code = "import sys; sys.stderr.buffer.write(b'\\xc2\\x00'); sys.stdout.buffer.write(b'{\"ok\": true}')"
    assert installer.run([sys.executable, "-c", code], capture=True) == {"ok": True}


@pytest.mark.parametrize("output", [b"", b"\xc2invalid-json-private-value", b"not-json", None])
def test_invalid_or_missing_result_is_a_controlled_error(output):
    installer = load_script("install")
    with pytest.raises(installer.InstallError) as error:
        installer.parse_json_output(output)
    assert "private-value" not in str(error.value)


def test_invalid_utf8_child_output_does_not_raise_readerthread_or_none_type_error():
    installer = load_script("install")
    with pytest.raises(installer.InstallError, match="invalid UTF-8 JSON"):
        installer.run(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xc2invalid')"], capture=True
        )


def test_auth_status_json_survives_cp1251_redirected_stdout_without_real_credentials(tmp_path):
    # Exercise the actual CLI status serializer with a Cyrillic name, but no account or vault access.
    code = """
import json
from types import SimpleNamespace
from moodle_mcp import cli
cli.Config.load = lambda **kwargs: object()
cli.make_auth = lambda cfg: SimpleNamespace(
    status=lambda **kwargs: {"auth_state": "ready", "fullname": "Василий Тестовый"},
    client=SimpleNamespace(close=lambda: None))
raise SystemExit(cli.main(["auth", "status"]))
"""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("MOODLE_")}
    environment.update(PYTHONUTF8="0", PYTHONIOENCODING="cp1251", PYTHONPATH=str(ROOT / "src"))
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, env=environment, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.isascii()
    assert json.loads(result.stdout.decode("utf-8"))["fullname"] == "Василий Тестовый"
