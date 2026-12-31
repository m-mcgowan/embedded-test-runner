#!/usr/bin/env bash
#
# Release one repo: version bump, CHANGELOG promotion, tag, push, GH release.
#
# Usage:
#   scripts/release.sh <version>              # e.g. scripts/release.sh 0.3.2
#   scripts/release.sh -n <version>           # dry run — print what would happen
#   scripts/release.sh --no-push <version>    # bump + commit + tag locally only
#   scripts/release.sh --publish <version>    # push + GH release for the above
#   scripts/release.sh --repo ../embedded-bridge <version>
#
# Options:
#   -n, --dry-run       Print each step without changing anything.
#       --no-push       Do the local work (bump, commit, tag) but stop before
#                       the push and the GitHub release.
#       --publish       Finish a release left local by --no-push: push main and
#                       the tag, then create the GitHub release. Makes no
#                       commits and creates no tag; the tag must already exist.
#                       Pushing by hand first is fine — the pushes are no-ops.
#       --repo <dir>    Repo to release. Defaults to this script's own repo
#                       (pio-test-runner).
#       --skip-venv     Skip the clean-virtualenv verification. Emergency use
#                       only: it is the check that catches undeclared
#                       dependencies, which a working checkout cannot see.
#       --skip-ci       Do not wait for CI before tagging. Emergency use only.
#       --skip-hil      Skip the hardware gate. Emergency use only: it is the
#                       only check that runs the orchestration at all.
#
#   PIO_LABGRID_DEVICE='<device name>' scripts/release.sh <version>
#                       Names the board for the hardware gate. Required
#                       unless --skip-hil.
#
# Three gates stand between a commit and a tag, because v0.3.3 was tagged on a
# red build:
#
#   1. A clean virtualenv, before anything is committed. The suite is installed
#      from `pip install -e ".[dev]"` into an empty environment and run the way
#      CI runs it. A working checkout has whatever its developer happened to
#      install -- PlatformIO's environment supplies pyserial here -- so it
#      cannot tell a declared dependency from an ambient one. An empty
#      environment can.
#
#   2. Real CI, before anything is tagged. The release commit is pushed, and
#      the tag is only created once every workflow run for that exact SHA has
#      concluded successfully. This is what a release-by-PR would buy, on the
#      real runners and the full matrix, without the round trip -- and it makes
#      tagging a red build structurally impossible rather than merely
#      discouraged.
#
#   3. The integration suite on a real board, before anything is committed.
#      Gates 1 and 2 both run without hardware, so neither can see a break in
#      the orchestration itself -- the sleep and restart cycles, the resume,
#      the protocol conversation -- which is most of what this library does.
#      The board is required rather than used when handy: `ci.sh --hil` exits
#      0 when it skips for want of one, so an opportunistic gate would read
#      as green on any machine without hardware, which is worse than having
#      no gate at all.
#
# Each repo carries its own version — they are NOT released in lockstep.
#
# pio-test-runner depends on embedded-bridge, so releasing pio-test-runner also
# checks that embedded-bridge has nothing unreleased. A bridge with no commits
# since its own last release tag is skipped silently — the common case, where
# all the changes were local to this repo. Unreleased bridge commits stop the
# release, because a pio-test-runner tag would then pin a bridge that no
# release describes: release embedded-bridge first
# (--repo ../embedded-bridge), then pio-test-runner.
#
# Prerequisites:
#   - Target repo clean, on main, in sync with origin/main
#   - CHANGELOG.md [Unreleased] section has content
#   - gh CLI authenticated (not needed with --no-push)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SELF_REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
DRY_RUN=false
MODE=full          # full | local | publish
SKIP_VENV=false
SKIP_CI=false
SKIP_HIL=false
REPO_DIR=""
TODAY="$(date +%Y-%m-%d)"

# --- Helpers ----------------------------------------------------------------

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo "==> $*"; }
step() { echo "  -> $*"; }

run() {
    if $DRY_RUN; then
        echo "  [dry-run] $*"
    else
        "$@"
    fi
}

# Print the header comment block as the usage text, so the two cannot drift.
usage() {
    awk 'NR>2 && /^#/ { sub(/^# ?/, ""); print; next } NR>2 { exit }' "$0"
    exit "${1:-1}"
}

