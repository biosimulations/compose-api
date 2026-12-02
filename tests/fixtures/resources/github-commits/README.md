# GitHub commit lookups

Real answers from GitHub's REST API, captured on 2026-12-02 with `gh api`, for
`tests/environments/test_branch_commits.py` (`compose_api/registry/upstream.py`). Each file is
`{"status": <HTTP status>, "body": <the JSON GitHub answered>}`.

Each body is cut to the fields the code can read, with `--jq`: GitHub's commit and comparison answers also
carry authors, committers, messages, file lists and avatar links, and a test needs none of them. Nothing here
is signed or secret.

| File | Request | Kept |
|---|---|---|
| `repository.json` | `GET /repos/biosimulations/pbsim_common` | `full_name`, `private`, `default_branch` |
| `commit-on-a-branch.json` | `GET /repos/biosimulations/pbsim_common/commits/04f5dd23…`, the head of the branch `dependabot/uv/cryptography-48.0.1`, which is not on `main` | `sha`, `url`, `html_url`, the parents' |
| `compare-diverged.json` | `GET /repos/biosimulations/pbsim_common/compare/main...04f5dd23…` | `status`, `ahead_by`, `behind_by`, `total_commits` |
| `compare-on-main.json` | `GET /repos/biosimulations/pbsim_common/compare/main...93ae0b59…`, the head of `chore/version-0.1.3.dev0`, which `main` contains | the same |
| `commit-not-found.json` | `GET /repos/biosimulations/pbsim_common/commits/eeee…` (40 times `e`): GitHub answers 422, not 404, for a full commit no one has | all |
| `repository-not-found.json` | `GET /repos/biosimulations/no-such-repo-xyz/commits/04f5dd23…` | all |
