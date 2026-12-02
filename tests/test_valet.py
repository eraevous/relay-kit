"""Valet (DEC-20261201-3598): classification, readiness, modes, the off switch and the ledger. No network."""
import importlib.util
import json
import pathlib
import tempfile
import unittest

TOOL = pathlib.Path(__file__).resolve().parents[1] / "tools" / "valet.py"
spec = importlib.util.spec_from_file_location("valet", TOOL)
valet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(valet)

HEAD = "a" * 40
KATE = "kate-review[bot]"
CFG = dict(valet.DEFAULTS, kate_logins=[KATE])


def codex_comment(sha=HEAD, unresolved=False, status="completed", login="chatgpt-codex-connector[bot]"):
    state = {"code_review": {"commit_sha": sha, "has_any_findings": unresolved,
                             "has_unresolved_findings": unresolved, "status": status}}
    return {"user": {"login": login}, "created_at": "2026-12-01T12:00:00Z",
            "body": f"<!-- codex-pull-request-review-summary -->\n<!-- codex-review-state:v1 {json.dumps(state)} -->"}


def kate_comment(sha=HEAD, verdict="clean", login=KATE, at="2026-12-01T12:30:00Z"):
    state = {"commit_sha": sha, "verdict": verdict, "reply": "replies/x.md"}
    return {"user": {"login": login}, "created_at": at,
            "body": f"API Kate review\n<!-- kate-review-state:v1 {json.dumps(state)} -->"}


def counted(f, cfg=CFG):
    """Whether readiness counted an approval other than Codex and Kate (listed in the notes; no longer enough alone)."""
    return any(n.startswith("other approvals") for n in valet.readiness({}, f, cfg)[2])


def facts(**kw):
    f = {"head_sha": HEAD, "head_at": "2026-12-01T10:00:00Z", "ci": {"state": "success", "failing": []},
         "mergeable": True, "files": ["README.md"], "files_complete": True, "changed_lines": 10, "labels": [],
         "reviews": [], "issue_comments": [codex_comment(), kate_comment()], "threads": [], "requested": [],
         "author": "eraevous", "builder": "claude:relay-kit#wake-1", "auto_merge": False}
    f.update(kw)
    return f


class Classify(unittest.TestCase):
    def test_docs_only_is_routine(self):
        """valet: a docs-only PR is routine (docs) without a declared kind"""
        c = valet.classify("Tidy the README", [], ["README.md", "docs/x.md"])
        self.assertTrue(c["routine"])
        self.assertEqual("docs", c["kind"])

    def test_tests_only_is_routine(self):
        """valet: a tests-only PR is routine (test)"""
        self.assertEqual("test", valet.classify("More cases", [], ["tests/test_x.py"])["kind"])

    def test_undeclared_code_is_not_routine(self):
        """valet: a code change with no declared kind is not routine (when unsure, not routine)"""
        c = valet.classify("Add a thing", [], ["tools/x.py"])
        self.assertFalse(c["routine"])
        self.assertIn("no declared kind", c["reasons"][0])

    def test_declared_kind_by_title_or_label(self):
        """valet: 'fix:' / 'refactor(cli):' titles and a 'bug' label declare a routine kind; 'feat:' doesn't"""
        self.assertEqual("fix", valet.classify("fix: off by one", [], ["tools/x.py"])["kind"])
        self.assertEqual("refactor", valet.classify("refactor(cli): split", [], ["tools/x.py"])["kind"])
        self.assertEqual("fix", valet.classify("Off by one", ["bug"], ["tools/x.py"])["kind"])
        self.assertFalse(valet.classify("feat: new mode", [], ["tools/x.py"])["routine"])

    def test_never_list_wins_over_declared_kind(self):
        """valet: every never-merge path class is not routine, even titled fix:"""
        for path in ("governance/purpose.md", "codex_++/project.purpose.md", "governance/decisions.jsonl",
                     "decisions/decision_events.jsonl", ".aec/records.jsonl", ".github/workflows/ci.yml",
                     ".github/rulesets/main.json", ".env", "deploy/prod.yml", "LICENSE", "AGENTS.md",
                     ".claude/settings.json", "infra/main.tf", "challenges/ledger.jsonl"):
            c = valet.classify("fix: tweak", [], ["tools/x.py", path])
            self.assertFalse(c["routine"], path)

    def test_decision_title_and_config_patterns(self):
        """valet: a 'Decision:' title, a config never_paths pattern and an incomplete file list are not routine"""
        self.assertFalse(valet.classify("Decision: adopt X", [], ["README.md"])["routine"])
        self.assertFalse(valet.classify("docs", [], ["kairos/wake/lane-rules.md"], True, ["kairos/wake/*"])["routine"])
        self.assertFalse(valet.classify("docs", [], ["README.md"], files_complete=False)["routine"])
        self.assertFalse(valet.classify("docs", [], [])["routine"])


