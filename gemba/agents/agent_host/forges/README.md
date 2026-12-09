# Forges

A forge is the host of a repository, such as GitHub. It holds the pull requests and runs the checks.

Each forge has one file in this folder: `<forge>.sh`. The session script `../gemba-session` loads one forge file.
That file holds each call to the host. The session script does the `git` work itself: fetch, push, branch names and
the rules for the text of a commit and of a pull request.

Now this folder has `github.sh`. It uses the program `gh`.

## How the script selects a forge

The script reads the variable `GEMBA_FORGE` of the user that runs the agents. Without the variable, the forge is
`github`. Set the variable in the file `~/.profile` of that user, because the script reads that file:

```sh
export GEMBA_FORGE=gitlab
```

The script refuses a name that has no file in this folder. All repositories of one machine use the same forge.

## The functions

Each forge file defines all of these functions. "Prints" means the standard output. Messages for a person go to
the error output. A function returns 0, or another number when it fails.

A function runs in the worktree of the session, so the forge can find the repository from the folder. The script
calls `forge_use_repository` first when no worktree exists.

`<pull request>` is the name of the branch of the pull request, or its number.

| Function | What it must do |
| --- | --- |
| `forge_use_repository <owner/name>` | Make the next functions work on this repository, with no worktree. Print nothing. |
| `forge_clone_url <owner/name>` | Print the address that `git` fetches the repository from and pushes to. |
| `forge_pr_status <pull request>` | Print `OPEN`, `CLOSED` or `MERGED`. Fail when no pull request exists. |
| `forge_pr_url <pull request>` | Print the address of the pull request. Fail when no pull request exists. |
| `forge_pr_merged_head <branch>` | Print the full hash of the head commit when the pull request is merged. Print nothing when it is not merged. |
| `forge_prs_of_branch <branch>` | Print the number of each pull request, in any state, that has the branch as its head. One number on each line. Print nothing when none exists. Fail only when the host gives no answer. |
| `forge_pr_publish <work branch> <branch> <title> <text>` | Open a pull request from the branch to the work branch. When the pull request exists, give it the new title and text. Print the address of the pull request. |
| `forge_pr_close <pull request>` | Close the pull request. Print nothing. |
| `forge_pr_reopen <pull request>` | Open a closed pull request again. Print nothing. |
| `forge_pr_state <branch>` | Print one JSON object. See "The state of a pull request". |
| `forge_pr_facts <number>` | Print one line with five values. See "The facts for a merge". |
| `forge_pr_merge <pull request> <work branch> [<commit>]` | Merge the pull request as one commit, or put it in the merge queue of the work branch when a queue exists. With a commit, merge only when that commit is the head of the pull request. Print nothing. |
| `forge_open_prs <owner/name>` | Print the open pull requests of the repository as a JSON list. See "The open pull requests". |
| `forge_check <owner/name> <work branch>` | Print one JSON object for the set-up page of the board, with the keys `program`, `signed_in`, `repository`, `push`, `branch`, `commit` and `ci`. `commit` is the newest commit of the work branch, or an empty text. Each other value is `true` or `false`. |
| `forge_source <owner/name> <branch>` | Print the files of the branch as one `.tar.gz` archive. Its one top folder has a name that ends with a hyphen and the commit. The board measures the code from it. |
| `forge_quality <owner/name> <branch>` | Print one JSON object for the page "Quality" of the board: `runs`, a list with the `name` and the `conclusion` (`success`, `failure`, `skipped`, `cancelled` or `null` while it runs) of each automatic check of the newest commit of the branch, and `alerts`, a list with the level of each open security alert, or `null` when the host has none to show. |
| `forge_set_secret <name> <owner/name>` | Set a secret of the repository for its workflows. The value comes on the standard input. Print nothing. |

### The state of a pull request

`forge_pr_state` prints one JSON object with these keys. The board reads the values as GitHub writes them, so
another forge must use the same words.

| Key | Value |
| --- | --- |
| `url` | The address of the pull request. |
| `state` | `OPEN`, `CLOSED` or `MERGED`. |
| `mergeable` | `MERGEABLE`, `CONFLICTING` or `UNKNOWN`. |
| `isInMergeQueue` | `true` or `false`. |
| `failed` | The list of the names of the failed checks. Only the newest run of each check counts. |
| `checks` | The state of all checks: `SUCCESS`, `PENDING`, `FAILURE`, `ERROR` or `EXPECTED`. `null` when the pull request has no check. |

Example:

```json
{"url": "https://github.com/example/project/pull/7", "state": "OPEN", "mergeable": "MERGEABLE",
 "isInMergeQueue": false, "failed": [], "checks": "SUCCESS"}
```

### The facts for a merge

`forge_pr_facts` prints one line with a space between two values:

```
<state> <head commit> <mergeable> <checks> <work branch>
```

`<checks>` is `NONE` when the pull request has no check. Example:

```
OPEN 0123456789abcdef0123456789abcdef01234567 MERGEABLE SUCCESS main
```

### The open pull requests

`forge_open_prs` prints a JSON list. Each pull request is one object with the keys `number`, `title`, `url`,
`headRefName` (the branch), `headRefOid` (the head commit) and `author` (an object with the key `login`).

## How to add GitLab

1. Copy `github.sh` to `gitlab.sh`.
2. Change each function, so that it calls GitLab. The program `glab` is one way to do that.
3. Print the same words and the same JSON keys as the tables above. Change the words of GitLab to these words.
   For example, a merge request with the state `opened` is `OPEN`.
4. Do not change `gemba-session` or the board.
5. Run `bash -n gitlab.sh`.
6. Set `GEMBA_FORGE=gitlab` for the user that runs the agents.
7. Add a test. `test_the_host_script_uses_the_forge_file_that_the_variable_names` in `../../test_autopilot.py`
   shows how a test runs the script with a forge file.

## Limits

- The board makes its links from GitHub addresses in some places, for example the link of a merged pull request.
  A second forge needs a check of these places.
- The agents use the program `gh` in their own sessions, for example to read the checks of a pull request. The
  rules for the agents (`../AGENTS.md`, `../common.md`) name that program.
