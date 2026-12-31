"""Long-lived setup-token accounts. Secrets stay in one private, atomic store."""

from __future__ import annotations

import os
from contextlib import contextmanager
import json
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import cauth
import diagnostics


HELP = """Claude OAuth token manager
  cauth                     open long-lived OAuth account manager
  cauth login <alias>        run claude setup-token, then securely save its token
  cauth add <alias>          paste an existing setup-token (hidden input)
  cauth switch <alias>       select the token for future Claude launches
  cauth run [--] [args...]   launch Claude with the selected token
  cauth verify              test the selected token through Claude
  cauth status [--json]      show aliases/check results, never tokens
  cauth list                list token aliases
  cauth rename <old> <new>   rename a token account
  cauth remove <alias>       delete a stored token
  cauth shell-init <shell>   print a secret-free claude function (bash/zsh/fish/powershell)
  cauth install-shell <shell> install the function in bash/zsh startup files
  cauth clear-login --yes    clear an old browser-login marker without rollback
  cauth reset --yes          remove all tokens, old profiles and local file logins
  cauth legacy [command]    access the previous browser-profile workflow
  cauth doctor [--fix]      check installation; --fix repairs the claude launcher
  cauth logs [--path]        show recent diagnostics or their location (no tokens/prompts)

Set CAUTH_ALIAS to use another saved account for one launch. Your selection stays the same:
  CAUTH_ALIAS=work claude

Use 'cauth run' or the shell function to apply your selection. Already-running Claude
processes retain their original environment. Setup-tokens have a documented one-year
lifetime; imported token age and server-side revocation cannot be inferred locally.
"""


class NoSelection(cauth.CauthError):
    """No account is selected and CAUTH_ALIAS names none."""


def path():
    return cauth.CONFIG_DIR / "tokens.json"


def launcher_dir():
    """Holds Cauth's secret-free `claude` launcher, placed first on PATH."""
    return cauth.CONFIG_DIR / "bin"


# Each of these sends Claude to another provider, whatever token it was given.
PROVIDER_OVERRIDES = (
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_GATEWAY",
)
# Caller-chosen authentication. A launch through the PATH launcher that already has one
# of these (for example a child of a Cauth-launched session) keeps it untouched. Every
# other launch drops them all.
AUTH_OVERRIDES = (
    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID",
    *PROVIDER_OVERRIDES,
)

# Setup-tokens last one year; warn a month ahead so renewal is not a surprise.
TOKEN_AGE_WARNING_DAYS = 330
# Real ones are a little longer. A copy of only the first line of a wrapped token is shorter.
USUAL_TOKEN_LENGTH = 100
SHELL_BLOCK = ("# >>> Claude Cauth OAuth >>>", "# <<< Claude Cauth OAuth <<<")


def load():
    if not path().exists():
        return {"active": None, "accounts": {}}
    data = cauth.read_json(path())
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        raise cauth.CauthError("Invalid token store. Reset all logins to start fresh.")
    data.setdefault("active", None)
    for alias, entry in data["accounts"].items():
        cauth.validate_alias(alias)
        if not isinstance(entry, dict):
            raise cauth.CauthError("Invalid token account.")
        validate_token(entry.get("token"))
        if entry.get("last_check") is not None and not isinstance(entry["last_check"], dict):
            raise cauth.CauthError("Invalid token check metadata. Reset the damaged token store.")
    if data.get("active") is not None and (
        not isinstance(data["active"], str) or data["active"] not in data["accounts"]
    ):
        raise cauth.CauthError("Selected token is missing. Reset the damaged token store.")
    return data


def new_alias(alias, accounts):
    """Refuse a new name that looks like an option. A saved one keeps working."""
    alias = cauth.validate_alias(alias)
    if alias.startswith("-") and alias not in accounts:
        raise cauth.CauthError("A new account name cannot start with a dash.")
    return alias


def validate_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"sk-ant-oat01-[A-Za-z0-9_-]+", token):
        raise cauth.CauthError("Paste only the OAuth token from claude setup-token, not an API key or authorization code.")
    return token


@diagnostics.traced("token.save")
def save(alias, token, source="imported"):
    token = validate_token(token.strip())
    with cauth.operation_lock(wait=cauth.LOCK_WAIT):
        data = load()
        alias = new_alias(alias, data["accounts"])
        diagnostics.event("token.save_details", replacing=alias in data["accounts"])
        # A single replace commits the secret and its metadata together. No stale backups.
        data["accounts"][alias] = {
            "token": token, "saved_at": int(time.time()), "source": source,
            "last_check": None,
        }
        if data["active"] is None:
            data["active"] = alias
        cauth.atomic_write_json(path(), data, mode=cauth.FILE_MODE)
    return ensure_shell_integration()


