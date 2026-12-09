"""scripts/create_builder_repository.sh (docs/plan-builder-versions.md, "Private entries"): every builder repository is
made from one deterministic commit of assets/builder, so one approved workflow SHA covers the public builder
repository and each access role's private one. Run for real, offline: --sha makes the commit, and --dry-run prints the
GitHub calls, with their bodies, instead of making them."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "create_builder_repository.sh"
AUDIENCE = "https://compose.example.org"
#: the builder commit of assets/builder as it is: change it with build.yml, in the same PR, and have it approved
#: (BUILDER_WORKFLOW_SHAS) before a builder repository is made from it
BUILDER_COMMIT = "7e4859787ea9fce60a8d64fd17935cbc3c3b33e1"


def _run(*args: str, script: Path = SCRIPT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 the repository's own script, with arguments from test constants
        [str(script), *args], capture_output=True, text=True, check=False, env=env
    )


def _git(repository: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 git, with arguments from test constants
        ["git", "-C", str(repository), *args],  # noqa: S607 the PATH's git, as the script runs it
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def test_the_builder_commit_is_the_one_approved_for_assets_builder() -> None:
    """Falsified if build.yml changes without its commit here (and so its approval) changing with it."""
    made = _run("--sha")
    assert made.returncode == 0, made.stderr
    assert made.stdout == f"{BUILDER_COMMIT}\n"


def test_no_setting_of_whoever_runs_it_changes_the_commit(tmp_path: Path) -> None:
    """Falsified if the caller's git settings (encoding, object format, ignores, templates, identity, signing) or a
    repository their environment points at change the commit, or if the script commits into that repository. (Of
    these, only the encoding and the object format change what `commit-tree` makes, and the script pins both.)"""
    hostile = tmp_path / "gitconfig"
    (tmp_path / "ignored").write_text("*.yml\n.github/\n")
    (tmp_path / "template" / "hooks").mkdir(parents=True)
    hostile.write_text(
        "[user]\n name = someone\n email = someone@example.org\n"
        "[commit]\n gpgsign = true\n"
        "[i18n]\n commitEncoding = ISO-8859-1\n"
        "[init]\n defaultObjectFormat = sha256\n"
        f" templateDir = {tmp_path / 'template'}\n"
        f"[core]\n excludesFile = {tmp_path / 'ignored'}\n autocrlf = true\n"
    )
    other = tmp_path / "other"
    _git(tmp_path, "init", "-q", str(other))
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(hostile), "GIT_DIR": str(other / ".git")}
    made = _run("--sha", env=env)
    assert made.returncode == 0, made.stderr
    assert made.stdout == f"{BUILDER_COMMIT}\n"
    assert _git(other, "rev-list", "--all") == ""  # nothing was committed where the caller's GIT_DIR pointed


def test_a_changed_workflow_is_another_commit_and_an_uncommitted_change_is_refused(tmp_path: Path) -> None:
    """Falsified if the commit were of anything but assets/builder as committed: the same files committed elsewhere
    make the same commit, whatever lies untracked beside them; a changed build.yml another; a change not yet committed
    none."""
    copy = tmp_path / "compose-api"
    (copy / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, copy / "scripts")
    shutil.copytree(ROOT / "assets" / "builder", copy / "assets" / "builder")
    _git(copy, "init", "-q")
    _git(copy, "add", "-A")
    _git(copy, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "copy")
    script = copy / "scripts" / SCRIPT.name
    (copy / "assets" / "builder" / ".DS_Store").write_text("left by an editor, never committed")
    assert _run("--sha", script=script).stdout == f"{BUILDER_COMMIT}\n"
    workflow = copy / "assets" / "builder" / ".github" / "workflows" / "build.yml"
    workflow.write_text(workflow.read_text() + "# changed\n")
    refused = _run("--sha", script=script)
    assert refused.returncode != 0 and "commit it first" in refused.stderr
    _git(copy, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-am", "changed")
    changed = _run("--sha", script=script)
    assert changed.returncode == 0 and changed.stdout not in ("", f"{BUILDER_COMMIT}\n")


def _bodies(out: str) -> list[dict[str, object]]:
    """The JSON bodies a dry run prints after the calls they go with."""
    bodies, current = [], ""
    for line in out.splitlines():
        if current or line.startswith("{"):
            current += line
            try:
                bodies.append(json.loads(current))
                current = ""
            except json.JSONDecodeError:
                continue
    return bodies


@pytest.mark.parametrize(("role", "visibility"), [("repo-v2ecoli", "--private"), (None, "--public")])
def test_a_dry_run_makes_the_repository_its_settings_say_and_prints_what_to_give_compose_api(
    role: str | None, visibility: str
) -> None:
    args = ["--dry-run", "--audience", AUDIENCE, *(["--role", role] if role else []), "lab/compose-builder-x"]
    done = _run(*args)
    assert done.returncode == 0, done.stderr
    out = done.stdout
    assert f"gh repo create lab/compose-builder-x {visibility}" in out
    # pushed with gh's own credentials, the commit itself, not whatever a branch holds
    assert "credential.helper=!gh auth git-credential -c http.extraHeader= push --no-verify" in out
    assert f"https://github.com/lab/compose-builder-x.git {BUILDER_COMMIT}:refs/heads/main" in out
    assert f"gh variable set COMPOSE_API_URL --repo lab/compose-builder-x --body {AUDIENCE}" in out
    environment, policy, ruleset = _bodies(out)
    assert environment == {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
    assert policy == {"name": "main", "type": "branch"}
    assert ruleset["conditions"] == {"ref_name": {"include": ["refs/heads/main"], "exclude": []}}
    assert ruleset["rules"] == [{"type": "non_fast_forward"}, {"type": "deletion"}]
    assert ruleset["enforcement"] == "active" and "bypass_actors" not in ruleset
    assert f"BUILDER_WORKFLOW_SHAS: include {BUILDER_COMMIT}" in out
    if role:
        assert f'{{"role": "{role}", "repository": "lab/compose-builder-x",' in out
    else:
        assert "BUILDER_REPOSITORY=lab/compose-builder-x" in out
        assert "make its package ghcr.io/lab/compose-builder-x public" in out


@pytest.mark.parametrize(
    "args",
    [
        ["--dry-run", "--audience", AUDIENCE],  # no repository
        ["--dry-run", "--audience", AUDIENCE, "no-owner"],
        ["--dry-run", "--audience", "http://compose.example.org", "lab/x"],  # not https
        ["--dry-run", "lab/x"],  # no audience
        ["--dry-run", "lab/x", "--audience"],  # no value
        ["--dry-run", "--audience", AUDIENCE, "--role", "a role", "lab/x"],
        ["--dry-run", "--audience", AUDIENCE, "lab/x", "lab/y"],
        ["--force", "lab/x"],
    ],
)
def test_what_it_cannot_make_a_repository_of_is_refused_saying_why(args: list[str]) -> None:
    refused = _run(*args)
    assert refused.returncode != 0
    assert refused.stderr.startswith("create_builder_repository: ")
    assert "gh repo create" not in refused.stdout


#: GitHub's answers, as `gh` prints them (on stdout, also for an error), and the calls it was asked, logged
_FAKE_GH = r"""#!/usr/bin/env bash
state=$FAKE_STATE
args="$*"
echo "gh $args" >> "$state/calls"
answer() { printf '%s\n' "$1"; exit "${2:-0}"; }
missing='{"message":"Not Found","status":"404"}'
case $args in
    "api -i user") printf 'HTTP/2.0 200 OK\r\nX-Oauth-Scopes: %s\r\n\r\n{}\n' "$(cat "$state/scopes")" ;;
    "api orgs/lab --jq"*) answer "$(cat "$state/plan")" ;;
    "repo create"*) touch "$state/created" ;;
    "api repos/lab/x/commits/main --jq .sha")
        [ -f "$state/pushed" ] && answer "$(cat "$state/pushed")"
        answer '{"message":"Git Repository is empty.","status":"409"}' 1 ;;
    "api repos/lab/x/commits/"*" --jq"*) answer "$(cat "$state/made")" ;;
    "api repos/lab/x --jq .private") answer "$(cat "$state/private")" ;;
    "api repos/lab/x --jq"*) answer "905300 77300" ;;
    "api repos/lab/x") [ -f "$state/created" ] && answer "{}"; answer "$missing" 1 ;;
    *"--method PUT repos/lab/x/environments/publish"*) cat > /dev/null ;;
    "api repos/lab/x/environments/publish/deployment-branch-policies --jq"*) answer "$(cat "$state/policies")" ;;
    *"--method POST repos/lab/x/environments/publish/deployment-branch-policies"*)
        cat > /dev/null; echo "branch:main" > "$state/policies" ;;
    "api repos/lab/x/rulesets?includes_parents=false --jq"*) answer "$(cat "$state/ruleset")" ;;
    "api repos/lab/x/rulesets/41 --jq"*) answer "$(cat "$state/enforces")" ;;
    *"--method POST repos/lab/x/rulesets"*) cat > /dev/null; echo 41 > "$state/ruleset" ;;
    "variable set"*) ;;
    *) echo "unexpected gh $args" >&2; exit 2 ;;
