"""Long-lived account lifecycle, safe child environments, and the default UI."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import cauth
import tokenauth
import tokenui


# As long as a real one, 108 characters.
ALICE = "sk-ant-oat01-FIXTURE-alice-long-lived-".ljust(108, "a")
BOB = "sk-ant-oat01-FIXTURE-bob-long-lived-".ljust(108, "b")


@pytest.mark.parametrize("pasted", [
    '"' + ALICE + '"',
    "export CLAUDE_CODE_OAUTH_TOKEN='" + ALICE + "'",
    "Your OAuth token (valid for 1 year):\n\n " + ALICE[:23] + "\n " + ALICE[23:] +
    "\n\nStore this token securely. You won't be able to see it again.\n\n"
    "Use this token by setting: export CLAUDE_CODE_OAUTH_TOKEN=<token>",
])
def test_read_token_accepts_known_copied_output(monkeypatch, capsys, pasted):
    attempts = iter([pasted])
    monkeypatch.setattr(tokenauth, "_read_token_paste", lambda: next(attempts))
    assert tokenauth.read_token() == ALICE
    assert ALICE not in capsys.readouterr().out


@pytest.mark.parametrize("pasted", [
    ALICE + "\n" + BOB,
    ALICE + "\n" + ALICE,
    ALICE[:23] + "...AA",
    ALICE[:23] + "\u2026AA",
    "export CLAUDE_CODE_OAUTH_TOKEN='" + ALICE,
    ALICE + " trailing words",
    "unknown-prefix " + ALICE,
    ALICE + "\n\nignored text",
    ALICE[:23] + "\n\n" + ALICE[23:],
    "Your OAuth token (valid for 1 year):\n\n" + ALICE + "\n\nunknown footer",
])
def test_copied_output_rejects_ambiguous_or_incomplete_candidates(pasted):
    with pytest.raises(cauth.CauthError):
        tokenauth._token_from_paste(pasted)


def test_bracketed_paste_finishes_with_one_enter_without_leaking_text():
    chars = iter("\x1b[200~" + ALICE[:23] + "\n " + ALICE[23:] + "\x1b[201~\r")
    notices = []
    assert tokenauth._collect_hidden_input(lambda: next(chars, ""), notices.append) == ALICE[:23] + "\n " + ALICE[23:]
    assert all(ALICE not in notice for notice in notices)


def test_atomic_renewal_selection_rename_remove_and_redacted_status(capsys):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    tokenauth.select("bob")
    tokenauth.save("alice", ALICE + "-renewed", "setup-token")
    assert tokenauth.selected() == ("bob", BOB)
    tokenauth.rename("alice", "personal")
    tokenauth.select("personal")
    assert tokenauth.selected()[1] == ALICE + "-renewed"
    assert cauth.main(["status", "--json"]) == 0
    output = capsys.readouterr().out
    assert "personal" in output
    assert "sk-ant-" not in output
    assert "refreshToken" not in tokenauth.path().read_text()
    if os.name == "posix":
        assert tokenauth.path().stat().st_mode & 0o777 == 0o600
    tokenauth.remove("personal")
    assert tokenauth.load()["active"] is None
    assert "personal" not in tokenauth.load()["accounts"]


def test_login_runs_setup_token_and_saves_hidden_input_without_legacy_pending(monkeypatch, capsys):
    tokenauth.save("alice", ALICE)
    (cauth.CONFIG_DIR / ".pending-login.json").write_text("{")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "old-environment-token")
    seen = {}
    def create(argv, **kw):
        seen.update(argv=argv, **kw)
        return 0
    monkeypatch.setattr(tokenauth.subprocess, "call", create)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    monkeypatch.setattr(tokenauth, "_read_token_paste", lambda: BOB)
    assert cauth.main(["login", "alice"]) == 0
    assert seen["argv"] == ["/fixture/claude", "setup-token"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]
    assert tokenauth.selected() == ("alice", BOB)
    assert "sk-ant-" not in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["exit", "cancel", "invalid", "write"])
def test_failed_renewal_keeps_old_token(monkeypatch, failure):
    tokenauth.save("alice", ALICE)
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *a, **k: 9 if failure == "exit" else 0)
    def read(replaces):
        if failure == "cancel":
            raise KeyboardInterrupt
        return "wrong" if failure == "invalid" else BOB
    monkeypatch.setattr(tokenauth, "read_token", read)
    if failure == "write":
        def fail(*a, **kw):
            raise OSError("fixture write failure")
        monkeypatch.setattr(cauth.os, "replace", fail)
    assert cauth.main(["login", "alice"]) in (1, 130)
    assert tokenauth.selected() == ("alice", ALICE)


def test_login_stops_at_a_damaged_store_before_the_sign_in(monkeypatch):
    cauth.CONFIG_DIR.mkdir(parents=True)
    tokenauth.path().write_text("{")
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *a, **k: pytest.fail("sign-in started"))
    monkeypatch.setattr(tokenauth, "read_token", lambda *_: pytest.fail("asked for a token"))
    for command in ("login", "add"):
        assert cauth.main([command, "alice"]) == 1
    assert tokenauth.path().read_text() == "{"


def test_failed_save_says_the_new_token_can_be_added(monkeypatch, capsys):
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *a, **k: 0)
    monkeypatch.setattr(tokenauth, "read_token", lambda *_: ALICE)
    def busy(*args):
        raise cauth.CauthError("Another Cauth process is working. Wait, then retry.")
    monkeypatch.setattr(tokenauth, "save", busy)
    assert cauth.main(["login", "alice"]) == 1
    err = capsys.readouterr().err
    assert "run cauth add alice and" in err and "Another Cauth process" in err
    assert ALICE not in err


def test_cauth_alias_picks_an_account_for_one_launch(monkeypatch):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    tokenauth.select("alice")
    monkeypatch.setenv("CAUTH_ALIAS", "bob")
    assert tokenauth.selected() == ("bob", BOB)
    monkeypatch.setenv("CAUTH_ALIAS", "nobody")
    with pytest.raises(cauth.CauthError):
        tokenauth.selected()
    monkeypatch.delenv("CAUTH_ALIAS")
    assert tokenauth.selected() == ("alice", ALICE)


def test_cauth_alias_from_launcher_never_uses_another_sign_in(monkeypatch):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    tokenauth.select("alice")
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/bin/claude")
    used = []
    monkeypatch.setattr(tokenauth.subprocess, "call",
                        lambda argv, env=None: used.append((env or os.environ).get("CLAUDE_CODE_OAUTH_TOKEN")) or 0)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", ALICE)
    monkeypatch.setenv("CAUTH_SHIM", "1")
    monkeypatch.setenv("CAUTH_ALIAS", "bob")
    assert tokenauth.run(["--", "-p", "hi"]) == 0
    assert used == [BOB]
    monkeypatch.setenv("CAUTH_SHIM", "1")
    monkeypatch.setenv("CAUTH_ALIAS", "nobody")
    with pytest.raises(cauth.CauthError):
        tokenauth.run(["--", "-p", "hi"])
    assert used == [BOB]


def test_child_receives_selected_token_without_mutating_parent_or_live_files(live_login, monkeypatch):
    live_login("legacy")
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    tokenauth.select("bob")
    before = cauth.snapshot_files([cauth.LIVE_CREDENTIALS, cauth.LIVE_CLAUDE_JSON])
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_VERTEX"):
        monkeypatch.setenv(name, "fixture-override")
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/bin/claude")
    def child(argv, env):
        assert argv[0] == "/fixture/bin/claude"
        assert argv[1] == "--settings"
        assert cauth.json.loads(argv[2]) == {"remoteControlAtStartup": False, "disableRemoteControl": True}
        assert argv[3:] == ["-p", "hello world"]
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == BOB
        assert "ANTHROPIC_API_KEY" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env
        assert "ANTHROPIC_BASE_URL" not in env
        assert "CLAUDE_CODE_USE_VERTEX" not in env
        return 17
    monkeypatch.setattr(tokenauth.subprocess, "call", child)
    assert cauth.main(["run", "--", "-p", "hello world"]) == 17
    assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "fixture-override"
    assert cauth.snapshot_files([cauth.LIVE_CREDENTIALS, cauth.LIVE_CLAUDE_JSON]) == before


# Written out here on purpose, so that dropping one from the shared list fails.
OTHER_SIGN_INS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_GATEWAY",
)


@pytest.mark.parametrize("name", OTHER_SIGN_INS)
def test_another_sign_in_is_dropped_unless_a_launcher_caller_brought_it(monkeypatch, capsys, name):
    tokenauth.save("alice", ALICE)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/bin/claude")
    seen = []
    monkeypatch.setattr(tokenauth.subprocess, "call",
                        lambda argv, env=None: seen.append(dict(os.environ if env is None else env)) or 0)
    monkeypatch.setenv(name, "fixture-secret")
    capsys.readouterr()
    assert tokenauth.run(["-p", "hi"]) == 0
    assert name not in seen[0] and seen[0]["CLAUDE_CODE_OAUTH_TOKEN"] == ALICE
    assert capsys.readouterr().err == ""
    monkeypatch.setenv("CAUTH_SHIM", "1")
    assert tokenauth.run(["-p", "hi"]) == 0
    assert seen[1][name] == "fixture-secret" and "CLAUDE_CODE_OAUTH_TOKEN" not in seen[1]
    # Only an API key is announced: one line, on the error stream, without its value.
    out, err = capsys.readouterr()
    assert out == "" and "fixture-secret" not in err
    assert err.count("\n") == err.count("ANTHROPIC_API_KEY") == (name == "ANTHROPIC_API_KEY")


def test_a_provider_switched_off_does_not_cost_the_launcher_its_token(monkeypatch):
    tokenauth.save("alice", ALICE)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/bin/claude")
    monkeypatch.setattr(tokenauth.subprocess, "call",
                        lambda argv, env: int(env["CLAUDE_CODE_OAUTH_TOKEN"] != ALICE))
    for value in ("0", "false"):
        monkeypatch.setenv("CLAUDE_CODE_USE_MANTLE", value)
        monkeypatch.setenv("CAUTH_SHIM", "1")
        assert tokenauth.run(["-p", "hi"]) == 0


def test_status_and_doctor_name_an_api_key_that_scripts_would_bill(monkeypatch, capsys):
    tokenauth.save("alice", ALICE)

    def output(command):
        capsys.readouterr()
        cauth.main([command])
        return capsys.readouterr().out

    for command in ("status", "doctor"):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        assert "ANTHROPIC_API_KEY" not in output(command)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-secret")
        text = output(command)
        assert "NOTE: ANTHROPIC_API_KEY is set." in text and "fixture-secret" not in text


def test_status_and_doctor_say_that_scripts_keep_a_token_this_terminal_has(monkeypatch, capsys):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)

    def output(*argv):
        capsys.readouterr()
        cauth.main(list(argv))
        text = capsys.readouterr().out
        assert "sk-ant-" not in text
        return text

    def as_json():
        return cauth.json.loads(output("status", "--json"))

    for command in ("status", "doctor"):
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in output(command)
    assert (as_json()["terminal_account"], as_json()["notes"]) == ("alice", [])
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", BOB)
    for command in ("status", "doctor"):
        assert output(command).count("NOTE: CLAUDE_CODE_OAUTH_TOKEN is set.") == 1
    assert len(as_json()["notes"]) == 1
    # CAUTH_ALIAS makes every launch use that account, so the other token does not matter.
    monkeypatch.setenv("CAUTH_ALIAS", "bob")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in output("status") + output("doctor")
    assert (as_json()["active"], as_json()["terminal_account"]) == ("alice", "bob")
    monkeypatch.setenv("CAUTH_ALIAS", "nobody")
    assert as_json()["terminal_account"] is None and "not saved" in as_json()["notes"][0]


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_after_a_command_only_prints_help(monkeypatch, capsys, flag):
    monkeypatch.setattr(tokenauth, "login", lambda *args, **kwargs: pytest.fail("started a sign-in"))
    monkeypatch.setattr(cauth, "reset_logins", lambda: pytest.fail("reset"))
    commands = ("login", "add", "switch", "verify", "status", "list", "rename", "remove", "shell-init",
                "install-shell", "clear-login", "reset", "doctor", "logs")
    for command in commands:
        assert cauth.main([command, flag]) == 0
        assert capsys.readouterr() == (tokenauth.HELP + "\n", "")
    for command in ("login", "add", "switch", "verify", "status", "list", "rename", "remove",
                    "recover", "rebuild", "clear-login", "reset", "doctor"):
        assert cauth.main(["legacy", command, flag]) == 0
        assert capsys.readouterr() == (cauth.USAGE + "\n", "")
    assert not tokenauth.path().exists()
    # Claude has its own help, so run hands the option on.
    monkeypatch.setattr(tokenauth, "run", lambda args, replace: args.index(flag))
    assert cauth.main(["run", "--", flag]) == 1


def test_new_name_cannot_look_like_an_option_but_a_saved_one_still_works(monkeypatch):
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *args, **kwargs: pytest.fail("started a sign-in"))
    monkeypatch.setattr(tokenauth, "read_token", lambda *_: pytest.fail("asked for a token"))
    tokenauth.save("alice", ALICE)
    for action in (lambda: tokenauth.login("-x"), lambda: tokenauth.login("-x", generate=False),
                   lambda: tokenauth.save(" -x", ALICE), lambda: tokenauth.rename("alice", "-x")):
        with pytest.raises(cauth.CauthError, match="cannot start with a dash"):
            action()
    data = tokenauth.load()
    assert list(data["accounts"]) == ["alice"]
    data["accounts"]["-x"] = data["accounts"].pop("alice")
    data["active"] = "-x"
    cauth.atomic_write_json(tokenauth.path(), data)
    assert tokenauth.selected() == ("-x", ALICE)
    tokenauth.save("-x", BOB)
    assert tokenauth.selected() == ("-x", BOB)
    tokenauth.rename("-x", "alice")
    assert tokenauth.selected() == ("alice", BOB)


def test_probe_uses_long_lived_token_and_redacts_error(monkeypatch):
    tokenauth.save("alice", ALICE)
    def probe(argv, **kw):
        assert kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == ALICE
        assert ALICE not in " ".join(argv)
        return SimpleNamespace(returncode=1, stdout="", stderr="unauthorized " + ALICE)
    monkeypatch.setattr(cauth.subprocess, "run", probe)
    result = tokenauth.verify()
    assert result.kind == "sign_in_required"
    assert ALICE not in result.output
    assert tokenauth.public_status()["accounts"]["alice"]["last_check"]["kind"] == "sign_in_required"
    assert tokenauth.selected() == ("alice", ALICE)


@pytest.mark.parametrize("value", ["", "code", "sk-ant-api03-fixture", ALICE + "\nexport BAD=yes"])
def test_invalid_token_never_stored(value):
    with pytest.raises(cauth.CauthError):
        tokenauth.save("alice", value)
    assert not tokenauth.path().exists()


def test_reset_also_erases_long_lived_tokens():
    tokenauth.save("alice", ALICE)
    cauth.reset_logins()
    assert not tokenauth.path().exists()


@pytest.mark.parametrize("shell,filename", [("bash", ".bashrc"), ("zsh", ".zshrc")])
def test_shell_installation_is_idempotent_and_preserves_config(tmp_path, monkeypatch, shell, filename):
    monkeypatch.setattr(tokenauth.Path, "home", lambda: tmp_path)
    target = tmp_path / filename
    target.write_text("# Existing settings\nexport EDITOR=vim\n")
    tokenauth.install_shell(shell)
    first = target.read_bytes()
    tokenauth.install_shell(shell)
    assert target.read_bytes() == first
    assert first.startswith(b"# Existing settings\nexport EDITOR=vim\n")
    assert b"sk-ant-" not in first
    assert first.count(b"command cauth run") == 1


def test_shell_block_stays_last_after_path_change(tmp_path, monkeypatch):
    monkeypatch.setattr(tokenauth.Path, "home", lambda: tmp_path)
    target = tmp_path / ".bashrc"
    target.write_text("# Existing settings\n")
    tokenauth.install_shell("bash")
    target.write_text(target.read_text() + "export PATH=/opt/tool:$PATH\nalias ll='ls -l'\n")
    tokenauth.install_shell("bash")
    moved = target.read_text()
    assert moved.startswith("# Existing settings\n\nexport PATH=/opt/tool:$PATH\nalias ll='ls -l'\n")
    assert moved.endswith("# <<< Claude Cauth OAuth <<<\n")
    assert moved.count("command cauth run") == 1
    tokenauth.install_shell("bash")
    assert target.read_text() == moved


def test_backup_prune_keeps_newest_three(tmp_path, monkeypatch):
    monkeypatch.setattr(tokenauth.Path, "home", lambda: tmp_path)
    target = tmp_path / ".bashrc"
    target.write_text("# Existing settings\n")
    old = [tmp_path / f".bashrc.cauth-backup-old{age}" for age in range(4)]
    for age, path in enumerate(old):
        path.write_text("old\n")
        os.utime(path, ns=(10**18 - age * 10**12,) * 2)
    others = [tmp_path / ".bashrc.bak", tmp_path / ".zshrc.cauth-backup-x"]
    for path in others:
        path.write_text("keep\n")
    tokenauth.install_shell("bash")
    kept = sorted(tmp_path.glob(".bashrc.cauth-backup-*"))
    assert len(kept) == 3
    assert old[0] in kept and old[1] in kept
    assert [p.read_text() for p in kept if p not in old] == ["# Existing settings\n"]
    assert all(p.read_text() == "keep\n" for p in others)


def test_hidden_input_refuses_visible_fallback(monkeypatch):
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    with pytest.raises(cauth.CauthError, match="cannot hide"):
        tokenauth._read_windows_paste()


@pytest.mark.skipif(os.name != "posix", reason="Bash is POSIX-only")
@pytest.mark.parametrize("original", [b"# caf\xe9\nexport EDITOR=vim\n", b"# one\r\n# two\r\n", b"# last line has no end"])
def test_shell_setup_keeps_every_other_byte(monkeypatch, capsys, original):
    target = Path.home() / ".bashrc"
    target.write_bytes(original)
    assert "shell setup failed" not in tokenauth.save("alice", ALICE)
    installed = target.read_bytes()
    assert installed.startswith(original) and b"\r" not in installed[len(original):]
    tokenauth.install_shell("bash")
    assert target.read_bytes() == installed
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    cauth.main(["doctor"])
    assert "OK: Cauth block in ~/.bashrc" in capsys.readouterr().out
    loaded = subprocess.run(["bash", "--noprofile", "--norc", "-c", f'source "{target}"; type -t claude'],
                            capture_output=True, text=True)
    assert loaded.stdout == "function\n"
    # Moved to the end after a later PATH line, with those bytes untouched too.
    later = b"export PATH=/opt/tool:$PATH # \xe9\r\n"
    target.write_bytes(installed + later)
    tokenauth.install_shell("bash")
    assert target.read_bytes().startswith(original) and later in target.read_bytes()


def test_zsh_setup_uses_zdotdir(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    tokenauth.save("alice", ALICE)
    assert "command cauth run" in (tmp_path / ".zshrc").read_text()
    assert not (Path.home() / ".zshrc").exists()
    cauth.main(["doctor"])
    assert f"OK: Cauth block in {tmp_path / '.zshrc'}" in capsys.readouterr().out
    tokenauth.install_shell("bash")
    assert (Path.home() / ".bashrc").exists()
    monkeypatch.delenv("ZDOTDIR")
    tokenauth.install_shell("zsh")
    assert (Path.home() / ".zshrc").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX dotfile symlink")
def test_shell_installation_preserves_dotfile_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(tokenauth.Path, "home", lambda: tmp_path)
    target = tmp_path / "managed-bashrc"
    target.write_text("# managed dotfile\n")
    link = tmp_path / ".bashrc"
    link.symlink_to(target)
    tokenauth.install_shell("bash")
    assert link.is_symlink()
    assert target.read_text().startswith("# managed dotfile\n")
    assert "command cauth run" in target.read_text()


@pytest.mark.parametrize("args", [["--bare"], ["--bare=true"]])
def test_bare_mode_is_refused_before_launch(args, monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("must not launch")
    monkeypatch.setattr(tokenauth.subprocess, "call", forbidden)
    assert cauth.main(["run", *args]) == 1


HELPER = '{"apiKeyHelper": "/fixture/helper"}'


@pytest.mark.parametrize("args, env, starts", [
    (["--bare", "-p", "hi"], {}, False),
    (["--bare", "-p", "hi"], {"CLAUDE_CODE_OAUTH_TOKEN": BOB}, False),
    (["--bare", "-p", "hi"], {"ANTHROPIC_API_KEY": "fixture-key"}, True),
    (["--bare", "-p", "hi"], {"ANTHROPIC_API_KEY": "fixture-key", "CAUTH_ALIAS": "alice"}, False),
    (["--bare", "-p", "hi"], {"CLAUDE_CODE_USE_BEDROCK": "1"}, True),
    (["--bare", "-p", "hi"], {"CLAUDE_CODE_USE_BEDROCK": "0"}, False),
    (["--bare", "--settings", HELPER], {}, True),
    (["--bare", "--settings", "FILE"], {}, True),
    (["--bare", "--settings", "PIPE"], {}, False),
    (["--bare", "--settings", '{"model": "sonnet"}'], {}, False),
    (["--bare", "--settings", '{"apiKeyHelper": true}'], {}, False),
    (["--bare", "-p", "hi"], {"ANTHROPIC_API_KEY": "fixture-key", "CLAUDE_CODE_OAUTH_TOKEN": BOB}, True),
    (["-p", "--", "--bare"], {}, True),
])
def test_launcher_lets_bare_mode_through_with_a_sign_in_it_can_use(
        monkeypatch, tmp_path, capsys, args, env, starts):
    tokenauth.save("alice", ALICE)
    (tmp_path / "settings.json").write_text(HELPER)
    reader, writer = os.pipe()  # What a shell makes of --settings <(command).
    os.write(writer, HELPER.encode())
    os.close(writer)
    args = [{"FILE": str(tmp_path / "settings.json"), "PIPE": f"/dev/fd/{reader}"}.get(arg, arg) for arg in args]
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    seen = []
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda argv, **kw: seen.append(argv) or 0)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CAUTH_SHIM", "1")
    capsys.readouterr()
    code = cauth.main(["run", "--", *args])
    err = capsys.readouterr().err
    os.close(reader)
    if not starts:
        assert (code, seen) == (1, []) and "Remove --bare" in err
    elif "--bare" in args[:1]:
        assert (code, seen) == (0, [["/fixture/claude", *args]])  # Nothing added or changed.
    else:
        assert code == 0 and seen[0][-3:] == args


def test_typed_bare_mode_still_stops_because_the_api_key_is_dropped(monkeypatch, capsys):
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *a, **kw: pytest.fail("must not launch"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    assert cauth.main(["run", "--", "--bare", "-p", "hi"]) == 1
    assert "Remove --bare" in capsys.readouterr().err


@pytest.mark.parametrize("launcher", [True, False])
def test_bare_mode_from_the_environment_is_named_but_never_stops_claude(monkeypatch, capsys, launcher):
    tokenauth.save("alice", ALICE)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *a, **kw: 0)

    def errors(value, **env):
        with monkeypatch.context() as patch:
            for name, setting in {"CLAUDE_CODE_SIMPLE": value, **env}.items():
                patch.setenv(name, setting)
            if launcher:
                patch.setenv("CAUTH_SHIM", "1")
            capsys.readouterr()
            assert cauth.main(["run", "--", "-p", "hi"]) == 0
            return capsys.readouterr().err

    message = "bare mode ignores OAuth tokens. Unset CLAUDE_CODE_SIMPLE"
    assert message in errors("1") and errors("0") == ""
    if launcher:  # Settings that Cauth cannot read are for Claude to judge.
        deep = '{"a":' + "[" * 100000
        monkeypatch.setattr(tokenauth, "split_settings", lambda args: (args, deep))
        assert message in errors("1", ANTHROPIC_AUTH_TOKEN="fixture-key")
    # A script's own key works in bare mode. The typed command drops the key.
    assert (message in errors("1", ANTHROPIC_API_KEY="fixture-key")) is not launcher


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_real_launch_and_shell_function_use_selected_token_without_refresh(tmp_path, monkeypatch, shell):
    if os.name != "posix":
        pytest.skip("POSIX executable fixture")
    import shutil
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_claude = fake_bin / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert os.environ['CLAUDE_CODE_OAUTH_TOKEN'] == os.environ['EXPECTED_FIXTURE_TOKEN']\n"
        "assert sys.argv[1] == '--settings'\n"
        "assert __import__('json').loads(sys.argv[2])['remoteControlAtStartup'] is False\n"
        "assert sys.argv[3:] == ['-p', 'hello world']\n"
        "print('fixture authenticated')\n"
    )
    fake_claude.chmod(0o700)
    launcher = fake_bin / "cauth"
    launcher.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(Path(cauth.__file__).parent)!r})\nimport cauth\nraise SystemExit(cauth.main())\n")
    launcher.chmod(0o700)
    env = os.environ.copy()
    env.update(HOME=str(cauth.CONFIG_DIR.parent.parent), PATH=str(fake_bin) + os.pathsep + env["PATH"])
    # Activate once, then switch A/B/A in the SAME shell. No restart or second eval.
    script = 'cc() { claude "$@"; }\n' + f'eval "$(cauth shell-init {shell})"\n'
    for alias, token in (("alice", ALICE), ("bob", BOB), ("alice", ALICE)):
        script += (f'cauth switch {alias} >/dev/null\n'
                   f'export EXPECTED_FIXTURE_TOKEN={token}\n'
                   'cc -p "hello world" || exit $?\n')
    flags = ["--noprofile", "--norc"] if shell == "bash" else ["-f"]
    completed = subprocess.run(
        [shell, *flags, "-c", script], env=env, capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.splitlines() == ["fixture authenticated"] * 3
    for token in (ALICE, BOB):
        assert token not in completed.stdout + completed.stderr


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_shell_function_starts_claude_when_nothing_is_selected(tmp_path, shell):
    import shutil
    if os.name != "posix" or not shutil.which(shell):
        pytest.skip(f"needs {shell}")
    tokenauth.save("alice", ALICE)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "claude").write_text(
        '#!/bin/sh\necho "started $* key=${ANTHROPIC_API_KEY-none} token=${CLAUDE_CODE_OAUTH_TOKEN-none}"\n')
    (fake_bin / "cauth").write_text(f'#!/bin/sh\nexec {sys.executable} {Path(cauth.__file__)} "$@"\n')
    for name in ("claude", "cauth"):
        (fake_bin / name).chmod(0o700)
    env = dict(os.environ, HOME=str(cauth.CONFIG_DIR.parent.parent), ANTHROPIC_API_KEY="fixture-key",
               PATH=f"{fake_bin}:/usr/bin:/bin")  # Never a real Claude.
    flags = ["--noprofile", "--norc"] if shell == "bash" else ["-f"]

    def launch(before=""):
        return subprocess.run(
            [shell, *flags, "-c", f'eval "$(cauth shell-init {shell})"\n{before}\nclaude --version'],
            env=env, capture_output=True, text=True)

    result = launch("cauth remove alice >/dev/null")
    # An API key in the terminal stays out, as with a selected token: it would bill per token.
    assert (result.returncode, result.stdout) == (0, "started --version key=none token=none\n"), result.stderr
    assert result.stderr.count("\n") == 1 and "Starting Claude without a saved token." in result.stderr
    stopped = launch("export CAUTH_ALIAS=nobody")
    assert (stopped.returncode, stopped.stdout) == (1, "") and "not saved" in stopped.stderr
    tokenauth.path().write_text("{")
    stopped = launch()
    assert (stopped.returncode, stopped.stdout) == (1, "") and "not valid JSON" in stopped.stderr


def test_plain_path_launch_gets_token_and_launcher_self_repairs(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX executable fixture")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_claude = fake_bin / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert os.environ['CLAUDE_CODE_OAUTH_TOKEN'] == os.environ['EXPECTED_FIXTURE_TOKEN']\n"
        "assert sys.argv[1] == '--settings'\n"
        "assert __import__('json').loads(sys.argv[2])['remoteControlAtStartup'] is False\n"
        "assert sys.argv[3:] == ['-p', 'hi'], sys.argv\n"
        "assert 'CAUTH_SHIM' not in os.environ\n"
        "print('fixture authenticated')\n"
    )
    fake_claude.chmod(0o700)
    (fake_bin / "cauth").write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(Path(cauth.__file__).parent)!r})\nimport cauth\nraise SystemExit(cauth.main())\n")
    (fake_bin / "cauth").chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ["PATH"])
    tokenauth.save("alice", ALICE)
    launcher = tokenauth.launcher_dir() / "claude"
    assert ALICE not in launcher.read_text()
    env = dict(os.environ, HOME=str(cauth.CONFIG_DIR.parent.parent))
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)

    def bash(script, **extra):
        return subprocess.run(["bash", "--noprofile", "--norc", "-c", script],
                              env={**env, **extra}, capture_output=True, text=True)

    # The shell block puts the launcher first on PATH; the function is not needed after.
    found = bash('eval "$(cauth shell-init bash)"; unset -f claude; type -P claude')
    assert found.stdout.strip() == str(launcher)
    # A plain launch with no shell function (script, tmux command) still gets the token,
    # and --remote-control, which would force a /login prompt, is removed with its name.
    plain = bash(f'PATH={launcher.parent}:$PATH; claude --remote-control box -p hi',
                 EXPECTED_FIXTURE_TOKEN=ALICE)
    assert plain.returncode == 0, plain.stderr
    assert plain.stdout.strip() == "fixture authenticated"
    assert "removed --remote-control" in plain.stderr
    # Caller-supplied authentication (a child of a running session) is left untouched.
    inherited = "sk-ant-oat01-inherited"
    child = bash(f'PATH={launcher.parent}:$PATH; claude -p hi',
                 CLAUDE_CODE_OAUTH_TOKEN=inherited, EXPECTED_FIXTURE_TOKEN=inherited)
    assert child.returncode == 0, child.stderr
    for output in (found, plain, child):
        assert ALICE not in output.stdout + output.stderr
    # Any Cauth command repairs a deleted launcher and a stripped shell block.
    launcher.unlink()
    bashrc = Path(env["HOME"]) / ".bashrc"
    bashrc.write_text("# user settings\n")
    assert bash("cauth status").returncode == 0
    assert launcher.exists() and "Claude Cauth OAuth" in bashrc.read_text()
    assert bashrc.read_text().startswith("# user settings\n")


def test_launcher_fallback_when_cauth_missing(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX executable fixture")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "claude").write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert 'CLAUDE_CODE_OAUTH_TOKEN' not in os.environ\n"
        f"assert {str(tokenauth.launcher_dir())!r} not in os.environ['PATH'].split(os.pathsep)\n"
        "print('fixture started', *sys.argv[1:])\n")
    (fake_bin / "claude").chmod(0o700)
    (fake_bin / "cauth").write_text("#!/bin/sh\nexit 99\n")
    (fake_bin / "cauth").chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ["PATH"])
    tokenauth.save("alice", ALICE)
    launcher = tokenauth.launcher_dir() / "claude"
    assert str(fake_bin / "cauth") in launcher.read_text()
    (fake_bin / "cauth").unlink()  # Cauth uninstalled or moved after the launcher was written.
    env = dict(os.environ, PATH=str(launcher.parent) + os.pathsep + os.environ["PATH"])
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    result = subprocess.run([str(launcher), "-p", "hi"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "fixture started -p hi"
    assert result.stderr.startswith("cauth: Cauth is missing") and result.stderr.count("\n") == 1
    assert ALICE not in result.stdout + result.stderr


@pytest.mark.parametrize("size", [(100, 30), (60, 20)])
def test_default_ui_selects_tokens_and_renews_legacy_alias(live_login, size):
    live_login("legacy")
    cauth.register_live_as("legacy")
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    async def drive():
        app = tokenui.TokenApp()
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await pilot.press("down", "enter")
            await pilot.pause()
            assert tokenauth.selected() == ("bob", BOB)
            feedback = str(app.screen.query_one("#token-result").render())
            assert 'eval "$(cauth shell-init bash)"' in feedback
            assert "open a new terminal" in feedback
            await pilot.press("down", "l")
            await pilot.pause()
            assert app.return_value == tokenui.Request("create", "legacy")
    asyncio.run(drive())


@pytest.mark.skipif(os.name != "posix", reason="POSIX terminal fixture")
@pytest.mark.parametrize("paste_style", ["wrapped", "leading_blanks", "bracketed", "bracketed_one_enter", "official_output", "crlf", "carriage_return"])
def test_default_ui_setup_token_handoff_and_hidden_paste(tmp_path, paste_style):
    import fcntl
    import json
    import pty
    import signal
    import struct
    import termios
    from test_login_handoff import _read_until, _drain, _wait_for_child

    repo = Path(cauth.__file__).parent
    fake_home = tmp_path / "terminal-home"
    fake_home.mkdir()
    fake_bin = tmp_path / "terminal-bin"
    fake_bin.mkdir()
    fake = fake_bin / "claude"
    fake.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "assert sys.argv[1:] == ['setup-token']\n"
        "assert os.isatty(0) and os.isatty(1)\n"
        "assert 'CLAUDE_CODE_OAUTH_TOKEN' not in os.environ\n"
        "print('FIXTURE_SETUP_TOKEN_COMPLETE', flush=True)\n"
    )
    fake.chmod(0o700)
    env = os.environ.copy()
    env.update(HOME=str(fake_home), PATH=str(fake_bin) + os.pathsep + env["PATH"], TERM="xterm-256color")
    env.pop("CLAUDE_CONFIG_DIR", None)
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.execve(sys.executable, [sys.executable, str(repo / "cauth.py")], env)
        finally:
            os._exit(127)
    output = bytearray()
    reaped = False
    try:
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
        _read_until(master, output, b"Selected:")
        os.write(master, b"a")
        _read_until(master, output, b"Name this long-lived token")
        os.write(master, b"personal\r")
        _read_until(master, output, b"FIXTURE_SETUP_TOKEN_COMPLETE")
        _read_until(master, output, b"then again if needed):")
        pasted = ALICE[:23] + "\n " + ALICE[23:] + "\n"
        if paste_style == "leading_blanks":
            pasted = "\n\n  \n" + pasted
        elif paste_style == "bracketed":
            pasted = "\x1b[200~\n\n" + pasted + "\x1b[201~\n"
        elif paste_style == "bracketed_one_enter":
            pasted = "\x1b[200~" + ALICE + "\x1b[201~"
        elif paste_style == "official_output":
            pasted = ("\x1b[200~This will guide you through long-lived (1-year) auth token setup for your Claude account. Claude subscription required.\n\n"
                      "Long-lived authentication token created successfully!\n\n"
                      "Your OAuth token (valid for 1 year):\n\n " + ALICE[:23] + "\n " + ALICE[23:] +
                      "\n\nStore this token securely. You won't be able to see it again.\n\n"
                      "Use this token by setting: export CLAUDE_CODE_OAUTH_TOKEN=<token>\x1b[201~")
        elif paste_style == "crlf":
            pasted = ALICE[:23] + "\r\n  " + ALICE[23:] + "\r\n"
        elif paste_style == "carriage_return":
            pasted = ALICE[:23] + "\r  " + ALICE[23:] + "\r\r"
        os.write(master, (pasted + "\n").encode())
        _read_until(master, output, b"Saved long-lived token for personal")
        os.write(master, b"\n")
        _drain(master, output, 0.5)
        os.write(master, b"q")
        status = _wait_for_child(pid, master, output)
        reaped = True
        assert os.waitstatus_to_exitcode(status) == 0
    finally:
        os.close(master)
        if not reaped:
            try:
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
    assert ALICE.encode() not in output
    assert ALICE[23:].encode() not in output
    assert b"Received hidden text" in output
    # Activation guidance must survive Textual clearing its alternate screen.
    after_ui = output.rsplit(b"\x1b[?1049l", 1)[-1]
    assert b'eval "$(cauth shell-init bash)"' in after_ui
    assert b"REFRESH THIS TERMINAL ONCE" in after_ui
    assert b"Use claude or your usual shortcut" in after_ui
    assert b"paste was incomplete" not in output
    store = fake_home / ".config" / "claude-oauth" / "tokens.json"
    assert json.loads(store.read_text())["accounts"]["personal"]["token"] == ALICE
    assert not (store.parent / ".pending-login.json").exists()
    assert not (fake_home / ".claude" / ".credentials.json").exists()


def test_wrapped_paste_is_joined_and_invalid_paste_retries_without_reauthorization(monkeypatch, capsys):
    attempts = iter(["only-a-tail", ALICE[:25] + "\n  " + ALICE[25:]])
    monkeypatch.setattr(tokenauth, "_read_token_paste", lambda: next(attempts))
    calls = []
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda argv, **kw: calls.append(argv) or 0)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    tokenauth.login("alice")
    assert calls == [["/fixture/claude", "setup-token"]]
    assert tokenauth.selected() == ("alice", ALICE)
    output = capsys.readouterr().out
    assert "do not need to authorize again" in output
    assert ALICE not in output
    assert "only-a-tail" not in output


@pytest.mark.parametrize("saved", [ALICE, None])
def test_a_token_cut_short_in_the_paste_needs_a_yes(monkeypatch, capsys, saved):
    if saved:
        tokenauth.save("alice", saved)
    cut = BOB[:70]

    def add(*pastes):
        attempts = iter(pastes)

        def paste():
            # Nothing is saved while Cauth still asks.
            assert tokenauth.load()["accounts"].get("alice", {}).get("token") == before
            return next(attempts)
        before = tokenauth.load()["accounts"].get("alice", {}).get("token")
        monkeypatch.setattr(tokenauth, "_read_token_paste", paste)
        capsys.readouterr()
        tokenauth.login("alice", generate=False)
        assert next(attempts, "all used") == "all used"
        output = capsys.readouterr().out
        assert "sk-ant-" not in output
        return output, tokenauth.selected()[1]

    output, token = add(cut, BOB)
    assert "looks cut short: it has 70 characters" in output and token == BOB
    # A yes counts only right after the question.
    output, token = add(cut, "nonsense", "yes", cut, "yes")
    assert output.count("looks cut short") == 2 and token == cut
    assert "looks cut short" not in add(ALICE)[0]


def test_windows_reader_ignores_leading_blank_lines(monkeypatch, capsys):
    chars = iter("\r\n  \r\n" + ALICE[:23] + "\r\n  " + ALICE[23:] + "\r\n\r\n")
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(getwch=lambda: next(chars)))
    assert tokenauth.re.sub(r"\s+", "", tokenauth._read_windows_paste()) == ALICE
    assert ALICE not in capsys.readouterr().out


@pytest.mark.parametrize("separator", ["\r\n  ", "\r  ", "\n  "])
def test_hidden_reader_keeps_tail_after_wrapped_line_break(separator):
    chars = iter(ALICE[:23] + separator + ALICE[23:] + "\r\r")
    pasted = tokenauth._collect_hidden_input(lambda: next(chars, ""), lambda message: None)
    assert tokenauth.re.sub(r"\s+", "", pasted) == ALICE


@pytest.mark.parametrize("shell,filename", [("bash", ".bashrc"), ("zsh", ".zshrc")])
def test_token_operations_install_and_repair_shell_integration(monkeypatch, shell, filename):
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    target = Path.home() / filename
    original = "export EDITOR=vim\n"
    target.write_text(original)
    notice = tokenauth.save("alice", ALICE)
    assert "open a new terminal" in notice
    assert f'eval "$(cauth shell-init {shell})"' in notice
    assert "cannot refresh its parent terminal" in notice
    installed = target.read_bytes()
    backups = list(target.parent.glob(filename + ".cauth-backup-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == original
    if os.name == "posix":
        assert backups[0].stat().st_mode & 0o777 == 0o600
    notice = tokenauth.save("bob", BOB)
    assert "open a new terminal" in notice
    assert tokenauth.selected() == ("alice", ALICE)
    assert target.read_bytes() == installed
    assert list(target.parent.glob(filename + ".cauth-backup-*")) == backups
    target.write_text(original)
    notice = tokenauth.save("alice", ALICE + "-renewed", "setup-token")
    assert target.read_bytes() == installed
    assert f'eval "$(cauth shell-init {shell})"' in notice
    target.write_text(original)
    notice = tokenauth.select("bob")
    assert f'eval "$(cauth shell-init {shell})"' in notice
    assert target.read_bytes() == installed
    assert tokenauth.selected() == ("bob", BOB)
    assert b"sk-ant-" not in installed


def test_quitting_ui_keeps_activation_instructions_in_terminal(monkeypatch, capsys):
    monkeypatch.setattr(tokenui.TokenApp, "run", lambda self: None)
    assert tokenui.run_tui() == 0
    output = capsys.readouterr().out
    assert "REFRESH THIS TERMINAL ONCE" in output
    assert "Use claude or your usual shortcut" in output
    assert 'eval "$(cauth shell-init bash)"' in output
    assert "open a new terminal" in output
    assert "no terminal refresh is needed" in output


def test_shell_setup_failure_retains_token_and_reports_cli_retry(capsys):
    target = Path.home() / ".bashrc"
    target.write_text("# >>> Claude Cauth OAuth >>>\n# incomplete block\n")
    notice = tokenauth.save("alice", ALICE)
    assert "shell setup failed" in notice
    assert tokenauth.selected() == ("alice", ALICE)
    assert cauth.main(["switch", "alice"]) == 0
    output = capsys.readouterr().out
    assert "cauth install-shell bash" in output
    assert ALICE not in output
    assert target.read_text().endswith("# incomplete block\n")


def test_unsupported_shell_keeps_token_and_provides_manual_setup(monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/bin/fish")
    notice = tokenauth.save("alice", ALICE)
    assert "cauth shell-init" in notice
    assert tokenauth.selected() == ("alice", ALICE)
    assert not (Path.home() / ".bashrc").exists()


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_stale_terminal_hint(monkeypatch, capsys, shell):
    monkeypatch.setenv("SHELL", f"/bin/{shell}")
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *args, **kwargs: 0)
    assert cauth.main(["status"]) == 0
    assert "exec" not in capsys.readouterr().err  # No token selected yet.
    tokenauth.save("alice", ALICE)
    assert cauth.main(["status"]) == 0
    assert f"'exec {shell}'" in capsys.readouterr().err
    for quiet in (["run", "-p", "hi"], ["shell-init", shell]):
        assert cauth.main(quiet) == 0
        assert "exec" not in capsys.readouterr().err
    # The full-screen UI would hide a hint printed before it, so it comes after.
    monkeypatch.setattr(tokenui, "run_tui", lambda: print("UI", file=sys.stderr) or 0)
    assert cauth.main([]) == 0
    err = capsys.readouterr().err
    assert err.index("UI") < err.index(f"'exec {shell}'")
    monkeypatch.setenv("PATH", str(tokenauth.launcher_dir()) + os.pathsep + os.environ["PATH"])
    assert cauth.main(["status"]) == 0
    assert capsys.readouterr().err == ""


def test_token_age_warning(monkeypatch, capsys):
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *args, **kwargs: 0)
    tokenauth.save("alice", ALICE, "setup-token")
    data = tokenauth.load()
    for days, source, warned in ((329, "setup-token", ""), (330, "setup-token", "is 330 days old"),
                                 (329, "imported", ""), (330, "imported", "is at least 330 days old")):
        data["accounts"]["alice"].update(saved_at=int(time.time()) - days * 86400, source=source)
        cauth.atomic_write_json(tokenauth.path(), data)
        capsys.readouterr()
        assert cauth.main(["run", "-p", "hi"]) == 0
        err = capsys.readouterr().err
        assert ("Run cauth login alice to renew it." in err) == bool(warned) and warned in err
        assert ALICE not in err
    # A damaged date must not stop Claude.
    for saved_at in (None, "x", float("inf"), float("nan")):
        data["accounts"]["alice"]["saved_at"] = saved_at
        cauth.atomic_write_json(tokenauth.path(), data)
        assert cauth.main(["run", "-p", "hi"]) == 0
        assert capsys.readouterr().err == ""


@pytest.mark.parametrize("stream", ["full", "closed"])
def test_a_notice_that_cannot_be_written_never_stops_claude(monkeypatch, capsys, stream):
    class Full:
        def write(self, text):
            raise BlockingIOError(11, "fixture full stream")
        flush = write

    tokenauth.save("alice", ALICE)
    data = tokenauth.load()
    data["accounts"]["alice"]["saved_at"] = 0
    cauth.atomic_write_json(tokenauth.path(), data)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda *args, **kwargs: 0)
    monkeypatch.setenv("CLAUDE_CODE_SIMPLE", "1")
    capsys.readouterr()
    monkeypatch.setattr(sys, "stderr", Full() if stream == "full" else None)
    assert cauth.main(["run", "--", "--remote-control", "-p", "hi"]) == 0
    assert capsys.readouterr().out == ""


def test_status_shows_saved_date_and_the_account_this_terminal_uses(monkeypatch, capsys):
    tokenauth.save("alice", ALICE, "setup-token")
    tokenauth.save("bob", BOB)
    data = tokenauth.load()
    saved_at = int(time.time()) - 35 * 86400
    data["accounts"]["alice"]["saved_at"] = saved_at
    data["accounts"]["bob"]["saved_at"] = None
    cauth.atomic_write_json(tokenauth.path(), data)

    def status():
        capsys.readouterr()
        assert cauth.main(["status"]) == 0
        output = capsys.readouterr().out
        assert "sk-ant-" not in output
        return output

    output = status()
    assert f"saved {time.strftime('%Y-%m-%d', time.localtime(saved_at))} (35 days ago)" in output
    assert "bob: Not checked, saved date unknown" in output
    assert "CAUTH_ALIAS" not in output
    monkeypatch.setenv("CAUTH_ALIAS", "bob")
    assert "Selected token: alice\nThis terminal uses: bob (set by CAUTH_ALIAS)\n" in status()
    monkeypatch.setenv("CAUTH_ALIAS", "nobody")
    assert "CAUTH_ALIAS names an account that is not saved" in status()


def test_switch_and_verify_name_the_account_this_terminal_uses(monkeypatch, capsys):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    checked = []
    monkeypatch.setattr(cauth, "run_claude_probe",
                        lambda oauth_token: checked.append(oauth_token) or cauth.ClaudeProbeResult(0, "ok"))

    def output(*argv):
        capsys.readouterr()
        assert cauth.main(list(argv)) == 0
        return capsys.readouterr().out

    assert "CAUTH_ALIAS" not in output("switch", "alice")
    assert output("verify").startswith("Checking alice with Claude...\nPASS")
    monkeypatch.setenv("CAUTH_ALIAS", "bob")
    assert "This terminal uses: bob (set by CAUTH_ALIAS)" in output("switch", "alice")
    assert output("verify").startswith("Checking bob with Claude...\nPASS")
    assert checked == [ALICE, BOB]


@pytest.mark.parametrize("override", [None, "bob", "nobody"])
def test_menu_names_the_account_this_terminal_uses(monkeypatch, override):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    if override:
        monkeypatch.setenv("CAUTH_ALIAS", override)
    monkeypatch.setattr(cauth, "run_claude_probe", lambda oauth_token: cauth.ClaudeProbeResult(0, "ok"))
    note = {None: "", "bob": "This terminal uses: bob (set by CAUTH_ALIAS)",
            "nobody": "CAUTH_ALIAS names an account that is not saved"}[override]

    async def drive():
        app = tokenui.TokenApp()
        async with app.run_test(size=(60, 24)) as pilot:
            await pilot.pause()
            def text(name):
                return str(app.screen.query_one(name).render())
            assert "Selected: alice" in text("#token-status")
            assert note in text("#token-status") and ("CAUTH_ALIAS" in text("#token-status")) is bool(note)
            assert app.screen.query_one("#launch").disabled is (override == "nobody")
            await pilot.press("enter")
            await pilot.pause()
            assert (note or "Press v to verify.") in text("#token-result")
            await pilot.press("v")
            await app.workers.wait_for_complete()
            await pilot.pause()
            expected = "not saved" if override == "nobody" else f"{override or 'alice'}: PASS"
            assert expected in text("#token-result")
            if override != "nobody":
                assert "Verified" in text("#token-status")
    asyncio.run(drive())


def test_heal_skips_when_busy(monkeypatch, capsys):
    import threading

    monkeypatch.setenv("SHELL", "/bin/bash")
    tokenauth.save("alice", ALICE)
    target = Path.home() / ".bashrc"
    target.write_text("# user line\n")
    with cauth.operation_lock():
        thread = threading.Thread(target=tokenauth.heal)
        thread.start()
        thread.join(timeout=5)
    assert target.read_text() == "# user line\n"
    assert capsys.readouterr().err == ""
    tokenauth.heal(hint=False)
    assert "# >>> Claude Cauth OAuth >>>" in target.read_text()


HOLD_LOCK = """
import sys, time
from pathlib import Path
import cauth
cauth.CONFIG_DIR = Path(sys.argv[1])
cauth.PROFILES_DIR = cauth.CONFIG_DIR / "profiles"
cauth.ACCOUNTS_JSON = cauth.CONFIG_DIR / "accounts.json"
with cauth.operation_lock():
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def test_token_changes_wait_for_a_busy_lock(monkeypatch):
    tokenauth.save("alice", ALICE)
    tokenauth.save("bob", BOB)
    monkeypatch.setattr(cauth, "run_claude_probe",
                        lambda **kwargs: cauth.ClaudeProbeResult(0, "ok"))

    def while_held(seconds, action):
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLD_LOCK, str(cauth.CONFIG_DIR), str(seconds)],
            cwd=Path(cauth.__file__).parent, stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline() == "held\n"
            action()
        finally:
            holder.kill()
            holder.communicate()

    while_held(0.5, lambda: tokenauth.select("bob"))
    assert tokenauth.load()["active"] == "bob"
    while_held(0.5, lambda: tokenauth.save("carol", ALICE + "-carol"))
    while_held(0.5, lambda: tokenauth.rename("carol", "dave"))
    assert "dave" in tokenauth.load()["accounts"]
    while_held(0.5, lambda: tokenauth.remove("dave"))
    assert "dave" not in tokenauth.load()["accounts"]
    while_held(0.5, tokenauth.verify)
    assert tokenauth.load()["accounts"]["bob"]["last_check"]["kind"] == "verified"

    def held_too_long():
        with pytest.raises(cauth.CauthError, match="Another Cauth process is working"):
            tokenauth.select("alice")
    while_held(30, held_too_long)
    assert tokenauth.load()["active"] == "bob"


