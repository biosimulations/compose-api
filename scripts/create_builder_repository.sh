#!/usr/bin/env bash
# Make a builder repository (docs/plan-builder-versions.md, "The builder repository and its workflow" and "Private
# entries"): the public one, or an access role's private one, in its entries' organization. Each holds one commit:
# assets/builder as this repository's HEAD has it, committed with git's plumbing by a fixed author and committer, at a
# fixed date, with a fixed message, no parent, and none of the caller's git settings. So every builder repository made
# from the same build.yml has the same commit, and one approved SHA (BUILDER_WORKFLOW_SHAS) covers them all.
#
# The repository gets, besides that commit on main:
# - the repository variable COMPOSE_API_URL (the service's BUILDER_AUDIENCE);
# - an environment named "publish" whose deployment branches are main alone;
# - a ruleset on main refusing force pushes and deletion.
# compose-api does not rely on the environment or the ruleset (it checks the run's repository, workflow file at main,
# approved commit and dispatch, docs/plan-builder-versions.md, B5); they keep a run that should not publish from doing
# so. A private repository has environments and rulesets only on a paid GitHub plan (Pro, Team or Enterprise): on
# GitHub Free, --role makes the repository without them and says so, and main is then kept by who may write to the
# repository (its organization's owners alone, by default). An organization owner then installs the builder App on the
# repository (the App's settings, "Only select repositories"). Each step checks what is there first, so a run stopped
# halfway is finished by running it again.
#
# Once assets/builder changes, --replace moves a repository's main from the builder commit it has to the new one: only
# from a commit this script made (no parent, its fixed author and date), and only from the main it read (a force push
# with a lease on it). A ruleset refusing force pushes refuses it, as it should, until an owner lifts it. The new commit
# is then approved in BUILDER_WORKFLOW_SHAS, and the old one taken out once no run of it is awaited.
#
# Needs gh signed in with the `workflow` scope (it pushes a workflow file), and git 2.28 or later.
#
# Usage:
#   scripts/create_builder_repository.sh --sha                   # the commit any builder repository is made from
#   scripts/create_builder_repository.sh [--dry-run] [--replace] --audience <compose-api URL> [--role <role>] <owner/name>
#
# With --role the repository is private, and the printed entry is one of BUILDER_ROLE_REPOSITORIES; without, it is
# public, and the printed settings are BUILDER_REPOSITORY's. --dry-run prints each GitHub call (with its body) instead
# of making it, and asks GitHub nothing.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
MESSAGE="The builder workflow, as compose-api ships it (assets/builder)"
WHO="compose-api"
EMAIL="53012665+biosimulations@users.noreply.github.com" # the biosimulations organization's own, by its id
WHEN="2026-01-01T00:00:00Z"

fail() {
    echo "create_builder_repository: $*" >&2
    exit 1
}

# git, with none of the caller's settings or repository variables: only this repository's own.
plain_git() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_OBJECT_DIRECTORY -u GIT_ALTERNATE_OBJECT_DIRECTORIES \
        -u GIT_CONFIG_PARAMETERS -u GIT_CONFIG_COUNT GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git -C "$ROOT" "$@"
}

# The commit every builder repository is made from: assets/builder's tree at HEAD, committed as above.
builder_commit() {
    local tree
    tree=$(plain_git rev-parse --verify --quiet "HEAD:assets/builder") || fail "HEAD has no assets/builder"
    plain_git diff --quiet HEAD -- assets/builder ||
        fail "assets/builder differs from HEAD: commit it first, so the approved commit is one anyone can make again"
    GIT_AUTHOR_NAME=$WHO GIT_AUTHOR_EMAIL=$EMAIL GIT_AUTHOR_DATE=$WHEN \
        GIT_COMMITTER_NAME=$WHO GIT_COMMITTER_EMAIL=$EMAIL GIT_COMMITTER_DATE=$WHEN \
        plain_git -c i18n.commitEncoding=UTF-8 commit-tree "$tree" -m "$MESSAGE"
}

unset BODY
protected=true
dry_run=false
replace=false
sha_only=false
audience=""
role=""
repository=""
while [ $# -gt 0 ]; do
    case $1 in
        --dry-run) dry_run=true ;;
        --replace) replace=true ;;
        --sha) sha_only=true ;;
        --audience | --role)
            [ $# -ge 2 ] || fail "$1 needs a value"
            if [ "$1" = --audience ]; then audience=$2; else role=$2; fi
            shift
            ;;
        -*) fail "unknown option $1" ;;
        *)
            [ -z "$repository" ] || fail "one repository at a time"
            repository=$1
            ;;
    esac
    shift
done

sha=$(builder_commit)
if $sha_only; then
    echo "$sha"
    exit 0
fi

