from pathlib import Path
import time

import pytest

from gemba import cli
from gemba.accounts.access import password_hash
from gemba.work.protection import GPG

OPTIONAL = ("GEMBA_FEED_REGISTRY", "GEMBA_UPSTREAM_KEYRING", "GEMBA_UPSTREAM_SIGNER", "GEMBA_OPERATOR_RECEIPTS")


@pytest.fixture
def no_optional_parts(monkeypatch):
    for name in OPTIONAL:
        monkeypatch.delenv(name, raising=False)


def options(tmp_path, *words):
    return cli.serve_options(["serve", "--data", str(tmp_path / "data"), *words])


def test_serve_uses_this_computer_only_and_the_project_main_when_no_option_is_given(tmp_path):
    chosen = options(tmp_path)
    assert (chosen.host, chosen.port, chosen.project, chosen.origin) == ("127.0.0.1", 8080, "main", None)


def test_a_new_data_folder_gives_a_board_that_prints_its_set_up_page_and_code(tmp_path, no_optional_parts):
    chosen = options(tmp_path)
    app = cli.board_app(chosen, "http://localhost:8080")

    text = cli.first_run_text(chosen, "http://localhost:8080", app.state.access)
    code = (tmp_path / "data" / "setup-code").read_text()
    assert text == ("This board has no account. Open http://localhost:8080/setup and make the first account.\n"
                    f"Set-up code: {code}")

    app.state.access.enroll("maria", password_hash("a long password"), "main", "owner")
    assert cli.first_run_text(chosen, "http://localhost:8080", app.state.access) == ""


def test_a_board_for_other_computers_needs_an_https_origin(tmp_path, no_optional_parts):
    with pytest.raises(ValueError, match="Configure the exact board origin"):
        cli.board_app(options(tmp_path), "http://board.example.test")
    cli.board_app(options(tmp_path), "https://board.example.test")


def test_the_vault_setting_stops_the_start_when_the_vault_is_not_available(tmp_path, no_optional_parts, monkeypatch):
    monkeypatch.setenv("GEMBA_OPERATOR_RECEIPTS", str(tmp_path / "missing.json"))
    with pytest.raises((RuntimeError, ValueError)):
        cli.board_app(options(tmp_path), "http://localhost:8080")


def test_the_upstream_signer_needs_its_keyring_and_its_fingerprint_together(tmp_path, no_optional_parts, monkeypatch):
    keyring = tmp_path / "upstream-keyring"
    keyring.mkdir()
    monkeypatch.setenv("GEMBA_UPSTREAM_KEYRING", str(keyring))
    with pytest.raises(ValueError, match="keyring and fingerprint together"):
        cli.board_app(options(tmp_path), "http://localhost:8080")

    monkeypatch.setenv("GEMBA_UPSTREAM_SIGNER", "a" * 40)
    workflow = cli.board_app(options(tmp_path), "http://localhost:8080").state.workflow
    assert isinstance(workflow.upstream_crypto, GPG) and workflow.upstream_crypto.home == keyring.resolve()
    assert workflow.upstream_signer == "A" * 40


def test_update_runs_the_install_script_of_the_folder_and_does_not_start_the_board(tmp_path, monkeypatch, capsys):
    (tmp_path / "install.sh").write_text('echo "$GEMBA_DIR $GEMBA_NO_START" > "$GEMBA_DIR/ran"\n')
    monkeypatch.setattr("sys.prefix", str(tmp_path / ".venv"))
    monkeypatch.setattr(cli, "BACKGROUND", f"gemba-test-{tmp_path.name}")  # not a real board on this computer

    assert cli.main(["update"]) == 0

    assert (tmp_path / "ran").read_text() == f"{tmp_path} 1\n"
    assert "If it runs in a terminal, stop it there and start it again." in capsys.readouterr().out


def test_update_starts_a_board_in_the_background_again(tmp_path, monkeypatch, capsys):
    (tmp_path / "install.sh").write_text("exit 0\n")
    monkeypatch.setattr("sys.prefix", str(tmp_path / ".venv"))
    monkeypatch.setattr(cli, "BACKGROUND", f"gemba-test-{tmp_path.name}")
    # A stand-in for the board: each start adds one line to a file.
    cli.tmux("new-session", "-d", "-s", cli.BACKGROUND, f"echo started >> {tmp_path}/starts; sleep 60")

    assert cli.main(["update"]) == 0

    assert "started again with the new version" in capsys.readouterr().out
    for _ in range(50):  # the new start writes its line a moment later
        if (tmp_path / "starts").read_text().count("started") == 2:
            break
        time.sleep(0.1)
    assert (tmp_path / "starts").read_text() == "started\nstarted\n"
    assert cli.main(["stop"]) == 0


def test_update_tells_when_the_board_was_installed_in_another_way(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.prefix", str(tmp_path / ".venv"))
    assert cli.main(["update"]) == 1
    assert "This board was not installed with install.sh." in capsys.readouterr().out


def test_an_installed_board_finds_its_data_folder_from_any_other_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMBA_DATA", raising=False)
    monkeypatch.setattr(cli.sys, "prefix", str(tmp_path / "board" / ".venv"))
    monkeypatch.chdir(tmp_path)
    assert cli.default_data() == Path("gemba-data")  # not installed with install.sh: the folder of the start

    (tmp_path / "board").mkdir()
    (tmp_path / "board" / "install.sh").touch()
    assert cli.default_data() == tmp_path / "board" / "gemba-data"


def test_start_runs_the_board_in_the_background_and_stop_ends_it(tmp_path, monkeypatch, capsys):
    # A stand-in for the command gemba: it prints its words and then stays, as the board does.
    command = tmp_path / "gemba"
    command.write_text('#!/bin/sh\necho "stand-in board: $*"\necho "Uvicorn running"\nsleep 60\n')
    command.chmod(0o755)
    monkeypatch.setattr(cli.sys, "argv", [str(command)])
    monkeypatch.setattr(cli, "BACKGROUND", f"gemba-test-{tmp_path.name}")

    assert cli.main(["stop"]) == 1
    assert cli.main(["start", "--port", "8123"]) == 0
    assert "stand-in board: serve --port 8123" in capsys.readouterr().out
    assert cli.main(["start"]) == 1  # a second board is refused
    assert "already runs" in capsys.readouterr().out
    assert cli.main(["stop"]) == 0
    assert cli.main(["stop"]) == 1
