#!/usr/bin/env python3
"""Valet: the merge steward (DEC-20261201-3598, adopting DEC-221's tiered-merge rules).

    relay-kit valet --root RECORDS [--repo OWNER/NAME ...] [--report FILE] [--clone OWNER/NAME=PATH ...]

For each open, non-draft pull request in the repositories listed in handoffs/.ledger.json (or given with
--repo), Valet decides two things by fixed rules in this file, never by a model's judgment:

1. **Routine or not** (`classify`), from the changed paths, the title and the labels.
   - Never routine, whatever the size: purpose files, governance/ and decision or challenge ledgers,
     .aec/ records, rulesets, workflows and other CI config (all of .github/), secrets and deploy config,
     licenses, agent rules (AGENTS.md, CLAUDE.md, CHARTER.md, CONTRIBUTING.md, .claude/), and any title
     starting "Decision:". The config can add patterns (`never_paths`); it can't remove these.
   - Routine: every changed path is docs or tests, or the PR declares itself a fix, test, docs or
     refactor (a conventional title prefix such as "fix:" or "refactor(cli):", or a label of that name).
   - When unsure, not routine: undeclared code changes, a file list that couldn't be read in full,
     more files than GitHub lists (3000).
2. **Ready or not** (`readiness`):
   - CI green on the head commit; GitHub reports it mergeable;
   - reviewed clean by two reviewers that did not build it, both on the exact head commit (Zach, sheet
     2026-12-02 reading 5: "Codex plus one more", the second "Kate (cross-family)"):
     1. Codex: its review state for the head commit completed with no unresolved finding;
     2. API Kate: a `kate-review-state:v1` block naming the full head SHA with verdict "clean", posted by a
        login in `kate_logins` that is not an owner or trusted login (those are the shared seat Claude
        sessions post from, so a Claude session's review or relay of one never counts). With no such login
        configured, no PR is ready: the rule fails closed.
     Other approvals (GitHub APPROVED, a signed APPROVED / LGTM naming the head) are listed in the notes but
     no longer make a PR ready on their own;
   - above the Copilot threshold (more than `copilot_min_lines` changed lines, a path under one of
     `copilot_paths` (src/, tools/), or a label containing "security"): a Copilot review exists, it is not
     still pending, and every thread it opened is resolved;
   - when Copilot found anything: Codex has reviewed the head commit (which contains every fix) and its
     review state shows no unresolved finding;
   - no unresolved review thread from anyone.

Then, per PR: routine and ready -> enable GitHub auto-merge (live) or report that it would (dry-run).
Anything else -> ask the owner to review it, so it shows in their "Waiting for review" list, with one
comment line saying what is missing (live; only when that line changed), or report that it would.

**Modes** (governance/valet.json, one line each):
- `"mode": "dry-run"` (the default, and what a missing or unreadable config means): reads GitHub, writes
  nothing to GitHub, appends to the ledger with `would-` actions.
- `"mode": "live"`: performs the actions. DEC-20261201-3598's handoff forbids turning this on in any repo
  before the Valet PR merges.
- `"frozen": true`: the single off switch (Ground Control, DEC-20261201-EQQ2). Valet reads nothing and
  writes nothing to GitHub, appends one `run` line saying it was frozen, and exits 0.

**Ledger**: governance/valet-ledger.jsonl, append-only, schema relay-kit/valet@1. One `pr` line per PR
whose verdict or action changed since its last line, one `merged` line when a PR Valet armed is seen
merged, and one `run` line per run. The daily sheet reads it for "what Valet merged and why".

Never: merges itself, force-pushes, edits rulesets or settings, touches a PR on the never-merge list
other than to request review. Standard library only. Exit 0 ok, 1 refused (bad config, unreadable root),
3 when a repository couldn't be read or a live action failed (both also in the ledger).
"""
import argparse
import datetime as dt
import fnmatch
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time

SCHEMA = "relay-kit/valet@1"
CONFIG = "governance/valet.json"
LEDGER = "governance/valet-ledger.jsonl"
HERE = pathlib.Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


PRS = _load("relaykit_prs_for_valet", "prs.py")
GH = PRS.GH
Refused = PRS.Refused
refused = PRS.refused
now_iso = PRS.now_iso

# ---------------- classification (paths, title, labels only) ----------------
# Each entry: (glob, reason). Matched against the full path and, for patterns without '/', the basename.
NEVER_PATHS = (
    ("*purpose*", "purpose file"),
    ("governance/*", "governance/"),
    ("*decision*", "decision record"),
    ("*challenges*.jsonl", "challenge ledger"),
    (".aec/*", ".aec record (may change purposes)"),
    ("*ruleset*", "ruleset"),
    (".github/*", "workflow or CI config (.github/)"),
    (".gitlab-ci.yml", "CI config"), (".circleci/*", "CI config"), ("Jenkinsfile", "CI config"),
    (".pre-commit-config.yaml", "CI config"), ("*.github/workflows/*", "workflow"),
    (".env", "secrets"), (".env.*", "secrets"), ("*.env", "secrets"), ("*secret*", "secrets"),
    ("*credential*", "secrets"), ("*.pem", "secrets"), ("*.key", "secrets"),
    ("deploy/*", "deploy config"), ("infra/*", "deploy config"), ("*.tf", "deploy config"),
    ("*.tfvars", "deploy config"), ("Dockerfile", "deploy config"), ("docker-compose*", "deploy config"),
    ("Procfile", "deploy config"), ("fly.toml", "deploy config"), ("vercel.json", "deploy config"),
    ("netlify.toml", "deploy config"), ("serverless.yml", "deploy config"), ("cdk.json", "deploy config"),
    ("LICENSE*", "license"), ("LICENCE*", "license"), ("COPYING*", "license"), ("NOTICE*", "license"),
    ("CLA*", "license"),
    ("*check_*", "check or guard"), ("*_check.*", "check or guard"), ("*guard*", "check or guard"),
    ("*policy*", "check or guard"), ("*drift*", "check or guard"), ("*prepublish*", "check or guard"),
    ("AGENTS.md", "agent rules"), ("CLAUDE.md", "agent rules"), ("CHARTER.md", "agent rules"),
    ("CONTRIBUTING.md", "agent rules"), (".claude/*", "agent rules"),
)
DOC_PATHS = ("*.md", "*.rst", "docs/*", "doc/*")   # not *.txt: requirements.txt and constraints.txt are dependencies
TEST_PATHS = ("tests/*", "test/*", "*/tests/*", "*/test/*", "test_*.py", "*_test.py", "*_test.go",
              "*.test.js", "*.test.ts", "*.spec.js", "*.spec.ts", "*.cjs.test")
