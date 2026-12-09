# The forge file for GitHub. gemba-session loads this file (forges/README.md).
# It holds each call to GitHub of the session script. The program is `gh`, which must be signed in for the user.
# A function runs in the worktree of the session, or after forge_use_repository.

# forge_use_repository <owner/name>: the next functions work on this repository, with no worktree.
forge_use_repository() { export GH_REPO=$1; }

# forge_clone_url <owner/name>: prints the address that git fetches the repository from and pushes to.
forge_clone_url() { echo "https://github.com/$1.git"; }

# forge_pr_status <branch or number>: prints OPEN, CLOSED or MERGED. Fails when no pull request exists.
forge_pr_status() { gh pr view "$1" --json state -q .state; }

# forge_pr_url <branch or number>: prints the address of the pull request. Fails when no pull request exists.
forge_pr_url() { gh pr view "$1" --json url -q .url; }

# forge_pr_merged_head <branch>: prints the head commit of the pull request when it is merged, and nothing when not.
forge_pr_merged_head() { gh pr view "$1" --json headRefOid,state -q 'select(.state == "MERGED") | .headRefOid'; }

# forge_prs_of_branch <branch>: prints the number of each pull request, in any state, that has the branch as its head.
forge_prs_of_branch() { gh pr list --head "$1" --state all --json number -q '.[].number'; }

# forge_pr_publish <work branch> <branch> <title> <text>: opens the pull request of the branch, or gives the open
# one the new title and text. Prints the address of the pull request.
forge_pr_publish() {
  # The caller reads the output, and bash then does not stop this function at a failed command. So each command
  # that can fail returns its failure.
  local base=$1 branch=$2 title=$3 text=$4 url
  if url=$(gh pr view "$branch" --json url -q .url 2>/dev/null); then
    # Not gh pr edit: it fails on GitHub's retired classic projects.
    gh api -X PATCH "repos/{owner}/{repo}/pulls/${url##*/}" -f title="$title" -f body="$text" > /dev/null || return
  else
    url=$(gh pr create --base "$base" --head "$branch" --title "$title" --body "$text") || return
  fi
  echo "$url"
}

# forge_pr_close <branch or number>, forge_pr_reopen <branch or number>: print nothing.
forge_pr_close() { gh pr close "$1" >&2; }
forge_pr_reopen() { gh pr reopen "$1" >&2; }

