# Decisions

Newest first. Larger design choices are in `docs/adr/`.

## 2026-12-31: Public copy updated to 0.3.4

- **Question:** Update the public copy, which was still at the September code?
- **Pick:** Yes, the owner said so. One snapshot from `scripts/publish-public.sh`, after a scan for
  private words and keys.
- **Undo:** Publish an older tree as a new snapshot. Copies that others made cannot be taken back.

## 2026-12-30: The installed command gets its own copy where the code is edited

- **Question:** Should `cauth` keep running from the checkout where its code is edited?
- **Pick:** No on that machine. It gets the managed copy that `install.sh` already knows how to
  make. Other machines stay as they are.
- **Why:** Every Claude launch goes through these files. One bad merge or half-done pull in the
  checkout would stop all of them.
- **Cost:** New code is live only after the installer runs again.
- **Known limit:** An update changes the managed copy before the installer checks it. If a bad
  `main` gets there, run `install.sh` from a good checkout.
- **Undo:** Run `./install.sh` in the checkout. For the installer change, revert the
  0.3.4 commits of 2026-12-30, newest first.

## 2026-12-30: Old work branches

- **Question:** Which old branches can go?
- **Pick:** Every `ready/` branch below. All are inside `main`. Keep `afk/self-heal` on origin at
  `8e98521a98544c5baa7a070fefb28e14d907b7eb`, since it has commits that are not on `main`.
- **State:** Written down first. The branches were still there when this was written.
- **Undo:** `git push origin <tip>:refs/heads/<branch>`

| Branch | Tip |
|---|---|
| `ready/2026-12-26` | `5f4c1b4a26be86e2ff86acd8e96374e5eb05b425` |
| `ready/2026-12-26c` | `4ebc25d3e9201d6aea4606279c2fd46921c6738e` |
| `ready/2026-12-26f` | `35f3b1f25c03af33507d53e8ff65a21e0bf6ff0b` |
| `ready/2026-12-26w` | `519c594536663c5ed4d129701397d404e4f9eee2` |
| `ready/2026-12-27g` | `c5b3fd4b4f7b23626260e57dc02e4720baaf2855` |
| `ready/2026-12-27j` | `397502d6da4b6066fbf61a55968e44c6ddc2c168` |
| `ready/2026-12-31a` | `4c9c33e1740d4da26604d974cf69f3890f0e763b` |
| `ready/2026-12-31e` | `522d47dc185c02dd4830ef8fe4473cfd7a216000` |
| `ready/2026-12-31t` | `7d34e166b46bafa0aafbb31cc4f96235cf50587a` |

## 2026-12-30: When bare mode may start, and two questions about tokens

- **Question:** Claude ignores a saved token in bare mode. When may it start through Cauth?
- **Pick:** Only through the launcher on `PATH`, and only with a sign-in that Claude's help names
  for this mode: `ANTHROPIC_API_KEY`, an `apiKeyHelper` in `--settings`, or a provider.
  `CLAUDE_CODE_SIMPLE=1` gets a line but never stops Claude.
- **Why:** The launcher keeps a sign-in the caller brought. The typed command drops an API key on
  purpose, so bare mode has nothing to use there. The variable also reaches commands that need no
  sign-in, such as `claude --version`, and those started before.
- **Known limit:** A key helper in settings that come through a pipe is not seen, because reading
  the pipe would leave nothing for Claude. `--bare` then stops as before.
- **Not tried:** Bare mode with a real key.
- **Also picked:** An imported token now gets the age warning, as "at least N days old", since it
  cannot be younger than the day it was saved. A token of fewer than 100 characters, or fewer than
  the one it replaces, needs a yes. It is not refused, since Claude may change the length.
- **Undo:** Revert the 0.3.3 commits of 2026-12-30, newest first.

## 2026-12-29: Which other sign-ins a token launch removes

- **Question:** Claude knows more sign-in settings than the ones Cauth removed. Which count?
- **Pick:** Every `CLAUDE_CODE_USE_` switch that picks a provider, plus `ANTHROPIC_PROFILE` and
  `ANTHROPIC_FEDERATION_RULE_ID`. One list serves both the removal and the launcher's check
  for a sign-in the caller brought.
- **Why:** Claude's documentation ranks a provider above the saved token. It ranks a profile
  and federation below the token but above `/login`, so they matter when no token is selected.
  The gateway switch is not in the documentation; the text of Claude 2.1.358 says it picks one.
- **Left out:** `ANTHROPIC_IDENTITY_TOKEN` and its `_FILE` form do nothing without the rule.
  `ANTHROPIC_UNIX_SOCKET` is a route for requests, not a sign-in.
  `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR` is not documented, and its rank is unknown.
- **Not tried:** No real provider account was used.
- **Undo:** Revert the 0.3.2 commit of 2026-12-29.

## 2026-12-29: Settings text stays text, and no selection does not block Claude

- **Question:** Must `--settings` always go through a temporary file, and must `claude` stop
  when no token is selected?
- **Pick:** No to both. On Linux and macOS, settings given as text are merged and passed on as
  text, so Claude takes over the process. With nothing selected, the `claude` function and
  `cauth run` start Claude with one notice line.
- **Why:** The text was in the command line already, and the file stayed behind when Cauth was
  stopped. After a reset, the function blocked even `claude --version`.
- **Kept as it was:** A settings file, settings text of 128 KiB or more, and Windows still use
  the private file. The function still removes an API key the terminal has, so a launch with
  no token cannot bill that key. Claude's own settings can still name one. An unknown `CAUTH_ALIAS` or a damaged store stops.
- **Undo:** Revert the 0.3.1 commit of 2026-12-29.

## 2026-12-26: Claude takes over the launcher process

- **Question:** Should Cauth stay open as the parent of every Claude chat?
- **Pick:** No on Linux and macOS. Yes when `--settings` needs a temporary file, for the
  menu, and on Windows.
- **Why:** The parent killed Claude a quarter second after Ctrl+C, did not pass on stop
  signals, and used memory for the whole chat.
- **Cost:** The diagnostic log has no exit line for these launches.
- **Known limit, as before:** With a `--settings` file, a stop signal sent only to Cauth ends Cauth
  but not Claude, and leaves the private temporary settings file. A signal to the whole
  group, which is what a terminal and `timeout` send, reaches Claude.
- **Undo:** Revert the two launch commits of 2026-12-26, newest first: "Report a Claude ended
  by Ctrl+C as 130..." and then "Claude takes over the cauth run process". Fix the notes by hand
  if git reports a conflict in them.

## 2026-12-26: Version 0.3.0

- **Question:** How can someone tell which machine runs old code?
- **Pick:** Raise the version to 0.3.0 now, and raise it again with each change people use.
- **Why:** It stayed at 0.2.0 from 2026-09-10 through many changes.
- **Undo:** Set `__version__` in `cauth.py` and the check in `tests/test_installers.py` back.

## Later

- The comment at the end of `.gitignore` says session transcripts are published. They are
  not: `scripts/publish-public.sh` leaves them out. Changing that file needs the owner's yes.
