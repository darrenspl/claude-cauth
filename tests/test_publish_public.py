"""The publish script is the only gate between private history and the public repository.

Every repository here is a throwaway one. Key-shaped text is put together at run time, so
this file passes the check it tests.
"""

import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the publish script needs Bash")

REPO = Path(__file__).resolve().parent.parent
KEYS = {
    "claude token": "sk-ant-" + "oat01-" + "aB3_-" * 19,
    "github token": "gh" + "p_" + "a1B2" * 9,
    "github fine-grained token": "github" + "_pat_" + "a1B2_" * 16,
    "aws key": "AK" + "IA" + "Q1" * 8,
    "temporary aws key": "AS" + "IA" + "Q1" * 8,
    "openai key": "sk-" + "a1B2" * 12,
    "openai project key": "sk-" + "proj-" + "a1B2_" * 16,
    "openai named service key": "sk-" + "my-app-" + "a1B2" * 5 + "T3Blbk" + "FJ" + "a1B2" * 5,
    "openrouter key": "sk-" + "or-v1-" + "a1b2" * 16,
    "private key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
}


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "private history")


@pytest.fixture
def source(tmp_path, monkeypatch):
    # conftest.py gives a throwaway HOME. No other git settings may reach these repositories.
    for name in [name for name in os.environ if name.startswith("GIT_") or name == "XDG_CONFIG_HOME"]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Private Person")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "private@example.test")
    repo, public = tmp_path / "source", tmp_path / "public.git"
    for args in (["init", "-q", str(repo)], ["init", "-q", "--bare", str(public)]):
        subprocess.run(["git", *args], check=True)
    git(repo, "checkout", "-q", "-b", "main")
    (repo / "app.py").write_text("print('old')\n")
    commit(repo)
    git(repo, "push", "-q", str(public), "main")
    git(repo, "config", "cauth.publicUrl", str(public))
    (repo / ".git" / "info" / "public-blocklist").write_text("# one per line\n\nsecretclient\n")
    (repo / "app.py").write_text("print('new')\n")
    commit(repo)
    return repo


def publish(repo, *args):
    """Run the script. Return its result and whether the public tip moved."""
    public = repo.parent / "public.git"
    before = git(public, "rev-parse", "main")
    done = subprocess.run(["bash", str(REPO / "scripts" / "publish-public.sh"), *args], cwd=repo,
                          capture_output=True, text=True)
    return done, git(public, "rev-parse", "main") != before


def test_push_sends_one_neutral_snapshot_without_private_paths(source):
    public = source.parent / "public.git"
    old_tip = git(public, "rev-parse", "main")
    (source / ".aichats").mkdir()
    (source / ".aichats" / "log.md").write_text(f"SecretClient {KEYS['claude token']}\n")
    (source / "RESUME.md").write_text("secretclient\n")
    commit(source)

    done, moved = publish(source)
    assert (done.returncode, moved) == (0, False), done.stderr
    assert "Dry run" in done.stdout

    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (0, True), done.stderr
    assert git(public, "ls-tree", "-r", "--name-only", "main") == "app.py"
    assert git(public, "show", "main:app.py") == "print('new')"
    assert git(public, "log", "-1", "--format=%P|%an|%cn|%s", "main") == \
        f"{old_tip}|Cauth contributors|Cauth contributors|Update source"


@pytest.mark.parametrize("place", ["file", "binary", "file name", "link", "message"])
def test_a_private_word_stops_the_publish(source, place):
    args = ["--push"]
    if place == "file":
        (source / "notes.txt").write_text("work for SecretClient\n")
    elif place == "binary":
        (source / "data.bin").write_bytes(b"\x00\xff\nsecretclient\x00")
    elif place == "file name":
        (source / "secretclient.txt").write_text("fine\n")
    elif place == "link":
        (source / "link").symlink_to("../secretclient/app.py")
    else:
        args += ["-m", "Update for secretclient"]
        (source / "notes.txt").write_text("fine\n")
    commit(source)
    done, moved = publish(source, *args)
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "REFUSED: private words or keys found" in done.stderr


@pytest.mark.parametrize("kind", KEYS)
def test_a_key_that_is_not_on_the_word_list_stops_the_publish(source, kind):
    (source / "notes.txt").write_text(f"value={KEYS[kind]}\n")
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "notes.txt" in done.stderr
    assert KEYS[kind] not in done.stdout + done.stderr


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("text", [KEYS["claude token"], "work for SecretClient"], ids=["token", "word"])
def test_utf16_text_is_checked_too(source, encoding, text):
    (source / "notes.txt").write_bytes(f"value\r\n{text}\r\n".encode(encoding))
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "notes.txt" in done.stderr


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_a_word_with_an_accent_is_found_in_utf16_text(source, encoding):
    (source / ".git" / "info" / "public-blocklist").write_text("caf\u00e9\n", encoding="utf-8")
    # The lone surrogate is not valid text. The check must read on after it.
    text = "bad \udc00 mark, lunch at caf\u00e9 today\n"
    (source / "notes.txt").write_bytes(text.encode(encoding, "surrogatepass"))
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout


def test_a_key_in_a_file_name_is_not_shown(source):
    key = KEYS["claude token"]
    (source / f"secretclient-{key}.txt").write_text("secretclient\n")
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "REFUSED: private words or keys found in file paths" in done.stderr
    assert key not in done.stdout + done.stderr


def test_the_made_up_tokens_in_this_repository_pass(source):
    ignore = shutil.ignore_patterns("__pycache__")
    for folder in ("tests", "scripts", "docs"):
        if (REPO / folder).is_dir():
            shutil.copytree(REPO / folder, source / folder, ignore=ignore)
    for path in [*REPO.glob("*.py"), *REPO.glob("*.md"), *REPO.glob("install.*")]:
        shutil.copy(path, source)
    commit(source)
    # This file names the usual made-up word, so the list needs another one.
    (source / ".git" / "info" / "public-blocklist").write_text("other" + "client\n")
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (0, True), done.stderr


def test_a_private_word_that_is_not_utf8_still_counts(source, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    (source / ".git" / "info" / "public-blocklist").write_bytes(b"nobodyhere\ncaf\xe9\n")
    (source / "notes.txt").write_bytes(b"lunch at caf\xe9 today\n")
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout


LIST_STYLES = {
    "windows": b"%s\r\nnobodyhere\r\n",
    "old mac": b"nobodyhere\r%s\r",
    "spaces": b"nobodyhere\n\t %s \t\n",
    "no last line end": b"nobodyhere\n%s",
    "byte-order mark": b"\xef\xbb\xbf%s\nnobodyhere\n",
    "mark, comment and windows": b"\xef\xbb\xbf# note\r\n\r\n%s \r\n",
}


@pytest.mark.parametrize("style", LIST_STYLES)
def test_lists_work_however_the_editor_saved_them(source, style):
    info = source / ".git" / "info"
    (info / "public-blocklist").write_bytes(LIST_STYLES[style] % b"secretclient")
    (info / "public-exclude").write_bytes(LIST_STYLES[style] % b"plans.md")
    (source / "plans.md").write_text("private\n")
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (0, True), done.stderr
    assert git(source.parent / "public.git", "ls-tree", "-r", "--name-only", "main") == "app.py"

    (source / "notes.txt").write_text("work for SecretClient\n")
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "notes.txt" in done.stderr


@pytest.mark.parametrize("text, encoding", [("nobodyhere\r\n", "utf-16-le"), ("\u674e\u660e", "utf-16")],
                         ids=["no byte-order mark", "no zero byte"])
@pytest.mark.parametrize("name", ["public-blocklist", "public-exclude"])
def test_a_utf16_list_stops_the_publish(source, name, text, encoding):
    (source / ".git" / "info" / name).write_bytes(text.encode(encoding))
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "save it as UTF-8" in done.stderr


def test_an_excluded_path_can_start_with_a_space(source):
    (source / ".git" / "info" / "public-exclude").write_text(" plans.md\n")
    (source / " plans.md").write_text("private\n")
    commit(source)
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (0, True), done.stderr
    assert git(source.parent / "public.git", "ls-tree", "-r", "--name-only", "main") == "app.py"


def test_a_broken_iconv_stops_the_publish(source, tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "iconv"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "iconv does not work" in done.stderr


@pytest.mark.parametrize("name", ["public-blocklist", "public-exclude"])
def test_a_named_pipe_as_list_stops_the_publish(source, name):
    path = source / ".git" / "info" / name
    path.unlink(missing_ok=True)
    os.mkfifo(path)
    run = subprocess.Popen(["bash", str(REPO / "scripts" / "publish-public.sh")], cwd=source,
                           stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        _, errors = run.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(run.pid, signal.SIGKILL)  # Its child holds the pipe, so end the whole group.
        run.communicate()
        pytest.fail("the script waits for the pipe")
    assert run.returncode == 1
    assert "REFUSED" in errors


def test_nothing_is_published_without_a_word_list(source):
    (source / ".git" / "info" / "public-blocklist").write_text("# no words yet\n")
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False)
    assert "has no words" in done.stderr


def test_an_extra_private_path_stays_out_and_an_unreadable_list_stops_the_publish(source):
    (source / "plans.md").write_text("private\n")
    commit(source)
    extra = source / ".git" / "info" / "public-exclude"
    extra.mkdir()  # Not readable as a file, also for root.
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    assert "could not read" in done.stderr
    extra.rmdir()
    extra.symlink_to("gone")
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (1, False), done.stdout
    extra.unlink()
    extra.write_text("plans.md\n")
    done, moved = publish(source, "--push")
    assert (done.returncode, moved) == (0, True), done.stderr
    assert git(source.parent / "public.git", "ls-tree", "-r", "--name-only", "main") == "app.py"