set_mode() {
    [[ "$MODE" == "full" ]] || die "--no-push and --publish are mutually exclusive"
    MODE="$1"
}

# --- Argument parsing -------------------------------------------------------

VERSION=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        -n|--dry-run) DRY_RUN=true; shift ;;
        --no-push)    set_mode local; shift ;;
        --publish)    set_mode publish; shift ;;
        --repo)       REPO_DIR="${2:-}"; [[ -n "$REPO_DIR" ]] || die "--repo needs a directory"; shift 2 ;;
        --skip-venv)  SKIP_VENV=true; shift ;;
        --skip-ci)    SKIP_CI=true; shift ;;
        --skip-hil)   SKIP_HIL=true; shift ;;
        -h|--help)    usage 0 ;;
        -*)           die "Unknown option: $1" ;;
        *)            [[ -z "$VERSION" ]] || die "Unexpected argument: $1"; VERSION="$1"; shift ;;
    esac
done

[[ -n "$VERSION" ]] || usage
TAG="v${VERSION}"

REPO_DIR="${REPO_DIR:-$SELF_REPO}"
[[ -d "$REPO_DIR" ]] || die "No such directory: $REPO_DIR"
REPO_DIR="$(cd "$REPO_DIR" && pwd)"
REPO_NAME="$(basename "$REPO_DIR")"

# Which halves of the release this run is responsible for.
DO_LOCAL=true
DO_PUBLISH=true
case "$MODE" in
    local)   DO_PUBLISH=false ;;
    publish) DO_LOCAL=false ;;
esac

# --- Preflight checks -------------------------------------------------------

info "Preflight checks — $REPO_NAME $TAG (mode: $MODE)"

if $DO_PUBLISH; then
    command -v gh >/dev/null 2>&1 || die "gh CLI not found (use --no-push to release locally)"
    gh auth status >/dev/null 2>&1 || die "gh CLI not authenticated — run 'gh auth login'"
fi

[[ -d "$REPO_DIR/.git" ]] || die "$REPO_NAME: not a git repo"

BRANCH="$(git -C "$REPO_DIR" branch --show-current)"
[[ "$BRANCH" == "main" ]] || die "$REPO_NAME: on branch '$BRANCH', expected 'main'"

DIRTY="$(git -C "$REPO_DIR" diff --stat HEAD)"
[[ -z "$DIRTY" ]] || die "$REPO_NAME: uncommitted changes:
$DIRTY"

git -C "$REPO_DIR" fetch origin --quiet
BEHIND="$(git -C "$REPO_DIR" rev-list HEAD..origin/main --count)"
[[ "$BEHIND" == "0" ]] || die "$REPO_NAME: $BEHIND commits behind origin/main"

# Unpushed commits are only a problem when this run does the local half and
# then publishes: they would ride out inside a release that does not describe
# them. --no-push leaves the release commit unpushed by design, and --publish
# exists precisely to push what is already sitting there.
if $DO_LOCAL && $DO_PUBLISH; then
    AHEAD="$(git -C "$REPO_DIR" rev-list origin/main..HEAD --count)"
    [[ "$AHEAD" == "0" ]] || die "$REPO_NAME: $AHEAD unpushed commits"
fi

TAG_EXISTS=false
if git -C "$REPO_DIR" tag -l "$TAG" | grep -q "^${TAG}$"; then
    TAG_EXISTS=true
fi

[[ -f "$REPO_DIR/CHANGELOG.md" ]] || die "$REPO_NAME: CHANGELOG.md not found"

if $DO_LOCAL; then
    if $TAG_EXISTS; then
        die "$REPO_NAME: tag $TAG already exists (use --publish to finish it)"
    fi

    UNRELEASED="$(sed -n '/^## \[Unreleased\]/,/^## \[/{/^## \[/d;p;}' "$REPO_DIR/CHANGELOG.md" | grep -v '^$' || true)"
    [[ -n "$UNRELEASED" ]] || die "$REPO_NAME: CHANGELOG.md [Unreleased] section is empty"

    [[ -f "$REPO_DIR/library.json" ]] || die "$REPO_NAME: library.json not found"
