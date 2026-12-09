<p align="center">
  <img src="docs/assets/banner.png" alt="Gemba Board" width="720">
</p>

<p align="center">
  <b>A board that runs AI coding agents against your repository.</b><br>
  You add the work. The agents plan it, build it, review it and merge it.
</p>

<p align="center">
  <a href="https://github.com/itigges22/gemba-board/actions/workflows/tests.yml"><img src="https://github.com/itigges22/gemba-board/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="docs/assets/badges/licence.svg" alt="Apache-2.0 licence"></a>
  <img src="docs/assets/badges/python.svg" alt="Python 3.11 and 3.12">
  <img src="docs/assets/badges/status.svg" alt="Status: before 0.1.0">
  <a href=".github/CONTRIBUTING.md"><img src="docs/assets/badges/pull-requests.svg" alt="Pull requests welcome"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#what-you-get">What you get</a> ·
  <a href="#guides">Guides</a> ·
  <a href="#status">Status</a>
</p>

---

"Gemba" (現場) is the place where the work is done. Gemba Board shows that place for a team of AI coding agents. You
see each item, each agent and each step, and you answer only the questions that need a person.

The board runs on your own computer. It uses the agent tools that you already have, signed in to your own accounts.

<p align="center">
  <img src="docs/assets/screenshots/factory-floor.jpg" alt="The Factory floor: what the agents do now, what they finished and what comes next" width="860">
</p>

<p align="center">
  <img src="docs/assets/screenshots/code.jpg" alt="The Code page: the file tree and the editor, with the work branch on GitHub and the local work of an agent" width="860">
</p>

## Quick start

One command installs the board and starts it, on macOS, Debian, Ubuntu and Raspberry Pi OS (64-bit):

```sh
curl -fsSL https://raw.githubusercontent.com/itigges22/gemba-board/main/install.sh | bash
```

The command installs the programs that are missing, puts the board in the folder `~/gemba-board` and starts it in the
background. You also need one agent tool, signed in: Claude Code, Codex, Antigravity or OpenCode.

After the install, three commands run the board:

| Command | What it does |
|---|---|
| `gemba start` | Starts the board in the background. You can close the terminal. |
| `gemba stop` | Stops the board. |
| `gemba update` | Gets the newest version. A board in the background starts again with it. |

[Commands](docs/commands.md) tells each command and its options.

Then:

1. Open http://localhost:8080 . Type the set-up code that the command printed.
2. Make your account and name your GitHub repository, for example `octocat/hello-world`.
3. The board checks your set-up and names the step for each thing that is not ready.
4. Turn the autopilot on, and add a work item on the Factory floor.

The [quick start guide](docs/quick-start.md) has each step in detail.

**With Docker:** `docker compose up` starts the board. The image does not contain the agent tools, so add a
[node](docs/nodes.md) that has them.

## How it works

```mermaid
flowchart LR
    add([You add a work item]) --> plan
    plan["<b>Plan</b><br>an agent writes the plan"] --> build
    build["<b>Build</b><br>an agent opens the pull request"] --> review
    review["<b>Review</b><br>a second agent reads it"] --> merge
    review -- changes needed --> build
    merge["<b>Merge</b><br>the board, after the checks"] --> done([Completed])
    plan -. a question that needs a person .-> you([My actions])
    build -.-> you
    review -.-> you

    classDef stage fill:#ffffff,stroke:#111111,color:#111111
    classDef person fill:#a4161a,stroke:#a4161a,color:#ffffff
    class plan,build,review,merge stage
    class add,you,done person
```

Each agent is a usual session of your agent tool in `tmux`, in its own `git` worktree. The board starts the session,
reads its report and decides the next step. [How the factory works](docs/autopilot-factory.md) gives the full rules.

## What you get

| | |
|---|---|
| **Factory floor** | One page shows what the agents do now, what they finished and what comes next. |
| **Autopilot** | The board starts the sessions, limits how many run and stops at your usage limit. |
| **Your tools** | Claude Code, Codex, Antigravity and OpenCode. One [adapter file](gemba/agents/agent_host/harnesses/README.md) adds a tool. |
| **Plans** | Give the factory a plan as it is: Word, PowerPoint, PDF, pictures or text. An agent reads it and asks you its questions. |
| **Code** | A code editor on the board. It shows the work branch as it is on GitHub and the local work of each agent, with a file tree, a search and colours for each language. Change a file and save it. Pictures, PDF and Markdown show as they look. |
| **History** | The commit graph of the repository: each branch in its own colour, each commit with the files that it changed and the lines that it added and removed. |
| **Agents page** | Each session with its model, each background agent and each scheduled job. |
| **Nodes** | Run the agents on this computer, or on [other machines](docs/nodes.md) through SSH. |
| **Accounts and roles** | Owner, maintainer, member and viewer. You manage them in [Settings](docs/roles.md). |
| **Measures** | Quality, flow of work and token use, with no set-up. The board reads the automatic checks (CI) and the security alerts of your repository from GitHub, and it measures the complexity of your code itself. |
| **Notices** | A message on your phone through ntfy when an item needs you. |
| **One data folder** | SQLite files in one folder. A copy of the folder is a backup. |

## Guides

- [Quick start on one computer](docs/quick-start.md)
- [Commands: start, stop and update](docs/commands.md)
- [Run the agents on a second machine](docs/nodes.md)
- [Accounts and roles](docs/roles.md)
- [How the factory works](docs/autopilot-factory.md)
- [Add an agent tool](gemba/agents/agent_host/harnesses/README.md)
- [Add a repository host](gemba/agents/agent_host/forges/README.md)
- [The vault, an optional second machine](docs/vault.md)
- [All documents](docs/README.md)

## Status

Gemba Board works, and it is new. It is before its first release, `0.1.0`. The agents change your repository only
through pull requests. Start with a repository where a wrong pull request does no harm, and protect your main branch.

| Part | Now |
|---|---|
| Start with one command on one computer | Yes. The install is tested on macOS and on a Raspberry Pi with Raspberry Pi OS (64-bit). |
| Work items, the Factory floor, measures and alerts | Yes |
| Agent sessions with Claude Code, Codex, Antigravity and OpenCode | Yes. A [rehearsal](docs/rehearsal.md) with a stand-in agent runs one item from capture to merge. With Claude Code on macOS, real items went from capture to a merged pull request on a real repository. The other three tools start and report, but they do not yet have a full real run. Tell us in an issue what you find. |
| GitHub repositories | Yes |
| GitLab repositories | Not yet. One file holds all calls to the repository host, so GitLab is one more file. |
| Agents on other machines through SSH | You add a node in Settings and test the connection. |

The board listens only on your computer. To open it to other computers, put an HTTPS proxy before it and start it
with `--origin https://your-address`.

## Contribute

```sh
(cd ui && npm ci --ignore-scripts && npm run build)
python3 -m venv .venv
.venv/bin/pip install -c constraints.txt -e . -r requirements-test.txt
.venv/bin/python -m pytest -q -n auto
```

The tests also need `openssl` and GnuPG. [CONTRIBUTING.md](.github/CONTRIBUTING.md) gives the rules of a change, and
[docs/README.md](docs/README.md) tells where each thing lives. Report a security problem as
[SECURITY.md](.github/SECURITY.md) says.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