[[ $repository =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "give the repository as owner/name"
[[ $audience =~ ^https://[^/[:space:]]+(/[^[:space:]]*)?$ ]] ||
    fail "give --audience, compose-api's https URL (its BUILDER_AUDIENCE)"
if [ -n "$role" ] && [[ ! $role =~ ^[A-Za-z0-9_.:-]+$ ]]; then
    fail "--role is an access role, as the manifest spells it"
fi
owner=${repository%%/*}

# A GitHub call that changes something: printed, with its body, on a dry run.
change() {
    local body=${BODY:-}
    if $dry_run; then
        printf 'gh'
        printf ' %q' "$@"
        printf '\n'
        [ -z "$body" ] || printf '%s\n' "$body"
    elif [ -n "$body" ]; then
        printf '%s' "$body" | gh "$@" --input -
    else
        gh "$@"
    fi
}

# Whether a GitHub GET finds something (never asked on a dry run: nothing is there yet).
there() {
    ! $dry_run && gh api "$@" >/dev/null 2>&1
}

# On an error `gh api` prints GitHub's answer on stdout, so a failed call's output is never taken as a value.
if ! $dry_run; then
    # the scopes of the token gh uses (a fine-grained token has none listed, and is not checked here)
    scopes=$({ gh api -i user 2>/dev/null || true; } | tr -d '\r' | sed -n 's/^[Xx]-[Oo][Aa]uth-[Ss]copes: //p')
    if [ -n "$scopes" ] && [[ ", $scopes," != *", workflow,"* ]]; then
        fail "gh's token lacks the workflow scope, which pushing a workflow file needs: gh auth refresh -s workflow"
    fi
    if [ -n "$role" ]; then
        plan=$(gh api "orgs/$owner" --jq '.plan.name // empty' 2>/dev/null) || plan=""
        if [ "$plan" = free ]; then
            protected=false
            echo "create_builder_repository: $owner is on GitHub Free, where a private repository has no environments" \
                "or rulesets: it is made without them, and main is kept by who may write to it" >&2
        fi
        [ -n "$plan" ] || echo "create_builder_repository: could not read $owner's plan (an owner can); going on" >&2
    fi
fi

if there "repos/$repository"; then
    private=$(gh api "repos/$repository" --jq .private)
    [ "$private" = "$([ -n "$role" ] && echo true || echo false)" ] ||
        fail "$repository is there already, but $([ "$private" = true ] && echo private || echo public)"
    echo "$repository is there already"
else
    visibility=--public
    [ -z "$role" ] || visibility=--private
    change repo create "$repository" "$visibility" --disable-wiki --disable-issues \
        --description "compose-api's builder workflow${role:+, for the access role $role}"
fi

push=(-c credential.helper= -c "credential.helper=!gh auth git-credential" -c http.extraHeader= push --no-verify)
target=("https://github.com/$repository.git" "$sha:refs/heads/main")
if $dry_run; then
    printf 'git %s\n' "${push[*]} ${target[*]}"
else
    head=$(gh api "repos/$repository/commits/main" --jq .sha 2>/dev/null) || head="" # an empty repository: 409
    if [ -z "$head" ]; then
        plain_git "${push[@]}" "${target[@]}"
        head=$(gh api "repos/$repository/commits/main" --jq .sha)
    fi
    if [ "$head" != "$sha" ] && $replace; then
        made=$(gh api "repos/$repository/commits/$head" \
            --jq '[(.parents | length), .commit.author.email, .commit.author.date, .commit.committer.email] | join(" ")')
        [ "$made" = "0 $EMAIL $WHEN $EMAIL" ] || fail "$repository's main is $head, which this script did not make"
        plain_git "${push[@]}" "--force-with-lease=refs/heads/main:$head" "${target[@]}"
        echo "$repository's main was $head: approve $sha, and take $head out once no run of it is awaited"
        head=$(gh api "repos/$repository/commits/main" --jq .sha)
    fi
    [ "$head" = "$sha" ] || fail "$repository's main is $head, not the builder commit $sha"
fi

change variable set COMPOSE_API_URL --repo "$repository" --body "$audience"
if $protected; then
    BODY='{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}' \
        change api --method PUT "repos/$repository/environments/publish"
    policies=$($dry_run || gh api "repos/$repository/environments/publish/deployment-branch-policies" \
        --jq '[.branch_policies[] | "\(.type):\(.name)"] | join(" ")')
    if [ "$policies" != branch:main ]; then
        [ -z "$policies" ] || fail "the publish environment deploys from $policies: make it the branch main alone"
        BODY='{"name": "main", "type": "branch"}' \
            change api --method POST "repos/$repository/environments/publish/deployment-branch-policies"
    fi
    # the repository's own ruleset named main (never one it inherits), and what it enforces
    ruleset=$($dry_run || gh api "repos/$repository/rulesets?includes_parents=false" \
        --jq '[.[] | select(.name == "main") | .id] | first // empty')
    if [ -n "$ruleset" ]; then
        enforces=$(gh api "repos/$repository/rulesets/$ruleset" --jq \
            '[.enforcement, .target, ([.rules[].type] | sort | join(",")), (.conditions.ref_name.include | join(","))]
            | join(" ")')
        [ "$enforces" = "active branch deletion,non_fast_forward refs/heads/main" ] ||
            fail "$repository's ruleset main enforces $enforces, not what a builder repository's must"
    else
        BODY='{"name": "main", "target": "branch", "enforcement": "active",
    "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
    "rules": [{"type": "non_fast_forward"}, {"type": "deletion"}]}' \
            change api --method POST "repos/$repository/rulesets"
    fi
fi

if $dry_run; then
    ids='<id> <owner id>'
else
    ids=$(gh api "repos/$repository" --jq '"\(.id) \(.owner.id)"')
fi
read -r repository_id owner_id <<<"$ids"
echo
echo "$repository holds $sha. Install the builder App on it, then give compose-api:"
if [ -n "$role" ]; then
    printf '  BUILDER_ROLE_REPOSITORIES entry: {"role": "%s", "repository": "%s", "repository_id": "%s", "owner_id": "%s"}\n' \
        "$role" "$repository" "$repository_id" "$owner_id"
else
    echo "  BUILDER_REPOSITORY=$repository"
    echo "  BUILDER_REPOSITORY_ID=$repository_id"
    echo "  BUILDER_REPOSITORY_OWNER_ID=$owner_id"
    echo "  BUILDER_AUDIENCE=$audience"
    echo "After its first run, make its package ghcr.io/$repository public: the cluster pulls it anonymously."
fi
echo "  BUILDER_WORKFLOW_SHAS: include $sha"