else
    # --publish finishes work an earlier run already committed and tagged.
    $TAG_EXISTS || die "$REPO_NAME: tag $TAG does not exist — nothing to publish.
     Run without --publish to make the release."
    grep -q "^## \[$VERSION\]" "$REPO_DIR/CHANGELOG.md" \
        || die "$REPO_NAME: CHANGELOG.md has no [$VERSION] section to draw notes from"
fi

REMOTE_URL="$(git -C "$REPO_DIR" remote get-url origin | sed 's/\.git$//')"

if $DO_PUBLISH && gh release view "$TAG" --repo "$REMOTE_URL" >/dev/null 2>&1; then
    die "$REPO_NAME: GitHub release $TAG already exists — $REMOTE_URL/releases/tag/$TAG"
fi

# Gate 1: install and run the suite in an empty virtualenv, exactly as CI does.
# A working checkout cannot distinguish a declared dependency from one that
# merely happens to be installed; an empty environment can. This is the check
# that would have caught pyserial going undeclared.
verify_clean_venv() {
    [[ -f "$REPO_DIR/pyproject.toml" ]] || return 0   # not a Python project

    if $SKIP_VENV; then
        step "Skipping clean-virtualenv check (--skip-venv)"
        return 0
    fi
    if $DRY_RUN; then
        step "[dry-run] Would verify the suite in a clean virtualenv"
        return 0
    fi

    step "Verifying the suite in a clean virtualenv"
    local venv
    venv="$(mktemp -d)"
    # shellcheck disable=SC2064
    trap "rm -rf '$venv'" RETURN

    python3 -m venv "$venv/env" \
        || die "$REPO_NAME: could not create a virtualenv"
    "$venv/env/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 || true
    if ! "$venv/env/bin/pip" install --quiet -e "$REPO_DIR[dev]" > "$venv/pip.log" 2>&1; then
        echo "--- pip output ---" >&2
        tail -30 "$venv/pip.log" >&2
        die "$REPO_NAME: the package does not install into a clean environment"
    fi
    if ! (cd "$REPO_DIR" && "$venv/env/bin/python" -m pytest tests/ -q \
            -p no:cacheprovider > "$venv/pytest.log" 2>&1); then
        echo "--- pytest output ---" >&2
        tail -40 "$venv/pytest.log" >&2
        die "$REPO_NAME: the suite fails in a clean environment.
     It may still pass in your working checkout -- that is the point of this
     check. A missing entry in the dev extra is the usual cause."
    fi
    step "  clean venv: $(tail -1 "$venv/pytest.log")"
}

# Gate 3: the integration suite, on a real board, before anything is
# committed. The host suite and CI both run without hardware, so nothing
# else in this script can see a break in the orchestration itself -- the
# sleep and restart cycles, the resume, the protocol conversation. Those are
# most of what this library is.
#
# This gate is deliberately not opportunistic. `ci.sh --hil` exits 0 when it
# skips for want of a board, so trusting its exit code alone would let a
# release sail past the gate on any machine that happened not to have one --
# a gate that silently does nothing is worse than no gate, because it reads
# as green. So the device is required here, and its absence is an error with
# a way out, rather than a shrug.
#
# A board locked by another session fails too, via piotest's own lock: that
# is a "come back in a minute", not a reason to tag untested.
verify_hardware() {
    [[ -x "$REPO_DIR/ci.sh" ]] || return 0   # repo has no hardware tier

    if $SKIP_HIL; then
        step "Skipping the hardware gate (--skip-hil)"
        return 0
    fi
    if $DRY_RUN; then
        step "[dry-run] Would run the integration suite on hardware"
        return 0
    fi

    if [[ -z "${PIO_LABGRID_DEVICE:-}" ]]; then
        die "$REPO_NAME: no board named, so the hardware gate cannot run.
     Set PIO_LABGRID_DEVICE to a registered usb-device name:
       PIO_LABGRID_DEVICE='<device name>' $0 $VERSION
     Or pass --skip-hil to release without running on hardware."
    fi

    step "Running the integration suite on '$PIO_LABGRID_DEVICE'"
    local log
    log="$(mktemp)"
    if ! "$REPO_DIR/ci.sh" --hil > "$log" 2>&1; then
        echo "--- hardware output ---" >&2
        tail -40 "$log" >&2
        rm -f "$log"
        die "$REPO_NAME: the integration suite failed on hardware.
     If the board is held by another session, wait and retry."
    fi
    step "  hardware: $(grep -E '^\[runner\] [0-9]+ ran' "$log" | tail -1)"
    rm -f "$log"
}

