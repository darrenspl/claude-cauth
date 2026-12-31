# Handoff

Updated 2026-12-31. Version 0.3.4.

## Where things stand

- Long-lived tokens are the default workflow and are in daily use. Browser profiles stay
  under `cauth legacy` for older setups.
- Since 0.2.0: `CAUTH_ALIAS` for one launch, self-repair of the `claude` launcher, saved
  dates in `cauth status`, a short wait for a busy lock, a safer installer and reset, and
  Claude taking over the launch process. The full list is in `CHANGELOG.md`.
- Choices and their undo steps are in `docs/DECISIONS.md`.

## Next

Run the installer once on each machine after 0.3.4 arrives. The `cauth` command it writes is what
keeps a project's Python settings out, and an old one stays as it is until then.

1. On the machine where Cauth's code is edited, use the command in `README.md` under "Keep the
   installed Cauth apart from a checkout you edit". Do it from a normal terminal, then run
   `cauth doctor`, `claude --version` and one short `claude -p`. Keep the checkout.
   Until then `cauth` there still runs from the checkout.
2. Clear the merged `ready/` branches and their worktrees. Their tips are in
   `docs/DECISIONS.md`. Keep `afk/self-heal` on origin.
3. After the next release, update the public copy. It got 0.3.4 on 2026-12-31. Each update needs
   the owner's yes first.

## Rules that are easy to break

- Push `main` to `origin` only. The public repository gets snapshots from
  `scripts/publish-public.sh`, never a push of `main`.
- An installed Cauth may run straight from a checkout. Work in a separate worktree, since
  a change in that checkout is live for the next Claude launch.
- Cauth cannot change the terminal it was started from. A terminal opened before the shell
  block existed needs `exec bash` or `exec zsh` once.
- The build server runs the tests as root, and root can read a file of mode 000.
- Run the tests with `~/.local/share/claude-cauth-tests/bin/python -m pytest tests/ -q` from the
  worktree under test. To make that environment again: `python3 -m venv
  ~/.local/share/claude-cauth-tests`, then its `bin/pip install -r requirements.txt pytest`.
  It is apart from the installed Cauth and from every worktree, so tidying cannot remove it.
- The tests use made-up tokens only. Passing on Linux does not prove native Windows or
  macOS, or a real sign-in.

## Old history

Two archive branches hold history from before the public release.
`docs/archived-branch-review.md` says how to read them.