KINDS = {"fix": "fix", "bugfix": "fix", "bug": "fix", "hotfix": "fix", "test": "test", "tests": "test",
         "docs": "docs", "doc": "docs", "documentation": "docs", "refactor": "refactor"}
TITLE_KIND = re.compile(r"^\s*([A-Za-z]+)(?:\([^)]*\))?!?\s*:")
MAX_FILES = 3000   # GitHub lists at most 3000 files of a pull request


def match(path, pattern):
    if fnmatch.fnmatchcase(path, pattern):
        return True
    if "/" not in pattern.rstrip("*") and fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], pattern):
        return True
    # a directory pattern ("governance/*") also matches that directory anywhere below the root? No:
    # top-level only, except the explicit "*/" forms. Nested repos are rare and a nested governance/
    # still matches "*decision*" or "*purpose*" for its ledgers.
    return False


def declared_kind(title, labels):
    m = TITLE_KIND.match(title or "")
    if m and m.group(1).lower() in KINDS:
        return KINDS[m.group(1).lower()], f"title prefix '{m.group(1)}:'"
    for lb in labels:
        if lb.lower() in KINDS:
            return KINDS[lb.lower()], f"label '{lb}'"
    return None, None


def classify(title, labels, files, files_complete=True, extra_never=(), contracts=()):
    """{"routine": bool, "kind": str|None, "reasons": [...]} from paths, title and labels alone."""
    reasons = []
    if (title or "").strip().lower().startswith("decision:"):
        reasons.append("title starts with 'Decision:'")
    for path in files:
        for pattern, why in (tuple(NEVER_PATHS) + tuple((p, "config never_paths") for p in extra_never)
                             + tuple((p, "contract spec or implementer (governance/contracts.json)") for p in contracts)):
            if match(path, pattern):
                reasons.append(f"{why}: {path}")
                break
    if not files_complete:
        reasons.append("changed files could not be read in full")
    if not files:
        reasons.append("no changed files listed")
    if reasons:
        return {"routine": False, "kind": None, "reasons": reasons[:12] + ([f"... {len(reasons) - 12} more"] if len(reasons) > 12 else [])}
    docs = all(any(match(p, g) for g in DOC_PATHS) for p in files)
    tests = all(any(match(p, g) for g in DOC_PATHS + TEST_PATHS) for p in files)
    if docs:
        return {"routine": True, "kind": "docs", "reasons": ["every changed path is documentation"]}
    if tests:
        return {"routine": True, "kind": "test", "reasons": ["every changed path is tests or documentation"]}
    kind, how = declared_kind(title, labels)
    if kind:
        return {"routine": True, "kind": kind, "reasons": [f"declared {kind} by {how}"]}
    return {"routine": False, "kind": None,
            "reasons": ["code change with no declared kind (fix:, test:, docs:, refactor: title prefix or label)"]}


# ---------------- readiness ----------------
COPILOT = ("copilot-pull-request-reviewer", "copilot")       # compared through bot()
CODEX = ("chatgpt-codex-connector",)
CODEX_STATE = re.compile(r"<!--\s*codex-review-state:v1\s*(\{.*?\})\s*-->", re.S)
KATE_STATE = re.compile(r"<!--\s*kate-review-state:v1\s*(\{.*?\})\s*-->", re.S)
APPROVE_WORDS = ("APPROVED", "APPROVE", "LGTM")


def actor_parts(actor):
    """'claude:relay-kit#wake-1' -> ('claude:relay-kit', 'wake-1'); no session -> (lane, None)."""
    lane, _, session = (actor or "").strip().partition("#")
    return lane.lower(), (session or None)


def bot(login):
    """'copilot-pull-request-reviewer[bot]' and GraphQL's 'copilot-pull-request-reviewer' read the same."""
    return (login or "").lower().removesuffix("[bot]")


COMMENTS = _load("relaykit_comments_for_valet", "comments.py")
LABELLED = COMMENTS.LABELLED


def signed_by(body):
    """The canonical actor id a review or comment is signed with: tools/comments.py's closing signature, else a
    'Reviewer: <actor>' line anywhere (Markdown emphasis stripped). Incidental mentions don't count."""
    sig = COMMENTS.signature(body)
    if sig:
        return sig
    for ln in (body or "").replace("\r\n", "\n").split("\n"):
        m = LABELLED.match(ln.strip())
        if m:
            return m.group(1)
    return None


SHA_WORD = re.compile(r"\b[0-9a-f]{40}\b|\b[0-9a-f]{64}\b")


def names_head(body, head):
    """Whether a comment names the head commit in full (40 or 64 hex characters). A short prefix can be
    matched by a mined commit, so it doesn't count."""
    head = (head or "").lower()
    return bool(head) and head in SHA_WORD.findall((body or "").lower())


def same_builder(reviewer, builder):
    """A reviewer is the builder when the actor ids match, or the lanes match and either lacks a session
    (when unsure, the same)."""
    if not reviewer or not builder:
        return False
    rl, rs = actor_parts(reviewer)
    bl, bs = actor_parts(builder)
    if rl != bl:
        return False
    return rs is None or bs is None or rs == bs


