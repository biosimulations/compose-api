# GitHub commit lookups

Real answers from GitHub's REST API, captured on 2026-12-02 (the first four) and 2026-12-03 (the rest) with `gh api`, for
`tests/environments/test_branch_commits.py` (`compose_api/registry/upstream.py`). Each file is
`{"status": <HTTP status>, "body": <the JSON GitHub answered>}`.

Each body is cut to the fields the code can read, with `--jq`: GitHub's commit and comparison answers also
carry authors, committers, messages, file lists and avatar links, and a test needs none of them. Nothing here
is signed or secret.

| File | Request | Kept |
|---|---|---|
| `repository.json` | `GET /repos/biosimulations/pbsim_common` | `full_name`, `private`, `default_branch` |
| `compare-diverged.json` | `GET /repos/biosimulations/pbsim_common/compare/main...04f5dd23…` | `status`, `ahead_by`, `behind_by`, `total_commits` |
| `compare-on-main.json` | `GET /repos/biosimulations/pbsim_common/compare/main...93ae0b59…`, the head of `chore/version-0.1.3.dev0`, which `main` contains | the same |
| `repository-not-found.json` | `GET /repos/biosimulations/no-such-repo-xyz/commits/04f5dd23…` | all |
| `branch-of-the-commit.json` | `GET /repos/biosimulations/pbsim_common/branches/dependabot%2Fuv%2Fcryptography-48.0.1`: its head is `04f5dd23…` | `name`, `commit.sha` |
| `branch-main.json` | `GET /repos/biosimulations/pbsim_common/branches/main` (head `8479cdd0…`) | the same |
| `branch-not-found.json` | `GET /repos/biosimulations/pbsim_common/branches/no-such-branch-xyz`: 404 | all |
| `compare-identical.json` | `GET /repos/biosimulations/pbsim_common/compare/04f5dd23…...04f5dd23…`, the branch's head with itself | `status`, `ahead_by`, `behind_by`, `total_commits` |
| `compare-behind.json` | `…/compare/04f5dd23…...2161fd49…`, the head with its parent: on the branch, behind its head | the same |
| `compare-other-branch.json` | `…/compare/04f5dd23…...175e52d2…`, the head of `feat/utc-step-options`, which the branch does not hold | the same |
| `compare-manifest-on-main.json` | `…/compare/8479cdd0…...d2ef7ece…`, the commit the manifest pinned pbsim-common at, on `main` | the same |
| `compare-nobody-has.json` | `…/compare/04f5dd23…...eeee…` (40 times `e`): 404, where `/commits/` answers 422 | all |
| `branch-behind-main.json` | `GET /repos/biosimulations/pbsim_common/branches/chore%2Fversion-0.1.3.dev0` (head `93ae0b59…`, which `main` contains) | `name`, `commit.sha` |
| `compare-ahead.json` | `…/compare/93ae0b59…...8479cdd0…`, that branch's head with `main`'s: `ahead`, the shape of a commit made on top of a branch elsewhere (in a fork, or another branch) | `status`, `ahead_by`, `behind_by`, `total_commits` |
| `branch-renamed.json` | `GET /repos/vivarium-collective/process-bigraph/branches/master`: GitHub redirects (301) to `main` and answers with `name: main` | `name`, `commit.sha` |
| `fork-commit-on-the-parent.json` | `GET /repos/vivarium-collective/process-bigraph/commits/79b2ed86…`: a merge commit that only the fork `AryaSingh22/process-bigraph` holds (its branch `debug-check-updates`), which no branch of process-bigraph holds, answered 200 as process-bigraph's own | `sha`, `html_url`, the parents' |
| `fork-parent-branch-main.json` | `GET /repos/vivarium-collective/process-bigraph/branches/main` (head `2756dff6…`) | `name`, `commit.sha` |
| `fork-compare.json` | `GET /repos/vivarium-collective/process-bigraph/compare/2756dff6…...79b2ed86…`: `diverged` | `status`, `ahead_by`, `behind_by`, `total_commits` |

The fork's commit is why `updates: branches` names a branch: that its repository answers for a commit says nothing
about whose it is (docs/plan-entry-updates.md, "Why the branch is asked for").
