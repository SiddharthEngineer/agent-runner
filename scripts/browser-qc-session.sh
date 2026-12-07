#!/usr/bin/env bash
# Run in a foreground VPS terminal while the operator checks the release in a local browser.
set -euo pipefail

tag=${1:-}
if [ "$#" != 1 ] || ! [[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || [ ! -t 0 ]; then
    echo "Usage (interactive VPS terminal): scripts/browser-qc-session.sh vX.Y.Z" >&2
    exit 2
fi

site_dir=$(cd "$(dirname "$0")/../../engineerfamily" && pwd)
state=${AGENT_RUNNER_STATE:-$HOME/.local/state/agent-runner}
umask 077
mkdir -p "$state"
exec 9>"$state/browser-qc.lock"
flock -n 9 || { echo "A browser QC session is already active." >&2; exit 1; }

cleanup() {
    local rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    if ! make -C "$site_dir" preprod-down; then
        echo "Preprod teardown failed. Run make -C $site_dir preprod-down on the VPS." >&2
        exit 1
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
make -C "$site_dir" preprod-deploy "ref=$tag" pinned=1

printf '\nBrowser QC batch %s at https://preprod.engineerfamily.net/\n' "$tag"
for checkout in engineerfamily Strelitzia Wordle xmas-gifts; do
    printf '%s %s\n' "$checkout" "$(git -C "/srv/$checkout-preprod" rev-parse HEAD)"
done
printf 'Press Enter to stop preprod. This session expires after two hours.\n'
IFS= read -r -t 7200 _
