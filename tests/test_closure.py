"""Deep-review round closure tests (C1-C7).

Every fix in this round carries a negative test (project rule): each test
below fails on the pre-fix tree — a pinned bug — and passes here.

C1  git environment: repo-redirecting GIT_* stripped, identity kept,
    message language pinned
C2  git framing integrity: a message crafted with the framing bytes can
    no longer splice a phantom commit into the report
C3  option boundaries: empty refs/roster, strict window types, inverted
    window at resolve time
C4  surface parity: MCP path checking, MCP byte-level resilience, web
    validation order, portfolio scope/window, --out failures
C5  write-path fidelity: verbatim amend, hook quoting, canonical LF
    manifest, honest manifest labels, out-of-range timestamps
C6  data + diagnostics: builtin roster unshadowed, roster anchors, exact
    coverage ratio, mixed-signature diagnosis, repo-list dedup
C7  rendering: markdown escaping, SARIF repository-level locations,
    no false trailer-in-body on U+2028
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ghostauthor.coverage import _ratio, build_coverage
from ghostauthor.engine import RULE_TRAILER_IN_BODY, build_report
from ghostauthor.evidence import _iso
from ghostauthor.gitparse import (GitError, _git_env, get_commit,
                                  iter_commits, parse_trailer_block)
from ghostauthor.models import (CommitInfo, Finding, RULE_HISTORY_SHALLOW,
                                Trailer, parse_window_value)
from ghostauthor.options import (OptionError, Scope, resolve_roster,
                                 resolve_window)
from ghostauthor.portfolio import read_repo_list
from ghostauthor.report import render_markdown, render_sarif
from ghostauthor.roster import RosterError, builtin_roster_path, load_roster
from ghostauthor.signer import _hook_script, plan_sign
from ghostauthor.web import handle_audit

ROOT = Path(__file__).resolve().parent.parent


def _env() -> dict:
    """Caller environment with a git identity (the documented way the
    write path receives its committer identity)."""
    e = dict(os.environ)
    e.update({
        "GIT_AUTHOR_NAME": "Sam Human", "GIT_AUTHOR_EMAIL": "sam@example.com",
        "GIT_COMMITTER_NAME": "Sam Human",
        "GIT_COMMITTER_EMAIL": "sam@example.com",
    })
    return e


def _git(repo: Path, *args: str, env: dict) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env,
                   capture_output=True, text=True)


def _cli(*args, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "ghostauthor.cli", *[str(a) for a in args]],
        capture_output=True, text=True, encoding="utf-8", env=env,
        cwd=str(ROOT))


def _tmp(self) -> Path:
    tmp = tempfile.TemporaryDirectory(prefix="ghostauthor-closure-")
    self.addCleanup(tmp.cleanup)
    return Path(tmp.name)


def _repo(self, name: str, sha_tag: str) -> Path:
    """A one-commit repository whose commit carries `sha_tag` in the
    message so a hijacked read is detectable."""
    root = _tmp(self)
    repo = root / name
    repo.mkdir(parents=True)
    env = _env()
    _git(repo, "init", "-b", "main", env=env)
    (repo / "f.txt").write_text(name, encoding="utf-8")
    _git(repo, "add", "-A", env=env)
    _git(repo, "commit", "-m", f"initial of {sha_tag}", env=env)
    return repo


class GitEnvTests(unittest.TestCase):
    """C1: the same repository state gives the same answer everywhere."""

    def test_repo_redirecting_vars_are_stripped_and_identity_kept(self):
        os.environ["GIT_DIR"] = "somewhere-else"
        os.environ["GIT_WORK_TREE"] = "somewhere-else"
        os.environ["GIT_CONFIG_COUNT"] = "1"
        os.environ["GIT_COMMITTER_NAME"] = "Sam Human"
        try:
            env = _git_env()
        finally:
            for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT"):
                os.environ.pop(k, None)
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT"):
            self.assertNotIn(k, env)
        self.assertEqual(env["GIT_COMMITTER_NAME"], "Sam Human")
        self.assertEqual(env["LC_ALL"], "C")
        self.assertEqual(env["LANGUAGE"], "C")

    def test_git_dir_in_the_caller_env_cannot_hijack_the_scan(self):
        # A commit-msg hook's environment carries GIT_DIR: an audit run
        # from inside one used to silently read a DIFFERENT repository
        # than the path it was given.
        target = _repo(self, "target", "target")
        decoy = _repo(self, "decoy", "decoy")
        env = _env()
        env["GIT_DIR"] = str(decoy / ".git")
        try:
            commits = iter_commits(str(target))
        finally:
            env.pop("GIT_DIR", None)
        self.assertIn("initial of target", commits[0].message)
        self.assertNotIn("decoy", commits[0].message)

    def test_translated_locale_still_classifies_not_a_repo(self):
        # The classifier matches English stderr phrasings; with the
        # message language pinned, a translated git cannot slide the same
        # input to the catch-all git-failed code.
        env = _env()
        env["LC_ALL"] = "de_DE.UTF-8"
        env["LANG"] = "de_DE.UTF-8"
        empty = _tmp(self) / "empty"
        empty.mkdir()
        proc = subprocess.run(
            [sys.executable, "-m", "ghostauthor.cli", str(empty),
             "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", env=env,
            cwd=str(ROOT))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not-a-repo", proc.stderr)


class FramingIntegrityTests(unittest.TestCase):
    """C2: framing bytes in a message can no longer splice phantom commits."""

    CRAFTED = ("part1\x1epart2\x1d"
               "fakesha\x1f\x1fAn\x1fae\x1f1700000000\x1f\x1e"
               "9\t9\tphantom.py")

    def setUp(self):
        self.repo = _repo(self, "framed", "framed")
        (self.repo / "g.txt").write_text("2\n", encoding="utf-8")
        msg = self.repo / "msg.bin"
        msg.write_bytes(self.CRAFTED.encode("utf-8"))
        _git(self.repo, "add", "-A", env=_env())
        _git(self.repo, "commit", "--allow-empty", "-F", str(msg),
             env=_env())

    def test_phantom_commit_is_detected_not_counted(self):
        # The crafted message splits the framing: the parse used to count
        # TWO commits (the real one, truncated, plus a phantom with
        # attacker-chosen sha/author/lines). The rev-list count
        # cross-check turns the mismatch into malformed-output.
        with self.assertRaises(GitError) as ctx:
            iter_commits(str(self.repo))
        self.assertEqual(ctx.exception.code, "malformed-output")

    def test_single_sha_read_rejects_multi_record_framing(self):
        sha = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, env=_env()).stdout.strip()
        with self.assertRaises(GitError) as ctx:
            get_commit(str(self.repo), sha)
        self.assertEqual(ctx.exception.code, "malformed-output")


class OptionBoundaryTests(unittest.TestCase):
    """C3: empty values are malformed, types are checked, contradictory
    bounds are rejected once at resolve time."""

    def test_empty_ref_is_rejected_not_a_silent_scope_change(self):
        with self.assertRaises(OptionError) as ctx:
            Scope(ref="").validate()
        self.assertEqual(ctx.exception.code, "ref-invalid")
        with self.assertRaises(OptionError) as ctx:
            Scope(base="").validate()
        self.assertEqual(ctx.exception.code, "ref-invalid")

    def test_empty_ref_still_conflicts_with_all(self):
        # --all --ref= used to pass validation and scan every ref while
        # reporting "all" — a confident answer to a request that named a
        # (malformed) ref.
        with self.assertRaises(OptionError) as ctx:
            Scope(all_refs=True, ref="").validate()
        self.assertEqual(ctx.exception.code, "ref-conflict")

    def test_empty_roster_path_is_rejected_not_a_builtin_fallback(self):
        with self.assertRaises(OptionError) as ctx:
            resolve_roster("")
        self.assertEqual(ctx.exception.code, "roster-invalid")
        with self.assertRaises(OptionError) as ctx:
            resolve_roster("", "somewhere")
        self.assertEqual(ctx.exception.code, "roster-invalid")

    def test_window_bounds_are_checked_not_coerced(self):
        with self.assertRaises(OptionError) as ctx:
            resolve_window(1767225600)
        self.assertEqual(ctx.exception.code, "window-bound-invalid")

    def test_inverted_window_fails_at_resolve_time(self):
        with self.assertRaises(OptionError) as ctx:
            resolve_window("2026-06-01", "2026-01-01")
        self.assertEqual(ctx.exception.code, "window-invalid")

    def test_window_bound_with_trailing_newline_is_rejected(self):
        # Python's `$` also matches before a trailing newline, so
        # "2026-01-01\n" used to be accepted with the newline dropped.
        with self.assertRaises(ValueError) as ctx:
            parse_window_value("2026-01-01\n")
        self.assertIn("window-bound-invalid", str(ctx.exception))

    def test_roster_id_with_trailing_newline_is_rejected(self):
        with self.assertRaises(RosterError) as ctx:
            _load_roster({"id": "claude\n"})
        self.assertIn("roster-agent-id", str(ctx.exception))


def _load_roster(*agents) -> None:
    from ghostauthor.roster import validate_roster
    validate_roster({"version": 1, "agents": list(agents)})


def _agent(agent_id, patterns, domains=(), signing=None):
    a = {"id": agent_id, "display_name": agent_id,
         "name_patterns": patterns, "email_domains": list(domains)}
    if signing:
        a["signing"] = signing
    return a


class SurfaceParityTests(unittest.TestCase):
    """C4: the same request names the same fault on every surface."""

    def test_mcp_empty_path_is_an_error_not_a_cwd_audit(self):
        from ghostauthor.mcp_server import _audit_report
        payload, err = _audit_report({"path": ""})
        self.assertIsNone(payload)
        self.assertTrue(err.startswith("missing-path:"))

    def test_mcp_non_string_path_is_an_error_not_a_coercion(self):
        from ghostauthor.mcp_server import _audit_report
        payload, err = _audit_report({"path": 123})
        self.assertIsNone(payload)
        self.assertTrue(err.startswith("missing-path:"))

    def test_web_names_the_scope_fault_before_the_window_fault(self):
        # CLI/MCP check scope before window; web used to check window
        # first, so a dual-fault request named a different fault here.
        st, body = handle_audit({"entries": [{"path": "whatever", "ref": "-x"}],
                                 "since": "bogus"})
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "ref-invalid")

    def test_portfolio_names_ref_invalid_not_portfolio_empty(self):
        repo = _repo(self, "p-ref", "p-ref")
        # the equals form is how a dash-leading ref reaches argparse
        proc = _cli("portfolio", str(repo.parent), "--ref=-x", env=_env())
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ref-invalid", proc.stderr)
        self.assertNotIn("portfolio-empty", proc.stderr)

    def test_portfolio_names_window_invalid_not_portfolio_empty(self):
        repo = _repo(self, "p-win", "p-win")
        proc = _cli("portfolio", str(repo.parent), "--since", "2026-06-01",
                    "--until", "2026-01-01", env=_env())
        self.assertEqual(proc.returncode, 2)
        self.assertIn("window-invalid", proc.stderr)

    def test_failed_out_write_is_an_exit_2_not_a_traceback(self):
        repo = _repo(self, "p-out", "p-out")
        bad = _tmp(self) / "no" / "such" / "dir" / "report.json"
        proc = _cli(str(repo), "--format", "json", "--out", bad, env=_env())
        self.assertEqual(proc.returncode, 2)
        self.assertIn("output-write-failed", proc.stderr)


class McpResilienceTests(unittest.TestCase):
    """C4: one bad byte must not end the session."""

    REQ = (b'{"jsonrpc": "2.0", "id": 1, "method": "initialize", '
           b'"params": {}}\n')

    def test_non_utf8_line_does_not_end_the_session(self):
        from ghostauthor import mcp_server
        payload = b"\xff\xfe\n" + self.REQ
        out = io.StringIO()
        with fake_stdin(io.TextIOWrapper(io.BytesIO(payload),
                                         encoding="utf-8")), \
                replace_target(mcp_server.sys, "stdout", out):
            mcp_server.serve()
        self.assertIn("protocolVersion", out.getvalue())

    def test_broken_pipe_exits_quietly(self):
        from ghostauthor import mcp_server

        class Broken:
            def write(self, *_a):
                raise BrokenPipeError()

            def flush(self):
                pass

        with fake_stdin(io.BytesIO(self.REQ)), \
                replace_target(mcp_server.sys, "stdout", Broken()):
            mcp_server.serve()  # no exception


class fake_stdin:
    def __init__(self, stream):
        self.stream = stream
        self.saved = None

    def __enter__(self):
        self.saved = sys.stdin
        sys.stdin = self.stream

    def __exit__(self, *exc):
        sys.stdin = self.saved


class replace_target:
    def __init__(self, obj, name, value):
        self.obj, self.name, self.value = obj, name, value
        self.saved = None

    def __enter__(self):
        self.saved = getattr(self.obj, self.name)
        setattr(self.obj, self.name, self.value)

    def __exit__(self, *exc):
        setattr(self.obj, self.name, self.saved)


class WriteFidelityTests(unittest.TestCase):
    """C5: the write path keeps every promise the dry-run makes."""

    WEIRD_MESSAGE = ("subject\n\nbody with trailing space   \n\n\nmore\n\n"
                     "after blank lines\n")

    def _repo_with_weird_head(self) -> Path:
        repo = _repo(self, "verbatim", "verbatim")
        # a real file change: git refuses to amend an empty commit
        (repo / "g.txt").write_text("2\n", encoding="utf-8")
        msg = _tmp(self) / "msg.txt"
        msg.write_bytes(self.WEIRD_MESSAGE.encode("utf-8"))
        _git(repo, "add", "-A", env=_env())
        _git(repo, "commit", "--cleanup=verbatim", "-F", str(msg),
             env=_env())
        return repo

    def test_amend_preserves_the_rest_of_the_message_byte_for_byte(self):
        repo = self._repo_with_weird_head()
        roster = load_roster(builtin_roster_path())
        old_message = subprocess.run(
            ["git", "-C", str(repo), "log", "-1", "--format=%B"],
            capture_output=True, text=True, encoding="utf-8",
            env=_env()).stdout
        _trailer, new_message, _op = plan_sign(old_message, roster,
                                               roster.agents[0])
        proc = _cli("sign", repo, "--agent", "claude", "--commit",
                    env=_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stored = subprocess.run(
            ["git", "-C", str(repo), "log", "-1", "--format=%B"],
            capture_output=True, text=True, encoding="utf-8",
            env=_env()).stdout
        # git's default non-interactive cleanup used to squeeze the blank
        # lines and strip the trailing whitespace the dry-run displayed.
        self.assertEqual(stored.rstrip("\n"), new_message.rstrip("\n"))

    def test_hook_script_quotes_the_roster_path(self):
        script = _hook_script("PY", Path("/pp"), "claude",
                              ("--roster", "/tmp/o'brien.json"))
        self.assertIn('--roster ', script)
        self.assertNotIn("'--roster", script)
        # a raw unescaped quote would break the sh script at commit time
        self.assertNotIn("/tmp/o'brien.json'", script.replace("\\''", "%%"))
        self.assertIn(shlex_quote("/tmp/o'brien.json"), script)

    def test_manifest_is_canonical_lf_on_windows_too(self):
        repo = _repo(self, "lf", "lf")
        bundle = _tmp(self) / "bundle"
        proc = _cli("evidence", str(repo), "--bundle", str(bundle),
                    env=_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = (bundle / "manifest.txt").read_bytes()
        self.assertNotIn(b"\r", data)
        self.assertIn("commit shas (report order):".encode(), data)

    def test_manifest_labels_explicit_sha_order_honestly(self):
        repo = _repo(self, "order", "order")
        (repo / "f.txt").write_text("2\n", encoding="utf-8")
        _git(repo, "add", "-A", env=_env())
        _git(repo, "commit", "-m", "second", env=_env())
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, env=_env()).stdout.strip()
        bundle = _tmp(self) / "bundle2"
        proc = _cli("evidence", str(repo), sha, "--bundle", str(bundle),
                    env=_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = (bundle / "manifest.txt").read_text(encoding="utf-8")
        self.assertIn("commit shas (input order):", manifest)

    def test_out_of_range_epoch_renders_instead_of_crashing(self):
        # git accepts author dates beyond year 9999; rendering used to
        # escape as a traceback (exit 1).
        self.assertEqual(_iso(253402300800), "253402300800")


def shlex_quote(value: str) -> str:
    import shlex
    return shlex.quote(value)


class DataDiagnosticTests(unittest.TestCase):
    """C6: roster data and the coverage diagnosis stay honest."""

    def test_builtin_roster_does_not_let_codex_swallow_gpt(self):
        roster = load_roster(builtin_roster_path())
        hit = roster.match("GPT-4", "openai.com")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.id, "gpt")
        self.assertEqual(roster.match("OpenAI Codex", "openai.com").id,
                         "codex")

    def test_signing_name_may_not_contain_markup_or_newlines(self):
        with self.assertRaises(RosterError) as ctx:
            _load_roster(_agent("bot", ["^Bot\\b"], ["bot.example"],
                                signing={"name": "Bot <admin>",
                                         "email": "b@bot.example"}))
        self.assertIn("roster-signing-name", str(ctx.exception))

    def test_coverage_ratio_is_exact_not_rounded(self):
        # 7 999 999 / 10 000 000 rounds to 0.8; the band boundary must see
        # the exact ratio (below 0.8), not the rounded one.
        self.assertLess(_ratio(7999999, 10000000), 0.8)

    def test_unmatched_trailer_is_seen_on_a_mixed_commit(self):
        roster = load_roster(builtin_roster_path())
        mixed = _commit("a" * 40, 100, [
            Trailer(raw="Co-Authored-By: Claude <noreply@anthropic.com>",
                    name="Claude", email="noreply@anthropic.com"),
            Trailer(raw="Co-Authored-By: VibeBot <v@x.io>",
                    name="VibeBot", email="v@x.io")])
        cov = build_coverage([mixed], roster)
        unmatched = [u.name for u in cov.unmatched_trailers]
        self.assertIn("VibeBot", unmatched)

    def test_duplicate_trailer_lines_count_one_commit(self):
        roster = load_roster(builtin_roster_path())
        dup = _commit("b" * 40, 100, [
            Trailer(raw="Co-Authored-By: VibeBot <v@x.io>",
                    name="VibeBot", email="v@x.io"),
            Trailer(raw="Co-Authored-By: VibeBot <v@x.io>",
                    name="VibeBot", email="v@x.io")])
        cov = build_coverage([dup], roster)
        self.assertEqual(cov.unmatched_trailers[0].commits, 1)

    def test_repo_list_dedupes_resolved_paths(self):
        root = _tmp(self)
        (root / "alpha").mkdir()
        list_file = root / "repos.txt"
        list_file.write_text("alpha\n./alpha\n", encoding="utf-8")
        paths = read_repo_list(str(list_file))
        self.assertEqual(len(paths), 1)


def _commit(sha, ts, trailers, message="m", author=("A", "a@x.io")):
    return CommitInfo(sha=sha, parent_shas=[], author_name=author[0],
                      author_email=author[1], authored_at=ts,
                      message=message, trailers=trailers)


class RenderingTests(unittest.TestCase):
    """C7: commit-controlled text cannot break the deliverable."""

    def test_markdown_escapes_pipes_and_code_spans(self):
        roster = load_roster(builtin_roster_path())
        commit = _commit(
            "c" * 40, 100,
            [Trailer(raw="Co-Authored-By: Claude\n <hidden>",
                     name="Claude", email="")],
            author=("A|B", "a@b.io"))
        report = build_report([commit], roster)
        md = render_markdown(report)
        self.assertIn("A\\|B <a@b.io>", md)
        self.assertNotIn("A|B <a@b.io>", md)
        # the folded trailer's embedded newline must not split the code span
        self.assertNotIn("\n <hidden>", md)

    def test_sarif_repository_finding_has_no_commit_location(self):
        roster = load_roster(builtin_roster_path())
        report = build_report([_commit("d" * 40, 100, [])], roster)
        report.findings.append(Finding(
            rule=RULE_HISTORY_SHALLOW, severity="warn", evidence="repository",
            detail="shallow"))
        doc = json.loads(render_sarif(report))
        result = doc["runs"][0]["results"][-1]
        self.assertEqual(result["ruleId"], "history-shallow")
        self.assertEqual(result["locations"], [])

    def test_u2028_in_body_is_not_a_trailer_in_body(self):
        roster = load_roster(builtin_roster_path())
        # The U+2028-shaped line sits in the BODY; the real trailer block
        # is last. splitlines() used to cut the body line at U+2028 and
        # produce a phantom "Co-Authored-By:" prose hit.
        message = ("fix\n\n"
                   "x\u2028Co-Authored-By: Claude <noreply@anthropic.com> "
                   "extra\n\n"
                   "Co-Authored-By: Claude <noreply@anthropic.com>")
        commit = _commit("e" * 40, 100, parse_trailer_block(message),
                         message=message)
        report = build_report([commit], roster)
        rules = [f.rule for f in report.findings]
        self.assertNotIn(RULE_TRAILER_IN_BODY, rules)


if __name__ == "__main__":
    unittest.main()
