# Commands

The board has one command, `gemba`. `install.sh` puts it in the folder `~/.local/bin`, so you can run it from any
folder. If your terminal does not find `gemba`, open a new terminal. On macOS, the folder `~/.local/bin` is not
in the `PATH` at first: `install.sh` prints the one line that adds it. You can always use the full path:
`~/gemba-board/.venv/bin/gemba`.

| Command | What it does |
| --- | --- |
| `gemba start` | Starts the board in the background. It prints the address of the board and then returns. You can close the terminal. |
| `gemba stop` | Stops the board that `gemba start` started. |
| `gemba update` | Gets the newest version of the board and installs it. If the board runs in the background, the command starts it again with the new version. |
| `gemba serve` | Starts the board in this terminal. The board stops when you push Ctrl+C or close the terminal. Use this to see an error at the start. |
| `gemba serve --help` | Shows the options. |

## The usual day

```sh
gemba start      # one time, and again after a restart of the computer
gemba update     # when the top of a page tells you that a newer version exists
gemba stop       # only when you want the board off
```

The board looks for a newer version each hour. When one exists, the top of each page tells the owner.

`gemba update` works for a board that `install.sh` installed. It does not change the data folder. For a board that
you installed by hand, get the new code with `git pull` and do the install steps of the
[quick start](quick-start.md) again.

## The board in the background

`gemba start` runs the board in a `tmux` session with the name `gemba-board`.

- To see what the board prints, run `tmux attach -t gemba-board`. To leave that view and keep the board on, push
  Ctrl+B and then D.
- If the board does not start, run `gemba serve` in place of `gemba start`. The terminal then shows the error.
- The board does not start by itself after a restart of the computer. Run `gemba start` again.

## Options of `gemba start` and `gemba serve`

The two commands take the same options.

| Option | Default | Use |
| --- | --- | --- |
| `--data` | `gemba-data` in the folder of the board | The folder for all data of the board. A board that you installed by hand, without `install.sh`, uses `gemba-data` in the folder where you start it. Make a copy of this folder as your backup. The variable `GEMBA_DATA` also names this folder. |
| `--port` | `8080` | The port that the board listens on. |
| `--host` | this computer only | The address that the board listens on. |
| `--origin` | `http://localhost:<port>` | The address that people open. It must start with `https://` when other computers reach the board. |
| `--project` | `main` | The name of the first project. |

To open the board to other computers, put an HTTPS proxy before it and give its address with `--origin`.

## A forgotten password

The second command, `gemba-admin`, changes the accounts from the terminal of the computer that runs the board.
You need it when no person can sign in. This command gives the account a new password:

```sh
~/gemba-board/.venv/bin/gemba-admin --data-root ~/gemba-board/gemba-data --name <account> reset-password
```

The command asks for the new password, of 12 characters or more. For each other change of an account, use the
Settings page, in the group "People and access" ([Accounts and roles](roles.md)).
