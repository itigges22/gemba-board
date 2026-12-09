"""Tests of gemba-race. They use fake go, uname, curl, zig and qemu programs, so they need no Go and no arm64 host."""
import os
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host/gemba-race"


def make_program(folder, name, text):
    path = folder / name
    path.write_text(text)
    path.chmod(0o755)
    return path


def run_script(tmp_path, *args, os_name="Linux", machine="x86_64", with_go=True, cache=None,
               system_path=True):
    """Run gemba-race with a fake uname and go. Return the result and the files where the fakes write."""
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    go_args = tmp_path / "go-args.txt"
    go_env = tmp_path / "go-env.txt"
    make_program(bin_folder, "uname", f"""#!/bin/sh
case "$1" in
  -s) echo {os_name} ;;
  -m) echo {machine} ;;
  *) echo {os_name} ;;
esac
""")
    if with_go:
        make_program(bin_folder, "go", f"""#!/bin/sh
printf '%s\\n' "$*" > {go_args}
printf '%s|%s|%s|%s\\n' "$GOOS" "$GOARCH" "$CGO_ENABLED" "$CC" > {go_env}
""")
    # A broken qemu on PATH must not hide the cached one. It also keeps the tests the same on a machine that has qemu.
    make_program(bin_folder, "qemu-x86_64", "#!/bin/sh\nexit 1\n")
    if system_path:
        path = os.pathsep.join([str(bin_folder), "/usr/bin", "/bin"])
    else:
        # The test runner may have a real go. A short PATH keeps it out; bash is still needed for the shebang.
        (bin_folder / "bash").symlink_to(shutil.which("bash"))
        path = str(bin_folder)
    env = {
        "PATH": path,
        "HOME": str(tmp_path / "home"),
        "GEMBA_RACE_CACHE": str(cache or tmp_path / "cache"),
    }
    result = subprocess.run([str(SCRIPT), *args], env=env, capture_output=True, text=True)
    return result, go_args, go_env


def test_help_needs_no_go_and_prints_the_examples(tmp_path):
    result, go_args, _ = run_script(tmp_path, "--help", with_go=False)

    assert result.returncode == 0
    assert "gemba-race ./..." in result.stdout
    assert not go_args.exists()


def test_a_missing_go_is_a_clear_error(tmp_path):
    result, go_args, _ = run_script(tmp_path, ".", with_go=False, system_path=False)

    assert result.returncode == 2
    assert "program go is missing" in result.stderr
    assert not go_args.exists()


def test_another_host_is_refused_with_a_clear_message(tmp_path):
    result, go_args, _ = run_script(tmp_path, ".", os_name="FreeBSD", machine="amd64")

    assert result.returncode == 2
    assert "not supported" in result.stderr
    assert not go_args.exists()


def test_amd64_runs_go_test_race_with_the_arguments(tmp_path):
    result, go_args, _ = run_script(tmp_path, "-count=1", "./...")

    assert result.returncode == 0
    assert go_args.read_text() == "test -race -count=1 ./...\n"


def test_no_argument_means_all_packages(tmp_path):
    result, go_args, _ = run_script(tmp_path)

    assert result.returncode == 0
    assert go_args.read_text() == "test -race ./...\n"


def test_arm64_uses_the_cached_zig_and_qemu_for_an_amd64_test_binary(tmp_path):
    cache = tmp_path / "cache"
    (cache / "zig-0.17.1").mkdir(parents=True)
    zig_args = tmp_path / "zig-args.txt"
    make_program(cache / "zig-0.17.1", "zig", f"#!/bin/sh\nprintf '%s\\n' \"$*\" > {zig_args}\n")
    make_program(cache, "qemu-x86_64", """#!/bin/sh
if [ "$1" = "--version" ]; then echo "qemu-x86_64 1"; exit 0; fi
exit 0
""")

    result, go_args, go_env = run_script(tmp_path, "-count=1", ".", machine="aarch64", cache=cache)

    assert result.returncode == 0
    assert "downloads" not in result.stderr
    assert go_args.read_text() == f"test -race -exec {cache}/qemu-x86_64 -count=1 .\n"
    assert go_env.read_text() == f"linux|amd64|1|{cache}/zigcc\n"
    assert os.access(cache / "zigcc", os.X_OK)

    wrapper = subprocess.run([str(cache / "zigcc"), "-v"], capture_output=True, text=True)
    assert wrapper.returncode == 0
    assert zig_args.read_text() == "cc -target x86_64-linux-musl -v\n"


def test_a_cache_path_with_a_shell_sign_needs_no_escape(tmp_path):
    cache = tmp_path / "cache$dollar"
    (cache / "zig-0.17.1").mkdir(parents=True)
    zig_args = tmp_path / "zig-args.txt"
    make_program(cache / "zig-0.17.1", "zig", f"#!/bin/sh\nprintf '%s\\n' \"$*\" > {zig_args}\n")
    make_program(cache, "qemu-x86_64", """#!/bin/sh
if [ "$1" = "--version" ]; then echo "qemu-x86_64 1"; exit 0; fi
exit 0
""")

    result, _, go_env = run_script(tmp_path, ".", machine="aarch64", cache=cache)

    assert result.returncode == 0
    assert go_env.read_text() == f"linux|amd64|1|{cache}/zigcc\n"
    wrapper = subprocess.run([str(cache / "zigcc"), "-v"], capture_output=True, text=True)
    assert wrapper.returncode == 0
    assert zig_args.read_text() == "cc -target x86_64-linux-musl -v\n"


def test_a_cache_path_with_a_space_is_refused_with_a_clear_message(tmp_path):
    result, go_args, _ = run_script(tmp_path, ".", machine="aarch64", cache=tmp_path / "cache with a space")

    assert result.returncode == 2
    assert "without a space" in result.stderr
    assert not go_args.exists()


def test_a_zig_download_with_the_wrong_checksum_stops_before_any_test(tmp_path):
    cache = tmp_path / "cache"
    bin_folder = tmp_path / "bin"
    bin_folder.mkdir()
    make_program(bin_folder, "uname", "#!/bin/sh\ncase \"$1\" in -s) echo Linux ;; -m) echo aarch64 ;; esac\n")
    make_program(bin_folder, "go", "#!/bin/sh\nexit 0\n")
    make_program(bin_folder, "curl", """#!/bin/sh
output=
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-o" ]; then output=$2; shift; fi
  shift
done
printf 'not a tarball\\n' > "$output"
""")
    env = {
        "PATH": os.pathsep.join([str(bin_folder), "/usr/bin", "/bin"]),
        "HOME": str(tmp_path / "home"),
        "GEMBA_RACE_CACHE": str(cache),
    }

    result = subprocess.run([str(SCRIPT), "."], env=env, capture_output=True, text=True)

    assert result.returncode == 2
    assert "correct checksum" in result.stderr
