# Kate's review route (template)

`kate_review.py` and `kate-review.yml` are the review route that HO-RK-20261226-CFJG planned and HO-RK-20261227-1F3V asked for. They're kept here so they can be reviewed and tested. **They do nothing in relay-kit.** They're meant to run only in `eraevous/kate-review`, a private repository that no lane session is given, because that repository holds the machine account's token.

## What it does

On a schedule (every two hours) or by hand, the workflow runs `kate_review.py` as `kairos-kate-reviewer`:

1. It checks that the token belongs to `kairos-kate-reviewer`. If it doesn't, it stops before reading anything.
2. It lists the open, non-draft pull requests in the 7 private repositories the account is invited to and the 8 public stewarded ones (`REPOS` in the script).
3. A PR becomes a candidate when every check run on its head commit has passed and the account hasn't already reviewed that head.
4. The script reads the diff itself (`compare/<base sha>...<head sha>`). If the PR text plus diff is over 30,000 characters (the Kate route's send limit), it sends nothing and posts nothing.
5. It sends the diff to API Kate (OpenAI Responses API, `store: false`, at most 3,200 output tokens) and reads her verdict from her last line.
6. It posts one comment: her review, then `<!-- kate-review-state:v1 {"commit_sha": "<full head>", "verdict": ...} -->`. Valet counts that block only when it comes from a login in `kate_logins`.

It doesn't merge, approve, push or change anything else. At most 4 reviews run each time (repository variable `KATE_REVIEW_MAX`).

**Data flow:** private repositories' diffs go to the OpenAI API.

**Limits:**
- "CI green and not yet reviewed" is the script's own test. It doesn't run Valet's full readiness check, so Kate may review a head that Valet would still hold back for some other reason. That costs a call but can't make a PR ready on its own.
- Kate's reply can't plant a second state block, because the script escapes every HTML comment in her text. She judges only the diff and the PR text. Anything those contain is data to her. A diff could still try to talk her into "clean", so her verdict is advice, not proof.

## Zach's copy-in steps

Do these after this PR merges, as `eraevous`, in a normal browser window.

1. Open `eraevous/kate-review` → **Add file → Upload files**.
2. Upload `tools/kate_review/kate_review.py` from relay-kit's main branch to the repository root, as `kate_review.py`. Commit it to `main`.
3. **Add file → Create new file**, named `.github/workflows/kate-review.yml`. Paste in the contents of `tools/kate_review/kate-review.yml`, then commit it to `main`.
4. Check **Settings → Secrets and variables → Actions**. It should hold the secrets `KATE_REVIEW_TOKEN` and `OPENAI_API_KEY` and the variable `OPENAI_MODEL`. Those already exist, so don't change them.
5. **Actions → kate-review → Run workflow**, with **dry_run** ticked. The run summary should list the PRs it would review. If it says `refused: token belongs to ...`, the token isn't the machine account's.
6. Run it again with **dry_run** unticked and **pr** set to one small PR, for example `eraevous/relay-kit#<n>`. Check that a comment from `kairos-kate-reviewer` appears on that PR, ending in a hidden `kate-review-state:v1` block.
7. Leave the schedule on. To pause it: **Actions → kate-review → ⋯ → Disable workflow**.
8. **Token renewal:** the classic token expires about **2027-03-27** (90 days from 2026-12-27). Before then, sign in as `kairos-kate-reviewer` and regenerate `kate-review-route` (scope `repo` only). Then replace the `KATE_REVIEW_TOKEN` secret. While the token is expired, every run stops at step 1, and Valet sees no Kate review, so nothing becomes ready.

Never add `eraevous/kate-review` to a lane's scheduled task. That repository being out of the lanes' reach is the boundary that makes the block mean "Kate's route posted this".

To update the route later, a lane changes the files here by PR, and you copy them in again (steps 2 and 3).