class Readiness(unittest.TestCase):
    def test_ready(self):
        """valet: green CI, mergeable, Codex clean on the head commit, under the threshold: ready"""
        ok, missing, notes = valet.readiness({}, facts(), CFG)
        self.assertTrue(ok, missing)

    def test_ci_and_mergeable(self):
        """valet: CI not green or not mergeable is missing"""
        ok, missing, _ = valet.readiness({}, facts(ci={"state": "failure", "failing": ["tests"]}, mergeable=False), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("CI not green" in m for m in missing))
        self.assertTrue(any("conflicts" in m for m in missing))

    def test_codex_on_old_commit_is_not_approval(self):
        """valet: a Codex review of an older commit, or one with unresolved findings, doesn't approve"""
        ok, missing, _ = valet.readiness({}, facts(issue_comments=[codex_comment(sha="b" * 40)]), CFG)
        self.assertFalse(ok)
        ok, missing, _ = valet.readiness({}, facts(issue_comments=[codex_comment(unresolved=True)]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("unresolved findings" in m for m in missing))

    def test_codex_state_from_another_login_is_ignored(self):
        """valet: a codex-review-state block posted by any other login is ignored"""
        ok, _, _ = valet.readiness({}, facts(issue_comments=[codex_comment(login="eraevous")]), CFG)
        self.assertFalse(ok)

    def test_stated_approval_needs_another_builder(self):
        """valet: a stated APPROVED counts from another session, not from the builder or its lane without a session"""
        def say(signer, at="2026-12-01T11:00:00Z"):
            return {"user": {"login": "eraevous"}, "created_at": at, "body": f"Review: APPROVED (head {HEAD})\n\nReviewer: {signer}"}
        self.assertTrue(counted(facts(issue_comments=[say("claude:research#s2")])))
        self.assertFalse(counted(facts(issue_comments=[say("claude:relay-kit#wake-1")])))
        self.assertFalse(counted(facts(issue_comments=[say("claude:relay-kit")])))
        self.assertTrue(counted(facts(issue_comments=[say("claude:relay-kit#wake-2")])))
        # before the head commit: stale
        self.assertFalse(counted(facts(issue_comments=[say("claude:research#s2", "2026-12-01T09:00:00Z")])))
        # builder unknown: an agent's approval isn't counted
        self.assertFalse(counted(facts(builder=None, issue_comments=[say("claude:research#s2")])))
        # and counted or not, it doesn't make the PR ready without Codex and Kate
        self.assertFalse(valet.readiness({}, facts(issue_comments=[say("claude:research#s2")]), CFG)[0])

    def test_unsigned_owner_approval_counts(self):
        """valet: the owner's own unsigned LGTM after the head commit approves"""
        c = {"user": {"login": "eraevous"}, "created_at": "2026-12-01T11:00:00Z", "body": f"LGTM {HEAD}"}
        self.assertTrue(counted(facts(issue_comments=[c])))
        self.assertFalse(valet.readiness({}, facts(issue_comments=[c]), CFG)[0])

    def test_copilot_threshold(self):
        """valet: over 50 lines, under tools/ or a security label needs a Copilot review"""
        for kw in ({"changed_lines": 51}, {"files": ["tools/x.py"]}, {"labels": ["security"]}):
            ok, missing, _ = valet.readiness({}, facts(**kw), CFG)
            self.assertFalse(ok, kw)
            self.assertTrue(any("Copilot review not requested" in m for m in missing), missing)
        cop = {"user": {"login": "copilot-pull-request-reviewer[bot]"}, "state": "COMMENTED", "body": "ok", "commit_id": HEAD}
        self.assertTrue(valet.readiness({}, facts(changed_lines=80, reviews=[cop]), CFG)[0])
        ok, missing, _ = valet.readiness({}, facts(changed_lines=80, reviews=[cop], requested=["Copilot"]), CFG)
        self.assertFalse(ok)

    def test_copilot_findings_need_resolution_and_codex(self):
        """valet: unresolved Copilot threads block; resolved ones still need Codex clean on the head"""
        cop = {"user": {"login": "copilot-pull-request-reviewer[bot]"}, "state": "COMMENTED", "body": "x", "commit_id": "c" * 40}
        t_open = {"resolved": False, "first_author": "Copilot"}
        t_done = {"resolved": True, "first_author": "copilot-pull-request-reviewer[bot]"}
        ok, missing, _ = valet.readiness({}, facts(changed_lines=80, reviews=[cop], threads=[t_open]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("Copilot finding" in m for m in missing))
        self.assertTrue(valet.readiness({}, facts(changed_lines=80, reviews=[cop], threads=[t_done]), CFG)[0])
        ok, missing, _ = valet.readiness({}, facts(changed_lines=80, reviews=[cop], threads=[t_done],
                                                    issue_comments=[codex_comment(sha="c" * 40)]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("re-reviewed by Codex" in m for m in missing))

    def test_other_open_threads_block(self):
        """valet: any unresolved review thread blocks readiness"""
        ok, missing, _ = valet.readiness({}, facts(threads=[{"resolved": False, "first_author": "eraevous"}]), CFG)
        self.assertFalse(ok)


class FakeClient:
    """GitHub in memory: one routine-ready PR (#1), one not routine (#2), one draft (#3), one merged earlier (#9)."""
    def __init__(self):
        self.stats = {"requests": 0}
        pr = lambda n, title, draft=False: {"number": n, "title": title, "draft": draft, "head": {"sha": HEAD},
                                            "user": {"login": "eraevous"}, "labels": [], "requested_reviewers": [],
                                            "html_url": f"https://github.com/o/r/pull/{n}",
                                            "body": "## What\nx\n\nAuthor: claude:relay-kit#wake-1"}
        self.prs = [pr(1, "Docs touch-up"), pr(2, "fix: workflow"), pr(3, "WIP", True)]
        self.files = {1: ["README.md"], 2: [".github/workflows/ci.yml"]}
        self.contracts = None   # no registry: 404

    def get(self, path):
        self.stats["requests"] += 1
        if path.endswith("/ccr/review_threads"):
            return []
        if path.endswith("/contents/governance/contracts.json"):
            if self.contracts is None:
                raise valet.Refused(f"GET {path}: HTTP 404: Not Found")
            return self.contracts
        if "/commits/" in path and path.endswith("/check-runs?per_page=100"):
            return {"check_runs": [{"status": "completed", "conclusion": "success", "name": "t"}]}
        if path.endswith("/status"):
            return {"statuses": []}
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-12-01T10:00:00Z"}}}
        if path == "repos/o/r/pulls/9":
            return {"number": 9, "title": "old", "merged_at": "2026-12-01T13:00:00Z", "state": "closed",
                    "html_url": "u9", "merge_commit_sha": "m"}
        n = int(path.rsplit("/", 1)[1])
        return {"mergeable": True, "additions": 3, "deletions": 1, "auto_merge": None}

    def pages(self, path, limit=100, **_):
        self.stats["requests"] += 1
        if "/pulls?" in path:
            return list(self.prs), False
        n = int(path.split("/pulls/")[-1].split("/issues/")[-1].split("/")[0]) if "/pulls/" in path or "/issues/" in path else 0
        if path.endswith("/files"):
            return [{"filename": f} for f in self.files.get(n, [])], False
        if path.endswith(f"/issues/{n}/comments"):
            return [codex_comment(), kate_comment()], False
        return [], False


class Mergeable(unittest.TestCase):
    def test_null_mergeable_is_read_again(self):
        """valet: GitHub's lazy mergeable (null on first read) is read again before it counts as not mergeable"""
        client = FakeClient()
        seen = []
        base_get = client.get

        def get(path):
            seen.append(path)
            if path == "repos/o/r/pulls/1":
                return {"mergeable": None, "additions": 1, "deletions": 0}
            if path.startswith("repos/o/r/pulls/1?valet_retry="):
                return {"mergeable": True, "additions": 1, "deletions": 0}
            return base_get(path)
        client.get = get
        f = valet.read_facts(client, "o/r", client.prs[0], CFG, sleep=lambda s: None)
        self.assertIs(True, f["mergeable"])
        self.assertIn("repos/o/r/pulls/1?valet_retry=1", seen)


class RunModes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "governance").mkdir()

    def cfg(self, **kw):
        (self.root / "governance" / "valet.json").write_text(json.dumps(dict({"repos": ["o/r"], "kate_logins": [KATE]}, **kw)))

    def ledger(self):
        return [json.loads(x) for x in (self.root / valet.LEDGER).read_text().splitlines()]

    def test_dry_run_writes_nothing_to_github(self):
        """valet: dry-run (the default) reports would- actions, writes nothing to GitHub, appends the ledger"""
        self.cfg()
        writes = []
        run_line, rows = valet.run(self.root, FakeClient(), write=lambda *a: writes.append(a), ts="2026-12-01T14:00:00Z")
        self.assertEqual([], writes)
        acts = {r["number"]: r["action"] for r in rows}
        self.assertEqual({1: "would-enable-auto-merge", 2: "would-request-review"}, acts)
        kinds = [x["kind"] for x in self.ledger()]
        self.assertEqual(["pr", "pr", "run"], kinds)
        # a second run with nothing changed appends only its run line
        valet.run(self.root, FakeClient(), ts="2026-12-01T15:00:00Z")
        self.assertEqual(["pr", "pr", "run", "run"], [x["kind"] for x in self.ledger()])

    def test_live_mode_acts(self):
        """valet: live mode enables auto-merge on the routine ready PR and comments on the other once"""
        self.cfg(mode="live")
        writes = []
        valet.run(self.root, FakeClient(), write=lambda *a: writes.append(a), ts="2026-12-01T14:00:00Z")
        self.assertIn(("PUT", "repos/o/r/pulls/1/ccr/auto_merge", [("merge_method", "squash")]), writes)
        comments = [w for w in writes if w[1] == "repos/o/r/issues/2/comments"]
        self.assertEqual(1, len(comments))
        self.assertFalse(any(w[1] == "repos/o/r/pulls/2/requested_reviewers" for w in writes))  # owner opened it
        writes.clear()
        valet.run(self.root, FakeClient(), write=lambda *a: writes.append(a), ts="2026-12-01T15:00:00Z")
        self.assertFalse(any(w[1].endswith("/comments") for w in writes), writes)   # same line: no second comment

    def test_dry_run_flag_overrides_live(self):
        """valet: --dry-run forces dry-run even when the config says live"""
        self.cfg(mode="live")
        writes = []
        valet.run(self.root, FakeClient(), write=lambda *a: writes.append(a), mode="dry-run")
        self.assertEqual([], writes)

    def test_frozen_is_the_off_switch(self):
        """valet: frozen: true reads and writes nothing on GitHub and logs a frozen run line"""
        self.cfg(mode="live", frozen=True)
        client = FakeClient()
        writes = []
        run_line, rows = valet.run(self.root, client, write=lambda *a: writes.append(a))
        self.assertEqual((0, [], []), (client.stats["requests"], writes, rows))
        self.assertTrue(self.ledger()[-1]["frozen"])

    def test_bad_config_means_dry_run(self):
        """valet: a missing, unreadable or unknown-mode config runs dry"""
        (self.root / "governance" / "valet.json").write_text("{not json")
        self.assertEqual("dry-run", valet.load_config(self.root)[0]["mode"])
        self.cfg(mode="yolo")
        self.assertEqual("dry-run", valet.load_config(self.root)[0]["mode"])

    def test_merged_line_for_armed_pr(self):
        """valet: a PR Valet armed that is now merged gets a merged line with its reason"""
        self.cfg()
        (self.root / valet.LEDGER).write_text(json.dumps({"kind": "pr", "repo": "o/r", "number": 9,
                                                          "action": "auto-merge-enabled", "summary": "routine (docs)"}) + "\n")
        valet.run(self.root, FakeClient(), ts="2026-12-01T14:00:00Z")
        merged = [x for x in self.ledger() if x["kind"] == "merged"]
        self.assertEqual(1, len(merged))
        self.assertEqual("routine (docs)", merged[0]["why"])

    def test_report_hides_private_titles(self):
        """valet: the report counts PRs of private repositories without listing their titles"""
        self.cfg()
        run_line, rows = valet.run(self.root, FakeClient())
        text = valet.report(run_line, rows, {"o/r"})
        self.assertNotIn("Docs touch-up", text)
        self.assertIn("2 PR(s) in private repositories", text)
        self.assertNotIn("o/r", text)


class CodexRoundOne(unittest.TestCase):
    """Findings from Codex's review of 48d2367 on relay-kit #84."""

    def test_threads_fall_back_to_graphql_then_unknown(self):
        """valet: review threads come from the session proxy, else GraphQL; unreadable threads block readiness"""
        def no_proxy(path):
            raise valet.Refused("GET ccr: HTTP 404")
        gql = {"data": {"repository": {"pullRequest": {"reviewThreads": {"totalCount": 1, "nodes": [
            {"isResolved": False, "isOutdated": False,
             "comments": {"nodes": [{"author": {"login": "copilot-pull-request-reviewer"}}]}}]}}}}}
        t = valet.read_threads(no_proxy, lambda q, v: gql, "o/r", 1, {})
        self.assertEqual([{"resolved": False, "outdated": False, "first_author": "copilot-pull-request-reviewer"}], t)
        ok, missing, _ = valet.readiness({}, facts(threads=t), CFG)
        self.assertTrue(any("Copilot finding" in m for m in missing), missing)   # GraphQL's bot login, no [bot]

        def no_graphql(q, v):
            raise valet.Refused("graphql: blocked")
        self.assertIsNone(valet.read_threads(no_proxy, no_graphql, "o/r", 1, {}))
        ok, missing, _ = valet.readiness({}, facts(threads=None), CFG)
        self.assertFalse(ok)
        self.assertIn("review threads could not be read", missing)
        many = {"data": {"repository": {"pullRequest": {"reviewThreads": {"totalCount": 101, "nodes": []}}}}}
        self.assertIsNone(valet.read_threads(no_proxy, lambda q, v: many, "o/r", 1, {}))

    def test_auto_merge_uses_graphql_then_proxy(self):
        """valet: auto-merge is enabled by the GraphQL mutation; the REST proxy only when GraphQL refuses"""
        writes, calls = [], []
        valet.enable_auto_merge(lambda *a: writes.append(a), lambda q, v: calls.append(v), "o/r", 1, "PR_x", "squash", HEAD)
        self.assertEqual([{"id": "PR_x", "method": "SQUASH", "head": HEAD}], calls)   # pinned to the evaluated head
        self.assertEqual([], writes)

        def refuse(q, v):
            raise valet.Refused("graphql: blocked")
        valet.enable_auto_merge(lambda *a: writes.append(a), refuse, "o/r", 1, "PR_x", "squash", HEAD)
        self.assertEqual([("PUT", "repos/o/r/pulls/1/ccr/auto_merge", [("merge_method", "squash")])], writes)
        writes.clear()
        with self.assertRaises(valet.Refused):
            valet.enable_auto_merge(lambda *a: writes.append(a), lambda q, v: None, "o/r", 1, "PR_x", "squash", None)
        self.assertEqual([], writes)

    def test_contract_paths_are_not_routine(self):
        """valet: a docs-only change to a contract spec listed in governance/contracts.json is not routine"""
        import base64
        doc = {"contracts": [{"spec": "docs/conversation-schema.md", "implementers": ["skills/x/SKILL.md"]}]}
        got = {"content": base64.b64encode(json.dumps(doc).encode()).decode()}
        paths = valet.contract_paths(lambda path: got, "o/r")
        self.assertEqual(["docs/conversation-schema.md", "skills/x/SKILL.md"], paths)
        c = valet.classify("docs: typo", [], ["docs/conversation-schema.md"], True, (), paths)
        self.assertFalse(c["routine"])
        self.assertIn("contract", c["reasons"][0])

        def missing(path):
            raise valet.Refused("GET contents: HTTP 404")
        self.assertEqual([], valet.contract_paths(missing, "o/r"))

    def test_dismissed_review_does_not_approve(self):
        """valet: a dismissed review's LGTM doesn't count as approval"""
        r = {"user": {"login": "eraevous"}, "state": "DISMISSED", "submitted_at": "2026-12-01T11:00:00Z",
             "body": "LGTM\n\nReviewer: claude:research#s2", "commit_id": HEAD}
        ok, missing, _ = valet.readiness({}, facts(reviews=[r], issue_comments=[]), CFG)
        self.assertFalse(ok)
        self.assertFalse(counted(facts(reviews=[r], issue_comments=[])))
        r["state"] = "COMMENTED"
        self.assertTrue(counted(facts(reviews=[r], issue_comments=[])))


class CodexRoundTwo(unittest.TestCase):
    """Findings from Codex's review of ff6f890 on relay-kit #84."""

    def test_check_and_guard_paths_are_not_routine(self):
        """valet: checks and guards (check_*, *guard*, *policy*, drift, prepublish) are not routine, and per-repo never_paths apply"""
        for path in ("tools/check_ledgers.py", "tools/drift_check.py", "governance/policy.json",
                     "tools/prepublish_scan.py", "tests/test_guard.py"):
            self.assertFalse(valet.classify("test: more", [], [path])["routine"], path)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        (root / "governance").mkdir()
        (root / "governance" / "valet.json").write_text(json.dumps(
            {"repos": ["o/r"], "never_paths": {"o/r": ["README.md"]}}))
        run_line, rows = valet.run(root, FakeClient())
        self.assertFalse(next(r for r in rows if r["number"] == 1)["class"]["routine"])

    def test_unreadable_contract_registry_fails_closed(self):
        """valet: a contract registry that can't be read (not a 404) makes every PR of the repo not routine"""
        def limited(path):
            raise valet.Refused(f"GET {path}: rate limited (until 2026-12-01T19:00:00Z)")
        self.assertIsNone(valet.contract_paths(limited, "o/r"))
        self.assertIsNone(valet.contract_paths(lambda path: {"content": "%%%not base64"}, "o/r"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        (root / "governance").mkdir()
        (root / "governance" / "valet.json").write_text(json.dumps({"repos": ["o/r"]}))
        client = FakeClient()
        client.contracts = {"content": "%%%not base64"}
        run_line, rows = valet.run(root, client)
        docs = next(r for r in rows if r["number"] == 1)
        self.assertFalse(docs["class"]["routine"])
        self.assertIn("fail closed", docs["class"]["reasons"][0])

    def test_file_list_cut_by_the_page_limit_is_incomplete(self):
        """valet: a file list whose completeness is unknown (pages() said None) counts as incomplete"""
        client = FakeClient()
        base_pages = client.pages

        def pages(path, limit=100, **kw):
            if path.endswith("/files"):
                return [{"filename": "README.md"}], None
            return base_pages(path, limit, **kw)
        client.pages = pages
        f = valet.read_facts(client, "o/r", client.prs[0], CFG, sleep=lambda s: None)
        self.assertFalse(f["files_complete"])


class CopilotRoundOne(unittest.TestCase):
    """Findings from Copilot's review of 36c65f4 on relay-kit #84."""

    def review(self, state, body, at="2026-12-01T11:00:00Z", commit=HEAD, login="eraevous"):
        return {"user": {"login": login}, "state": state, "body": body, "submitted_at": at, "commit_id": commit}

    def test_latest_verdict_per_reviewer(self):
        """valet: a reviewer's later CHANGES REQUESTED on the head cancels their earlier approval; other commits don't count"""
        ok_ = self.review("COMMENTED", "Review: APPROVED\n\nReviewer: claude:research#s2", "2026-12-01T11:00:00Z")
        no_ = self.review("COMMENTED", "Review: REQUEST CHANGES\n\nReviewer: claude:research#s2", "2026-12-01T12:00:00Z")
        self.assertFalse(counted(facts(reviews=[ok_, no_], issue_comments=[])))
        self.assertTrue(counted(facts(reviews=[ok_], issue_comments=[])))
        old = self.review("COMMENTED", "Review: APPROVED\n\nReviewer: claude:research#s2", commit="b" * 40)
        self.assertFalse(counted(facts(reviews=[old], issue_comments=[])))

    def test_latest_codex_state_decides(self):
        """valet: a later Codex state with unresolved findings overrides an earlier clean one for the same head"""
        clean = codex_comment()
        dirty = dict(codex_comment(unresolved=True), created_at="2026-12-01T13:00:00Z")
        ok, missing, _ = valet.readiness({}, facts(issue_comments=[clean, dirty]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("unresolved findings" in m for m in missing))

    def test_markdown_signature_is_canonical(self):
        """valet: 'Reviewer: **claude:relay-kit#wake-1**' is the builder; an incidental mention isn't a signature"""
        own = {"user": {"login": "eraevous"}, "created_at": "2026-12-01T11:00:00Z",
               "body": "APPROVED\n\nReviewer: **claude:relay-kit#wake-1**"}
        self.assertFalse(valet.readiness({}, facts(issue_comments=[own]), CFG)[0])
        mention = {"user": {"login": "eraevous"}, "created_at": "2026-12-01T11:00:00Z",
                   "body": "LGTM, as claude:research#s2 said earlier.\n\nclaude:relay-kit#wake-1"}
        self.assertFalse(valet.readiness({}, facts(issue_comments=[mention]), CFG)[0])

    def test_head_moved_and_partial_evidence_block(self):
        """valet: a head that moved during the read, or review evidence read in part, blocks readiness"""
        self.assertFalse(valet.readiness({}, facts(head_moved=True), CFG)[0])
        ok, missing, _ = valet.readiness({}, facts(partial=["inline comments"]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("read only in part" in m for m in missing))

    def test_txt_is_not_docs(self):
        """valet: requirements.txt is not documentation"""
        self.assertFalse(valet.classify("Bump x", [], ["requirements.txt"])["routine"])

    def test_disarm_and_posted_dedupe(self):
        """valet: live mode disarms auto-merge on a PR that is no longer ready; a dry-run summary doesn't suppress the first live comment"""
        f = facts(auto_merge=True, node_id="PR_x")
        writes, calls = [], []
        prev = {"summary": "x", "action": "would-request-review"}   # a dry-run row: nothing was posted
        done, err, posted = valet.act(lambda *a: writes.append(a), "o/r", 2, {"action": "request-review", "summary": "x"},
                                      f, CFG, prev, lambda q, v: calls.append((q, v)))
        self.assertIn("auto-merge-disabled", done)
        self.assertTrue(any("disablePullRequestAutoMerge" in q for q, _ in calls))
        self.assertEqual("x", posted)
        self.assertTrue(any(w[1] == "repos/o/r/issues/2/comments" for w in writes))

    def test_armed_pr_merge_survives_a_later_dry_run_row(self):
        """valet: a PR armed live and then re-read in dry-run still gets its merged line"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        (root / "governance").mkdir()
        (root / "governance" / "valet.json").write_text(json.dumps({"repos": ["o/r"]}))
        rows = [{"kind": "pr", "repo": "o/r", "number": 9, "action": "auto-merge-enabled", "summary": "routine (docs)"},
                {"kind": "pr", "repo": "o/r", "number": 9, "action": "would-enable-auto-merge", "summary": "routine (docs)"}]
        (root / valet.LEDGER).write_text("".join(json.dumps(r) + "\n" for r in rows))
        valet.run(root, FakeClient())
        lines = [json.loads(x) for x in (root / valet.LEDGER).read_text().splitlines()]
        self.assertEqual(1, sum(x["kind"] == "merged" for x in lines))

    def test_open_pr_list_past_the_limit_is_reported(self):
        """valet: open PRs past the page limit are reported as partial coverage, not silently dropped"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        (root / "governance").mkdir()
        (root / "governance" / "valet.json").write_text(json.dumps({"repos": ["o/r"]}))
        client = FakeClient()
        base_pages = client.pages
        client.pages = lambda path, limit=100, **kw: (base_pages(path, limit, **kw)[0], None) if "/pulls?" in path else base_pages(path, limit, **kw)
        run_line, _ = valet.run(root, client)
        self.assertIn("o/r", run_line.get("partial") or {})


class RoundThree(unittest.TestCase):
    """Findings from Codex's review of f9b6459 and Copilot's later comments on 36c65f4."""

    def test_wrapped_base64_registry(self):
        """valet: the Contents API's newline-wrapped base64 decodes; malformed content still fails closed"""
        import base64
        doc = json.dumps({"contracts": [{"spec": "docs/" + "x" * 80 + ".md"}]}).encode()
        b = base64.b64encode(doc).decode()
        wrapped = "\n".join(b[i:i + 60] for i in range(0, len(b), 60)) + "\n"
        self.assertEqual(["docs/" + "x" * 80 + ".md"], valet.contract_paths(lambda p: {"content": wrapped}, "o/r"))
        self.assertIsNone(valet.contract_paths(lambda p: {"content": "%%%"}, "o/r"))

    def test_untrusted_login_cannot_approve(self):
        """valet: an approval from a login outside owner_logins / trusted_logins doesn't count, whatever actor it claims"""
        c = {"user": {"login": "drive-by"}, "created_at": "2026-12-01T11:00:00Z",
             "body": f"APPROVED {HEAD}\n\nReviewer: claude:research#s2"}
        r = {"user": {"login": "drive-by"}, "state": "APPROVED", "body": "", "submitted_at": "2026-12-01T11:00:00Z", "commit_id": HEAD}
        self.assertFalse(counted(facts(issue_comments=[c], reviews=[r])))
        cfg = dict(CFG, trusted_logins=["drive-by"])
        self.assertTrue(counted(facts(issue_comments=[c], reviews=[]), cfg))


class AlreadyMergeable(unittest.TestCase):
    """Codex P1 on 86dc7ee: GitHub refuses auto-merge on a PR that can merge now (mergeable_state clean)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        (self.root / "governance").mkdir()

    def client(self):
        c = FakeClient()
        base_get = c.get

        def get(path):
            got = base_get(path)
            if path == "repos/o/r/pulls/1":
                got = dict(got, mergeable_state="clean")
            return got
        c.get = get
        return c

    def test_clean_without_direct_merge_goes_to_owner(self):
        """valet: a routine, ready PR that is already mergeable isn't armed; with direct_merge off it goes to the owner"""
        (self.root / "governance" / "valet.json").write_text(json.dumps({"repos": ["o/r"], "mode": "live", "kate_logins": [KATE]}))
        writes = []
        _, rows = valet.run(self.root, self.client(), write=lambda *a: writes.append(a), graphql=lambda q, v: None)
        one = next(r for r in rows if r["number"] == 1)
        self.assertIn("needs Zach's merge", one["summary"])
        self.assertFalse(any("auto_merge" in w[1] or w[1].endswith("/merge") for w in writes), writes)

    def test_clean_with_direct_merge_merges_pinned_to_head(self):
        """valet: with direct_merge on, an already-mergeable routine ready PR is merged pinned to the evaluated head"""
        (self.root / "governance" / "valet.json").write_text(json.dumps({"repos": ["o/r"], "mode": "live", "direct_merge": True, "kate_logins": [KATE]}))
        writes = []
        _, rows = valet.run(self.root, self.client(), write=lambda *a: writes.append(a), graphql=lambda q, v: None)
        self.assertIn(("PUT", "repos/o/r/pulls/1/merge", [("sha", HEAD), ("merge_method", "squash")]), writes)
        self.assertEqual("merged-directly", next(r for r in rows if r["number"] == 1)["action"])


class SecurityRoundOne(unittest.TestCase):
    """Codex security review of 9e9d2f3: a commit date can be backdated, so a comment approval must name the head."""

    def test_comment_approval_must_name_the_head(self):
        """valet: a later LGTM comment that doesn't name the head commit (or names another) approves nothing"""
        plain = {"user": {"login": "eraevous"}, "created_at": "2026-12-01T11:00:00Z", "body": "LGTM"}
        other = dict(plain, body="LGTM bbbbbbb")
        named = dict(plain, body=f"LGTM for {HEAD}")
        self.assertFalse(counted(facts(issue_comments=[plain])))
        self.assertFalse(counted(facts(issue_comments=[other])))
        self.assertTrue(counted(facts(issue_comments=[named])))
        self.assertTrue(valet.names_head(f"approved {HEAD}", HEAD))
        self.assertFalse(valet.names_head("approved aaaaaa", HEAD))
        self.assertFalse(valet.names_head(f"LGTM {HEAD[:7]}", HEAD))   # a short prefix can be mined (security P2 on 2bf563f)


class SecurityRoundTwo(unittest.TestCase):
    """Codex security review of 2bf563f."""

    def test_copilot_on_head_option(self):
        """valet: by default (DEC-221) a Copilot review of an earlier commit plus Codex clean on the head is enough; copilot_on_head requires Copilot on the head"""
        cop = {"user": {"login": "copilot-pull-request-reviewer[bot]"}, "state": "COMMENTED", "body": "ok", "commit_id": "c" * 40}
        self.assertTrue(valet.readiness({}, facts(changed_lines=80, reviews=[cop]), CFG)[0])
        ok, missing, _ = valet.readiness({}, facts(changed_lines=80, reviews=[cop]), dict(CFG, copilot_on_head=True))
        self.assertFalse(ok)
        self.assertTrue(any("Copilot review" in m for m in missing))
        self.assertTrue(valet.readiness({}, facts(changed_lines=80, reviews=[dict(cop, commit_id=HEAD)]),
                                        dict(CFG, copilot_on_head=True))[0])


class CodexPlusKate(unittest.TestCase):
    """Sheet 2026-12-02 reading 5 (HO-RK-20261202-9KCF): Zach, "Codex plus one more", the second "Kate (cross-family)"."""

    def test_both_needed_on_the_exact_head(self):
        """valet: ready needs Codex clean and API Kate clean, both on the full head SHA; either alone isn't enough"""
        self.assertTrue(valet.readiness({}, facts(), CFG)[0])
        ok, missing, _ = valet.readiness({}, facts(issue_comments=[codex_comment()]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("API Kate" in m for m in missing), missing)
        ok, missing, _ = valet.readiness({}, facts(issue_comments=[kate_comment()]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("Codex" in m for m in missing), missing)
        for sha in ("b" * 40, HEAD[:7], HEAD[:39], HEAD + "a"):   # another commit, a prefix, a near miss
            self.assertFalse(valet.readiness({}, facts(issue_comments=[codex_comment(), kate_comment(sha=sha)]), CFG)[0], sha)
        self.assertTrue(valet.readiness({}, facts(issue_comments=[codex_comment(), kate_comment(sha=HEAD.upper())]), CFG)[0])

    def test_kate_verdict_and_newest_state(self):
        """valet: Kate's verdict must be "clean"; her newest state for the head decides"""
        ok, missing, _ = valet.readiness({}, facts(issue_comments=[codex_comment(), kate_comment(verdict="findings")]), CFG)
        self.assertFalse(ok)
        self.assertTrue(any("not clean" in m for m in missing), missing)
        later_dirty = kate_comment(verdict="findings", at="2026-12-01T13:00:00Z")
        self.assertFalse(valet.readiness({}, facts(issue_comments=[codex_comment(), kate_comment(), later_dirty]), CFG)[0])
        later_clean = kate_comment(at="2026-12-01T13:00:00Z")
        self.assertTrue(valet.readiness({}, facts(issue_comments=[codex_comment(), later_dirty, later_clean]), CFG)[0])

    def test_claude_seat_cannot_post_a_kate_review(self):
        """valet: a kate-review-state block counts only from kate_logins, never from an owner or trusted login (the seat Claude sessions post from)"""
        for login in ("eraevous", "drive-by", "chatgpt-codex-connector[bot]"):
            self.assertFalse(valet.readiness({}, facts(issue_comments=[codex_comment(), kate_comment(login=login)]), CFG)[0], login)
        seat = dict(CFG, kate_logins=["eraevous", KATE], trusted_logins=["kairos-runner-eraevous[bot]"])
        self.assertFalse(valet.readiness({}, facts(issue_comments=[codex_comment(), kate_comment(login="eraevous")]), seat)[0])
        runner = dict(CFG, kate_logins=["kairos-runner-eraevous[bot]"], trusted_logins=["kairos-runner-eraevous[bot]"])
        self.assertFalse(valet.readiness({}, facts(issue_comments=[codex_comment(),
                                                    kate_comment(login="kairos-runner-eraevous[bot]")]), runner)[0])

    def test_fails_closed_without_a_kate_login(self):
        """valet: with no kate_logins configured (the default), nothing is ready, and the missing line says why"""
        ok, missing, _ = valet.readiness({}, facts(), dict(valet.DEFAULTS))
        self.assertFalse(ok)
        self.assertTrue(any("kate_logins" in m for m in missing), missing)

    def test_other_approvals_no_longer_suffice(self):
        """valet: a GitHub APPROVED or the owner's LGTM naming the head is noted but doesn't replace Codex plus Kate"""
        owner = {"user": {"login": "eraevous"}, "created_at": "2026-12-01T11:00:00Z", "body": f"LGTM {HEAD}"}
        self.assertFalse(valet.readiness({}, facts(issue_comments=[owner, codex_comment()]), CFG)[0])
        self.assertFalse(valet.readiness({}, facts(issue_comments=[owner, kate_comment()]), CFG)[0])
        self.assertTrue(valet.readiness({}, facts(issue_comments=[owner, codex_comment(), kate_comment()]), CFG)[0])


if __name__ == "__main__":
    unittest.main()
