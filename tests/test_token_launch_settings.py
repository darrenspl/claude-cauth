"""Token launches must not auto-start the browser-login-only Remote Control."""

import json
from pathlib import Path

import pytest

import cauth
import tokenauth


@pytest.mark.parametrize("shim", [False, True])
@pytest.mark.parametrize("settings", [None, "inline", "file", "equals"])
def test_token_launch_disables_remote_control_preserving_settings(tmp_path, monkeypatch, shim, settings):
    tokenauth.save("alice", "sk-ant-oat01-FIXTURE-alice")
    original = {"remoteControlAtStartup": True, "disableRemoteControl": False,
                "env": {"PRIVATE_FIXTURE": "private-value"}, "model": "sonnet"}
    source = tmp_path / "settings.json"
    source.write_text(json.dumps(original))
    args = []
    if settings:
        value = str(source) if settings == "file" else json.dumps(original)
        args = ["--settings=" + value] if settings == "equals" else ["--settings", value]
    args += ["-p", "hello world"]
    if shim:
        monkeypatch.setenv("CAUTH_SHIM", "1")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-FIXTURE-inherited")
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    temporary = []

    def child(argv, **kwargs):
        value = argv[argv.index("--settings") + 1]
        if value.startswith("{"):
            effective = json.loads(value)
        else:
            temporary.append(Path(value))
            effective = json.loads(Path(value).read_text())
        assert effective["remoteControlAtStartup"] is False
        assert effective["disableRemoteControl"] is True
        if settings:
            assert effective["env"] == original["env"]
            assert effective["model"] == "sonnet"
            # Text from the caller stays text on POSIX; a file never moves into the arguments.
            assert value.startswith("{") is (settings != "file" and tokenauth.os.name == "posix")
            assert ("private-value" in " ".join(argv)) is value.startswith("{")
        assert argv[-2:] == ["-p", "hello world"]
        return 17

    monkeypatch.setattr(tokenauth.subprocess, "call", child)
    assert tokenauth.run(args) == 17
    assert json.loads(source.read_text()) == original
    assert all(not p.exists() for p in temporary)


@pytest.mark.parametrize("flag", ["--remote-control", "--rc", "--remote-control=desk", "--rc=desk"])
def test_remote_control_aliases_are_removed(flag):
    assert tokenauth.strip_remote_control([flag, "-p", "hello"]) == ["-p", "hello"]


def test_remote_control_text_after_option_separator_is_preserved():
    assert tokenauth.strip_remote_control(["--", "--remote-control"]) == ["--", "--remote-control"]


@pytest.mark.parametrize("value", ["missing-file", "{invalid-json", ""])
def test_invalid_launch_settings_fail_without_exposing_content(value):
    with pytest.raises(cauth.CauthError, match="Cannot read --settings as a JSON object"):
        with tokenauth.token_launch_args(["--settings", value]):
            pytest.fail("must not launch with discarded settings")


def test_settings_last_value_wins_and_temporary_file_is_removed_on_failure(tmp_path):
    source = tmp_path / "original.json"
    source.write_text('{"model":"sonnet"}')
    with pytest.raises(RuntimeError):
        with tokenauth.token_launch_args([
            "--settings", "missing-earlier-file", "--settings", str(source),
            "--", "--settings=prompt-text",
        ]) as args:
            target = Path(args[1])
            assert json.loads(target.read_text())["model"] == "sonnet"
            assert args[-2:] == ["--", "--settings=prompt-text"]
            if tokenauth.os.name == "posix":
                assert target.stat().st_mode & 0o777 == 0o600
            raise RuntimeError("child failed")
    assert not target.exists()


def test_settings_text_too_long_for_one_argument_uses_a_file():
    # Each letter becomes six characters, so text that fit on the way in may not fit on the way out.
    with tokenauth.token_launch_args(["--settings", json.dumps({"note": "é" * 30000}, ensure_ascii=False)]) as args:
        assert json.loads(Path(args[1]).read_text())["note"] == "é" * 30000


def test_path_launch_with_api_key_keeps_caller_settings(monkeypatch):
    monkeypatch.setenv("CAUTH_SHIM", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    args = ["--settings", '{"model":"sonnet"}', "-p", "hello"]
    def child(argv, **kwargs):
        assert argv == ["/fixture/claude", *args]
        return 0
    monkeypatch.setattr(tokenauth.subprocess, "call", child)
    assert tokenauth.run(args) == 0
