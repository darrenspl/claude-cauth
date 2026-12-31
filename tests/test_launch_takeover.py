"""Claude takes over the launcher's process, so signals and exit codes are its own."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import cauth
import tokenauth
import tokenui

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Windows keeps Cauth as the parent")

TOKEN = "sk-ant-oat01-FIXTURE-takeover"
# Prints its process number, then needs half a second to clean up after a signal.
FAKE_CLAUDE = f"""#!{sys.executable}
import os, signal, sys, time
def stop(number, frame):
    time.sleep(0.5)
    print("cleaned up", number, flush=True)
    sys.exit(7)
signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == {TOKEN!r}
os.write(1, b"%d\\n" % os.getpid())
time.sleep(30)
"""


def settings_file(tmp_path, content="{}"):
    """Settings from a file are the case where Cauth stays open to delete its own copy."""
    target = tmp_path / "settings.json"
    target.write_text(content)
    return ["--settings", str(target)]


def launch(tmp_path, body, *args):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "claude").write_text(body)
    (fake_bin / "claude").chmod(0o700)
    (tmp_path / "temp").mkdir()
    tokenauth.save("alice", TOKEN)
    env = dict(os.environ, HOME=str(cauth.CONFIG_DIR.parent.parent), TMPDIR=str(tmp_path / "temp"),
               PATH=f"{fake_bin}:/usr/bin:/bin")  # Never a real Claude.
    return subprocess.Popen([sys.executable, str(Path(cauth.__file__)), "run", "--", *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)


@pytest.mark.parametrize("settings", [False, True])
def test_ctrl_c_lets_claude_clean_up_and_keeps_its_exit_code(tmp_path, settings):
    process = launch(tmp_path, FAKE_CLAUDE, *(settings_file(tmp_path) if settings else []))
    pid = int(process.stdout.readline())
    # Only a temporary settings file needs Cauth to stay behind and delete it.
    assert (pid == process.pid) is not settings
    os.killpg(process.pid, signal.SIGINT)  # A terminal sends Ctrl+C to the whole group.
    out, err = process.communicate(timeout=20)
    assert (process.returncode, out) == (7, f"cleaned up {int(signal.SIGINT)}\n"), err
    assert "Cancelled" not in err
    assert not list((tmp_path / "temp").glob("cauth-launch-*"))


@pytest.mark.parametrize("settings, code", [(False, -signal.SIGINT), (True, 128 + signal.SIGINT)])
def test_claude_ended_by_ctrl_c_is_reported_as_such(tmp_path, settings, code):
    process = launch(tmp_path, "#!/bin/sh\necho ready\nexec sleep 30\n", *(settings_file(tmp_path) if settings else []))
    process.stdout.readline()
    os.killpg(process.pid, signal.SIGINT)
    _, err = process.communicate(timeout=20)
    assert (process.returncode, err) == (code, "")


def test_second_ctrl_c_stops_a_claude_that_ignores_the_first(tmp_path):
    body = "#!/bin/sh\ntrap '' INT\necho ready\nexec sleep 30\n"
    process = launch(tmp_path, body, *settings_file(tmp_path))
    process.stdout.readline()
    process.send_signal(signal.SIGINT)
    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(timeout=1)
    process.send_signal(signal.SIGINT)
    _, err = process.communicate(timeout=20)
    assert (process.returncode, err) == (130, "Cancelled.\n")
    assert not list((tmp_path / "temp").glob("cauth-launch-*"))


@pytest.mark.parametrize("args", [[], ["--settings", json.dumps({"model": "sonnet"})]])
def test_stop_signal_to_the_launcher_reaches_claude(tmp_path, args):
    process = launch(tmp_path, FAKE_CLAUDE, *args)
    assert int(process.stdout.readline()) == process.pid  # One process, so nothing can be left running.
    process.terminate()
    out, err = process.communicate(timeout=20)
    assert (process.returncode, out) == (7, f"cleaned up {int(signal.SIGTERM)}\n"), err
    assert not list((tmp_path / "temp").glob("cauth-launch-*"))


def test_claude_gets_the_normal_broken_pipe_signal(tmp_path):
    # Python ignores SIGPIPE. If Claude inherited that, `yes` would end with an error, not 128 + 13.
    process = launch(tmp_path, '#!/bin/sh\n(yes; echo "yes $?" >&2) | head -n 1\n')
    out, err = process.communicate(timeout=20)
    assert (process.returncode, out, err) == (0, "y\n", f"yes {128 + signal.SIGPIPE}\n")


def test_menu_launch_returns_to_the_menu(monkeypatch):
    tokenauth.save("alice", TOKEN)
    monkeypatch.setattr(cauth, "claude_executable", lambda: "/fixture/claude")
    monkeypatch.setattr(tokenauth, "replace_process", lambda *_: pytest.fail("the menu was replaced"))
    launched = []
    monkeypatch.setattr(tokenauth.subprocess, "call", lambda argv, **kw: launched.append(argv) or 0)
    requests = iter([type("Request", (), {"action": "launch", "alias": None}), None])
    monkeypatch.setattr(tokenui.TokenApp, "run", lambda self: next(requests))
    monkeypatch.setattr("builtins.input", lambda *_: "")
    assert tokenui.run_tui() == 0
    assert len(launched) == 1 and next(requests, "both used") == "both used"