def test_doctor_launcher_checks_and_fix(monkeypatch, capsys):
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    tokenauth.save("alice", ALICE)
    launcher = tokenauth.launcher_dir() / "claude"
    target = Path.home() / ".bashrc"
    launcher.unlink()
    target.write_text("# user line\n")
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(tokenauth, "load", lambda: pytest.fail("doctor read the token store"))
        assert cauth.main(["doctor"]) == 1
    output = capsys.readouterr().out
    for label in ("Claude launcher present", "Cauth block in ~/.bashrc", "Launcher directory on"):
        assert f"MISSING: {label}" in output
    assert "cauth doctor --fix" in output
    assert not launcher.exists() and target.read_text() == "# user line\n"
    monkeypatch.setenv("PATH", str(tokenauth.launcher_dir()) + os.pathsep + os.environ["PATH"])
    assert cauth.main(["doctor", "--fix"]) == 0
    output = capsys.readouterr().out
    assert "MISSING" not in output and "OK: Claude launcher present" in output
    assert os.access(launcher, os.X_OK)
    assert "# >>> Claude Cauth OAuth >>>" in target.read_text()
    assert ALICE not in output


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell executable fixture")
def test_installed_function_routes_arbitrary_shortcuts_without_rewriting_them(tmp_path):
    launcher = tmp_path / "cauth"
    launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    launcher.chmod(0o700)
    target = Path.home() / ".bashrc"
    original = ("shopt -s expand_aliases\nalias my_ai='claude --verbose'\n"
                'work_ai() { claude --model sonnet "$@"; }\n'
                "alias claude='false'\n")
    target.write_text(original)
    tokenauth.save("alice", ALICE)
    assert target.read_text().startswith(original)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c",
         f'source "{target}"\nmy_ai hello\nwork_ai world'],
        env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "run", "--", "--verbose", "hello", "run", "--", "--model", "sonnet", "world"]