# Gate 2: wait for every workflow run on a pushed SHA to conclude successfully.
# Tagging is what makes a release permanent, so the tag waits for the real
# runners rather than trusting a local run on one developer's machine.
wait_for_ci() {
    local sha="$1"

    if $SKIP_CI; then
        step "Skipping CI gate (--skip-ci)"
        return 0
    fi
    if $DRY_RUN; then
        step "[dry-run] Would wait for CI to pass on ${sha:0:8}"
        return 0
    fi

    step "Waiting for CI on ${sha:0:8} (this is what gates the tag)"
    local deadline=$((SECONDS + 2400))
    local seen=false

    while (( SECONDS < deadline )); do
        local runs summary
        runs="$(gh run list --repo "$REMOTE_URL" --limit 30 \
                  --json headSha,status,conclusion,name 2>/dev/null || echo '[]')"
        summary="$(printf '%s' "$runs" | SHA="$sha" python3 -c '
import json, os, sys
sha = os.environ["SHA"]
try:
    runs = [r for r in json.load(sys.stdin) if r.get("headSha") == sha]
except Exception:
    runs = []
if not runs:
    print("none")
    sys.exit()
pending = [r for r in runs if r.get("status") != "completed"]
bad = [r for r in runs
       if r.get("status") == "completed"
       and r.get("conclusion") not in ("success", "skipped", "neutral")]
if pending:
    print("pending %d %s" % (len(pending), ",".join(r["name"] for r in pending)))
elif bad:
    print("failed %s" % ",".join("%s=%s" % (r["name"], r["conclusion"]) for r in bad))
else:
    print("ok %d" % len(runs))
')"

        case "$summary" in
            none)
                # A run can take a few seconds to be created after the push.
                if $seen; then
                    die "$REPO_NAME: CI runs for ${sha:0:8} disappeared mid-wait"
                fi
                sleep 10
                ;;
            pending*)
                seen=true
                step "  $summary"
                sleep 20
                ;;
            failed*)
                die "$REPO_NAME: CI failed on ${sha:0:8} -- ${summary#failed }
     The release commit is pushed but NOT tagged, which is the point.
     Fix forward on main, then re-run with the same version:
       scripts/release.sh --publish $VERSION
     A local tag may already exist from an earlier --no-push run; remove it
     with 'git tag -d $TAG' if you need to re-cut it."
                ;;
            ok*)
                seen=true
                step "  CI green (${summary#ok } run(s))"
                return 0
                ;;
        esac
    done
    die "$REPO_NAME: timed out waiting for CI on ${sha:0:8}"
}

# pio-test-runner depends on embedded-bridge. If the bridge sitting alongside
# us has commits past its own last release tag, they would ship inside this
# release undescribed by any bridge release. Silence is the expected outcome:
# no bridge checkout, or a bridge already fully released, says nothing.
check_bridge_released() {
    local dir="$SELF_REPO/../embedded-bridge"
    [[ -d "$dir/.git" ]] || return 0
    dir="$(cd "$dir" && pwd)"

    git -C "$dir" fetch origin --quiet 2>/dev/null || return 0

    local last_tag
    last_tag="$(git -C "$dir" tag -l 'v*' --sort=-creatordate | head -n1)"
    [[ -n "$last_tag" ]] || return 0

    # Only the part of the bridge we actually install can affect this release.
    # The dependency names it with #subdirectory=..., so read it from there
    # rather than assuming: a commit confined to the bridge's CI or docs cannot
    # reach a pio-test-runner consumer, and blocking on it would demand a
    # bridge release that its own CHANGELOG has nothing to say about.
    local subdir
    subdir="$(sed -n 's|.*embedded-bridge[^"]*#subdirectory=\([A-Za-z0-9_./-]*\).*|\1|p' \
                "$REPO_DIR/pyproject.toml" 2>/dev/null | head -n1)"

    local unreleased
    if [[ -n "$subdir" ]]; then
        unreleased="$(git -C "$dir" rev-list "${last_tag}..origin/main" --count -- "$subdir")"
    else
        # Could not tell what we consume — count everything, the safe default.
        unreleased="$(git -C "$dir" rev-list "${last_tag}..origin/main" --count)"
    fi
    [[ "$unreleased" != "0" ]] || return 0

    die "embedded-bridge: $unreleased commit(s) since $last_tag touch ${subdir:-the repo} and are unreleased.
     This repo installs that path, so a tag here would pin bridge code that no
     bridge release describes. Release embedded-bridge first:
       scripts/release.sh --repo $dir <bridge-version>
     Then release this repo."
}

