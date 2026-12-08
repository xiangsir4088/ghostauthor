"""Git data extraction.

Deterministic: results depend only on the repository state (commit data
read from git), never on the wall clock, the network, or file mtimes.

Trailer semantics follow git: only the TRAILER BLOCK counts — the final
paragraph of a commit message consisting solely of `key: value` lines.
A "Co-Authored-By:" line written in the body of a message is prose, not
metadata: it is ignored here and surfaced as a finding by the engine.

Missing parts are empty values, never exceptions: a trailer without
<email> yields email=""; a commit without a trailer block yields no
trailers.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import List, Optional, Tuple

from .models import (COAUTHOR_LINE_RE, CommitInfo, Finding, Report,
                     RULE_HISTORY_SHALLOW, Trailer)

# Framing characters: C1 control characters, invisible in prose and
# effectively never emitted by humans or LLMs into commit messages.
# NUL (\x00) is deliberately NOT used: Windows rejects argv containing
# NUL bytes (CreateProcess: "embedded null character"), which would make
# the tool unrunnable on a major platform. \x1d/\x1e/\x1f are all safe.
RECORD_START = "\x1d"
FIELD_SEP = "\x1f"
RECORD_SEP = "\x1e"

# Per commit git emits:  <START> sha FS parents FS an FS ae FS at FS <SEP>
#                        message <SEP> numstat-block
# and glues the next commit's <START> straight onto the numstat block.
# So: split on RECORD_START first (one segment per commit), then split each
# segment on RECORD_SEP: head is the first part, numstat the last, and the
# message is everything between (a message containing RECORD_SEP re-joins
# losslessly). A message containing RECORD_START corrupts the framing —
# which is why `iter_commits` cross-checks the parsed record count against
# `git rev-list --count` for the same refspec: a message crafted with the
# framing bytes can otherwise splice a phantom commit into the report, and
# a phantom is a wrong answer that looks right.
_LOG_FORMAT = (RECORD_START + "%H" + FIELD_SEP + "%P" + FIELD_SEP +
               "%an" + FIELD_SEP + "%ae" + FIELD_SEP + "%at" + FIELD_SEP +
               RECORD_SEP + "%B" + RECORD_SEP)

_TRAILER_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)(\s*):\s*(.*)$")
_NAME_EMAIL_RE = re.compile(r"^(?P<name>.+?)(?:\s*<(?P<email>[^<>]*)>)?$")
_NUMSTAT_RE = re.compile(r"^(?P<added>\d+|-)\t(?P<removed>\d+|-)\t(?P<path>.+)$")

COAUTHOR_KEY = "co-authored-by"


class GitError(RuntimeError):
    """Raised for unusable repositories. `code` is one of:
    git-missing | not-a-repo | no-commits | git-failed | malformed-output
    | sha-unknown (get_commit: the sha is not a commit in this repo)."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# The GIT_* variables that would REDIRECT the git call away from the
# `-C <path>` repository this tool asked about, or pollute the stderr the
# error classifier reads. Identity variables (GIT_AUTHOR_*,
# GIT_COMMITTER_*) are deliberately NOT stripped: the amend write path is
# documented to take the committer identity from the caller's environment,
# and a hook that signs commits legitimately runs under one.
_GIT_ENV_BLOCKLIST = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                      "GIT_OBJECT_DIRECTORY",
                      "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR",
                      "GIT_PREFIX", "GIT_NAMESPACE", "GIT_QUARANTINE_PATH",
                      "GIT_CONFIG", "GIT_TRACE", "GIT_DISCOVERY_ACROSS_"
                      "FILESYSTEM")