def codex_states(comments):
    """Codex review-state blocks in issue comments: [{commit_sha, has_unresolved_findings, status, at}]."""
    out = []
    for c in comments:
        if bot((c.get("user") or {}).get("login")) not in CODEX:
            continue
        for m in CODEX_STATE.finditer(c.get("body") or ""):
            try:
                st = (json.loads(m.group(1)) or {}).get("code_review") or {}
            except ValueError:
                continue
            if isinstance(st, dict):
                out.append(dict(st, at=c.get("created_at") or c.get("updated_at")))
    return out


def kate_logins(cfg):
    """The logins whose kate-review-state blocks count: `kate_logins` minus owner and trusted logins. Those are
    the seat Claude sessions post from (DEC-217), so a block from them could be a Claude session's relay."""
    seat = {x.lower() for x in (cfg.get("owner_logins") or []) + (cfg.get("trusted_logins") or [])}
    listed = cfg.get("kate_logins")
    listed = listed if isinstance(listed, list) else []   # a bare string is a mistake, not a list of letters
    return {bot(x) for x in listed if isinstance(x, str) and x.strip()} - {bot(x) for x in seat}


def kate_states(comments, cfg):
    """API Kate's review-state blocks in issue comments from a Kate login: [{commit_sha, verdict, at, ...}]."""
    logins, out = kate_logins(cfg), []
    for c in comments:
        if bot((c.get("user") or {}).get("login")) not in logins:
            continue
        for m in KATE_STATE.finditer(c.get("body") or ""):
            try:
                st = json.loads(m.group(1))
            except ValueError:
                continue
            if isinstance(st, dict):
                out.append(dict(st, at=c.get("created_at") or c.get("updated_at")))
    return out


def readiness(pr, facts, cfg):
    """(ready: bool, missing: [str], notes: [str]). `facts` holds what was read for this PR:
    ci {state, failing}, mergeable (bool|None), files, changed_lines, labels, reviews (raw GitHub reviews),
    issue_comments (raw), threads (review_threads with first author), requested (logins), head_sha,
    head_at (commit date), builder (actor id or None)."""
    missing, notes = [], []
    head = facts["head_sha"]
    ci = facts["ci"]
    if ci.get("state") != "success":
        missing.append("CI not green" + (f" ({', '.join(ci.get('failing') or [])})" if ci.get("failing") else f" ({ci.get('state')})"))
    if facts.get("mergeable") is not True:
        missing.append("not mergeable" + (" (GitHub still computing)" if facts.get("mergeable") is None else " (conflicts with base)"))
    for c in facts.get("collisions") or []:
        missing.append(c)
    if facts.get("partial"):
        missing.append("review evidence read only in part (" + ", ".join(facts["partial"]) + ")")
    if facts.get("head_moved"):
        missing.append("head moved while Valet read the PR; evaluated on the next run")
    # independent approval: each reviewer's latest verdict on the head commit counts, nothing earlier
    builder = facts.get("builder")
    owner_logins = {x.lower() for x in cfg.get("owner_logins") or []}
    author_login = (facts.get("author") or "").lower()
    head_at = facts.get("head_at") or ""
    trusted = owner_logins | {x.lower() for x in cfg.get("trusted_logins") or []}
    approvals, latest = [], {}
    for r in facts["reviews"]:   # GitHub reviews: on the head commit, submitted, not dismissed, by a trusted login
        login = ((r.get("user") or {}).get("login") or "")
        if login.lower() not in trusted:   # anyone can comment on a public PR and claim an actor id
            continue
        if bot(login) in CODEX or bot(login) in COPILOT or r.get("commit_id") != head \
                or r.get("state") in (None, "PENDING", "DISMISSED"):
            continue
        body = r.get("body") or ""
        signer = signed_by(body)
        stated = PRS.stated_verdict(body)
        verdict = r.get("state") if r.get("state") in ("APPROVED", "CHANGES_REQUESTED") else stated
        key = signer or f"login:{login.lower()}"
        at = r.get("submitted_at") or ""
        if verdict and (key not in latest or at >= latest[key][0]):
            latest[key] = (at, verdict, signer, login, "review")
    for c in facts["issue_comments"]:   # comments: after the head commit only
        login = ((c.get("user") or {}).get("login") or "")
        at = c.get("created_at") or ""
        if login.lower() not in trusted or not head_at or at < head_at:
            continue
        verdict = PRS.stated_verdict(c.get("body"))
        if not verdict:
            continue
        if verdict in APPROVE_WORDS and not names_head(c.get("body"), head):
            # a commit date can be backdated, so a comment approves only the commit it names in full
            notes.append(f"{login}'s {verdict} comment not counted: it doesn't name the full head commit {head}")
            continue
        signer = signed_by(c.get("body"))
        key = signer or f"login:{login.lower()}"
        if key not in latest or at >= latest[key][0]:
            latest[key] = (at, verdict, signer, login, "comment")
    for key, (at, verdict, signer, login, kind) in sorted(latest.items()):
        if verdict not in APPROVE_WORDS:
            continue
        if signer:
            if builder and not same_builder(signer, builder):
                approvals.append(f"{verdict} by {signer}")
            elif not builder:
                notes.append(f"{signer}'s {verdict} not counted: the PR body names no Author:, so the builder is unknown")
        elif login.lower() in owner_logins:
            approvals.append(f"{verdict} by the owner ({login})")
        elif kind == "review" and login.lower() != author_login and verdict == "APPROVED":
            approvals.append(f"GitHub approval by {login}")
    codex = sorted((s_ for s_ in codex_states(facts["issue_comments"]) if s_.get("commit_sha") == head),
                   key=lambda s_: str(s_.get("at") or ""))
    codex_latest = codex[-1] if codex else None   # the newest state for the head decides; an older one can't
    codex_clean = bool(codex_latest and codex_latest.get("status") == "completed"
                       and codex_latest.get("has_unresolved_findings") is False)
    # both reviewers on the exact head (sheet 2026-12-02 reading 5): Codex, then API Kate (cross-family)
    if not codex_clean:
        missing.append("no clean Codex review of the head commit")
    kate = sorted((k for k in kate_states(facts["issue_comments"], cfg)
                   if isinstance(k.get("commit_sha"), str) and k["commit_sha"].lower() == (head or "").lower()
                   and SHA_WORD.fullmatch(k["commit_sha"].lower())),
                  key=lambda k: str(k.get("at") or ""))
    kate_clean = bool(kate and kate[-1].get("verdict") == "clean")   # her newest state for the head decides
    if kate_clean:
        notes.append("API Kate review of the head commit: clean")
    elif not kate_logins(cfg):
        missing.append("no clean API Kate review of the head commit (no Kate reviewer login configured: kate_logins)")
    elif kate:
        missing.append(f"API Kate's review of the head commit is not clean ({kate[-1].get('verdict')!r})")
    else:
        missing.append("no clean API Kate review of the head commit")
    if approvals:
        notes.append("other approvals (not sufficient alone): " + "; ".join(sorted(set(approvals))))
    if codex_clean:
        notes.append("Codex review of the head commit, no unresolved findings")
    # Copilot threshold and findings
    lines = facts.get("changed_lines") or 0
    paths = facts.get("files") or []
    why = []
    if lines > int(cfg.get("copilot_min_lines", 50)):
        why.append(f"{lines} changed lines")
    under = sorted({p for p in paths for d in cfg.get("copilot_paths") or [] if p.startswith(d)})
    if under:
        why.append(f"changes under {', '.join(sorted({d for d in cfg.get('copilot_paths') or [] for p in under if p.startswith(d)}))}")
    if any("security" in lb.lower() for lb in facts.get("labels") or []):
        why.append("security label")
    threads = facts["threads"]
    if threads is None:
        missing.append("review threads could not be read")
        threads = []
    copilot_reviews = [r for r in facts["reviews"] if bot((r.get("user") or {}).get("login")) in COPILOT]
    if cfg.get("copilot_on_head") is True:   # stricter than DEC-221: Copilot must have seen the head itself
        copilot_reviews = [r for r in copilot_reviews if r.get("commit_id") == head]
    copilot_pending = any(bot(x) in COPILOT for x in facts.get("requested") or [])
    copilot_threads = [t for t in threads if bot(t.get("first_author")) in COPILOT]
    if why:
        notes.append("Copilot required: " + ", ".join(why))
        if not copilot_reviews:
            missing.append("Copilot review " + ("requested, not yet posted" if copilot_pending else "not requested") + f" ({', '.join(why)})")
        elif copilot_pending:
            missing.append("Copilot review re-requested, not yet posted")
    open_copilot = [t for t in copilot_threads if not t.get("resolved")]
    if open_copilot:
        missing.append(f"{len(open_copilot)} Copilot finding(s) unresolved")
    if copilot_threads or any((r.get("body") or "").strip() and "changes recommended" in (r.get("body") or "").lower() for r in copilot_reviews):
        if not codex_clean:
            missing.append("Copilot fixes not re-reviewed by Codex on the head commit with no unresolved finding")
    open_other = [t for t in threads if not t.get("resolved") and t not in open_copilot]
    if open_other:
        who = sorted({t.get("first_author") or "?" for t in open_other})
        missing.append(f"{len(open_other)} unresolved review thread(s) ({', '.join(who)})")
    if codex_latest and codex_latest.get("has_unresolved_findings") and not codex_clean:
        missing.append("Codex reports unresolved findings on the head commit")
    return (not missing), missing, notes