@diagnostics.traced("token.select")
def select(alias):
    with cauth.operation_lock(wait=cauth.LOCK_WAIT):
        data = load()
        if alias not in data["accounts"]:
            raise cauth.CauthError(f"No long-lived token for '{alias}'. Run cauth login '{alias}' first.")
        data["active"] = alias
        cauth.atomic_write_json(path(), data)
    return ensure_shell_integration()


@diagnostics.traced("token.remove")
def remove(alias):
    with cauth.operation_lock(wait=cauth.LOCK_WAIT):
        data = load()
        if alias not in data["accounts"]:
            raise cauth.CauthError(f"Unknown token alias '{alias}'.")
        del data["accounts"][alias]
        if data["active"] == alias:
            data["active"] = None
        cauth.atomic_write_json(path(), data)


@diagnostics.traced("token.rename")
def rename(old, new):
    with cauth.operation_lock(wait=cauth.LOCK_WAIT):
        data = load()
        new = new_alias(new, data["accounts"])
        if old not in data["accounts"] or new in data["accounts"]:
            raise cauth.CauthError("Source alias must exist and destination must be unused.")
        data["accounts"][new] = data["accounts"].pop(old)
        if data["active"] == old:
            data["active"] = new
        cauth.atomic_write_json(path(), data)


def warn(text):
    """One line on the error stream. A closed or full stream must never stop a launch."""
    try:
        if sys.stderr is not None:  # None when closed, and then print would use the output.
            print(text, file=sys.stderr)
    except (OSError, ValueError):
        pass


def public_status():
    data = load()
    # Explicit allowlist: secrets must never reach status JSON, UI, or reports.
    return {"active": data["active"], "accounts": {
        alias: {key: entry.get(key) for key in ("saved_at", "source", "last_check")}
        for alias, entry in data["accounts"].items()
    }}


