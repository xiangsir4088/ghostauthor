"""Red-proof for the v1.8.1 deep-review round: 15 checks, shared APIs only.

Every check exercises a fix from this round using ONLY APIs that exist in
both the pre-fix and post-fix trees (the same discipline as
redproof-ml.py), so the file can be dropped into an exported old tree and
run: on the pre-fix tree checks print BAD (the bug is observable), on the
post-fix tree every check prints OK. Tests that cannot go red do not
count; neither do red proofs that only import errors.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

RESULTS = []


def check(name):
    def wrap(fn):
        try:
            fn()
            RESULTS.append((name, "OK"))
        except Exception as exc:
            RESULTS.append((name, f"BAD ({type(exc).__name__}: {exc})"))
    return wrap


def _env():
    e = dict(os.environ)
    e.update({"GIT_AUTHOR_NAME": "Sam", "GIT_AUTHOR_EMAIL": "s@x.io",
              "GIT_COMMITTER_NAME": "Sam", "GIT_COMMITTER_EMAIL": "s@x.io"})
    return e


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=_env(),
                   capture_output=True, text=True)


def _repo(tmp, name, marker):
    repo = tmp / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "f.txt").write_text(name, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"initial of {marker}")
    return repo


def main():
    from ghostauthor.coverage import _ratio, build_coverage
    from ghostauthor.engine import build_report
    from ghostauthor.evidence import _iso
    from ghostauthor.gitparse import GitError, iter_commits
    from ghostauthor.models import CommitInfo, Trailer, parse_window_value
    from ghostauthor.options import (OptionError, Scope, resolve_roster,
                                     resolve_window)
    from ghostauthor.portfolio import read_repo_list
    from ghostauthor.roster import (RosterError, builtin_roster_path,
                                    load_roster, validate_roster)

    tmp = Path(tempfile.mkdtemp(prefix="redproof-closure-"))

    # 1 GIT_DIR hijack
    def c1():
        target = _repo(tmp, "target", "target")
        decoy = _repo(tmp, "decoy", "decoy")
        os.environ["GIT_DIR"] = str(decoy / ".git")
        try:
            commits = iter_commits(str(target))
        finally:
            os.environ.pop("GIT_DIR", None)
        assert "decoy" not in commits[0].message, "read the decoy repo"
    check("git-dir-hijack")(c1)

    # 2 framing injection
    def c2():
        repo = _repo(tmp, "framed", "framed")
        (repo / "g.txt").write_text("2\n", encoding="utf-8")
        msg = tmp / "msg.bin"
        msg.write_bytes(("part1\x1epart2\x1d"
                         "fakesha\x1f\x1fAn\x1fae\x1f1700000000\x1f\x1e"
                         "9\t9\tphantom.py").encode("utf-8"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-F", str(msg))
        try:
            commits = iter_commits(str(repo))
        except GitError as exc:
            assert "malformed-output" in str(exc), f"wrong fault: {exc}"
            return
        assert len(commits) == 1, f"parsed {len(commits)} records"
    check("framing-phantom-commit")(c2)

    # 3-7 option boundaries
    def c3():
        try:
            Scope(ref="").validate()
        except OptionError as exc:
            assert "ref-invalid" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("empty ref accepted")
    check("empty-ref-rejected")(c3)

    def c4():
        try:
            resolve_roster("")
        except OptionError as exc:
            assert "roster-invalid" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("empty roster accepted")
    check("empty-roster-rejected")(c4)

    def c5():
        try:
            resolve_window(1767225600)
        except OptionError as exc:
            assert "window-bound-invalid" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("int window bound accepted")
    check("window-type-checked")(c5)

    def c6():
        try:
            resolve_window("2026-06-01", "2026-01-01")
        except OptionError as exc:
            assert "window-invalid" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("inverted window accepted at resolve time")
    check("window-order-at-resolve")(c6)

    def c7():
        try:
            parse_window_value("2026-01-01\n")
        except ValueError as exc:
            assert "window-bound-invalid" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("trailing newline accepted")
    check("window-newline-rejected")(c7)

    # 8 coverage ratio exactness
    def c8():
        assert _ratio(7999999, 10000000) < 0.8, "rounded ratio crossed band"
    check("coverage-exact-ratio")(c8)

    # 9-10 roster validation
    def c9():
        try:
            validate_roster({"version": 1, "agents": [
                {"id": "claude\n", "display_name": "x",
                 "name_patterns": ["^x\\b"]}]})
        except RosterError as exc:
            assert "roster-agent-id" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("id with trailing newline accepted")
    check("roster-id-anchor")(c9)

    def c10():
        try:
            validate_roster({"version": 1, "agents": [
            {"id": "bot", "display_name": "x", "name_patterns": ["^Bot\\b"],
             "email_domains": ["bot.example"],
             "signing": {"name": "Bot <admin>", "email": "b@bot.example"}}]})
        except RosterError as exc:
            assert "roster-signing-name" in str(exc), f"wrong fault: {exc}"
            return
        raise AssertionError("signing name with '<' accepted")
    check("signing-name-markup")(c10)

    # 11 out-of-range epoch
    def c11():
        out = _iso(253402300800)
        assert out == "253402300800", f"unexpected render {out!r}"
    check("iso-overflow-fallback")(c11)

    # 12 builtin roster shadowing
    def c12():
        roster = load_roster(builtin_roster_path())
        hit = roster.match("GPT-4", "openai.com")
        assert hit is not None and hit.id == "gpt", "gpt still shadowed"
    check("builtin-gpt-unshadowed")(c12)

    # 13 coverage mixed-signature diagnosis
    def c13():
        roster = load_roster(builtin_roster_path())
        commit = CommitInfo(
            sha="a" * 40, parent_shas=[], author_name="A", author_email="a@x",
            authored_at=100, message="m", trailers=[
                Trailer(raw="Co-Authored-By: Claude <noreply@anthropic.com>",
                        name="Claude", email="noreply@anthropic.com"),
                Trailer(raw="Co-Authored-By: VibeBot <v@x.io>",
                        name="VibeBot", email="v@x.io")])
        cov = build_coverage([commit], roster)
        assert any(u.name == "VibeBot" for u in cov.unmatched_trailers), \
            "mixed-signature trailer invisible"
    check("coverage-mixed-signature")(c13)

    # 14 U+2028 false positive
    def c14():
        roster = load_roster(builtin_roster_path())
        message = ("fix\n\n"
                   "x\u2028Co-Authored-By: Claude <noreply@anthropic.com> "
                   "extra\n\n"
                   "Co-Authored-By: Claude <noreply@anthropic.com>")
        from ghostauthor.gitparse import parse_trailer_block
        commit = CommitInfo(sha="e" * 40, parent_shas=[], author_name="A",
                            author_email="a@x", authored_at=100,
                            message=message,
                            trailers=parse_trailer_block(message))
        report = build_report([commit], roster)
        assert not any(f.rule == "trailer-in-body" for f in report.findings), \
            "U+2028 produced a false trailer-in-body finding"
    check("no-u2028-false-positive")(c14)

    # 15 repo list dedup
    def c15():
        root = tmp / "dedup"
        (root / "alpha").mkdir(parents=True)
        list_file = root / "repos.txt"
        list_file.write_text("alpha\n./alpha\n", encoding="utf-8")
        paths = read_repo_list(str(list_file))
        assert len(paths) == 1, f"duplicate not deduped: {len(paths)}"
    check("repo-list-dedup")(c15)

    bad = [n for n, s in RESULTS if s.startswith("BAD")]
    for name, status in RESULTS:
        print(f"[{status:>4}] {name}")
    print(f"RESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} OK "
          f"({len(bad)} red)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