esac
"""

#: git, but a push is recorded instead of sent
_FAKE_GIT = r"""#!/usr/bin/env bash
for arg in "$@"; do
    if [ "$arg" = push ]; then
        echo "git $*" >> "$FAKE_STATE/calls"
        last=${!#}
        echo "${last%%:*}" > "$FAKE_STATE/pushed"
        exit 0
    fi
done
exec REAL_GIT "$@"
"""


def _github(tmp_path: Path, **state: str) -> tuple[dict[str, str], Path]:
    """A PATH with the fake gh and git, and the state they answer from (what GitHub has before the run)."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    real_git = shutil.which("git")
    assert real_git
    for name, text in (("gh", _FAKE_GH), ("git", _FAKE_GIT.replace("REAL_GIT", real_git))):
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)
    held = tmp_path / "state"
    held.mkdir()
    defaults = {"scopes": "repo, workflow", "plan": "team", "private": "true", "policies": "", "ruleset": ""}
    defaults["enforces"] = "active branch deletion,non_fast_forward refs/heads/main"
    for key, value in {**defaults, **state}.items():
        (held / key).write_text(value)
    env = {**os.environ, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "FAKE_STATE": str(held)}
    return env, held


def _make(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run("--audience", AUDIENCE, "--role", "repo-v2ecoli", "lab/x", env=env)


def test_a_new_repository_gets_the_builder_commit_and_its_settings_once(tmp_path: Path) -> None:
    """Falsified if the commit is not pushed to a new, empty repository (GitHub answers its main with a 409, printed
    on stdout), if it is pushed with the caller's headers or hooks, or if a second run makes anything twice."""
    env, held = _github(tmp_path)
    made = _make(env)
    assert made.returncode == 0, made.stderr
    calls = (held / "calls").read_text().splitlines()
    pushes = [c for c in calls if c.startswith("git ")]
    assert len(pushes) == 1
    assert "-c http.extraHeader= push --no-verify" in pushes[0]
    assert pushes[0].endswith(f"https://github.com/lab/x.git {BUILDER_COMMIT}:refs/heads/main")
    assert sum(c.startswith("gh repo create lab/x --private") for c in calls) == 1
    assert "905300" in made.stdout and f"BUILDER_WORKFLOW_SHAS: include {BUILDER_COMMIT}" in made.stdout

    (held / "calls").write_text("")
    again = _make(env)
    assert again.returncode == 0, again.stderr
    rerun = (held / "calls").read_text().splitlines()
    made_again = [c for c in rerun if c.startswith(("git ", "gh repo create")) or "--method POST" in c]
    assert made_again == []  # already there: finished, never made twice


@pytest.mark.parametrize(
    ("state", "refusal"),
    [
        ({"created": "", "private": "false"}, "is there already, but public"),
        ({"created": "", "pushed": "0" * 40}, f"not the builder commit {BUILDER_COMMIT}"),
        ({"policies": "branch:main tag:v*"}, "deploys from branch:main tag:v*"),
        (
            {"ruleset": "41", "enforces": "disabled branch deletion,non_fast_forward refs/heads/main"},
            "enforces disabled",
        ),
        ({"scopes": "repo, read:org"}, "lacks the workflow scope"),
    ],
    ids=["public", "another commit", "a tag policy", "a disabled ruleset", "no workflow scope"],
)
def test_what_a_builder_repository_must_not_be_is_refused(tmp_path: Path, state: dict[str, str], refusal: str) -> None:
    env, _ = _github(tmp_path, **state)
    refused = _make(env)
    assert refused.returncode != 0
    assert refusal in refused.stderr


def test_on_github_free_a_private_repository_is_made_without_what_free_cannot_give_it(tmp_path: Path) -> None:
    """Falsified if the script stops on GitHub Free, where a private repository has no environments or rulesets
    (compose-api does not rely on them), does so without saying, or leaves out what Free does give: the builder
    commit and the variable."""
    env, held = _github(tmp_path, plan="free")
    made = _make(env)
    assert made.returncode == 0, made.stderr
    assert "lab is on GitHub Free" in made.stderr
    calls = (held / "calls").read_text()
    assert f"{BUILDER_COMMIT}:refs/heads/main" in calls
    assert "gh variable set COMPOSE_API_URL" in calls
    assert "environments" not in calls and "rulesets" not in calls


#: how GitHub describes a commit this script made (`--replace` reads its parents, author, date and committer)
_ORGANIZATION = "53012665+biosimulations@users.noreply.github.com"
_MADE_HERE = f"0 {_ORGANIZATION} 2026-01-01T00:00:00Z {_ORGANIZATION}"


def test_replace_moves_main_from_an_earlier_builder_commit_to_this_one(tmp_path: Path) -> None:
    """Falsified if, once assets/builder changed, --replace does not move main from the builder commit there to this
    one, or does so without a lease on the main it read (a push made meanwhile would be lost), or without saying which
    commit to approve."""
    earlier = "89a655ff48000034cd22fced6fcfbd50f42d2506"
    env, held = _github(tmp_path, created="", pushed=earlier, made=_MADE_HERE)
    replaced = _run("--replace", "--audience", AUDIENCE, "--role", "repo-v2ecoli", "lab/x", env=env)
    assert replaced.returncode == 0, replaced.stderr
    pushes = [c for c in (held / "calls").read_text().splitlines() if c.startswith("git ")]
    assert len(pushes) == 1
    assert (
        f"--force-with-lease=refs/heads/main:{earlier} https://github.com/lab/x.git {BUILDER_COMMIT}:refs/heads/main"
        in (pushes[0])
    )
    assert f"approve {BUILDER_COMMIT}, and take {earlier} out" in replaced.stdout


@pytest.mark.parametrize(
    "made",
    [
        f"1 {_ORGANIZATION} 2026-01-01T00:00:00Z {_ORGANIZATION}",
        "0 someone@example.com 2026-01-01T00:00:00Z someone@example.com",
        f"0 {_ORGANIZATION} 2026-06-01T00:00:00Z {_ORGANIZATION}",
        '{"message":"Not Found","status":"404"}',
    ],
    ids=["has a parent", "another author", "another date", "not described"],
)
def test_replace_never_moves_main_from_a_commit_this_script_did_not_make(tmp_path: Path, made: str) -> None:
    """Falsified if --replace force-pushes over a main that is not an earlier builder commit (someone's own work)."""
    env, held = _github(tmp_path, created="", pushed="0" * 40, made=made)
    refused = _run("--replace", "--audience", AUDIENCE, "--role", "repo-v2ecoli", "lab/x", env=env)
    assert refused.returncode != 0
    assert "which this script did not make" in refused.stderr
    assert not [c for c in (held / "calls").read_text().splitlines() if c.startswith("git ")]
