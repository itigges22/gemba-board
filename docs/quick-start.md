# Quick start on one computer

This guide starts the board on one computer and connects one GitHub repository. The agents run on the same computer.

## 1. What you need

- Python 3.11 or later, Node.js 20.19 or later, `git`, `tmux` and `bash` 4 or later. macOS has an older `bash`: install a new one, for example with Homebrew.
- The GitHub command line program `gh`, signed in to an account that can push to your repository.
- One agent tool or more, signed in: Claude Code (`claude`), Codex (`codex`), Antigravity (`agy`) or OpenCode (`opencode`).

On Debian, Ubuntu or Raspberry Pi OS (64-bit), this command installs the programs, without Node.js and the agent
tool:

```sh
sudo apt install git tmux gh python3-venv
```

Then run `node --version`. If Node.js is missing or older than 20.19, install a newer one from
https://nodejs.org/en/download . Sign in to GitHub with `gh auth login`.

With Docker you need only Docker for the board. The Docker image does not contain the agent tools, so add a
[node](nodes.md) that has them.

## 2. Start the board

One command does the steps 1 and 2 on macOS, Debian, Ubuntu and Raspberry Pi OS (64-bit). It installs the programs
that are missing, puts the board in the folder `~/gemba-board` and starts it. A second run updates the board.

```sh
curl -fsSL https://raw.githubusercontent.com/itigges22/gemba-board/main/install.sh | bash
```

The command starts the board in the background and prints its address and the set-up code. You can close the
terminal. These commands run the board after that:

| Command | What it does |
| --- | --- |
| `gemba start` | Starts the board in the background. You can close the terminal. Run it again after a restart of the computer. |
| `gemba stop` | Stops the board. |
| `gemba update` | Gets the newest version. A board in the background starts again with it. The data folder stays as it is. |

The board looks for a newer version each hour. When one exists, the top of each page tells the owner.
[Commands](commands.md) tells each command, and what to do when your terminal does not find `gemba`.

To do the steps by hand:

```sh
git clone https://github.com/itigges22/gemba-board
cd gemba-board
(cd ui && npm ci --ignore-scripts && npm run build)
python3 -m venv .venv
.venv/bin/pip install -c constraints.txt .
.venv/bin/gemba start
```

A board that you install by hand has its command at `.venv/bin/gemba`.

With Docker, run `docker compose up` in the folder of the repository.

The command prints the address of the board and a set-up code.

The board listens only on its own computer. If the board runs on a second computer, such as a Raspberry Pi, make
a tunnel from your own computer and then open http://localhost:8080 there:

```sh
ssh -L 8080:localhost:8080 <user>@<address of the second computer>
```

## 3. Make the first account

1. Open http://localhost:8080 . A new board shows the set-up page.
2. Type the set-up code, a name for your account and a password of 12 characters or more.
3. Type your repository as GitHub names it, for example `octocat/hello-world`, and the branch that receives the work.

The board signs you in. This account is the owner of the project.

## 4. Check the set-up

The board opens the page "Check the set-up". The page shows each thing that the agents need: `git`, `tmux`, the
sign-in of `gh`, the repository, the work branch and each agent tool that the board found.

1. Do the step of each line that is not ready. Then load the page again.
2. An agent reports its work to the board through a small plugin. Push "Register the plugin" for each tool.
3. If the repository has no automatic checks (CI), the page offers one work item in which the agents add them.
   GitHub Actions can cost money for a private repository. Clear the box if you do not want the item.

The factory uses each agent tool that is ready, and each tool runs its usual model. For better results, open
Settings, Keys. There you enter a free key of [Artificial Analysis](https://artificialanalysis.ai), and the board
then chooses the best model for each kind of work. Or you choose the model of each kind of work yourself in
Settings, Agents, Models.

The page Quality needs no set-up. The board reads the automatic checks (CI) and the open security alerts of the work
branch from GitHub, and it measures the code itself.

You can open the page again at any time: http://localhost:8080/setup/checks .

Your theme (light or dark), the density of the pages and your time zone are in "Personal settings", in the account
menu at the top right.

## 5. Give the factory work

1. On the page "Check the set-up", turn the autopilot on.
2. On the Factory floor, add a work item. Write what you want and how you know that it is done. If you have a
   plan as a document, slides or pictures, give the files to the factory on the page Plans.
3. The board starts a session that plans the item. Then sessions build it, review it and merge the pull request.
4. The Agents page shows each session, each background agent and each scheduled job.
5. The Code page shows the files of your repository: the work branch as it is on GitHub, and the local work of each
   agent. You can change a file there. "History" shows the commit graph and what each commit changed. When GitHub
   does not allow a direct change of the work branch, the board opens a pull request with your change.
6. The Quality page shows the automatic checks (CI) of the work branch and the board's own measure of the code.
7. My actions shows each question that needs you. You get nothing there when the agents can decide.

## 6. Options and other computers

`gemba start` and `gemba serve` take options for the data folder, the port and the address.
[Commands](commands.md) lists them.

The board listens only on its own computer. To open the board to other computers, put an HTTPS proxy before it and
give its address with `--origin`.

Protect the data folder and each backup of it. The folder holds the password hashes of the accounts, the SSH key
of the board and the ntfy tokens of the phones. The tokens are not encrypted. Only the user of the board must be
able to read the folder.

## 7. Phone notices (optional)

The board can send a short ping to your phone through [ntfy](https://ntfy.sh) when you have an action. The ping
holds no text of the item. Set your phone in Settings, in the part "Phones".

## Next steps

- [Commands: start, stop and update](commands.md)
- [Run the agents on a second machine](nodes.md)
- [Accounts and roles](roles.md)
- [Add an agent tool](../gemba/agents/agent_host/harnesses/README.md)
- [How the factory works](autopilot-factory.md)