# ---------------- reading GitHub ----------------
THREADS_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
                 "pullRequest(number:$number){reviewThreads(first:100){totalCount nodes{isResolved isOutdated "
                 "comments(first:1){nodes{author{login}}}}}}}}")


def read_threads(get, graphql, repo, n, by_id):
    """Review threads with their resolved flag and first author, or None when they can't be read.
    GitHub serves threads through GraphQL only (PullRequest.reviewThreads); a Claude cloud session proxies
    them at REST .../pulls/<n>/ccr/review_threads and blocks GraphQL, so that path is tried first."""
    try:
        got = get(f"repos/{repo}/pulls/{n}/ccr/review_threads")
        if isinstance(got, list):
            return [dict(t, first_author=by_id.get((t.get("comment_ids") or [None])[0]))
                    for t in got if isinstance(t, dict)]
    except Exception as x:
        if not refused(x):
            raise
    try:
        owner, name = repo.split("/", 1)
        data = graphql(THREADS_QUERY, {"owner": owner, "name": name, "number": n})
        conn = data["data"]["repository"]["pullRequest"]["reviewThreads"]
        if conn.get("totalCount", 0) > len(conn.get("nodes") or []):
            return None    # more than 100 threads: not all read, so not known to be resolved
        out = []
        for t in conn.get("nodes") or []:
            first = ((t.get("comments") or {}).get("nodes") or [{}])[0] or {}
            out.append({"resolved": bool(t.get("isResolved")), "outdated": bool(t.get("isOutdated")),
                        "first_author": ((first.get("author") or {}).get("login"))})
        return out
    except Exception as x:
        if not refused(x) and not isinstance(x, (KeyError, TypeError, ValueError, IndexError)):
            raise
        return None


def gh_graphql(query, variables, token=None):
    """One GraphQL call through the gh CLI. Raises Refused on failure."""
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        cmd += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                       env=gh_env(token))
    if p.returncode:
        raise Refused(f"graphql: {(p.stderr or p.stdout).strip()[:200]}")
    try:
        data = json.loads(p.stdout)
    except ValueError:
        raise Refused("graphql: response isn't JSON")
    if data.get("errors"):
        raise Refused(f"graphql: {str(data['errors'])[:200]}")
    return data


