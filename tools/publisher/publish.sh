#!/bin/sh
# Publish one already-committed branch from the development checkout.
set -eu

repo=${1:?development checkout required}
expected_url=${VERIQOS_PUBLISH_URL:?approved origin URL required}
branch=${VERIQOS_PUBLISH_BRANCH:?approved branch required}

case "$branch" in
    ubuntu/*) ;;
    *) echo 'Choose an approved ubuntu/* branch' >&2; exit 1 ;;
esac
ref="refs/heads/$branch"
git check-ref-format "$ref"

actual_url=$(git -C "$repo" remote get-url --push --all origin)
if [ "$actual_url" != "$expected_url" ]; then
    echo 'Origin push URL differs from the approved URL' >&2
    exit 1
fi

commit=$(git -C "$repo" rev-parse --verify "$ref^{commit}")
export GIT_TERMINAL_PROMPT=0 GH_PROMPT_DISABLED=1
git -C "$repo" push --porcelain --no-follow-tags "$expected_url" "$commit:$ref"
printf 'Published %s at %s\n' "$branch" "$commit"
