"""Trailer parsing: git trailer-block semantics, including the negative
cases where a line only LOOKS like a signature.
"""
import unittest

from ghostauthor.gitparse import parse_trailer_block


class TrailerBlockTests(unittest.TestCase):
    def test_plain_trailer(self):
        msg = ("feat: thing\n\n"
               "Signed-off-by: me <me@x.io>\n"
               "Co-Authored-By: Claude <noreply@anthropic.com>\n")
        ts = parse_trailer_block(msg)
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0].name, "Claude")
        self.assertEqual(ts[0].email, "noreply@anthropic.com")

    def test_trailer_without_email(self):
        ts = parse_trailer_block("fix\n\nCo-Authored-By: Ghost\n")
        self.assertEqual(ts[0].name, "Ghost")
        self.assertEqual(ts[0].email, "")  # missing == empty, never an error

    def test_multiple_trailers(self):
        msg = "m\n\nCo-Authored-By: A <a@a.io>\nCo-Authored-By: B <b@b.io>\n"
        self.assertEqual([t.name for t in parse_trailer_block(msg)], ["A", "B"])

    def test_key_is_case_insensitive(self):
        ts = parse_trailer_block(
            "m\n\nco-authored-by: Claude <noreply@anthropic.com>\n")
        self.assertEqual(ts[0].name, "Claude")

    def test_crlf_message(self):
        msg = "m\r\n\r\nCo-Authored-By: Claude <noreply@anthropic.com>\r\n"
        self.assertEqual(parse_trailer_block(msg)[0].name, "Claude")

    def test_continuation_kept_in_raw_only(self):
        msg = ("m\n\n"
               "Co-Authored-By: Claude <noreply@anthropic.com>\n"
               "  (continued line)\n")
        ts = parse_trailer_block(msg)
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0].name, "Claude")
        self.assertEqual(ts[0].email, "noreply@anthropic.com")
        self.assertIn("continued", ts[0].raw)

    # ---- negative: prose that looks like a trailer must be ignored ----

    def test_trailer_in_body_is_ignored(self):
        msg = ("m\n\n"
               "Co-Authored-By: Claude <noreply@anthropic.com>\n\n"
               "some other paragraph here\n")
        self.assertEqual(parse_trailer_block(msg), [])

    def test_prose_last_paragraph_is_ignored(self):
        msg = ("m\n\n"
               "Co-Authored-By: Claude <noreply@anthropic.com>\n"
               "but see below for more context\n")
        self.assertEqual(parse_trailer_block(msg), [])

    def test_no_trailer_block_at_all(self):
        self.assertEqual(parse_trailer_block("just a message\n\nno trailers"), [])

    def test_empty_message(self):
        self.assertEqual(parse_trailer_block(""), [])
        self.assertEqual(parse_trailer_block("\n\n"), [])

    # ---- log framing: the parse contract is pinned, not assumed ----

    def test_parse_log_framing_roundtrip(self):
        from ghostauthor import gitparse
        g = gitparse
        sha1, sha2 = "a" * 40, "b" * 40
        out = (
            g.RECORD_START + sha1 + g.FIELD_SEP + "" + g.FIELD_SEP +
            "Sam" + g.FIELD_SEP + "sam@x.io" + g.FIELD_SEP + "1767225600" +
            g.FIELD_SEP + g.RECORD_SEP +
            "first commit\n" + g.RECORD_SEP +
            "1\t0\tmain.py" + "\n" +
            g.RECORD_START + sha2 + g.FIELD_SEP + sha1 + g.FIELD_SEP +
            "Sam" + g.FIELD_SEP + "sam@x.io" + g.FIELD_SEP + "1767229200" +
            g.FIELD_SEP + g.RECORD_SEP +
            "second\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n" +
            g.RECORD_SEP + "2\t1\tparser.py"
        )
        commits = g._parse_log(out)
        self.assertEqual([c.sha for c in commits], [sha1, sha2])
        self.assertEqual(commits[0].lines_added, 1)
        self.assertEqual(len(commits[1].trailers), 1)
        self.assertEqual(commits[1].trailers[0].name, "Claude")

    def test_parse_log_rejects_unframed_output(self):
        from ghostauthor import gitparse
        with self.assertRaises(gitparse.GitError) as ctx:
            gitparse._parse_log("not framed at all")
        self.assertEqual(ctx.exception.code, "malformed-output")

    def test_unborn_head_is_no_commits(self):
        # A repo with everything staged but nothing committed must be
        # classified as no-commits (exit 2), not a generic git failure.
        import subprocess
        import tempfile
        from pathlib import Path
        from ghostauthor.gitparse import GitError, iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "empty"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)],
                           check=True, capture_output=True)
            with self.assertRaises(GitError) as ctx:
                iter_commits(str(repo))
            self.assertEqual(ctx.exception.code, "no-commits")