def _git_env() -> dict:
    """A pinned environment for every git subprocess — ONE definition.

    Two hazards live in the inherited environment, both of which change
    the ANSWER rather than failing it:

    - repository-redirecting variables (`GIT_DIR`, `GIT_WORK_TREE`, …)
      outrank the `-C <path>` discovery this tool relies on. A commit-msg
      hook's environment carries `GIT_DIR`, so an audit run from inside
      one silently read a DIFFERENT repository than the path it was given
      — a confident report about the wrong commits. Those are stripped.
    - git translates its fatal messages (gettext); the error classifier
      below matches on the English phrasings. Under a translated locale
      the same input slid to the catch-all `git-failed` code, so the same
      repository state produced different error codes on different
      machines. `LC_ALL`/`LANGUAGE` pinned to `C` keep the classification
      deterministic.

    Everything else (PATH, HOME, TEMP, SystemRoot, identity variables,
    …) passes through untouched.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(_GIT_ENV_BLOCKLIST)}
    env["LC_ALL"] = "C"
    env["LANGUAGE"] = "C"
    return env


def _run_git(args: List[str]) -> str:
    try:
        # git's output encoding follows i18n.logOutputEncoding and non-ASCII
        # paths get escaped unless core.quotepath is off; pin both so decoding
        # as UTF-8 always matches what we asked git to emit.
        proc = subprocess.run(
            ["git", "-c", "i18n.logOutputEncoding=UTF-8",
             "-c", "core.quotepath=false", *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, env=_git_env())
    except FileNotFoundError:
        raise GitError("git-missing", "git executable not found on PATH")
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        if "not a git repository" in err:
            raise GitError("not-a-repo", err)
        # A path that does not exist (or is not accessible) reports
        # "cannot change to ...". For the auditor that is the same
        # real-world state as "no repo here" — classified not-a-repo (404),
        # never a server-side git failure.
        if "cannot change to" in err:
            raise GitError("not-a-repo", err)
        # Both phrasings mean the same real-world state: a repo with an
        # unborn HEAD (common in the vibe-coding era: everything staged,
        # nothing committed). Found in the wild on a first production run.
        if "does not have any commits" in err or "ambiguous argument 'HEAD'" in err:
            raise GitError("no-commits", err)
        raise GitError("git-failed", err)
    return proc.stdout


def is_shallow(repo_path: str) -> bool:
    """True when the repository is a shallow clone.

    A shallow history is a fact about the repository (the `.git/shallow`
    boundary), read from git — deterministic with respect to repository
    state, never inferred. It matters because an audit of a shallow clone
    covers only the truncated history: the ledger is honest about what it
    saw, but the reader must be told the floor is artificial. CI checkouts
    (`actions/checkout` defaults to `fetch-depth: 1`) are shallow, which
    makes this the most common way a truncated ledger reaches a reader.
    """
    out = _run_git(["-C", str(repo_path), "rev-parse",
                    "--is-shallow-repository"])
    return out.strip() == "true"


def flag_shallow_history(report: Report, repo_path: str) -> None:
    """Append the `history-shallow` finding when the repository is a
    shallow clone.

    Called by every surface that builds an audit report from a real
    repository (the CLI `audit` command and the `evidence --bundle`
    report, the MCP `audit` tool, the web `/api/audit` endpoint, and the
    per-repository portfolio scan): the boundary is defined ONCE here,
    not copied per surface. The shallow state is read from git
    (`is_shallow`) — a repository fact, never inferred — and the finding
    is appended after all per-commit findings, so the order is
    deterministic. Call it only after a successful commit read: a path
    that is not a repository is classified by the commit read itself,
    never by this check.
    """
    if is_shallow(repo_path):
        report.findings.append(Finding(
            rule=RULE_HISTORY_SHALLOW, severity="warn",
            evidence="repository",
            detail="shallow clone: commits older than the clone depth "
                   "are invisible to this audit; every ratio is computed "
                   "on the visible slice only"))


def parse_trailer_block(message: str) -> List[Trailer]:
    """Return the Co-Authored-By trailers of `message`, per git semantics.

    The trailer block is the final paragraph where every non-continuation
    line looks like `key: value`. If that test fails, the message has no
    trailer block and no trailers are returned — never an error.
    """
    lines = message.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    paragraphs: List[List[str]] = []
    current: List[str] = []
    for line in lines:
        if line.strip() == "":
            if current:
                paragraphs.append(current)
                current = []
        else:
            current.append(line)
    if current:
        paragraphs.append(current)
    if not paragraphs:
        return []

    block = paragraphs[-1]
    for line in block:
        if line[:1] in (" ", "\t"):
            continue  # continuation line: valid in a trailer block
        if _TRAILER_LINE_RE.match(line) is None:
            return []  # final paragraph is prose, not a trailer block

    trailers: List[Trailer] = []
    i = 0
    while i < len(block):
        line = block[i]
        m = _TRAILER_LINE_RE.match(line)
        key = m.group(1).casefold() if m else None
        raw_lines = [line]
        i += 1
        while i < len(block) and block[i][:1] in (" ", "\t"):
            raw_lines.append(block[i])
            i += 1
        if key != COAUTHOR_KEY:
            continue
        # name/email come from the main line only; continuation text stays
        # in `raw` for audit. (Letting prose change the parsed address would
        # make matching depend on wording — exactly what this tool refuses.)
        name, email = _split_name_email(m.group(3))
        trailers.append(Trailer(raw="\n".join(raw_lines), name=name, email=email))
    return trailers


def iter_coauthor_lines(message: str) -> List[Trailer]:
    """Every Co-Authored-By-shaped line in the message, wherever it is.

    `parse_trailer_block` applies git's trailer semantics: only the FINAL
    paragraph counts, so a signature that prose follows is prose to git.
    This function does not apply that rule — it finds the lines anywhere.

    The write path needs it: if the conflict guard only looked at the
    trailer block, a commit that already carries another agent's signature
    would be signed a second time simply because someone added a line
    after the trailer block (a tool marker, a note). The commit still says
    who signed it, so the guard must see it — the read side and the write
    side must not disagree about whether a commit carries a signature.
    """
    lines = message.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[Trailer] = []
    for line in lines:
        if COAUTHOR_LINE_RE.match(line) is None:
            continue
        _, sep, value = line.partition(":")
        name, email = _split_name_email(value if sep else "")
        out.append(Trailer(raw=line.strip(), name=name, email=email))
    return out


def _split_name_email(value: str) -> Tuple[str, str]:
    value = value.strip()
    if not value:
        return "", ""
    m = _NAME_EMAIL_RE.match(value)
    name = (m.group("name") if m else value).strip()
    email = (m.group("email") or "").strip() if m else ""
    return name, email


def _parse_numstat(block: str) -> Tuple[int, int]:
    added = removed = 0
    for line in block.split("\n"):
        line = line.rstrip("\r")
        if not line:
            continue
        m = _NUMSTAT_RE.match(line)
        if not m:
            continue  # rename headers etc. are not line counts: skip, never error
        if m.group("added") != "-":
            added += int(m.group("added"))
        if m.group("removed") != "-":
            removed += int(m.group("removed"))
    return added, removed


def _parse_log(out: str) -> List[CommitInfo]:
    """Parse git output framed with RECORD_START / RECORD_SEP / FIELD_SEP."""
    segments = out.split(RECORD_START)
    if segments and segments[0].strip():
        raise GitError("malformed-output", "data before first record")
    commits: List[CommitInfo] = []
    for seg in segments[1:]:
        parts = seg.split(RECORD_SEP)
        if len(parts) < 3:
            raise GitError("malformed-output", "expected 3 sections per record")
        head, numstat = parts[0], parts[-1]
        message = RECORD_SEP.join(parts[1:-1]).strip("\n")
        fields = head.rstrip(FIELD_SEP).split(FIELD_SEP)
        if len(fields) != 5:
            raise GitError("malformed-output", "expected 5 header fields")
        sha, parents, an, ae, at = fields
        try:
            ts = int(at)
        except ValueError:
            raise GitError("malformed-output", f"bad timestamp {at!r}") from None
        added, removed = _parse_numstat(numstat)
        commits.append(CommitInfo(
            sha=sha.strip(),
            parent_shas=[p for p in parents.split(" ") if p],
            author_name=an,
            author_email=ae,
            authored_at=ts,
            message=message,
            trailers=parse_trailer_block(message),
            lines_added=added,
            lines_removed=removed,
        ))
    return commits


def _check_record_count(commits: List[CommitInfo], repo_path: str,
                        refspec_args: List[str]) -> None:
    """Parsed records must equal git's own commit count for the refspec.

    The framing separators are control bytes a commit message may carry;
    if one splits a record, the parse can splice in a PHANTOM commit (or
    truncate the real one's message). The count cross-check turns that
    silent corruption into `malformed-output`: same refspec, same commits,
    so any disagreement is framing damage, never repository state.
    """
    out = _run_git(["-C", str(repo_path), "rev-list", "--count",
                    *refspec_args])
    try:
        expected = int(out.strip())
    except ValueError:
        raise GitError("malformed-output",
                       "unparsable commit count from git") from None
    if len(commits) != expected:
        raise GitError(
            "malformed-output",
            f"framing corruption: parsed {len(commits)} records but git "
            f"counts {expected} commits for this scope")


def iter_commits(repo_path: str, all_refs: bool = False,
                 ref: Optional[str] = None,
                 base: Optional[str] = None) -> List[CommitInfo]:
    """Extract every commit of the repository, oldest data last.

    `ref` scopes the scan to one ref (branch / tag / commit-ish) instead of
    HEAD; it is mutually exclusive with `all_refs` (ref-conflict). `base`
    further scopes the scan to git's `base..(ref|HEAD)` range — the commits
    reachable from the target but not from `base`, i.e. the two-branch diff.
    It is mutually exclusive with `all_refs` too. Returns commits in git log
    order (newest first); the engine sorts deterministically by
    (authored_at, sha). An empty range (e.g. `main..main`) is no-commits,
    never a silent empty report.
    """
    if all_refs and ref:
        raise ValueError("ref-conflict: use all_refs or ref, not both")
    if all_refs and base:
        raise ValueError("ref-conflict: use all_refs or base, not both")
    for name, value in (("ref", ref), ("base", base)):
        if value is not None and value.startswith("-"):
            # Git ref names cannot start with '-'. Rejecting (never silently
            # "fixing") keeps the refspec unambiguous — it can never be misread
            # as a git option, which matters on the network-facing web transport.
            raise ValueError(f"ref-invalid: {name} cannot start with '-'")
    if base is not None:
        refspec = f"{base}..{ref or 'HEAD'}"
    else:
        refspec = "--all" if all_refs else (ref or "HEAD")
    args = ["-C", str(repo_path), "log", "--numstat",
            "--format=" + _LOG_FORMAT, "--no-show-signature", refspec]
    out = _run_git(args)
    commits = _parse_log(out)
    _check_record_count(commits, str(repo_path),
                        ["--all"] if all_refs else [refspec])
    if not commits:
        raise GitError("no-commits")
    return commits


# A git sha is 1-64 hex characters (full or short form). Anything else —
# a leading '-', whitespace, non-hex — is not a name git would resolve,
# and on the network-facing surfaces a '-'-leading value must never reach
# git's argv, where it would be misread as an option. The check lives
# HERE, at the one place every explicit sha enters git, so the CLI
# `evidence` command, the MCP `commit_evidence` tool and the web
# `/api/evidence` endpoint all reject it identically — the boundary is
# defined once, not copied per surface.
_SHA_RE = re.compile(r"[0-9a-fA-F]{1,64}")


def get_commit(repo_path: str, sha: str) -> CommitInfo:
    """Extract one commit by sha — any commit object in the object store,
    not limited to a ref. `sha-invalid` (ValueError) when the value is
    not a sha at all (1-64 hex characters); `sha-unknown` (GitError)
    when the sha names no commit in this repository; `not-a-repo`
    (GitError) when the path is not a repository.

    Uses the exact same framing as `iter_commits`, so a per-sha reading
    equals what a scan of the same repository state would read: the
    evidence command and the audit can never see two different versions
    of the same commit.
    """
    if _SHA_RE.fullmatch(sha) is None:
        raise ValueError(
            f"sha-invalid: {sha!r} is not a sha (1-64 hex characters)")
    proc = subprocess.run(
        ["git", "-c", "i18n.logOutputEncoding=UTF-8",
         "-c", "core.quotepath=false", "-C", str(repo_path), "cat-file",
         "-e", sha + "^{commit}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_git_env())
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        # The same real-world states _run_git classifies for the audit:
        # a missing or non-repository path is `not-a-repo`, never a
        # claim about the sha.
        if "cannot change to" in err or "not a git repository" in err:
            raise GitError("not-a-repo", err)
        raise GitError("sha-unknown",
                       f"{sha[:12]} is not a commit in this repository")
    out = _run_git(["-C", str(repo_path), "log", "-1", "--numstat",
                    "--format=" + _LOG_FORMAT, "--no-show-signature", sha])
    parsed = _parse_log(out)
    if len(parsed) != 1:
        raise GitError("malformed-output",
                       "framing corruption: one sha must parse as one record")
    return parsed[0]