def days_since(saved_at):
    """Whole days since a token was saved, or None when the store holds no usable date."""
    try:
        return max(0, int((time.time() - saved_at) // 86400))
    except (TypeError, OverflowError, ValueError):
        return None


def saved_description(saved_at):
    """The saved date and its age. Never an end date: Cauth cannot know one."""
    days = days_since(saved_at)
    if days is None:
        return "saved date unknown"
    try:
        return f"saved {time.strftime('%Y-%m-%d', time.localtime(saved_at))} ({days} day{'' if days == 1 else 's'} ago)"
    except (TypeError, OverflowError, ValueError, OSError):
        return "saved date unknown"


def environment(token=None):
    env = os.environ.copy()
    diagnostics.event(
        "claude.environment", oauth_override=bool(env.get("CLAUDE_CODE_OAUTH_TOKEN")),
        api_key_override=bool(env.get("ANTHROPIC_API_KEY")),
        bearer_override=bool(env.get("ANTHROPIC_AUTH_TOKEN")),
        provider_override=any(bool(env.get(key)) for key in PROVIDER_OVERRIDES),
        endpoint_override=bool(env.get("ANTHROPIC_BASE_URL")),
    )
    for key in AUTH_OVERRIDES:
        env.pop(key, None)
    if token is not None:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = validate_token(token)
    return env


def selected(warn_age=False):
    data = load()
    # CAUTH_ALIAS picks an account for one launch and leaves the saved choice alone.
    alias = os.environ.get("CAUTH_ALIAS") or data["active"]
    if not alias:
        diagnostics.event("token.selection_rejected", reason="missing_selection")
        raise NoSelection("No token selected. Run cauth login <alias>, then cauth switch <alias>.")
    if alias not in data["accounts"]:
        diagnostics.event("token.selection_rejected", reason="unknown_alias")
        raise cauth.CauthError("CAUTH_ALIAS names an account that is not saved. Run cauth list.")
    entry = data["accounts"][alias]
    days = days_since(entry.get("saved_at"))
    if warn_age and days is not None and days >= TOKEN_AGE_WARNING_DAYS:
        # A pasted token can be older than the day it was saved, never younger.
        least = "" if entry.get("source") == "setup-token" else "at least "
        warn(f"cauth: the token for {alias} is {least}{days} days old and setup-tokens last one "
             f"year. Run cauth login {alias} to renew it.")
    return alias, entry["token"]


def override_note(accounts):
    """The account CAUTH_ALIAS makes this terminal use, or "" when it is not set."""
    override = os.environ.get("CAUTH_ALIAS")
    if not override:
        return ""
    if override in accounts:
        return f"This terminal uses: {override} (set by CAUTH_ALIAS)"
    return "CAUTH_ALIAS names an account that is not saved, so Claude will not start here."


def caller_sign_in(keys=AUTH_OVERRIDES):
    """True when this environment brings its own sign-in. A provider set to 0 is off."""
    return any(os.environ.get(key) and not (
        key in PROVIDER_OVERRIDES and os.environ[key].strip().lower() in ("0", "false", "no", "off"))
        for key in keys)


def bare_sign_in(args):
    """True when the caller brought a sign-in that Claude's bare mode reads: an API key, a
    provider, or a key helper in --settings. Bare mode never reads an OAuth token."""
    if caller_sign_in(("ANTHROPIC_API_KEY", *PROVIDER_OVERRIDES)):
        return True
    try:
        value = split_settings(args)[1]
        # Only a regular file: reading a pipe here would leave nothing for Claude.
        if value is None or not (value.lstrip().startswith("{") or os.path.isfile(value)):
            return False
        helper = read_settings(value).get("apiKeyHelper")
        return isinstance(helper, str) and bool(helper.strip())
    except cauth.CauthError:
        return False


def sign_in_notes():
    """One line for each sign-in this terminal has that some launches keep."""
    notes = {
        "ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY is set. Claude started by a script or 'command claude' may "
                             "bill it per token instead of using your saved account.",
        "CLAUDE_CODE_OAUTH_TOKEN": "CLAUDE_CODE_OAUTH_TOKEN is set. Claude started by a script or "
                                   "'command claude' here keeps that token, even after cauth switch.",
    }
    # CAUTH_ALIAS makes every launch drop them.
    return [] if os.environ.get("CAUTH_ALIAS") else [text for name, text in notes.items() if os.environ.get(name)]


def _read_windows_paste():
    try:
        import msvcrt
    except ImportError as exc:
        diagnostics.event("token.input_rejected", reason="hidden_input_unavailable")
        raise cauth.CauthError("This terminal cannot hide input. Use a real terminal; token was not read.") from exc
    def read_character():
        while True:
            char = msvcrt.getwch()  # Console input without echo; never a visible fallback.
            if char in ("\x00", "\xe0"):
                msvcrt.getwch()  # Ignore the rest of a function/arrow-key sequence.
                continue
            return char
    print("Paste setup-token (hidden; press Enter after pasting, then again if needed): ", end="", flush=True)
    try:
        return _collect_hidden_input(read_character, lambda message: print("\n" + message, flush=True))
    finally:
        print()


def _collect_hidden_input(read_character, notice):
    """Keep pasted paragraphs intact; Enter submits after a bracketed paste."""
    lines, current = [], ""
    escape = ""
    bracketed = False
    paste_complete = False
    previous_cr = False
    waiting_notice = False
    while True:
        char = read_character()
        if not char or char == "\x04":
            raise EOFError
        if char == "\x03":
            raise KeyboardInterrupt
        if escape:
            escape += char
            if escape == "\x1b[200~":
                bracketed, escape = True, ""
                paste_complete = False
            elif escape == "\x1b[201~":
                bracketed, escape = False, ""
                paste_complete = True
                notice("Received hidden text. Press Enter to finish.")
            elif not any(marker.startswith(escape) for marker in ("\x1b[200~", "\x1b[201~")):
                escape = ""
            continue
        if char == "\x1b":
            escape = char
            previous_cr = False
            continue
        if char == "\n" and previous_cr:
            previous_cr = False
            continue
        previous_cr = char == "\r"
        if char in ("\r", "\n"):
            if paste_complete and (lines or current.strip()):
                return "\n".join(lines + ([current] if current.strip() else []))
            if not current.strip():
                if lines and not bracketed:
                    return "\n".join(lines)
                if lines and bracketed:
                    lines.append("")
                if not lines and not waiting_notice:
                    notice("No text received yet. Paste the token; input stays hidden.")
                    waiting_notice = True
            else:
                lines.append(current)
                if not bracketed:
                    notice("Received hidden text. Paste any remaining lines, or press Enter to finish.")
            current = ""
        elif char in ("\x7f", "\b"):
            current = current[:-1]
        elif char == "\x15":
            current = ""
        else:
            current += char
            paste_complete = False


def _read_token_paste():
    if os.name == "nt":
        return _read_windows_paste()
    import termios
    # Keep echo disabled for the ENTIRE paste, including embedded newlines. Repeated
    # standalone getpass calls restore echo between lines and can expose queued text.
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError as exc:
        diagnostics.event("token.input_rejected", reason="hidden_input_unavailable")
        raise cauth.CauthError("A real terminal is required for hidden token input.") from exc
    with os.fdopen(fd, "r") as terminal:
        original = termios.tcgetattr(fd)
        hidden = original[:]
        hidden[6] = original[6][:]
        hidden[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON)
        hidden[3] |= termios.ISIG
        # Preserve CR/LF bytes: mapping CR to LF would turn a Windows CRLF into
        # two newlines, prematurely submitting a wrapped token before its tail.
        hidden[0] &= ~(termios.ICRNL | termios.IGNCR | termios.INLCR)
        hidden[6][termios.VMIN] = 1
        hidden[6][termios.VTIME] = 0
        try:
            termios.tcsetattr(fd, termios.TCSANOW, hidden)
            os.write(fd, b"\x1b[?2004h")
            os.write(fd, b"Paste setup-token (hidden; press Enter after pasting, then again if needed): ")
            return _collect_hidden_input(
                lambda: os.read(fd, 1).decode("latin1"),
                lambda message: os.write(fd, ("\n" + message + "\n").encode()),
            )
        finally:
            termios.tcsetattr(fd, termios.TCSAFLUSH, original)
            os.write(fd, b"\x1b[?2004l\n")


def _token_from_paste(pasted):
    """Accept one token, a quoted/export value, or Claude's labelled output."""
    invalid = "Paste one complete OAuth token or the labelled setup-token output."
    if pasted.count("sk-ant-oat01-") != 1:
        raise cauth.CauthError(invalid)
    lines = pasted.strip().splitlines()
    index = next(i for i, line in enumerate(lines) if "sk-ant-oat01-" in line)
    # Only the official heading may precede a copied output block. Do not extract
    # a credential embedded in arbitrary prose, commands, or diagnostic output.
    before = "\n".join(lines[:index]).strip()
    if before and not before.endswith("Your OAuth token (valid for 1 year):"):
        raise cauth.CauthError(invalid)
    first = lines[index].strip()
    if first.startswith("export CLAUDE_CODE_OAUTH_TOKEN="):
        first = first[len("export CLAUDE_CODE_OAUTH_TOKEN="):]
    quote = first[:1] if first[:1] in ("'", '"') else ""
    if quote:
        first = first[1:]
    parts = [first]
    remaining = lines[index + 1:]
    for offset, line in enumerate(remaining):
        if not line.strip():
            suffix = "\n".join(remaining[offset:]).strip()
            if suffix and (not before or suffix != (
                "Store this token securely. You won't be able to see it again.\n\n"
                "Use this token by setting: export CLAUDE_CODE_OAUTH_TOKEN=<token>"
            )):
                raise cauth.CauthError(invalid)
            break
        parts.append(line.strip())
    token = "".join(parts)
    if quote:
        if not token.endswith(quote):
            raise cauth.CauthError(invalid)
        token = token[:-1]
    return validate_token(token)


def read_token(replaces=""):
    """Ask until a paste holds one token. One that looks cut short needs a yes, since Claude
    may change the length one day."""
    usual, short = max(USUAL_TOKEN_LENGTH, len(replaces)), None
    while True:
        pasted = _read_token_paste()
        if short and pasted.strip().lower() in ("y", "yes"):
            return short
        short = None
        # Diagnostics describe shape only; parsing never logs the pasted value.
        token = re.sub(r"\s+", "", pasted)
        diagnostics.event("token.paste", characters=len(token), lines=len(pasted.splitlines()),
                          has_prefix=token.startswith("sk-ant-oat01-"), whitespace_removed=token != pasted)
        try:
            token = _token_from_paste(pasted)
            if len(token) >= usual:
                return token
            short = token
            diagnostics.event("token.paste_rejected", reason="looks_cut")
            print(f"This token looks cut short: it has {len(token)} characters, and {usual} or more are "
                  "expected. Nothing is saved yet. Paste the full token, including all wrapped lines, "
                  "or type yes to save this one.")
        except cauth.CauthError:
            diagnostics.event("token.paste_rejected", reason="invalid_format")
            print("No single complete token found. Copy the full token or its export assignment, including all wrapped lines. A terminal with bracketed paste also accepts Claude's labelled token output. Abbreviated tokens and multiple tokens cannot be saved. Ctrl+C cancels; you do not need to authorize again.")


@diagnostics.traced("token.login")
def login(alias, generate=True):
    diagnostics.event("token.login_details", generate=generate)
    # A damaged store or a bad name must stop this before the sign-in, not after it.
    accounts = load()["accounts"]
    alias = new_alias(alias, accounts)
    if generate:
        print("Claude will create a long-lived OAuth token. Copy its FULL token, including wrapped lines, then paste it into Cauth's hidden prompt. Press Enter after pasting; terminals without bracketed paste need a blank line to finish.")
        # The official command needs the real terminal; it prints the new token itself.
        code = subprocess.call([cauth.claude_executable(), "setup-token"], env=environment())
        diagnostics.event("token.generator_exit", returncode=code)
        if code:
            raise cauth.CauthError(f"Token creation exited with status {code}. Stored token unchanged.")
    token = read_token(accounts.get(alias, {}).get("token", ""))
    try:
        notice = save(alias, token, "setup-token" if generate else "imported")
    except (cauth.CauthError, OSError):
        print(f"The new token was not saved. Fix the problem below, then run cauth add {shlex.quote(alias)} and "
              "paste the same token. You do not need to sign in again.", file=sys.stderr)
        raise
    print(f"Saved long-lived token for {alias}.")
    print(notice)


def replace_process(argv, env):
    """Turn this process into Claude, so signals and the exit code are Claude's own.

    Files the caller left open stay open, as when Claude is started directly. A script
    that holds a lock that way keeps it until Claude exits.
    """
    # Python ignores these; an ignored signal would stay ignored in Claude.
    for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    os.execve(argv[0], argv, env)


def start_claude(argv, env=None, replace=False):
    env = os.environ if env is None else env
    if os.name != "posix":  # Windows has no real exec: the caller would not wait for Claude.
        return subprocess.call(argv, env=env)
    if replace:
        return replace_process(argv, env)
    # Ctrl+C reaches Claude too, so wait for its own clean-up. A second one ends the wait.
    default = signal.getsignal(signal.SIGINT) is signal.default_int_handler
    if default:
        signal.signal(signal.SIGINT, lambda *_: signal.signal(signal.SIGINT, signal.default_int_handler))
    try:
        code = subprocess.call(argv, env=env)
        return 128 - code if code < 0 else code  # Ended by a signal: the code a shell gives.
    finally:
        if default:
            signal.signal(signal.SIGINT, signal.default_int_handler)


@diagnostics.traced("claude.launch")
def run(args, replace=False):
    """Launch Claude. With `replace` it takes over this process and run does not return,
    unless Cauth must stay to delete a temporary settings file."""
    if args[:1] == ["--"]:
        args = args[1:]
    # A launch that names its account never falls back to another sign-in: it takes the strict path below.
    via_launcher = os.environ.pop("CAUTH_SHIM", None) == "1" and not os.environ.get("CAUTH_ALIAS")
    options = args[:args.index("--")] if "--" in args else args  # The rest is prompt text.
    bare = any(arg == "--bare" or arg.startswith("--bare=") for arg in options)
    simple = os.environ.get("CLAUDE_CODE_SIMPLE", "").strip().lower() in ("1", "true", "yes", "on")
    # Only the launcher keeps a sign-in the caller brought. The strict path drops an API key.
    own_bare_sign_in = (bare or simple) and via_launcher and bare_sign_in(args)
    if bare and not own_bare_sign_in:
        diagnostics.event("claude.launch_rejected", reason="bare_mode")
        raise cauth.CauthError("Claude bare mode ignores OAuth tokens. Remove --bare, or use it in a "
                               "script that has its own API key.")
    claude = cauth.claude_executable()
    if not os.path.isabs(claude):
        raise cauth.CauthError("Claude executable not found on PATH. Reinstall Claude Code.")
    if args[:1] == ["setup-token"]:
        return start_claude([claude, *args], environment(), replace)
    if simple and not own_bare_sign_in:
        # Not a stop: the variable also reaches commands that need no sign-in, such as --version.
        warn("cauth: Claude bare mode ignores OAuth tokens. Unset CLAUDE_CODE_SIMPLE to use your "
             "saved account.")
    if via_launcher:
        # A plain `claude` launch that skipped the shell function. Supply the token when
        # the caller brought no authentication of its own; never block the launch.
        token = None
        if not own_bare_sign_in and not caller_sign_in():
            try:
                token = selected(warn_age=True)[1]
            except cauth.CauthError as exc:
                warn(f"cauth: {exc} Starting Claude without a saved token.")
        diagnostics.event("claude.launcher", token_supplied=token is not None)
        if os.environ.get("ANTHROPIC_API_KEY"):
            warn("cauth: ANTHROPIC_API_KEY is set, so this Claude may bill it per token instead of "
                 "using your saved account.")
        if token is None:
            if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and not bare:
                with token_launch_args(args) as guarded:
                    return start_claude([claude, *guarded], replace=replace and inline_settings(guarded))
            return start_claude([claude, *args], replace=replace)
    else:
        try:
            _, token = selected(warn_age=True)
        except NoSelection as exc:
            # The shell function must not block Claude after a reset. Unlike the launcher it
            # still drops an inherited API key, so that key cannot start billing per token.
            warn(f"cauth: {exc} Starting Claude without a saved token.")
            return start_claude([claude, *args], environment(), replace)
    diagnostics.event("claude.launch_details", argument_count=len(args), interactive=not bool(args))
    with token_launch_args(args) as guarded:
        code = start_claude([claude, *guarded], environment(token), replace and inline_settings(guarded))
    diagnostics.event("claude.exit", returncode=code)
    return code


def inline_settings(guarded):
    """True when token_launch_args made no temporary file to delete after Claude exits."""
    return guarded[1].startswith("{")


def split_settings(args):
    """The arguments without --settings, and its last value: Claude accepts only that one."""
    kept, value = [], None
    iterator = iter(args)
    for arg in iterator:
        if arg == "--":
            kept.extend([arg, *iterator])
            break
        if arg == "--settings":
            value = next(iterator, None)
            if value is None:
                raise cauth.CauthError("--settings requires a JSON object or settings file.")
        elif arg.startswith("--settings="):
            value = arg.split("=", 1)[1]
        else:
            kept.append(arg)
    return kept, value


def read_settings(value):
    try:
        settings = json.loads(value if value.lstrip().startswith("{")
                              else Path(value).read_text(encoding="utf-8-sig"))
        if not isinstance(settings, dict):
            raise ValueError("settings object required")
        return settings
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise cauth.CauthError("Cannot read --settings as a JSON object; Claude was not launched.") from None


@contextmanager
def token_launch_args(args):
    """Disable browser-only Remote Control for this token launch, not globally.

    Claude accepts only the last --settings value. Preserve that object's other keys.
    Settings given as text were in argv already and stay there, so no file can be left
    behind. Settings from a file go through a private temporary file, to keep them out of
    argv. So does text that Linux would refuse as one argument (128 KiB), and all of it on
    Windows, where Cauth stays open anyway and a batch file could misread the text.
    """
    kept, settings_value = split_settings(strip_remote_control(args))
    settings = {} if settings_value is None else read_settings(settings_value)
    settings.update(remoteControlAtStartup=False, disableRemoteControl=True)
    text = json.dumps(settings)
    if settings_value is None or (os.name == "posix" and settings_value.lstrip().startswith("{")
                                  and len(text) < 128 * 1024):
        yield ["--settings", text, *kept]
    else:
        with tempfile.TemporaryDirectory(prefix="cauth-launch-") as directory:
            target = Path(directory) / "settings.json"
            cauth.atomic_write_json(target, settings, mode=cauth.FILE_MODE)
            yield ["--settings", str(target), *kept]


def strip_remote_control(args):
    """Setup-tokens cannot run Remote Control; Claude answers the flag with a /login
    prompt. Drop it (and its optional name, parsed the way Claude parses it)."""
    kept, skip_name, dropped = [], False, False
    iterator = iter(args)
    for arg in iterator:
        if arg == "--":
            kept.extend([arg, *iterator])
            break
        if skip_name:
            skip_name = False
            if not arg.startswith("-"):
                continue
        if arg in ("--remote-control", "--rc"):
            skip_name = dropped = True
            continue
        if arg.startswith(("--remote-control=", "--rc=")):
            dropped = True
            continue
        kept.append(arg)
    if dropped:
        warn("cauth: removed --remote-control. Long-lived tokens cannot use Remote Control, "
             "and Claude would ask you to log in.")
    return kept


@diagnostics.traced("token.verify")
def verify(account=None):
    alias, token = account or selected()
    result = cauth.run_claude_probe(oauth_token=token)
    diagnostics.event("token.verify_result", returncode=result.returncode, kind=result.kind)
    # Every launch holds this lock for a moment. Do not lose a 90 second check to that.
    with cauth.operation_lock(wait=cauth.LOCK_WAIT):
        data = load()
        entry = data["accounts"].get(alias)
        if entry and entry["token"] == token:
            entry["last_check"] = {"kind": result.kind, "at": int(time.time())}
            cauth.atomic_write_json(path(), data)
    return result


def shell_init(shell):
    # Put the launcher first on PATH (moving it if already present), so scripts, tmux
    # commands and `command claude` also get the token, not only typed commands.
    front = (f"_cauth_bin={shlex.quote(str(launcher_dir()))}\n"
             'PATH=":$PATH:"; PATH="${PATH//":$_cauth_bin:"/:}"; PATH="${PATH#:}"; PATH="${PATH%:}"\n'
             'export PATH="$_cauth_bin${PATH:+:$PATH}"; unset _cauth_bin\n')
    posix = front + 'unalias claude 2>/dev/null || true\nclaude() { command cauth run -- "$@"; }'
    scripts = {
        "bash": posix,
        "zsh": posix,
        "fish": 'function claude; command cauth run -- $argv; end',
        "powershell": 'function global:claude { & cauth run -- @args }',
    }
    if shell not in scripts:
        raise cauth.CauthError("Supported shells: bash, zsh, fish, powershell.")
    return scripts[shell]


def launch_instructions():
    shell = Path(os.environ.get("SHELL", "")).name
    commands = {
        "bash": 'eval "$(cauth shell-init bash)"',
        "zsh": 'eval "$(cauth shell-init zsh)"',
        "fish": "cauth shell-init fish | source",
        "pwsh": "cauth shell-init powershell | Out-String | Invoke-Expression",
        "powershell": "cauth shell-init powershell | Out-String | Invoke-Expression",
    }
    command = commands.get(shell)
    notice = "Use claude or your usual shortcut (such as cc) outside Cauth."
    if command:
        notice += ("\nExisting terminal still asks for login? Exit Claude, then run once:\n  "
                   + command)
    else:
        notice += "\nLoad the function from cauth shell-init <shell> in your terminal."
    if shell in ("bash", "zsh"):
        notice += "\nOr open a new terminal session after successful shell setup."
    notice += ("\nCauth cannot refresh its parent terminal. Once integration is loaded, "
               "token switches apply on the next Claude launch; no terminal refresh is needed."
               "\nAlready-running Claude sessions keep their original token.")
    return notice + "\nLong-lived tokens do not support Remote Control (--remote-control)."


def install_launcher():
    """Write the secret-free PATH launcher. Rewritten only when it differs."""
    found = shutil.which("cauth", path=os.pathsep.join(
        entry for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and os.path.realpath(entry) != os.path.realpath(launcher_dir())))
    script = str(Path(cauth.__file__).resolve())
    # -E: a project's PYTHONPATH must not break Cauth. Claude still gets the variable.
    command = " ".join(map(shlex.quote, [found] if found else [sys.executable, "-E", script]))
    usable = f"[ -x {shlex.quote(found or sys.executable)} ]" + (
        "" if found else f" && [ -r {shlex.quote(script)} ]")
    target = launcher_dir() / "claude"
    body = ("#!/bin/sh\n"
            "# Generated by Cauth. Contains no token. Sends plain `claude` launches through\n"
            "# Cauth so the selected long-lived token is supplied. Cauth repairs this file.\n"
            f'if {usable}; then CAUTH_SHIM=1 exec {command} run -- "$@"; fi\n'
            "# Cauth is gone: start the real Claude, found on PATH without this launcher.\n"
            "echo 'cauth: Cauth is missing, so Claude starts without your saved token. "
            "Reinstall Cauth, then run cauth status to repair.' >&2\n"
            "set -f; IFS=:; kept=\n"
            f'for entry in $PATH; do [ "${{entry:-.}}/claude" -ef {shlex.quote(str(target))} ] '
            '|| kept="${kept:+$kept:}$entry"; done\n'
            'unset IFS; set +f; PATH=$kept; export PATH\nexec claude "$@"\n')
    if target.exists() and not target.is_symlink():
        try:
            if target.read_text() == body and os.access(target, os.X_OK):
                return target
        except (OSError, UnicodeError):
            pass
    launcher_dir().mkdir(parents=True, exist_ok=True, mode=cauth.DIR_MODE)
    fd, temporary = cauth.tempfile.mkstemp(prefix=".claude-", dir=launcher_dir())
    temp = Path(temporary)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(body)
        os.chmod(temp, 0o700)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target


def launcher_on_path():
    target = os.path.normcase(os.path.realpath(launcher_dir()))
    return any(entry and os.path.normcase(os.path.realpath(entry)) == target
               for entry in os.environ.get("PATH", "").split(os.pathsep))


def heal(hint=True):
    """Quietly repair the launcher and shell block on every Cauth use. Only once a token
    is selected, so browser-login-only users keep a plain `claude`. Never raises.
    With `hint`, a terminal opened before the shell block existed is told to reload.
    A busy operation lock skips the repair; the next Cauth call does it."""
    try:
        if not load()["active"]:
            return
        shell = Path(os.environ.get("SHELL", "")).name
        if shell in ("bash", "zsh"):
            with cauth.operation_lock():
                install_shell(shell)
            if hint and not launcher_on_path():
                print(f"cauth: this terminal was opened before Cauth set up claude. Run "
                      f"'exec {shell}' here once so plain claude launches get your token.",
                      file=sys.stderr)
    except (OSError, UnicodeError, cauth.CauthError):
        diagnostics.event("shell.heal_failed")


def ensure_shell_integration():
    """Repair persistent routing after a committed token operation, without losing it."""
    shell = Path(os.environ.get("SHELL", "")).name
    if shell not in ("bash", "zsh"):
        return ("Token saved/selected. Use cauth run, or cauth shell-init <shell> "
                "to enable ordinary claude commands in your shell.")
    try:
        install_shell(shell)
    except (OSError, UnicodeError, cauth.CauthError):
        diagnostics.event("shell.install_failed", reason="startup_file_unavailable")
        return (f"Token saved/selected, but shell setup failed. Use cauth run now; "
                f"run cauth install-shell {shell} to diagnose and retry.")
    return "Claude startup integration installed/checked.\n" + launch_instructions()


def startup_file(shell):
    """The file this shell reads at start. Zsh looks in ZDOTDIR when that is set."""
    if shell == "zsh":
        return Path(os.environ.get("ZDOTDIR") or Path.home()) / ".zshrc"
    return Path.home() / ".bashrc"


def read_startup(target):
    """Text that turns back into the same bytes: old-style letters and line ends stay."""
    with open(target, encoding="utf-8", errors="surrogateescape", newline="") as stream:
        return stream.read()


def install_shell(shell):
    if shell not in ("bash", "zsh"):
        raise cauth.CauthError("Automatic installation supports bash/zsh. Use shell-init for fish/PowerShell.")
    install_launcher()
    destination = startup_file(shell)
    if destination.is_symlink():
        destination = destination.resolve(strict=True)
    original = read_startup(destination) if destination.exists() else ""
    start, end = SHELL_BLOCK
    block = start + "\n" + shell_init(shell) + "\n" + end

    def append(text):
        return text + ("\n" if text and not text.endswith("\n") else "") + "\n" + block + "\n"
    if start in original or end in original:
        if original.count(start) != 1 or original.count(end) != 1 or original.index(end) < original.index(start):
            raise cauth.CauthError("Cauth shell block is damaged; startup file was not changed.")
        before, rest = original.split(start, 1)
        _, after = rest.split(end, 1)
        # A later PATH line could push the launcher off the front, so move the block last.
        updated = (append(before + after.removeprefix("\n")) if "PATH" in after
                   else before + block + after)
    else:
        updated = append(original)
    if updated != original:
        if destination.exists():
            backup_fd, backup = cauth.tempfile.mkstemp(
                prefix=destination.name + ".cauth-backup-", dir=destination.parent)
            os.close(backup_fd)
            shutil.copyfile(destination, backup)
        fd, temporary = cauth.tempfile.mkstemp(prefix=".cauth-shell-", dir=destination.parent)
        temp = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as stream:
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp, cauth.file_mode_of(destination, cauth.FILE_MODE))
            os.replace(temp, destination)
        finally:
            temp.unlink(missing_ok=True)
        prune_shell_backups(destination)
    return destination


def prune_shell_backups(destination, keep=3):
    """Keep the newest few startup-file backups Cauth made; never touch other files."""
    prefix = destination.name + ".cauth-backup-"
    try:
        backups = sorted((p for p in destination.parent.iterdir()
                          if p.name.startswith(prefix) and p.is_file() and not p.is_symlink()),
                         key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for old in backups[keep:]:
            old.unlink(missing_ok=True)
    except OSError:
        diagnostics.event("shell.backup_prune_failed")


def main(argv):
    if not argv:
        heal(hint=False)
        from tokenui import run_tui
        code = run_tui()
        heal()  # After the full-screen UI closes, so an old terminal can see the hint.
        return code
    cmd, *args = argv
    if cmd != "shell-init":
        heal(hint=cmd != "run")
    if cmd == "logs" and args in ([], ["--path"]):
        print(str(diagnostics.path()) if args else diagnostics.read_recent() or "No diagnostic events recorded yet.")
        return 0
    cmd = {"ls": "list", "st": "status", "rm": "remove"}.get(cmd, cmd)
    arity = {"login": 1, "add": 1, "switch": 1, "remove": 1, "rename": 2,
             "verify": 0, "list": 0, "status": 0, "shell-init": 1, "install-shell": 1}
    if cmd == "run":
        return run(args, replace=True)
    if cmd not in arity or (len(args) != arity[cmd] and not (cmd == "status" and args == ["--json"])):
        print(HELP)
        return 2
    if cmd in ("login", "add"):
        login(args[0], generate=cmd == "login")
    elif cmd == "switch":
        notice = select(args[0])
        print(f"Selected {args[0]} for future launches through cauth run / the claude shell function. Not yet verified.")
        note = override_note(load()["accounts"])
        if note:
            print(note)
        print(notice)
    elif cmd == "remove":
        remove(args[0])
        print("Stored token removed. Already-running Claude sessions keep their token.")
    elif cmd == "rename":
        rename(*args)
    elif cmd == "verify":
        account = selected()
        print(f"Checking {account[0]} with Claude...", flush=True)
        result = verify(account)
        print(result.summary)
        if not result.ok:
            print(result.output)
        return 0 if result.ok else (1 if result.kind == "sign_in_required" else 3)
    elif cmd == "shell-init":
        print(shell_init(args[0]))
    elif cmd == "install-shell":
        destination = install_shell(args[0])
        print(f"Installed secret-free Claude function in {destination}. Open a new terminal, or evaluate cauth shell-init in this one.")
    else:
        status = public_status()
        if cmd == "list":
            print("\n".join(sorted(status["accounts"])))
        elif args:
            alias = os.environ.get("CAUTH_ALIAS") or status["active"]
            # What this terminal uses, which CAUTH_ALIAS or another sign-in can change.
            status["terminal_account"] = alias if alias in status["accounts"] else None
            status["notes"] = [note for note in (override_note(status["accounts"]), *sign_in_notes()) if note]
            print(cauth.json.dumps(status))
        else:
            print(f"Selected token: {status['active'] or 'none'}")
            note = override_note(status["accounts"])
            if note:
                print(note)
            for alias, info in sorted(status["accounts"].items()):
                print(f"  {alias}: {cauth.check_description(info['last_check'])}, {saved_description(info['saved_at'])}")
            for note in sign_in_notes():
                print(f"NOTE: {note}")
    return 0
