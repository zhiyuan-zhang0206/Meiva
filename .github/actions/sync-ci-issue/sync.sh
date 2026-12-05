#!/usr/bin/env bash
# Each check serializes its writers. GitHub Issues stores the last result beside its run link.
set -euo pipefail

case "$CHECK_RESULT" in
  success|failure) ;;
  *) echo "::error::Unexpected check result: $CHECK_RESULT"; exit 1 ;;
esac

marker="<!-- $ISSUE_MARKER -->"
issues_api="repos/$GITHUB_REPOSITORY/issues"
issue=$(gh api --paginate --slurp --method GET "$issues_api" \
  -f state=all -f 'creator=github-actions[bot]' -f per_page=100 |
  jq -c --arg marker "$marker" '
    [.[][] | select(has("pull_request") | not)
      | select((.body // "" | split("\n")[0]) == $marker)]
    | max_by(.number)')

if [[ "$issue" != null ]]; then
  number=$(jq -r '.number' <<< "$issue")
  previous=$(jq -r '
    (.body // "") | split("\n")[1] // "" |
    capture("^<!-- ci-run: (?<run>[0-9]+) (?<attempt>[0-9]+) -->$") |
    [.run, .attempt] | @tsv' <<< "$issue")
  if [[ -n "$previous" ]]; then
    IFS=$'\t' read -r previous_run previous_attempt <<< "$previous"
    if (( SOURCE_RUN_NUMBER < previous_run ||
          (SOURCE_RUN_NUMBER == previous_run && SOURCE_RUN_ATTEMPT <= previous_attempt) )); then
      echo "Issue #$number already reflects this result or a newer one."
      exit 0
    fi
  fi
fi

if [[ "$CHECK_RESULT" == success ]]; then
  state=closed
  summary='The check passed.'
else
  state=open
  summary='The check failed.'
fi

run_url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$SOURCE_RUN_ID/attempts/$SOURCE_RUN_ATTEMPT"
body="$marker
<!-- ci-run: $SOURCE_RUN_NUMBER $SOURCE_RUN_ATTEMPT -->

$summary
$CHECK_DETAIL

[Run attempt $SOURCE_RUN_ATTEMPT]($run_url) at `$SOURCE_SHA`."

if [[ "$issue" == null ]]; then
  if [[ "$state" == open ]]; then
    gh api --method POST "$issues_api" -f title="$ISSUE_TITLE" -f body="$body" --jq .html_url
  fi
else
  # Keep the latest result even on a closed issue so a delayed run cannot reopen it.
  args=(--method PATCH "$issues_api/$number" -f body="$body" -f state="$state")
  if [[ "$state" == closed ]]; then
    args+=(-f state_reason=completed)
  fi
  gh api "${args[@]}" --jq .html_url
fi