if [[ "$REPO_DIR" == "$SELF_REPO" ]]; then
    check_bridge_released
fi

# Before anything is committed, not after: a failure here should cost nothing
# to recover from.
if $DO_LOCAL; then
    verify_clean_venv
    verify_hardware
fi

info "Preflight OK"

# --- Local half: bump, commit, tag ------------------------------------------

if $DO_LOCAL; then
    info "Releasing $REPO_NAME $TAG"

    step "Updating library.json version to $VERSION"
    if ! $DRY_RUN; then
        # Use python for reliable JSON editing
        python3 -c "
import json
path = '$REPO_DIR/library.json'
with open(path) as f:
    data = json.load(f)
data['version'] = '$VERSION'
with open(path, 'w') as f:
    json.dump(data, f, indent=4)
    f.write('\n')
"
    fi

    step "Updating CHANGELOG.md"
    if ! $DRY_RUN; then
        sed -i '' "s/^## \[Unreleased\]/## [Unreleased]\n\n## [$VERSION] — $TODAY/" "$REPO_DIR/CHANGELOG.md"
    fi

    step "Committing version bump"
    run git -C "$REPO_DIR" add CHANGELOG.md library.json
    if ! $DRY_RUN; then
        git -C "$REPO_DIR" commit -m "release: $TAG"
    fi

    step "Creating tag $TAG"
    run git -C "$REPO_DIR" tag -a "$TAG" -m "$TAG"
fi

# --- Publish half: push, GitHub release -------------------------------------

if ! $DO_PUBLISH; then
    info "Stopping before push (--no-push)"
    echo ""
    echo "  $REPO_NAME $TAG is committed and tagged locally. To publish:"
    echo ""
    REPO_ARG=""
    [[ "$REPO_DIR" == "$SELF_REPO" ]] || REPO_ARG=" --repo $REPO_DIR"
    echo "    scripts/release.sh --publish $VERSION$REPO_ARG"
    echo ""
    exit 0
fi

info "Publishing $REPO_NAME $TAG"

# Release notes: content between the version header and the next ## heading.
NOTES_FILE="$(mktemp)"
trap 'rm -f "$NOTES_FILE"' EXIT
sed -n "/^## \[$VERSION\]/,/^## \[/{/^## \[/d;p;}" "$REPO_DIR/CHANGELOG.md" \
    | sed '1{/^$/d;}' | sed '${/^$/d;}' > "$NOTES_FILE"

step "Pushing to origin"
run git -C "$REPO_DIR" push origin main

# The tag is the permanent artifact, so it goes out only after the real
# runners have passed on this exact commit. Pushing the branch first is what
# makes that possible -- and if CI fails, main simply carries an untagged
# commit, which is an ordinary state to fix forward from.
wait_for_ci "$(git -C "$REPO_DIR" rev-parse HEAD)"

step "Pushing the tag"
run git -C "$REPO_DIR" push origin "$TAG"

step "Creating GitHub release"
run gh release create "$TAG" \
    --repo "$REMOTE_URL" \
    --title "$TAG" \
    --notes-file "$NOTES_FILE"

info "Done! Released $REPO_NAME $TAG"
echo ""
echo "  $REMOTE_URL/releases/tag/$TAG"
