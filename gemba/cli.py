"""The `gemba` command: start the board on this computer.

    gemba start              the board in the background, on http://localhost:8080. You can close the terminal
    gemba stop               stop the board that gemba start started
    gemba serve              the board in this terminal, until you push Ctrl+C
    gemba serve --help       the options. gemba start takes the same options
    gemba update             get the newest board, for a board that install.sh installed, and start a board in
                             the background again

docs/commands.md tells each command to the user.

The data folder holds all that the board keeps: its databases and its SSH key. A new data folder gives a new board,
and the board then prints the address of its set-up page and the set-up code.
"""
import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import uvicorn

from gemba.accounts import first_run
from gemba import jobs
from gemba.measures.feeds import read_enrollment
from gemba.vault.operator_receipts import OperatorReceipts
from gemba.work.protection import GPG, _fingerprint
from gemba.pages.web import create_app


def default_data():
    """The data folder when the option --data is not given: $GEMBA_DATA, or gemba-data in the folder of a board that
    install.sh installed, or gemba-data in this folder. The installed board thus finds its data from any folder."""
    if os.environ.get("GEMBA_DATA"):
        return Path(os.environ["GEMBA_DATA"])
    installed = Path(sys.prefix).parent
    return (installed if (installed / "install.sh").exists() else Path()) / "gemba-data"


def serve_options(argv=None):
    parser = argparse.ArgumentParser(prog="gemba", description="Run the Gemba Board.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("update", help="get the newest board, for a board that install.sh installed")
    commands.add_parser("stop", help="stop the board that gemba start started")
    for name, text in (("serve", "start the board and its scheduled jobs in this terminal"),
                       ("start", "start the board in the background, with the options of gemba serve")):
        serve_arguments(commands.add_parser(name, help=text))
    return parser.parse_args(argv)


def serve_arguments(serve):
    serve.add_argument("--data", type=Path, default=default_data(),
                       help="the data folder (default: $GEMBA_DATA, or gemba-data in the folder of the board)")
    serve.add_argument("--host", default="127.0.0.1",
                       help="the address to listen on (default: 127.0.0.1, this computer only)")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--origin", help="the address that people open, when it is not http://localhost:<port>. "
                                        "It must start with https:// when other computers reach the board")
    serve.add_argument("--project", default="main", help="the name of the board's first project (default: main)")


def first_run_text(options, origin, access):
    """What a new board prints at its start, or "" for a board that has an account."""
    if not first_run.needed(access):
        return ""
    return (f"This board has no account. Open {origin}/setup and make the first account.\n"
            f"Set-up code: {first_run.setup_code(options.data.resolve())}")


def board_app(options, origin):
    """The board, with the optional parts that these environment variables turn on:

    GEMBA_FEED_REGISTRY                               the file that names the measures feeds of each project
    GEMBA_UPSTREAM_KEYRING, GEMBA_UPSTREAM_SIGNER  the signer that verifies delivery receipts
    GEMBA_OPERATOR_RECEIPTS                           the vault: a second machine keeps a signed receipt of each edit
    """
    keyring, signer = os.environ.get("GEMBA_UPSTREAM_KEYRING"), os.environ.get("GEMBA_UPSTREAM_SIGNER")
    if bool(keyring) != bool(signer):
        raise ValueError("Configure the upstream signer keyring and fingerprint together")
    registry = os.environ.get("GEMBA_FEED_REGISTRY")
    app = create_app(root=options.data, project=options.project, origin=origin,
                     feed_resolver=(lambda project, source: read_enrollment(registry, project, source)) if registry else None,
                     upstream_crypto=GPG(keyring) if keyring else None,
                     upstream_signer=_fingerprint(signer) if signer else None)
    receipts = os.environ.get("GEMBA_OPERATOR_RECEIPTS")
    if receipts:
        app.state.operator_receipts = OperatorReceipts.from_config(options.data.resolve(), app.state.ledger, Path(receipts))
        if app.state.operator_receipts is None:
            raise RuntimeError("The vault for the receipts is not available")
    return app


def update():
    """Update a board that install.sh installed: the script gets the new code, builds the pages and installs the
    board again. The data folder stays as it is. A board that gemba start started then starts again with the new
    code. Returns the exit code of the script."""
    folder = Path(sys.prefix).parent  # install.sh makes the Python environment in the folder of the code
    script = folder / "install.sh"
    if not script.exists():
        print("This board was not installed with install.sh. Get the new code and install the board again.")
        return 1
    # The script comes on the standard input, because the update replaces the file install.sh during its run.
    done = subprocess.run(["bash", "-s"], input=script.read_bytes(), env={**os.environ, "GEMBA_DIR": str(folder), "GEMBA_NO_START": "1"})
    if done.returncode:
        return done.returncode
    if tmux("has-session", "-t", "=" + BACKGROUND).returncode == 0:
        # tmux runs the command of the session again, with the options that gemba start gave it.
        tmux("respawn-pane", "-k", "-t", "=" + BACKGROUND + ":")
        print("The board is updated. The board in the background started again with the new version.")
    else:
        print("The board is updated. If it runs in a terminal, stop it there and start it again.")
    return 0


BACKGROUND = "gemba-board"  # the tmux session of a board that runs in the background


def tmux(*words):
    return subprocess.run(["tmux", *words], capture_output=True, text=True)


def start(words):
    """Start `gemba serve` with these options in a tmux session, so that the board runs after the terminal closes.
    Prints what the board printed at its start. Returns the exit code."""
    if tmux("has-session", "-t", "=" + BACKGROUND).returncode == 0:
        print("The board already runs in the background. Stop it with: gemba stop")
        return 1
    # A tmux server that already runs does not give its sessions the variables of this terminal.
    variables = [f"{name}={value}" for name, value in os.environ.items() if name == "PATH" or name.startswith("GEMBA_")]
    # A wide window, so that tmux does not break the lines that the board prints.
    made = tmux("new-session", "-d", "-x", "200", "-y", "50", "-s", BACKGROUND, "-c", os.getcwd(),
                shlex.join(["env", *variables, sys.argv[0], "serve", *words]))
    if made.returncode:
        print("tmux did not start the board. " + made.stderr.strip())
        return 1
    # The board prints its address and then the line of its web server. A slow computer needs some seconds for that.
    # A board that cannot start ends its session.
    for _ in range(120):
        time.sleep(0.5)
        shown = tmux("capture-pane", "-p", "-t", "=" + BACKGROUND + ":")
        if shown.returncode:
            print("The board did not start. Run this command to see the cause: gemba serve " + shlex.join(words))
            return 1
        if "Uvicorn running" in shown.stdout:
            break
    print(shown.stdout.strip())
    print(f"The board runs in the background. Stop it with: gemba stop\nSee its output with: tmux attach -t {BACKGROUND}")
    return 0


def stop():
    if tmux("kill-session", "-t", "=" + BACKGROUND).returncode:
        print("No board runs in the background.")
        return 1
    print("The board is stopped.")
    return 0


def main(argv=None):
    words = sys.argv[1:] if argv is None else argv
    options = serve_options(words)
    if options.command == "update":
        return update()
    if options.command == "stop":
        return stop()
    if options.command == "start":
        return start(words[1:])
    origin = options.origin or f"http://localhost:{options.port}"
    os.umask(0o077)  # only the board's user reads the data folder
    app = board_app(options, origin)
    print(f"Gemba Board: {origin}  (data folder: {options.data.resolve()})")
    print(first_run_text(options, origin, app.state.access), flush=True)
    jobs.start(options.data.resolve(), origin)
    uvicorn.run(app, host=options.host, port=options.port, access_log=False, proxy_headers=False)
