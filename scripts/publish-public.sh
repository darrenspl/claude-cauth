#!/usr/bin/env bash
# Publish the current source to the public repository as one new snapshot commit.
#
# The public history is separate from private history. Each run takes the tree of
# a private branch (default: main), removes private paths, checks every published
# file, path and the commit identity against a local word list and for text shaped
# like a real key, and commits the result on top of the public tip under a neutral
# identity. It never force-pushes.
#
# Local setup, per clone (neither value is tracked):
#   git config cauth.publicUrl <public repository URL>
#   $(git rev-parse --git-path info/public-blocklist): one private word per line
#   $(git rev-parse --git-path info/public-exclude): optional extra paths to drop
# Save both lists as UTF-8 text. Lines that start with # are notes.
#
# Usage: scripts/publish-public.sh [--push] [-m message] [branch]
# Without --push it only shows what would be published.
set -uo pipefail

NAME="Cauth contributors"
EMAIL="contributors@example.invalid"
PUBLIC_REF="refs/public/main"
# Session logs, planning notes and review notes never leave private history.
EXCLUDE=(.aichats .ai-chats .planning .taskmaster .claude RESUME.md docs/archived-branch-review.md)

push=0
message="Update source"
source_ref="main"
while [ $# -gt 0 ]; do
  case "$1" in
    --push) push=1 ;;
    -m) shift; message="${1:?-m needs a message}" ;;
    -*) echo "unknown option: $1" >&2; exit 2 ;;
    *) source_ref="$1" ;;
  esac
  shift
done

fail() { echo "REFUSED: $*" >&2; exit 1; }

cd "$(git rev-parse --show-toplevel)" || exit 1
url="$(git config --get cauth.publicUrl)" || fail "set git config cauth.publicUrl first"
blocklist="$(git rev-parse --git-path info/public-blocklist)"
extra_exclude="$(git rev-parse --git-path info/public-exclude)"
[ -s "$blocklist" ] || fail "word list $blocklist is missing or empty"
work="$(mktemp -d)" || exit 1
trap 'rm -rf "$work"' EXIT
words="$work/words" index="$work/index"
# A list read in part, or a word with an unseen mark on it, would let private text through.
# So Windows and old Mac line ends and a byte-order mark are dropped. Each line counts twice,
# as written and without spaces around it, since a file name can start or end with a space.
# The C locale keeps lines that are not valid UTF-8. A named pipe would wait forever.
read_list() {
  [ -f "$1" ] || fail "could not read $1 as a plain file"
  # The added line end is for a list whose last line has none.
  { LC_ALL=C tr '\r' '\n' < "$1" && echo; } > "$work/list" || fail "could not read $1"
  # UTF-8 text never holds these bytes. UTF-16 text has a zero byte or starts with the others.
  LC_ALL=C tr -d '\0\376\377' < "$work/list" | cmp -s - "$work/list" || fail "$1 is not plain text, save it as UTF-8"
  LC_ALL=C sed -e $'1s/^\xef\xbb\xbf//' -e '/^#/d' -e '/^[[:space:]]*$/d' \
    -e p -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "$work/list" || fail "could not read $1"
}
read_list "$blocklist" > "$words" || exit 1
[ -s "$words" ] || fail "word list $blocklist has no words"
if [ -e "$extra_exclude" ] || [ -L "$extra_exclude" ]; then
  read_list "$extra_exclude" > "$work/extra" || exit 1
  while IFS= read -r line; do
    [ -n "$line" ] && EXCLUDE+=("$line")
  done < "$work/extra" || fail "could not read $extra_exclude"
fi

git fetch -q --no-tags "$url" "+refs/heads/main:$PUBLIC_REF" || fail "could not fetch $url"
parent="$(git rev-parse --verify -q "$PUBLIC_REF^{commit}")" || fail "no public tip"
source_commit="$(git rev-parse --verify -q "$source_ref^{commit}")" || fail "no branch $source_ref"

GIT_INDEX_FILE="$index" git read-tree "$source_commit" || fail "read-tree failed"
GIT_INDEX_FILE="$index" git rm -r -q -f --cached --ignore-unmatch -- "${EXCLUDE[@]}" >/dev/null \
  || fail "could not remove private paths"
tree="$(GIT_INDEX_FILE="$index" git write-tree)" || fail "write-tree failed"

if [ "$tree" = "$(git rev-parse "$parent^{tree}")" ]; then
  echo "Nothing to publish: the public tip already has this source."
  exit 0