def read_facts(client, repo, pr, cfg, sleep=None, graphql=None):
    sleep = sleep or time.sleep
    get, pages = client.get, client.pages
    n, head = pr["number"], (pr.get("head") or {}).get("sha")
    full = get(f"repos/{repo}/pulls/{n}") or {}
    for attempt in range(1, 4):   # GitHub computes mergeable lazily: the first read often says null
        if full.get("mergeable") is not None:
            break
        sleep(2 * attempt)
        full = get(f"repos/{repo}/pulls/{n}?valet_retry={attempt}") or full
    files, more = pages(f"repos/{repo}/pulls/{n}/files", limit=MAX_FILES)
    names = [f.get("filename") for f in files if isinstance(f, dict) and f.get("filename")]
    # a rename moves both paths: the old one counts too
    names += [f.get("previous_filename") for f in files if isinstance(f, dict) and f.get("previous_filename")]
    partial = []
    reviews, more_r = pages(f"repos/{repo}/pulls/{n}/reviews", limit=1000)
    comments, more_c = pages(f"repos/{repo}/issues/{n}/comments", limit=1000)
    inline, more_i = pages(f"repos/{repo}/pulls/{n}/comments", limit=1000)
    for what, more_ in (("reviews", more_r), ("comments", more_c), ("inline comments", more_i)):
        if more_ is not False:
            partial.append(what)
    by_id = {c.get("id"): ((c.get("user") or {}).get("login") or "") for c in inline if isinstance(c, dict)}
    threads = read_threads(get, graphql or gh_graphql, repo, n, by_id)
    commit = get(f"repos/{repo}/commits/{head}") or {}
    head_at = (((commit.get("commit") or {}).get("committer") or {}).get("date")) or ""
    body = PRS.parse_body(pr.get("body"))
    builder = None
    if body.get("author") and (m := PRS.ACTOR.search(body["author"])):
        builder = m.group(1)
    return {"head_sha": head, "head_at": head_at, "ci": PRS.ci_state(get, repo, head),
            "mergeable": full.get("mergeable"), "files": sorted(set(names)),
            "files_complete": more is False and len(names) < MAX_FILES,   # None: the page limit hit, so unknown
            "changed_lines": int(full.get("additions") or 0) + int(full.get("deletions") or 0),
            "labels": [lb.get("name") for lb in pr.get("labels") or [] if isinstance(lb, dict) and lb.get("name")],
            "reviews": [r for r in reviews if isinstance(r, dict)],
            "issue_comments": [c for c in comments if isinstance(c, dict)], "threads": threads,
            "requested": [u.get("login") for u in pr.get("requested_reviewers") or [] if isinstance(u, dict)],
            "author": (pr.get("user") or {}).get("login"), "builder": builder,
            "auto_merge": bool(full.get("auto_merge")), "node_id": full.get("node_id") or pr.get("node_id"),
            "partial": partial, "merge_state": (full.get("mergeable_state") or "").lower(),
            "head_moved": bool(((full.get("head") or {}).get("sha")) and (full.get("head") or {}).get("sha") != head)}


def collisions(clone, base_ref, ready):
    """Merge-simulate ready PRs of one repository against each other with tools/merge_preflight.py.
    `ready` is [(number, head_sha)] oldest first; a PR that conflicts with an older ready one waits for it.
    Returns {number: [reason]}. The clone must already hold the heads (fetched by the caller)."""
    pf = _load("relaykit_preflight_for_valet", "merge_preflight.py")
    out = {}
    for i, (n, sha) in enumerate(ready):
        for m, other in ready[:i]:
            state, _ = pf.merge_sim(pathlib.Path(clone), other, sha)
            if state == "conflict":
                out.setdefault(n, []).append(f"conflicts with ready #{m}; waits for it to land")
            elif state == "error":
                out.setdefault(n, []).append(f"merge simulation with #{m} failed")
    return out


