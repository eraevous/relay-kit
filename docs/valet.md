# Valet: the merge steward

Valet lands routine pull requests across the Kairos repositories under DEC-20261201-3598, which adopts DEC-221's tiered-merge rules. It's `tools/valet.py` (`relay-kit valet`), standard library only. Run it from a workflow or a lane wake, against the records store:

```bash
relay-kit valet --root RECORDS --report valet-report.md            # mode from governance/valet.json
relay-kit valet --root RECORDS --dry-run                           # dry-run, whatever the config says
relay-kit valet --root RECORDS --clone owner/repo=/path/to/clone   # also merge-simulate ready PRs against each other
```

## What it decides, and how

Fixed rules in code decide everything. No model judges a PR. When a rule can't tell, the PR is treated as **not routine**.

**Routine or not.** This is decided from the changed paths, the title and the labels.

- **Never routine, whatever the size:**
  - purpose files (`*purpose*`);
  - `governance/` and decision or challenge ledgers;
  - `.aec/` records (Valet can't tell from a path whether a record changes a purpose);
  - rulesets;
  - all of `.github/` (workflows and other CI config), plus other CI files;
  - secrets and deploy config;
  - licenses;
  - agent rules (`AGENTS.md`, `CLAUDE.md`, `CHARTER.md`, `CONTRIBUTING.md`, `.claude/`);
  - checks and guards (`*check_*`, `*_check.*`, `*guard*`, `*policy*`, `*drift*`, `*prepublish*`), because a change to a check needs outside review;
  - any title starting `Decision:`.
  - every spec and implementer path that the repository's own `governance/contracts.json` lists, because a contract change needs the outside review its CONTRIBUTING asks for.
    - If that file exists but can't be read, every PR in the repository is not routine (fail closed). Only a 404 means the repository has no contracts file.

  `never_paths` in the config adds patterns but can't remove these.
- **Routine:**
  - every changed path is docs (`*.md`, `docs/`) or tests; or
  - the PR declares its kind: a `fix:`, `test:`, `docs:` or `refactor:` title prefix (a scope is allowed, as in `refactor(cli):`), or a label with one of those names.

  An undeclared code change is not routine. That includes Dependabot bumps, which go in Zach's weekly batch (lane rules §21).

**Ready or not.** A PR is ready when all of these hold:

- CI is green on the head commit, and GitHub reports the PR mergeable.
- Two reviewers that did not build it have each reviewed the **exact head commit** clean (Zach, sheet 2026-12-02 reading 5: "Codex plus one more", the second "Kate (cross-family)"; HO-RK-20261202-9KCF). Both are needed:
  1. **Codex:** its review state for the head commit (the `codex-review-state:v1` block Codex posts), completed with no unresolved finding.
  2. **API Kate** (cross-family, OpenAI): an issue comment on the PR carrying `<!-- kate-review-state:v1 {"commit_sha": "<full head SHA>", "verdict": "clean", "reply": "<where her full reply lives>"} -->`.
     - The SHA must equal the head in full (40 or 64 hex characters). A prefix, another commit or a missing SHA doesn't count. Her newest state for the head decides.
     - The comment counts only when it is posted by a login in `kate_logins`. Owner and trusted logins are removed from that list, because they are the seat Claude sessions post from (DEC-217): a Claude session's review, or its relay of Kate's words, never counts as the second reviewer.
     - `kate_logins` is empty by default, so until an identity that only Kate's route can post from exists, **no PR is ready**. The rule fails closed; it doesn't fall back to another approval.
  - Other approvals are still read and listed in the notes, but no longer make a PR ready on their own: a GitHub `APPROVED` review on the head commit from another login; a review (not dismissed) or comment stating APPROVED or LGTM, posted after the head commit, naming its full SHA and signed with an actor id other than the builder's (the `Author:` line in the PR body; two ids count as the same builder when they share a lane and either one has no session); the owner's own unsigned approval.
  - **Why Kate's record is bound this way, and what is still open:** see "Recording a Kate review" below.
- Above the Copilot threshold, Copilot has reviewed it and every thread Copilot opened is resolved. The threshold is any of:
  - more than `copilot_min_lines` changed lines (default 50);
  - a path under one of `copilot_paths` (default `src/`, `tools/`);
  - a label containing `security`.
- If Copilot found anything, Codex has reviewed the head commit and has no unresolved finding. The head commit contains every fix commit.
- Each reviewer's **latest** verdict on the head commit counts, so a later request for changes cancels an earlier approval. Codex's newest state for the head decides.
- Signatures are read with `tools/comments.py`'s closing-signature parser, so Markdown emphasis and passing mentions don't change who signed.
- Review evidence must be read in full, and the head must not move while Valet reads the PR.
- No review thread from anyone is unresolved.
  - GitHub serves threads only through GraphQL. Valet tries the Claude session's REST proxy (`.../ccr/review_threads`) first, then GraphQL.
  - Threads that can't be read, or more than 100 of them, keep the PR from being ready.
- With `--clone`, a ready PR doesn't conflict with an older ready PR in the same repository. The check is `tools/merge_preflight.py`'s isolated merge simulation.

**Action.**

- **Routine and ready:** Valet enables GitHub auto-merge (squash by default). It uses GraphQL's `enablePullRequestAutoMerge`, and the session proxy (`PUT .../ccr/auto_merge`) only when GraphQL is refused.
  - The mutation pins `expectedHeadOid` to the evaluated commit. The session proxy can't pin it, which leaves a short race on that path only.
- **Armed but no longer ready:** in live mode, Valet disables auto-merge again.
- **Otherwise:**
  - it asks the owner to review the PR, so it shows in his "Waiting for review" list. GitHub already lists PRs the owner opened, so those get no request;
  - it posts one comment line saying what's missing, but only when that line has changed since the last run.

## Config: `governance/valet.json` in the records store

```json
{"mode": "dry-run", "frozen": false}
```

| Key | Default | Meaning |
|---|---|---|
| `mode` | `dry-run` | `dry-run` writes nothing to GitHub; `live` acts. Anything else, or a missing or unreadable file, means dry-run. |
| `frozen` | `false` | **The off switch** (Ground Control, DEC-20261201-EQQ2). When true, Valet reads and writes nothing on GitHub, logs one frozen run line, and exits 0. |
| `repos` | `handoffs/.ledger.json` `repos` | The repositories to steward. |
| `owner_logins` | `["eraevous"]` | Whose review is requested. An unsigned approval from these logins counts. |
| `trusted_logins` | `[]` | Other GitHub logins whose reviews and comments can approve. Valet ignores any other login, whatever actor id it claims, because anyone can comment on a public PR. |
| `copilot_min_lines`, `copilot_paths` | `50`, `["src/", "tools/"]` | The Copilot threshold. |
| `never_paths` | `[]` | Extra never-routine globs. Use a list for all repositories, or `{"*": [...], "owner/name": [...]}` to set them per repository. For example, `kairos/wake/*` in the records repository, or `tests/run_tests.py` in relay-kit, whose test runner carries its guards. |
| `merge_method` | `squash` | The merge method auto-merge uses. |
| `kate_logins` | `[]` | The GitHub logins whose `kate-review-state:v1` blocks count as API Kate's review. Owner and trusted logins are ignored here. Empty means no PR is ready (fails closed). |
| `copilot_on_head` | `false` | With `true`, the Copilot review must be of the head commit itself. The default follows DEC-221: a Copilot review of an earlier commit counts when Codex is clean on the head. |
| `direct_merge` | `false` | GitHub won't arm auto-merge on a PR that can already merge (`mergeable_state` clean). With `true`, Valet merges such a routine, ready PR itself, pinned to the evaluated head (`sha`). With `false`, the PR goes to Zach with a line saying so. |

The DEC-20261201-3598 handoff forbids turning `live` on in any repository before the Valet PR merges.

## Recording a Kate review

What Valet checks is the comment above: a `kate-review-state:v1` block, from a `kate_logins` login, naming the full head SHA, verdict `clean`. What has to be true for that to mean "Kate reviewed this commit":

1. **Kate sees the commit's own diff, fetched by her route, not supplied by a builder.** The route reads `GET repos/<repo>/pulls/<n>` for the head SHA and `GET repos/<repo>/compare/<base>...<head>` for the diff, sends that to the model, and writes the same SHA into the block. A diff pasted into a handoff by the builder doesn't bind: Kate can't tell it matches the head.
2. **Only Kate's route can post from the `kate_logins` identity.** If a Claude session can post as that login, the block proves nothing.

**Today neither holds**, so `kate_logins` stays empty:
- The existing route (`kairos/kate/kate_api.py` and the `kate` workflow in the records repository) answers asks a lane writes into a handoff. The diff it sees is whatever the asker pasted, and its replies land on a branch that lanes, posting as the owner's account, can also write.
- Its token is the records repository's own read-only `GITHUB_TOKEN`. That token can't read the other repositories' diffs or comment on their PRs.

Closing the gap needs a setting change that is Zach's call: an identity for Kate's route (a GitHub App or bot account) that can read PR diffs and comment on the stewarded repositories, held only by that workflow, with the OpenAI key. The handoff output for HO-RK-20261202-9KCF sets out the options.

**Cost:** one API Kate call per PR head that is otherwise ready, counted under the existing Kate budget. Each call is at most 3,200 output tokens plus the diff as input (the Kate route's send limit applies, so a large diff is refused rather than cut). A new push needs a new call, because the review binds to the head.

## Ledger: `governance/valet-ledger.jsonl` (relay-kit/valet@1)

The ledger is append-only. It holds three kinds of line:

- **`pr`:** written when a PR's head, verdict or action changed since its last line. It records the class and reasons, `ready`, `missing`, the approvals found, the one-line `summary`, and the `action`. Actions are `auto-merge-enabled`, `review-requested+commented`, `failed`, or in dry-run `would-…`.
- **`merged`:** written when a PR that Valet armed is later seen merged, or closed unmerged. It carries the `why` from its last `pr` line.
- **`run`:** one per run. It records the mode, frozen, the repositories read and failed, counts, and the API cost.

The daily sheet reads the `merged` lines to list what Valet merged and why.

## What it never does

- Merges by itself (GitHub merges once auto-merge is on and the branch rules pass).
- Force-pushes.
- Edits rulesets or settings.
- Arms auto-merge on anything on the never-merge list.