fi

# Check everything that leaves: file contents, file paths, message, identity.
# Each check reads a whole file, so an early grep exit cannot hide a match.
# grep exit 1 means clean; a match (0) or an error (2) is refused.
# Real Claude tokens run to about 100 characters. The made-up ones in the tests stay
# under 40 after the prefix, so length tells them apart. The sk- forms after it are OpenAI
# keys (T3BlbkFJ is in the middle of each) and services that copy their shape.
keys='sk-ant-[a-z]+[0-9]*-[A-Za-z0-9_-]{40}|sk-[A-Za-z0-9]{32}|sk-(proj|svcacct|admin|None|or-v1)-[A-Za-z0-9_-]{40}|sk-[A-Za-z0-9_-]+T3BlbkFJ[A-Za-z0-9_-]{16}|gh[a-z]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40}|A[KS]IA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY'
scan() {
  grep -a -q -i -F -f "$words" "$1"; [ $? -eq 1 ] || return 1
  LC_ALL=C grep -a -q -E -e "$keys" "$1"; [ $? -eq 1 ]
}
# UTF-16 puts a zero byte beside each plain letter, so those bytes go before the scan.
# Letters outside ASCII need a real decode. Not every UTF-16 file says that it is one, so
# each file is tried both ways. iconv reports an error for most other files, which is fine.
[ "$(printf 'c\0\351\0' | iconv -c -f UTF-16LE -t UTF-8)" = $'c\xc3\xa9' ] \
  || fail "iconv does not work here, so UTF-16 text cannot be checked"
clean() {
  local order
  LC_ALL=C tr -d '\0' < "$1" > "$work/plain" && scan "$work/plain" || return 1
  for order in UTF-16LE UTF-16BE; do
    # cat reports a full disk, which iconv would report with the same 1 as text it cannot read.
    { iconv -c -f "$order" -t UTF-8 "$1" 2> /dev/null; [ $? -le 1 ]; } | cat > "$work/plain" || return 1
    scan "$work/plain" || return 1
  done
}

# Paths first, so the file check below can name a file without showing a key.
# NUL-separated names avoid Git's escaping of non-ASCII paths.
git ls-tree -r -z --name-only "$tree" > "$work/names" || fail "could not list file names"
tr '\0' '\n' < "$work/names" > "$work/paths" || fail "could not read the file names"
clean "$work/paths" || fail "private words or keys found in file paths:
$(grep -a -i -F -f "$words" "$work/paths" | LC_ALL=C grep -a -v -E -e "$keys")"
# Every blob is read raw, so binaries and symlink targets are checked too.
git ls-tree -r -z "$tree" > "$work/entries" || fail "could not list the snapshot"
hits=""
while IFS= read -r -d '' entry; do
  read -r _ type object <<< "${entry%%$'\t'*}"
  path="${entry#*$'\t'}"
  if [ "$type" != blob ]; then hits+="$path (unsupported $type)"$'\n'; continue; fi
  { git cat-file blob "$object" > "$work/blob" && clean "$work/blob"; } || hits+="$path"$'\n'
done < "$work/entries"
[ -z "$hits" ] || fail "private words or keys found in files:
$hits"
printf '%s\n%s\n%s\n' "$message" "$NAME" "$EMAIL" > "$work/message" || fail "could not write the message"
clean "$work/message" || fail "private words or keys found in the message or identity"

commit="$(printf '%s\n' "$message" | GIT_AUTHOR_NAME="$NAME" GIT_AUTHOR_EMAIL="$EMAIL" \
  GIT_COMMITTER_NAME="$NAME" GIT_COMMITTER_EMAIL="$EMAIL" \
  git commit-tree "$tree" -p "$parent")" || fail "commit-tree failed"

echo "Snapshot $commit of $source_ref on public tip $parent:"
git diff --stat "$parent" "$commit"

if [ "$push" != 1 ]; then
  echo "Dry run. Add --push to publish."
  exit 0
fi

git push -q "$url" "$commit:refs/heads/main" || fail "push failed (nothing was forced)"
git fetch -q --no-tags "$url" "+refs/heads/main:$PUBLIC_REF" || fail "pushed, but could not re-fetch to confirm"
[ "$(git rev-parse "$PUBLIC_REF")" = "$commit" ] || fail "public tip is not the new snapshot"
echo "Published: public main is now $commit"