def fetch_heads(clone, prs):
    """git fetch pull/<n>/head for each (n, sha) and check the evaluated commit is now present.
    Returns the numbers whose exact evaluated commit is available; the simulation then uses that SHA."""
    got = []
    for n, sha in prs:
        p = subprocess.run(["git", "-C", str(clone), "fetch", "-q", "origin", f"+pull/{n}/head:refs/valet/{n}"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        c = subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{sha}^{{commit}}"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if p.returncode == 0 and c.returncode == 0:
            got.append(n)
    return got


# ---------------- writing GitHub (live mode only) ----------------
def gh_env(token=None):
    """The environment for gh: with a token, gh uses that token, not whatever account is signed in."""
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
        env.pop("GITHUB_TOKEN", None)
    return env


def gh_writer(method, path, fields, token=None):
    """One REST write through the gh CLI. Raises Refused on failure."""
    cmd = ["gh", "api", "-X", method, path]
    for k, v in fields:
        cmd += ["-f", f"{k}={v}"]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                       env=gh_env(token))
    if p.returncode:
        raise Refused(f"{method} {path}: {(p.stderr or p.stdout).strip()[:200]}")
    return p.stdout


FOOTER = "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"


AUTO_MERGE = ("mutation($id:ID!,$method:PullRequestMergeMethod!,$head:GitObjectID!){enablePullRequestAutoMerge("
              "input:{pullRequestId:$id,mergeMethod:$method,expectedHeadOid:$head}){pullRequest{number}}}")
NO_AUTO_MERGE = ("mutation($id:ID!){disablePullRequestAutoMerge(input:{pullRequestId:$id}){pullRequest{number}}}")


def disable_auto_merge(write, graphql, repo, n, node_id):
    """Disarm: a PR Valet armed that is no longer routine and ready must not merge on GitHub's rules alone."""
    try:
        if not node_id:
            raise Refused("no node id for the GraphQL mutation")
        graphql(NO_AUTO_MERGE, {"id": node_id})
    except Exception as x:
        if not refused(x):
            raise
        write("DELETE", f"repos/{repo}/pulls/{n}/ccr/auto_merge", [])


def enable_auto_merge(write, graphql, repo, n, node_id, method, head=None):
    """GitHub enables auto-merge through GraphQL (enablePullRequestAutoMerge). A Claude cloud session blocks
    GraphQL and proxies it at REST PUT .../pulls/<n>/ccr/auto_merge, which is tried when GraphQL refuses."""
    if not head:   # never arm without pinning the commit that was evaluated
        raise Refused("no evaluated head commit: auto-merge not enabled")
    try:
        if not node_id:
            raise Refused("no node id for the GraphQL mutation")
        graphql(AUTO_MERGE, {"id": node_id, "method": method.upper(), "head": head})
    except Exception as x:
        if not refused(x):
            raise
        write("PUT", f"repos/{repo}/pulls/{n}/ccr/auto_merge", [("merge_method", method.lower())])


def act(write, repo, n, verdict, facts, cfg, prev, graphql=None):
    """Perform one PR's action in live mode. Returns (action, error)."""
    try:
        if verdict["action"] == "merge-directly":
            # GitHub refuses auto-merge on a PR that can merge now (mergeable_state clean). Only with
            # direct_merge: true does Valet merge it itself, pinned to the evaluated head with `sha`.
            if not facts.get("head_sha"):
                raise Refused("no evaluated head commit: not merged")
            write("PUT", f"repos/{repo}/pulls/{n}/merge",
                  [("sha", facts["head_sha"]), ("merge_method", cfg.get("merge_method", "squash").lower())])
            return "merged-directly", None, None
        if verdict["action"] == "enable-auto-merge":
            if not facts.get("auto_merge"):
                enable_auto_merge(write, graphql or gh_graphql, repo, n, facts.get("node_id"),
                                  cfg.get("merge_method", "squash"), facts.get("head_sha"))
            return "auto-merge-enabled", None, None
        owner = cfg.get("owner_logins", ["eraevous"])[0]
        did = []
        if facts.get("auto_merge"):
            disable_auto_merge(write, graphql or gh_graphql, repo, n, facts.get("node_id"))
            did.append("auto-merge-disabled")
        if (facts.get("author") or "").lower() not in {x.lower() for x in cfg.get("owner_logins") or []} \
                and owner not in (facts.get("requested") or []):
            write("POST", f"repos/{repo}/pulls/{n}/requested_reviewers", [("reviewers[]", owner)])
            did.append("review-requested")
        line = verdict["summary"]
        if not prev or prev.get("posted") != line:   # only a comment that was actually posted suppresses a repeat
            write("POST", f"repos/{repo}/issues/{n}/comments", [("body", f"Valet (DEC-20261201-3598): {line}{FOOTER}")])
            did.append("commented")
            return "+".join(did), None, line
        return "+".join(did) or "none", None, None
    except Exception as x:
        if not refused(x):
            raise
        return "failed", str(x)[:300], None


# ---------------- config, ledger, run ----------------
DEFAULTS = {"mode": "dry-run", "frozen": False, "repos": None, "owner_logins": ["eraevous"], "trusted_logins": [],
            "copilot_min_lines": 50, "copilot_paths": ["src/", "tools/"], "never_paths": [],
            "merge_method": "squash", "direct_merge": False,
            "copilot_on_head": False, "kate_logins": []}


def load_config(root):
    path = pathlib.Path(root) / CONFIG
    cfg = dict(DEFAULTS)
    if not path.exists():
        return cfg, "no config: dry-run"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as x:
        return cfg, f"config unreadable ({str(x)[:80]}): dry-run"
    if not isinstance(raw, dict):
        return cfg, "config isn't an object: dry-run"
    cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
    if cfg["mode"] not in ("dry-run", "live"):
        return dict(DEFAULTS, frozen=bool(raw.get("frozen"))), f"unknown mode {cfg['mode']!r}: dry-run"
    cfg["frozen"] = cfg["frozen"] is True or cfg["frozen"] == "true"
    return cfg, None


def last_by_pr(path):
    out = {}
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            try:
                x = json.loads(ln)
            except ValueError:
                continue
            if isinstance(x, dict) and x.get("kind") in ("pr", "merged"):
                out[(x.get("repo"), x.get("number"))] = x
    return out


def armed_by_pr(path):
    """PRs whose last arming (auto-merge-enabled, live) has no later merged line or disarm: {key: that pr line}.
    Kept apart from the latest line, so a later dry-run row can't hide an armed PR's merge."""
    out = {}
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            try:
                x = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(x, dict):
                continue
            key = (x.get("repo"), x.get("number"))
            if x.get("kind") == "pr" and x.get("action") in ("auto-merge-enabled", "merged-directly"):
                out[key] = x
            elif x.get("kind") == "merged" or (x.get("kind") == "pr" and "auto-merge-disabled" in str(x.get("action"))):
                out.pop(key, None)
    return out


def append(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        f.seek(0, os.SEEK_END)
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        for x in lines:
            f.write(json.dumps(x, ensure_ascii=False, sort_keys=True) + "\n")


def contract_paths(get, repo):
    """Spec and implementer paths of the repository's governance/contracts.json, if it has one: a change to a
    contract needs the outside review its CONTRIBUTING asks for, so those paths are never routine.
    Returns None when the registry exists or may exist but can't be read: the caller then treats every PR
    of the repository as not routine (fail closed). Only a 404 means "no registry"."""
    import base64
    try:
        got = get(f"repos/{repo}/contents/governance/contracts.json")
    except Exception as x:
        if not refused(x):
            raise
        return [] if "HTTP 404" in str(x) else None
    try:
        raw = re.sub(r"\s+", "", (got or {}).get("content") or "")   # the Contents API wraps base64 at 60 columns
        data = json.loads(base64.b64decode(raw, validate=True).decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, AttributeError):
        return None
    out = []
    for c in (data.get("contracts") if isinstance(data, dict) else None) or []:
        if isinstance(c, dict):
            out += [p for p in [c.get("spec")] + list(c.get("implementers") or []) if isinstance(p, str) and p]
    return sorted(set(out))


def run(root, client, repos=None, write=None, clones=None, ts=None, mode=None, graphql=None):
    """One pass. Returns (run_line, pr_rows) where pr_rows has one verdict per open PR read."""
    root = pathlib.Path(root)
    if not (root / "governance").is_dir():
        raise Refused(f"{root} has no governance/ folder; is it a records store?")
    ledger = root / LEDGER
    if ledger.is_symlink() or (root / "governance").is_symlink():
        raise Refused("governance/ or the Valet ledger is a symlink; refusing to append through it")
    cfg, cfg_note = load_config(root)
    if mode:   # --mode on the command line can only make a run safer
        cfg["mode"] = "dry-run" if mode == "dry-run" else cfg["mode"]
    ts = ts or now_iso()
    live = cfg["mode"] == "live" and not cfg["frozen"]
    run_line = {"schema": SCHEMA, "kind": "run", "ts": ts, "mode": cfg["mode"], "frozen": cfg["frozen"],
                "config_note": cfg_note, "repos": [], "failed": {}, "counts": {}}
    if cfg["frozen"]:
        run_line["note"] = "frozen (governance/valet.json): nothing read, nothing written to GitHub"
        append(ledger, [run_line])
        return run_line, []
    repos = PRS.repos_of(root, repos or cfg.get("repos"))
    run_line["repos"] = repos
    last = last_by_pr(ledger)
    armed = armed_by_pr(ledger)
    rows, lines = [], []
    for repo in repos:
        try:
            prs, more = client.pages(f"repos/{repo}/pulls?state=open&sort=created&direction=asc", limit=1000)
            if more is not False:
                run_line.setdefault("partial", {})[repo] = f"read the oldest {len(prs)} open PRs; more may be open"
            # PRs Valet armed earlier and no longer open: record the merge (or that it closed unmerged)
            open_numbers = {p.get("number") for p in prs if isinstance(p, dict)}
            for (r_, n_), prev in sorted(armed.items(), key=lambda kv: str(kv[0][1])):
                if r_ != repo or n_ in open_numbers:
                    continue
                one = client.get(f"repos/{repo}/pulls/{n_}") or {}
                if one.get("merged_at"):
                    lines.append({"schema": SCHEMA, "kind": "merged", "ts": ts, "repo": repo, "number": n_,
                                  "title": one.get("title"), "url": one.get("html_url"), "merged_at": one.get("merged_at"),
                                  "merge_sha": one.get("merge_commit_sha"), "why": prev.get("summary"),
                                  "class": prev.get("class"), "approvals": prev.get("notes")})
                elif one.get("state") == "closed":
                    lines.append({"schema": SCHEMA, "kind": "merged", "ts": ts, "repo": repo, "number": n_,
                                  "title": one.get("title"), "url": one.get("html_url"), "merged_at": None,
                                  "why": "closed without merging after Valet armed auto-merge"})
            found = []
            contracts = contract_paths(client.get, repo)
            never = list(cfg.get("never_paths") or []) if isinstance(cfg.get("never_paths"), list) else []
            if isinstance(cfg.get("never_paths"), dict):   # {"*": [...], "owner/name": [...]}
                never = list(cfg["never_paths"].get("*") or []) + list(cfg["never_paths"].get(repo) or [])
            for pr in prs:
                if not isinstance(pr, dict) or pr.get("draft"):
                    continue
                facts = read_facts(client, repo, pr, cfg, graphql=graphql)
                cls = classify(pr.get("title"), facts["labels"], facts["files"], facts["files_complete"],
                               never, contracts or [])
                if contracts is None:
                    cls = {"routine": False, "kind": None,
                           "reasons": ["governance/contracts.json could not be read (fail closed)"] + cls["reasons"][:2]}
                found.append((pr, facts, cls))
            ready_routine = []
            for pr, facts, cls in found:
                ok, _, _ = readiness(pr, facts, cfg)
                if ok and cls["routine"]:
                    ready_routine.append((pr["number"], facts["head_sha"]))
            clash = {}
            if clones and repo in clones and len(ready_routine) > 1:
                fetched = fetch_heads(clones[repo], ready_routine)
                clash = {n: ["head not fetched for the merge simulation"] for n, _ in ready_routine if n not in fetched}
                for n, more_ in collisions(clones[repo], None, [(n, sha) for n, sha in ready_routine if n in fetched]).items():
                    clash.setdefault(n, []).extend(more_)
            for pr, facts, cls in found:
                n = pr["number"]
                facts["collisions"] = clash.get(n, [])
                ready, missing, notes = readiness(pr, facts, cfg)
                if cls["routine"] and ready and facts.get("merge_state") == "clean" and cfg.get("direct_merge") is True:
                    action, summary = "merge-directly", f"routine ({cls['kind']}) and ready, already mergeable: merged directly"
                elif cls["routine"] and ready and facts.get("merge_state") == "clean":
                    action = "request-review"
                    summary = (f"routine ({cls['kind']}) and ready, but GitHub won't arm auto-merge on a PR that can merge "
                               "now, and direct_merge is off: needs Zach's merge")
                elif cls["routine"] and ready:
                    action, summary = "enable-auto-merge", f"routine ({cls['kind']}) and ready: auto-merge"
                elif not cls["routine"]:
                    action = "request-review"
                    summary = "not routine (" + "; ".join(cls["reasons"][:3]) + ")" + \
                              (f"; also missing: {'; '.join(missing[:3])}" if missing else "") + ": needs Zach"
                else:
                    action = "request-review"
                    summary = f"routine ({cls['kind']}) but missing: " + "; ".join(missing[:4])
                verdict = {"action": action, "summary": summary}
                prev = last.get((repo, n))
                done, error, posted = (None, None, None)
                if live:
                    done, error, posted = act(write or gh_writer, repo, n, verdict, facts, cfg, prev, graphql)
                row = {"schema": SCHEMA, "kind": "pr", "ts": ts, "repo": repo, "number": n,
                       "title": pr.get("title"), "url": pr.get("html_url"), "head_sha": facts["head_sha"],
                       "class": {"routine": cls["routine"], "kind": cls["kind"], "reasons": cls["reasons"]},
                       "ready": ready, "missing": missing, "notes": notes, "summary": summary,
                       "mode": cfg["mode"], "action": done if live else "would-" + action}
                if error:
                    row["error"] = error
                if posted or (prev or {}).get("posted"):
                    row["posted"] = posted or prev.get("posted")
                rows.append(row)
                keep = ("head_sha", "summary", "action", "mode")
                if not prev or prev.get("kind") != "pr" or any(prev.get(k) != row.get(k) for k in keep):
                    lines.append(row)
            run_line["repos"] = repos
        except Exception as x:
            if not refused(x):
                raise
            run_line["failed"][repo] = str(x)[:300]
    c = run_line["counts"]
    for r in rows:
        c[r["action"]] = c.get(r["action"], 0) + 1
    c["prs"] = len(rows)
    stats = dict(getattr(client, "stats", {}) or {})
    run_line["client"] = {k: stats.get(k) for k in ("requests", "rate_limit_remaining", "first_at", "last_at") if k in stats}
    append(ledger, lines + [run_line])
    return run_line, rows


def report(run_line, rows, private=()):
    """Markdown report of one run. Repositories in `private` are counted, not listed by title."""
    out = [f"# Valet {run_line['mode']} report, {run_line['ts']}", "",
           f"Mode: **{run_line['mode']}**{' (frozen)' if run_line['frozen'] else ''}. "
           f"Repositories read: {len(run_line['repos']) - len(run_line['failed'])} of {len(run_line['repos'])}. "
           f"Open, non-draft PRs: {len(rows)}.", ""]
    if run_line.get("config_note"):
        out += [f"Config: {run_line['config_note']}", ""]
    if run_line["failed"]:
        out += ["## Not read", ""] + [f"- {r}: {e}" for r, e in sorted(run_line["failed"].items()) if r not in private]
        n_private = sum(r in private for r in run_line["failed"])
        out += ([f"- {n_private} private repositor{'y' if n_private == 1 else 'ies'}"] if n_private else []) + [""]
    part = {r: e for r, e in (run_line.get("partial") or {}).items() if r not in private}
    if part:
        out += ["## Read in part", ""] + [f"- {r}: {e}" for r, e in sorted(part.items())] + [""]
    out += ["## Would auto-merge" if run_line["mode"] != "live" else "## Auto-merge enabled", ""]
    merge = [r for r in rows if r["action"] in ("would-enable-auto-merge", "auto-merge-enabled", "would-merge-directly", "merged-directly")]
    hidden = 0
    for r in merge:
        if r["repo"] in private:
            hidden += 1
            continue
        out.append(f"- {r['repo']}#{r['number']} {r['title']}: {r['summary']}. {'; '.join(r['notes'])}")
    if not merge:
        out.append("- none")
    out += ["", "## Would ask Zach to review" if run_line["mode"] != "live" else "## Asked Zach to review", ""]
    for r in rows:
        if r in merge:
            continue
        if r["repo"] in private:
            hidden += 1
            continue
        out.append(f"- {r['repo']}#{r['number']} {r['title']}: {r['summary']}")
    if hidden:
        out += ["", f"{hidden} PR(s) in private repositories are counted above but not listed here."]
    by_repo = {}
    for r in rows:   # private repositories are summed into one row, unnamed
        k = by_repo.setdefault("private repositories" if r["repo"] in private else r["repo"], [0, 0, 0])
        k[0] += 1
        k[1] += r["class"]["routine"]
        k[2] += r["action"] in ("would-enable-auto-merge", "auto-merge-enabled", "would-merge-directly", "merged-directly")
    out += ["", "| Repository | Open PRs | Routine | Would merge |", "|---|---|---|---|"]
    out += [f"| {repo} | {a} | {b} | {c} |" for repo, (a, b, c) in sorted(by_repo.items())]
    return "\n".join(out) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", required=True, type=pathlib.Path, help="the records store (governance/ holds the config and ledger)")
    p.add_argument("--repo", action="append", default=[], help="OWNER/NAME; default: valet.json repos, else handoffs/.ledger.json")
    p.add_argument("--dry-run", action="store_true", help="force dry-run whatever the config says")
    p.add_argument("--report", type=pathlib.Path, help="write a Markdown report of this run here")
    p.add_argument("--private", action="append", default=[], help="OWNER/NAME whose PR titles the report counts but doesn't list")
    p.add_argument("--clone", action="append", default=[], metavar="OWNER/NAME=PATH",
                   help="a local clone, to merge-simulate ready PRs against each other (tools/merge_preflight.py)")
    p.add_argument("--via", choices=("gh", "token"), default="gh")
    p.add_argument("--token-env", default="GITHUB_TOKEN")
    a = p.parse_args(argv)
    clones = {}
    for item in a.clone:
        repo, sep, path = item.partition("=")
        if not sep:
            print("valet: --clone must be OWNER/NAME=PATH", file=sys.stderr)
            return 1
        clones[repo] = path
    if a.via == "token":
        token = os.environ.get(a.token_env) or os.environ.get("GH_TOKEN")
        if not token:
            print(f"valet: no token in ${a.token_env}", file=sys.stderr)
            return 1
        client = GH.Client(GH.token_transport(token))
        write = lambda method, path, fields: gh_writer(method, path, fields, token)   # the same credential writes
        graphql = lambda query, variables: gh_graphql(query, variables, token)
    else:
        client = GH.Client(GH.gh_transport())
        write, graphql = gh_writer, gh_graphql
    try:
        run_line, rows = run(a.root, client, a.repo or None, write=write, clones=clones,
                             mode="dry-run" if a.dry_run else None, graphql=graphql)
    except Exception as x:
        if not refused(x):
            raise
        print(f"valet: {x}", file=sys.stderr)
        return 1
    text = report(run_line, rows, set(a.private))
    if a.report:
        a.report.parent.mkdir(parents=True, exist_ok=True)
        a.report.write_text(text, encoding="utf-8")
    print(text)
    failed_acts = sum(r.get("action") == "failed" for r in rows)
    if run_line["failed"] or failed_acts:   # recorded in the ledger, and visible to a scheduler
        print(f"valet: {len(run_line['failed'])} repositor(ies) not read, {failed_acts} action(s) failed", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
