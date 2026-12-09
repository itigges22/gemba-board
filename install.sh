#!/usr/bin/env bash
# Installs Gemba Board in one step and starts it:
#
#   curl -fsSL https://raw.githubusercontent.com/itigges22/gemba-board/main/install.sh | bash
#
# The script installs the programs that are missing (on Debian, Ubuntu and Raspberry Pi OS with apt, on macOS with
# Homebrew), gets the code into ~/gemba-board, builds the pages, installs the board and starts it in the background. A second run
# updates the board, and so does the command: gemba update. The script also puts the command gemba in ~/.local/bin.
# The page "Check the set-up" of the board then names each step that only you can do: the
# sign-in of gh and of your agent tool.
#
# GEMBA_DIR names another folder. GEMBA_NO_START=1 installs the board and does not start it.
set -euo pipefail

folder=${GEMBA_DIR:-$HOME/gemba-board}
repository=https://github.com/itigges22/gemba-board

say() { echo "gemba install: $*"; }
stop() { echo "gemba install: $*" >&2; exit 1; }
missing() { ! command -v "$1" > /dev/null; }

# ---- The programs that the board and the agents need. ----
install_programs() {
  local wanted=()
  if command -v apt-get > /dev/null; then
    if missing git; then wanted+=(git); fi
    if missing tmux; then wanted+=(tmux); fi
    if missing gh; then wanted+=(gh); fi
    if missing curl; then wanted+=(curl); fi
    if missing xz; then wanted+=(xz-utils); fi
    # Debian has the venv module of Python in a package of its own.
    if missing python3 || ! python3 -c 'import ensurepip' 2> /dev/null; then wanted+=(python3-venv); fi
    if [[ ${#wanted[@]} -gt 0 ]]; then
      say "installs with apt: ${wanted[*]}"
      local sudo=sudo
      if [[ $(id -u) == 0 ]]; then sudo=; fi
      $sudo apt-get update -q
      $sudo apt-get install -y -q "${wanted[@]}"
    fi
  elif command -v brew > /dev/null; then
    if missing git; then wanted+=(git); fi
    if missing tmux; then wanted+=(tmux); fi
    if missing gh; then wanted+=(gh); fi
    if missing python3; then wanted+=(python); fi
    # The session script of the board needs bash 4 or later, and macOS has bash 3.
    if [[ ${BASH_VERSINFO[0]} -lt 4 ]] && ! brew list bash > /dev/null 2>&1; then wanted+=(bash); fi
    if [[ ${#wanted[@]} -gt 0 ]]; then
      say "installs with Homebrew: ${wanted[*]}"
      brew install "${wanted[@]}"
    fi
  fi
  local program
  for program in git tmux gh python3 curl; do
    if missing "$program"; then stop "the program $program is missing. Install it, then run this command again."; fi
  done
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    stop "Python 3.11 or later is necessary. This computer has $(python3 --version)."
}

# ---- Node.js builds the pages. The board does not need it after the build. ----
# A computer with no Node.js 20.19 or later gets the official build of Node.js in a temporary folder.
node_is_new() {
  command -v node > /dev/null && command -v npm > /dev/null &&
    node -e 'const [a, b] = process.versions.node.split(".").map(Number); process.exit(a > 20 || (a === 20 && b >= 19) ? 0 : 1)'
}

temporary_node() {
  local system machine name sums
  case "$(uname -s)" in Linux) system=linux ;; Darwin) system=darwin ;; *) stop "install Node.js 20.19 or later, then run this command again." ;; esac
  case "$(uname -m)" in aarch64 | arm64) machine=arm64 ;; x86_64) machine=x64 ;; *) stop "Node.js has no build for $(uname -m). A 64-bit system is necessary." ;; esac
  node_folder=$(mktemp -d)
  sums=$(curl -fsSL https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt)
  name=$(echo "$sums" | grep -o "node-v[0-9.]*-$system-$machine.tar.gz")
  say "gets $name for the build of the pages"
  curl -fsSL "https://nodejs.org/dist/latest-v22.x/$name" -o "$node_folder/$name"
  # The download must have the checksum that nodejs.org publishes.
  (cd "$node_folder" && echo "$sums" | grep " $name\$" | if command -v sha256sum > /dev/null; then sha256sum -c -; else shasum -a 256 -c -; fi) > /dev/null ||
    stop "the download of Node.js does not have the correct checksum."
  tar -xzf "$node_folder/$name" -C "$node_folder"
  PATH="$node_folder/${name%.tar.gz}/bin:$PATH"
}

install_programs

if [[ -d "$folder/.git" ]]; then
  say "updates $folder"
  git -C "$folder" pull -q --ff-only
else
  say "gets the code into $folder"
  git clone -q "$repository" "$folder"
fi
cd "$folder"

node_folder=
if ! node_is_new; then temporary_node; fi
say "builds the pages"
# npm prints many warnings that need no step. The output shows only when the build fails.
build_log=$(mktemp)
(cd ui && npm ci --ignore-scripts --no-audit --no-fund && npm run build) > "$build_log" 2>&1 ||
  { tail -30 "$build_log" >&2; stop "the build of the pages failed."; }
rm -f "$build_log"
if [[ -n "$node_folder" ]]; then rm -rf "$node_folder"; fi

say "installs the board"
python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check -c constraints.txt .

if missing claude && missing codex && missing agy && missing opencode; then
  say "no agent tool is installed yet. Install Claude Code, Codex, Antigravity or OpenCode, and sign in."
fi
# The command gemba works from any folder: a link in ~/.local/bin, which the usual systems have in the PATH.
mkdir -p "$HOME/.local/bin"
ln -sf "$folder/.venv/bin/gemba" "$HOME/.local/bin/gemba"
ln -sf "$folder/gemba/agents/agent_host/gemba-race" "$HOME/.local/bin/gemba-race"
gemba=gemba
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  gemba=$folder/.venv/bin/gemba
  say "the folder ~/.local/bin is not in your PATH. To use the short command gemba, run this line one time"
  say "and open a new terminal:  echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.$(basename "${SHELL:-bash}")rc"
fi
say "ready. The commands of the board:"
say "  $gemba start    start the board in the background"
say "  $gemba stop     stop it"
say "  $gemba update   get the newest version"
if [[ -n "${GEMBA_NO_START:-}" ]]; then exit 0; fi
# The board starts in the background, so this terminal can close. A board that runs already starts again.
.venv/bin/gemba stop > /dev/null 2>&1 || true
exec .venv/bin/gemba start
