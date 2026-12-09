# Contributing to Gemba Board

You can propose a feature, a fix or a change to this guide. A small fix can start with a pull request.
A large change starts with an issue, so that the design is agreed before the work.

## Where to start

- A question about the install or the use goes to [Discussions](https://github.com/itigges22/gemba-board/discussions).
- An issue with the label `good first issue` is a small task that needs little knowledge of the code.
- To take an issue, write `/claim` as a comment on it. The bot assigns the issue to you, so that two people do not
  do the same work. `/unclaim` releases it. You can hold one issue before your first merged pull request, and two
  after it. A claim with no pull request gets a reminder after 10 days and is released after 14 days.
- Write `Closes #<number>` in the text of your pull request. The bot then knows that the claim is in work.
- Make your change on a branch of your own fork and open a pull request to `main`.

## The first rule: code that a person can read

Human readability and long-term maintainability come first.

- Write code that a person can read from top to bottom and understand without its author.
- Use the plain form, not the clever form. Add an abstraction only when it removes real repetition.
- A test shows in its own body what it sets up, what it does and what it expects.
- More code is not better code. Before you add a file, a function or a test, check that it is necessary.

## Set up and test

You need Python 3.11 or later, Node.js 20.19 or later, `git`, `openssl` and GnuPG (`gpg`, `gpgv`, `gpg-agent`).

```sh
(cd ui && npm ci --ignore-scripts && npm run build)
python3 -m venv .venv
.venv/bin/pip install -c constraints.txt -e . -r requirements-test.txt
.venv/bin/python -m pytest -q -n auto
```

The first line builds the React pages into `gemba/pages/dist`. Git does not hold that folder. The board package
does not install without the built pages, and the board tests read them. Build the pages again after you change a
file in `ui`. `npm run check` in that folder checks the types.

`constraints.txt` holds the exact versions of the packages that the board runs with. `requirements-test.txt` holds
the exact versions of the test tools. CI installs the same way.

The tests make their own synthetic data (keys, ledgers, repositories) in temporary folders. Use only synthetic data
in a test. Tests with real GnuPG run only when you set `GEMBA_NATIVE_GPG_TEST=1`. CI sets it.

After you change a response model in `gemba/pages/page_api.py`, make the page types again:

```sh
.venv/bin/python ui/make_types.py > ui/src/api.ts
```

## Where a file goes

The repository is laid out like a library. [docs/README.md](../docs/README.md) tells where each thing lives, and
[decision record 0003](../docs/decisions/0003-repository-layout.md) gives the rules. Put a new module on the shelf
of its subject in `gemba/`, and its test in the folder of the same name in `tests/gemba/`. Import a module by its
full name, for example `from gemba.work.ledger import Ledger`.

## Complexity limits

Each function in the production Python code has three limits. Test files are not measured at this time.

| Rule | Limit | Tool |
| --- | --- | --- |
| Cyclomatic complexity | 10 or less | `lizard` |
| Length | 60 lines or less | `lizard` |
| Cognitive complexity | 15 or less | `complexipy` |

The length is the number of lines of a function that are not blank and not only a comment.

Run the checks before you push:

```sh
.venv/bin/ruff check .
.venv/bin/python tools/quality/check.py
```

`ruff` finds errors only, such as a name that is not used. It does not change the format of the code.

`tools/quality/baseline.txt` lists the old functions that are above a limit. The baseline only gets shorter.

- Do not add a line to the baseline. Make the new function smaller.
- When you repair an old function, remove its line from the baseline in the same change.
- The check fails when a baseline line has no function above the limit.

## What CI checks

Each pull request must pass these jobs before it can merge:

| Job | What it checks |
| --- | --- |
| `test (3.11)`, `test (3.12)`, `test (3.14)` | The types and the build of the pages, the self-check of the commit graph, and all tests. The tests include the links of the documents: each link in a Markdown file must go to a file that exists. |
| `test-debian-12` | All tests on Debian 12 with its own Python 3.11.2. Raspberry Pi OS has the same Python. |
| `quality` | `ruff`, the complexity limits, the syntax of each shell script, and the export check. |

GitHub also scans the code for security problems (CodeQL).

## A change that needs a decision record

Write a decision record for a change that breaks something for users or that changes more than one part:
an authorization rule, a database migration, the interface to a tool or to a repository host.
Copy [docs/decisions/template.md](../docs/decisions/template.md), fill it in, and merge it before or with the change.

## Review

1. A maintainer reads each new issue and pull request. The maintainer accepts it, asks for a decision record, or
   closes it with the reason.
2. A reviewer who is not the author reads the change.
3. The `tests` workflow must pass on the exact commit. A later push needs a new review and a new test run.
4. A maintainer merges the change. The pull request becomes one commit on `main`.

## Commits

The author of a commit is a person. Do not add a `Co-Authored-By` line for an AI tool, and do not add a line that
says a tool generated the text. You can use any tool to write a change, but you are responsible for it.

## Conduct

The [code of conduct](../CODE_OF_CONDUCT.md) applies to each issue, pull request and discussion. It also tells how
to report a conduct problem privately.

## Security

Report a security problem privately, as [SECURITY.md](SECURITY.md) describes.

## Check before a push

`tools/export_check.py` reads each file version and each commit message of the branches that you name. It finds
keys, access tokens, private network addresses and home folders. Run it before you push a new branch:

```sh
python3 tools/export_check.py --accept tools/export_accept.txt <branch>...
```

The file `tools/export_accept.txt` holds the findings that a maintainer checked and found harmless, such as a test
address. Without it, the check reports those findings as open. The last line must be `result: 0 open findings`.

It lists each finding by rule and location and never prints the value. Remove a real key or token and replace it
at its source. Do not accept one.