class RefExtractionTests(unittest.TestCase):
    """Ref scoping (additive over HEAD), pinned against a real repository."""

    def _build(self, root):
        import os
        import shutil
        import subprocess
        from pathlib import Path
        repo = Path(root) / "refrepo"
        if repo.exists():
            shutil.rmtree(repo)
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                       check=True, capture_output=True)

        def commit(ts, msg, content):
            (repo / "f.txt").write_text(content, encoding="utf-8")
            e = dict(os.environ)
            e.update({"GIT_AUTHOR_NAME": "Sam",
                      "GIT_AUTHOR_EMAIL": "sam@example.com",
                      "GIT_COMMITTER_NAME": "Sam",
                      "GIT_COMMITTER_EMAIL": "sam@example.com",
                      "GIT_AUTHOR_DATE": f"{ts} +0000",
                      "GIT_COMMITTER_DATE": f"{ts} +0000"})
            subprocess.run(["git", "-C", str(repo), "add", "-A"],
                           check=True, env=e, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg],
                           check=True, env=e, capture_output=True)

        commit(1767225600, "one", "1\n")
        commit(1767229200,
               "two\n\nCo-Authored-By: Claude <noreply@anthropic.com>", "2\n")
        # `side` branches off `two` and adds one more commit; main stays at two.
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "side"],
                       check=True, capture_output=True)
        commit(1767232800, "side change", "3\n")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"],
                       check=True, capture_output=True)
        return repo

    def test_ref_scopes_to_branch(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            head = iter_commits(str(repo))
            self.assertEqual(len(head), 2)
            side = iter_commits(str(repo), ref="side")
            self.assertEqual(len(side), 3)
            self.assertEqual(len({c.sha for c in side}
                                 - {c.sha for c in head}), 1)

    def test_all_refs_covers_every_branch(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            self.assertEqual(len(iter_commits(str(repo), all_refs=True)), 3)

    def test_ref_conflict_is_rejected(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                iter_commits(str(repo), all_refs=True, ref="main")
            self.assertIn("ref-conflict", str(ctx.exception))

    def test_ref_starting_with_dash_is_rejected(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                iter_commits(str(repo), ref="-e")
            self.assertIn("ref-invalid", str(ctx.exception))

    def test_missing_path_is_not_a_repo(self):
        import tempfile
        from pathlib import Path
        from ghostauthor.gitparse import GitError, iter_commits
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(GitError) as ctx:
                iter_commits(str(Path(td) / "does-not-exist"))
            self.assertEqual(ctx.exception.code, "not-a-repo")

    def test_unknown_ref_is_git_failed(self):
        import tempfile
        from ghostauthor.gitparse import GitError, iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(GitError) as ctx:
                iter_commits(str(repo), ref="no-such-branch")
            self.assertEqual(ctx.exception.code, "git-failed")

    # ---- two-branch diff (base..target) ----

    def test_base_scopes_to_diff(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            # main..side: exactly the one commit side adds over main.
            diff = iter_commits(str(repo), base="main", ref="side")
            self.assertEqual(len(diff), 1)
            self.assertEqual(diff[0].message, "side change")
            # every commit in the diff is NOT in the base
            base = {c.sha for c in iter_commits(str(repo), ref="main")}
            self.assertFalse({c.sha for c in diff} & base)

    def test_base_empty_diff_is_no_commits(self):
        import tempfile
        from ghostauthor.gitparse import GitError, iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            # main..main is empty: a contract error, never a silent report.
            with self.assertRaises(GitError) as ctx:
                iter_commits(str(repo), base="main")  # target = HEAD = main
            self.assertEqual(ctx.exception.code, "no-commits")

    def test_base_with_all_refs_rejected(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                iter_commits(str(repo), all_refs=True, base="main")
            self.assertIn("ref-conflict", str(ctx.exception))

    def test_base_starting_with_dash_is_rejected(self):
        import tempfile
        from ghostauthor.gitparse import iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                iter_commits(str(repo), base="-e")
            self.assertIn("ref-invalid", str(ctx.exception))

    def test_unknown_base_is_git_failed(self):
        import tempfile
        from ghostauthor.gitparse import GitError, iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(GitError) as ctx:
                iter_commits(str(repo), base="no-such-branch")
            self.assertEqual(ctx.exception.code, "git-failed")

    # ---- explicit sha boundary (get_commit) ----
    # A sha is 1-64 hex characters, checked at the one place every explicit
    # sha enters git. A '-'-leading value must never reach git's argv, where
    # it would be misread as an option — on the web/MCP surfaces that is a
    # network-facing request.

    def test_sha_starting_with_dash_is_sha_invalid(self):
        import tempfile
        from ghostauthor.gitparse import get_commit
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                get_commit(str(repo), "--all")
            self.assertIn("sha-invalid", str(ctx.exception))

    def test_sha_non_hex_is_sha_invalid(self):
        import tempfile
        from ghostauthor.gitparse import get_commit
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                get_commit(str(repo), "zzzz")
            self.assertIn("sha-invalid", str(ctx.exception))

    def test_sha_too_long_is_sha_invalid(self):
        import tempfile
        from ghostauthor.gitparse import get_commit
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(ValueError) as ctx:
                get_commit(str(repo), "0" * 65)
            self.assertIn("sha-invalid", str(ctx.exception))

    def test_get_commit_missing_path_is_not_a_repo(self):
        import tempfile
        from pathlib import Path
        from ghostauthor.gitparse import GitError, get_commit
        # A missing path is about the PATH, not the sha: the same
        # classification the audit uses, never a sha-unknown mislabel.
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(GitError) as ctx:
                get_commit(str(Path(td) / "does-not-exist"),
                           "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
            self.assertEqual(ctx.exception.code, "not-a-repo")

    def test_get_commit_unknown_sha_still_sha_unknown(self):
        # Control: a well-formed sha the repo does not hold keeps its code.
        import tempfile
        from ghostauthor.gitparse import GitError, get_commit
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            with self.assertRaises(GitError) as ctx:
                get_commit(str(repo),
                           "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
            self.assertEqual(ctx.exception.code, "sha-unknown")

    def test_get_commit_short_sha_round_trips(self):
        # Control: short hex prefixes remain valid sha forms.
        import tempfile
        from ghostauthor.gitparse import get_commit, iter_commits
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            head = iter_commits(str(repo))[0]
            c = get_commit(str(repo), head.sha[:8])
            self.assertEqual(c.sha, head.sha)


class ShallowRepositoryTests(unittest.TestCase):
    """A shallow clone's ledger must say the floor is artificial.

    CI checkouts (`actions/checkout` defaults to `fetch-depth: 1`) are
    shallow: the audit of such a repository covers only the truncated
    history, and the report must carry a `history-shallow` finding —
    the same finding on every surface, from the one definition in
    `gitparse.flag_shallow_history`.
    """

    def _build(self, root):
        import os
        import subprocess
        from pathlib import Path
        repo = Path(root) / "full"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                       check=True, capture_output=True)

        def commit(ts, msg, content):
            (repo / "f.txt").write_text(content, encoding="utf-8")
            e = dict(os.environ)
            e.update({"GIT_AUTHOR_NAME": "Sam",
                      "GIT_AUTHOR_EMAIL": "sam@example.com",
                      "GIT_COMMITTER_NAME": "Sam",
                      "GIT_COMMITTER_EMAIL": "sam@example.com",
                      "GIT_AUTHOR_DATE": f"{ts} +0000",
                      "GIT_COMMITTER_DATE": f"{ts} +0000"})
            subprocess.run(["git", "-C", str(repo), "add", "-A"],
                           check=True, env=e, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg],
                           check=True, env=e, capture_output=True)

        commit(1767225600, "one", "1\n")
        commit(1767229200, "two", "2\n")
        # The tip carries an UNRECOGNIZED co-author, so a depth-1 clone of
        # it has a per-commit finding to order history-shallow against.
        commit(1767232800,
               "three\n\nCo-Authored-By: Unknown Bot <bot@unknown.example>",
               "3\n")
        return repo

    def _shallow_clone(self, root, src):
        import subprocess
        from pathlib import Path
        dst = Path(root) / "shallow"
        # `file://` URI on purpose: git IGNORES --depth for plain local
        # path clones ("--depth is ignored in local clones; use file://
        # instead"), so a path source would silently give a FULL clone.
        subprocess.run(["git", "clone", "-q", "--depth", "1",
                        Path(src).resolve().as_uri(), str(dst)],
                       check=True, capture_output=True)
        return dst

    def _report(self, repo):
        from ghostauthor.engine import build_report
        from ghostauthor.gitparse import iter_commits
        from ghostauthor.roster import builtin_roster_path, load_roster
        return build_report(iter_commits(str(repo)),
                            load_roster(builtin_roster_path()))

    def test_is_shallow_false_on_full_repo(self):
        import tempfile
        from ghostauthor.gitparse import is_shallow
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            self.assertFalse(is_shallow(str(repo)))

    def test_is_shallow_true_on_shallow_clone(self):
        import tempfile
        from ghostauthor.gitparse import is_shallow
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td)
            dst = self._shallow_clone(td, src)
            self.assertTrue(is_shallow(str(dst)))

    def test_flag_appends_history_shallow_after_commit_findings(self):
        import tempfile
        from ghostauthor.gitparse import flag_shallow_history
        with tempfile.TemporaryDirectory() as td:
            src = self._build(td)
            dst = self._shallow_clone(td, src)
            report = self._report(dst)
            self.assertEqual(report.total_commits, 1)  # the truncated floor
            flag_shallow_history(report, str(dst))
            rules = [f.rule for f in report.findings]
            # The per-commit finding keeps its place; history-shallow
            # lands after all of them — a deterministic order.
            self.assertEqual(rules, ["cosigned-unknown", "history-shallow"])
            last = report.findings[-1]
            self.assertEqual(last.severity, "warn")
            self.assertEqual(last.evidence, "repository")

    def test_flag_is_a_no_op_on_full_repo(self):
        import tempfile
        from ghostauthor.gitparse import flag_shallow_history
        with tempfile.TemporaryDirectory() as td:
            repo = self._build(td)
            report = self._report(repo)
            flag_shallow_history(report, str(repo))
            self.assertNotIn("history-shallow",
                             [f.rule for f in report.findings])


class EncodingTests(unittest.TestCase):
    """Non-ASCII commit data must survive the git subprocess round-trip.

    git emits UTF-8; decoding with the platform locale (GBK on Chinese
    Windows) mangles Chinese names/messages or raises UnicodeDecodeError.
    Pinned against a real repository with Chinese author + message.
    """

    def test_chinese_commit_roundtrip(self):
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from ghostauthor.gitparse import iter_commits
        author = "\u5f20\u4e09"          # 张三
        message = ("\u4fee\u590d\u767b\u5f55\u6d41\u7a0b\n\n"
                   "Co-Authored-By: Claude <noreply@anthropic.com>")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "zh"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                           check=True, capture_output=True)
            (repo / "f.txt").write_text("1\n", encoding="utf-8")
            e = dict(os.environ)
            e.update({"GIT_AUTHOR_NAME": author,
                      "GIT_AUTHOR_EMAIL": "zhang@example.com",
                      "GIT_COMMITTER_NAME": author,
                      "GIT_COMMITTER_EMAIL": "zhang@example.com",
                      "GIT_AUTHOR_DATE": "1767225600 +0000",
                      "GIT_COMMITTER_DATE": "1767225600 +0000"})
            subprocess.run(["git", "-C", str(repo), "add", "-A"],
                           check=True, env=e, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m",
                            message],
                           check=True, env=e, capture_output=True)
            commits = iter_commits(str(repo))
            self.assertEqual(len(commits), 1)
            self.assertEqual(commits[0].author_name, author)
            self.assertTrue(commits[0].message.startswith(
                "\u4fee\u590d\u767b\u5f55\u6d41\u7a0b"))  # 修复登录流程
            # the co-author trailer still parses from the Chinese message
            self.assertEqual(len(commits[0].trailers), 1)
            self.assertEqual(commits[0].trailers[0].name, "Claude")


if __name__ == "__main__":
    unittest.main()