# forge_pr_state <branch>: prints the state of the pull request and its checks as one JSON object:
# {"url", "state", "mergeable", "isInMergeQueue", "failed": [names of the failed checks], "checks"}.
forge_pr_state() {
  local number
  number=$(gh pr view "$1" --json number -q .number) || return
  gh api graphql -F owner='{owner}' -F repo='{repo}' -F number="$number" -f query='
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          url state mergeable isInMergeQueue
          commits(last: 1) { nodes { commit { statusCheckRollup { state contexts(first: 100) {
            pageInfo { hasNextPage }
            nodes { ... on CheckRun { name conclusion databaseId
                                       checkSuite { app { databaseId } workflowRun { workflow { databaseId } } } }
                    ... on StatusContext { name: context conclusion: state } } } } } } }
        }
      }
    }' -q '.data.repository.pullRequest | .commits.nodes[0].commit.statusCheckRollup as $checks |
           # A check that ran again on the same commit (a new pull request text, 2026-12-05) keeps its old failed
           # run in the rollup, and the rollup state stays FAILURE. Only the newest run of each check counts. A
           # check is its name in one workflow or app: two workflows can each have a job of the same name.
           ([$checks.contexts.nodes[]?]
            | group_by([.name, .checkSuite.workflowRun.workflow.databaseId, .checkSuite.app.databaseId])
            # A skipped run does not replace a run that ran (a job that runs only on a push, then a new text).
            # shortcut: matrix jobs with one fixed name count as one check, as for GitHub; name each job to fix it.
            | map(max_by([.conclusion != "SKIPPED", .databaseId // 0]))) as $newest |
           ([$newest[] | select(.conclusion | IN("FAILURE", "ERROR", "TIMED_OUT")) | .name] | unique) as $failed |
           {url, state, mergeable, isInMergeQueue, failed: $failed,
            # Keep the state of GitHub when the board did not see each check (more than one page, or none).
            checks: (if ($checks.state | IN("FAILURE", "ERROR")) and ($newest | length) > 0
                        and ($checks.contexts.pageInfo.hasNextPage | not)
                        and all($newest[]; .conclusion | IN("SUCCESS", "NEUTRAL", "SKIPPED", null, "PENDING", "EXPECTED"))
                     then (if all($newest[]; .conclusion | IN("SUCCESS", "NEUTRAL", "SKIPPED")) then "SUCCESS" else "PENDING" end)
                     else $checks.state end)}'
}

# forge_pr_facts <number>: prints one line: state, head commit, mergeable, state of the checks (NONE when the pull
# request has no check) and work branch, with a space between two values.
forge_pr_facts() {
  gh api graphql -F owner='{owner}' -F repo='{repo}' -F number="$1" -f query='
    query($owner: String!, $repo: String!, $number: Int!) {
      repository(owner: $owner, name: $repo) {
        pullRequest(number: $number) {
          state headRefOid mergeable baseRefName
          commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } } }' -q '
    .data.repository.pullRequest
    | [.state, .headRefOid, .mergeable, .commits.nodes[0].commit.statusCheckRollup.state // "NONE", .baseRefName]
    | join(" ")'
}

# forge_pr_merge <branch or number> <work branch> [<commit>]: merges the pull request. With a commit, GitHub merges
# only when that commit is still the head of the pull request.
forge_pr_merge() {
  local pr=$1 branch=$2 commit=${3:-} queue id
  queue=$(gh api graphql -F owner='{owner}' -F repo='{repo}' -F branch="$branch" -f query='
    query($owner: String!, $repo: String!, $branch: String!) {
      repository(owner: $owner, name: $repo) { mergeQueue(branch: $branch) { id } } }' -q .data.repository.mergeQueue.id)
  if [[ -n "$queue" ]]; then
    # The merge queue of the work branch sets the merge strategy and merges the pull request when the queue's own
    # checks pass. Not gh pr merge: for a branch with a merge queue it asks for auto-merge, which a repository can
    # refuse, so that no pull request is queued.
    id=$(gh pr view "$pr" --json id -q .id)
    gh api graphql -F id="$id" -f query='
      mutation($id: ID!, $head: GitObjectID) {
        enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) { mergeQueueEntry { position } } }' \
      ${commit:+-f head="$commit"} >&2
  else
    # A work branch with no merge queue (each private repository on GitHub's free plan) has nothing more to wait
    # for. The pull request merges now, as one commit, as a merge queue does.
    gh pr merge "$pr" --squash ${commit:+--match-head-commit "$commit"} >&2
  fi
}

# forge_open_prs <owner/name>: prints the open pull requests of the repository as a JSON list. Each one has
# number, title, url, headRefName, headRefOid and author.
forge_open_prs() {
  gh pr list --repo "$1" --state open --limit 200 --json number,title,url,headRefName,headRefOid,author
}

# forge_check <owner/name> <work branch>: prints what the set-up page of the board shows, as one JSON object:
# {"program": gh is installed, "signed_in": gh is signed in, "repository": the user can read the repository, "push":
# the user can push to it, "branch": the work branch exists, "commit": the newest commit of the work branch or "",
# "ci": the repository has one automatic check or more}. A value is false when a value before it is false.
forge_check() {
  local program=false signed_in=false repository=false push=false branch=false ci=false commit=
  if command -v gh > /dev/null; then
    program=true
    if gh auth status > /dev/null 2>&1; then
      signed_in=true
      if push=$(gh api "repos/$1" -q .permissions.push 2> /dev/null); then
        repository=true
        if commit=$(gh api "repos/$1/branches/$2" -q .commit.sha 2> /dev/null); then branch=true; else commit=; fi
        # shortcut: counts only the workflows of GitHub Actions; read the checks of the newest commit when a user
        # has another service for the checks.
        if [[ $(gh api "repos/$1/actions/workflows" -q .total_count 2> /dev/null) -gt 0 ]]; then ci=true; fi
      else
        push=false
      fi
    fi
  fi
  echo "{\"program\": $program, \"signed_in\": $signed_in, \"repository\": $repository, \"push\": $push," \
       "\"branch\": $branch, \"commit\": \"$commit\", \"ci\": $ci}"
}

# forge_source <owner/name> <branch>: prints the files of the branch as one .tar.gz archive. Its one top folder has
# a name that ends with a hyphen and the commit of the branch.
forge_source() { gh api "repos/$1/tarball/$2"; }

# forge_quality <owner/name> <branch>: prints what the page "Quality" of the board shows, as one JSON object:
# {"runs": [{"name", "conclusion"}] the automatic checks of the newest commit of the branch, "alerts": the level of
# each open security alert, or null when the repository has no code scanning or does not show it}.
forge_quality() {
  local runs alerts
  runs=$(gh api "repos/$1/commits/$2/check-runs?per_page=100" --jq '[.check_runs[] | {name, conclusion}]') || return
  alerts=$(gh api "repos/$1/code-scanning/alerts?state=open&per_page=100" \
    --jq '[.[] | .rule.security_severity_level // .rule.severity]' 2> /dev/null) || alerts=null
  echo "{\"runs\": $runs, \"alerts\": $alerts}"
}

# forge_set_secret <name> <owner/name>: sets a secret of the repository for its workflows. The value comes on the
# standard input.
forge_set_secret() { gh secret set "$1" --repo "$2" >&2; }  # gh reads the value from stdin when no --body is given
