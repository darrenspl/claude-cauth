"""A file swap is not successful until Claude accepts the selected login."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import cauth
import diagnostics
from conftest import make_credentials, make_logged_out_credentials


def test_claude_probe_is_a_real_bounded_print_request(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="CAUTH_OK\n", stderr="")

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-FIXTURE")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-FIXTURE")
    monkeypatch.setattr(cauth.subprocess, "run", fake_run)

    result = cauth.run_claude_probe(timeout_seconds=17)

    assert result.ok
    assert result.returncode == 0
    assert result.output == "CAUTH_OK"
    assert cauth.Path(seen["argv"][0]).stem.lower() == "claude"
    assert seen["argv"][1] == "-p"
    assert "--model" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--model") + 1] == "haiku"
    assert "--tools" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--tools") + 1] == ""
    assert "--no-session-persistence" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--mcp-config") + 1] == (
        '{"mcpServers":{}}'
    )
    assert seen["kwargs"]["capture_output"] is True
    assert seen["kwargs"]["timeout"] == 17
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["kwargs"]["env"]
    assert "ANTHROPIC_API_KEY" not in seen["kwargs"]["env"]


def test_claude_probe_preserves_the_error_but_redacts_tokens(monkeypatch):
    def fake_run(_argv, **_kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                "OAuth session expired and could not be refreshed "
                "sk-ant-oat01-FIXTURE-public-test-1\n"
            ),
        )

    monkeypatch.setattr(cauth.subprocess, "run", fake_run)

    result = cauth.run_claude_probe()

    assert not result.ok
    assert "OAuth session expired" in result.output
    assert "NEVER-SHOW-THIS" not in result.output
    assert "[REDACTED_TOKEN]" in result.output


@pytest.mark.parametrize(
    "output, kind",
    [
        ("Failed to authenticate: OAuth token revoked. Log in again.", "sign_in_required"),
        ("OAuth token has been revoked", "sign_in_required"),
        ("OAuth access token has been revoked", "sign_in_required"),
        ("OAuth access token is invalid", "sign_in_required"),
        ("Failed to authenticate. API Error: 401 Invalid bearer token", "sign_in_required"),
        ("API Error: Unable to connect to API (ECONNREFUSED)", "unavailable"),
        ("API Error: 401 Invalid bearer token (req_429)", "sign_in_required"),
        ("API Error: Request rejected (429)", "rate_limited"),
        ("Your organization is out of usage credits", "rate_limited"),
        ("API Error: 429 rate_limit_error", "rate_limited"),
        ("You've hit your session limit. Resets 3pm", "rate_limited"),
        ("You've hit your limit", "rate_limited"),
        ("You've hit your monthly spend limit", "rate_limited"),
        ("Credit balance is too low", "rate_limited"),
        ("API Error: Server is temporarily limiting requests (not your usage limit)", "unavailable"),
        ("API Error: 400 req_429 This organization has been disabled.", "account_blocked"),
        ("Your organization has disabled Claude subscription access for Claude Code", "account_blocked"),
    ],
)
def test_probe_kind_names_the_real_problem(output, kind):
    result = cauth.ClaudeProbeResult(1, output)
    assert result.kind == kind
    assert result.summary
    assert cauth.check_description({"kind": kind}) != cauth.check_description({"kind": "unknown"})
    assert kind in diagnostics._ENUMS["kind"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable fixture")
@pytest.mark.parametrize("cancellable", [False, True])
def test_probe_leaves_the_callers_input_alone(tmp_path, cancellable):
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!{sys.executable}\nimport json, sys\n"
                    "print(json.dumps([sys.stdin.read(), sys.argv]))\n")
    fake.chmod(0o700)
    script = ("import cauth, sys, threading\n"
              "if sys.argv[1] == 'True': cauth._local_operation.cancel_event = threading.Event()\n"
              "print(cauth.run_claude_probe(timeout_seconds=20).output)\n"
              "print(sys.stdin.read())")
    done = subprocess.run([sys.executable, "-c", script, str(cancellable)], input="rest of the list",
                          env={"PATH": str(fake.parent), "HOME": str(tmp_path)},
                          cwd=Path(cauth.__file__).parent, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    answer, left = done.stdout.splitlines()
    seen, argv = json.loads(answer)
    assert (seen, left) == ("", "rest of the list")
    assert json.loads(argv[argv.index("--settings") + 1]) == {"disableAllHooks": True}


def test_failed_probe_restores_previous_alias_and_preserves_target_profile(
    live_login, monkeypatch
):
    live_login("alice")
    cauth.register_live_as("alice")
    live_login("bob")
    cauth.register_live_as("bob")
    cauth.switch_to("alice")
    bob_credentials, _ = cauth.profile_paths("bob")
    bob_before = bob_credentials.read_bytes()

    def failed_probe():
        assert cauth.read_live_state().email == "bob@example.test"
        cauth.atomic_write_json(cauth.LIVE_CREDENTIALS, make_logged_out_credentials())
        return cauth.ClaudeProbeResult(
            returncode=1,
            output="OAuth session expired and could not be refreshed",
        )

    monkeypatch.setattr(cauth, "run_claude_probe", failed_probe)

    outcome = cauth.switch_with_probe("bob")

    assert not outcome.ok
    assert outcome.previous_alias == "alice"
    assert outcome.restored_alias == "alice"
    assert outcome.rollback_error is None
    assert cauth.load_accounts()["active"] == "alice"
    assert cauth.read_live_state().email == "alice@example.test"
    assert bob_credentials.read_bytes() == bob_before


@pytest.mark.parametrize("result", [
    cauth.ClaudeProbeResult(1, "You've hit your session limit"),
    cauth.ClaudeProbeResult(130, "Check cancelled."),
])
def test_failed_probe_keeps_a_login_that_claude_renewed(live_login, monkeypatch, result):
    live_login("alice")
    cauth.register_live_as("alice")
    live_login("bob")
    cauth.register_live_as("bob")
    cauth.switch_to("alice")
    renewed = make_credentials("bob", refresh="renewed")

    def probe():
        cauth.atomic_write_json(cauth.LIVE_CREDENTIALS, renewed)
        return result

    monkeypatch.setattr(cauth, "run_claude_probe", probe)
    outcome = cauth.switch_with_probe("bob")

    assert (outcome.probe, outcome.restored_alias) == (result, "alice")
    assert cauth.read_json(cauth.profile_paths("bob")[0]) == renewed
    assert cauth.read_json(cauth.LIVE_CREDENTIALS) == make_credentials("alice")
    assert cauth.read_json(cauth.profile_paths("alice")[0]) == make_credentials("alice")
    assert cauth.read_live_state().email == "alice@example.test"


def test_a_login_renewed_twice_keeps_the_latest(live_login, monkeypatch):
    live_login("alice")
    cauth.register_live_as("alice")
    live_login("bob")
    cauth.register_live_as("bob")
    cauth.switch_to("alice")
    latest = make_credentials("bob", refresh="latest")

    def probe():
        cauth.atomic_write_json(cauth.LIVE_CREDENTIALS, make_credentials("bob", refresh="first"))
        return cauth.ClaudeProbeResult(1, "You've hit your session limit")

    backup = cauth.backup_profile

    def backup_while_another_session_renews(path):
        backup(path)
        if cauth.read_json(cauth.LIVE_CREDENTIALS) != latest:
            cauth.atomic_write_json(cauth.LIVE_CREDENTIALS, latest)

    def probe_then_race():
        monkeypatch.setattr(cauth, "backup_profile", backup_while_another_session_renews)
        return probe()

    monkeypatch.setattr(cauth, "run_claude_probe", probe_then_race)
    assert cauth.switch_with_probe("bob").restored_alias == "alice"
    assert cauth.read_json(cauth.profile_paths("bob")[0]) == latest
    assert cauth.read_json(cauth.LIVE_CREDENTIALS) == make_credentials("alice")


def test_renewed_login_survives_when_the_earlier_account_cannot_come_back(live_login, monkeypatch):
    live_login("alice")
    cauth.register_live_as("alice")
    live_login("bob")
    cauth.register_live_as("bob")
    cauth.switch_to("alice")
    before = cauth.LIVE_CREDENTIALS.read_bytes()
    renewed = make_credentials("bob", refresh="renewed")

    def probe():
        cauth.atomic_write_json(cauth.LIVE_CREDENTIALS, renewed)
        return cauth.ClaudeProbeResult(1, "You've hit your session limit")

    install = cauth.activate

    def activate(alias):
        if alias == "alice":
            # A crash here must find the renewed login in the recovery record too.
            record = cauth.read_json(cauth.CONFIG_DIR / ".transaction.json")["files"]
            saved = cauth.base64.b64decode(record[str(cauth.profile_paths("bob")[0])]["data"])
            assert json.loads(saved) == renewed
            raise cauth.CauthError("fixture failure")
        install(alias)

    monkeypatch.setattr(cauth, "run_claude_probe", probe)
    monkeypatch.setattr(cauth, "activate", activate)
    with pytest.raises(cauth.CauthError, match="Could not restore the previous profile"):
        cauth.switch_with_probe("bob")
    assert cauth.LIVE_CREDENTIALS.read_bytes() == before
    assert cauth.load_accounts()["active"] == "alice"
    assert cauth.read_json(cauth.profile_paths("bob")[0]) == renewed


def test_successful_probe_keeps_selected_alias_active(live_login, monkeypatch):
    live_login("alice")
    cauth.register_live_as("alice")
    live_login("bob")
    cauth.register_live_as("bob")
    cauth.switch_to("alice")

    monkeypatch.setattr(
        cauth,
        "run_claude_probe",
        lambda: cauth.ClaudeProbeResult(returncode=0, output="CAUTH_OK"),
    )

    outcome = cauth.switch_with_probe("bob")

    assert outcome.ok
    assert outcome.restored_alias is None
    assert cauth.load_accounts()["active"] == "bob"
    assert cauth.read_live_state().email == "bob@example.test"
