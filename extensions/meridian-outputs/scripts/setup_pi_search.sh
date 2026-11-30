#!/usr/bin/env bash
# Sets up the Pi search server from Linux, macOS or WSL (Ubuntu). It runs the same steps as
# setup_pi_search.ps1, and both launchers share the Pi-side files in scripts/pi_setup/.
#
# Pi side, over an ssh alias. Safe to re-run: each step checks before it changes anything.
# PC side: user-scope Claude Code entries <prefix>-outputs, <prefix>-serena and
# <prefix>-codebase-memory. Each one launches: ssh <alias> '<remote command>'.
#
# The alias holds the login name, so this script never reads or prints it.
# On WSL, if the WSL ssh has no entry or key for the alias, the Windows OpenSSH client
# (/mnt/c/Windows/System32/OpenSSH/ssh.exe) is used instead, because it reads the Windows
# ~/.ssh config and key. Set SSH_BIN to choose a client yourself.

set -euo pipefail

HOST_ALIAS=meridian-pi
NAME_PREFIX=pi
SKIP_INDEX=0
SKIP_PC=0
SYNC_ONLY=0
DRY_RUN=0

usage() {
  cat <<'USAGE'
usage: setup_pi_search.sh [options]

  --host-alias NAME         ssh alias for the Pi (default: meridian-pi)
  --name-prefix PREFIX      prefix for the Claude Code entry names (default: pi)
  --skip-code-index         do not build the codebase-memory index (several minutes)
  --skip-pc-registration    do not touch Claude Code on this PC
  --sync-only               refresh the copies and dependencies, then stop
  --dry-run                 print what would run, change nothing
  -h, --help                show this help

Environment: SSH_BIN overrides the ssh client used for the Pi.
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --host-alias) HOST_ALIAS="${2:?--host-alias needs a value}"; shift 2 ;;
    --name-prefix) NAME_PREFIX="${2:?--name-prefix needs a value}"; shift 2 ;;
    --skip-code-index) SKIP_INDEX=1; shift ;;
    --skip-pc-registration) SKIP_PC=1; shift ;;
    --sync-only) SYNC_ONLY=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXT_DIR="$(dirname "$SCRIPT_DIR")"
REPO_DIR="$(cd "$EXT_DIR/../.." && pwd)"
PI_SETUP="$SCRIPT_DIR/pi_setup"
WIN_SSH=/mnt/c/Windows/System32/OpenSSH/ssh.exe
SSH=""

step() { printf '\n== %s\n' "$1"; }
note() { printf '  %s\n' "$1"; }
die() { echo "error: $1" >&2; exit 1; }

is_wsl() { grep -qi microsoft /proc/version 2>/dev/null; }

resolve_ssh() {
  if [ -n "${SSH_BIN:-}" ]; then
    SSH="$SSH_BIN"
    return 0
  fi
  if ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST_ALIAS" true >/dev/null 2>&1; then
    SSH=ssh
    return 0
  fi
  if is_wsl && [ -x "$WIN_SSH" ] && "$WIN_SSH" -o BatchMode=yes -o ConnectTimeout=10 "$HOST_ALIAS" true >/dev/null 2>&1; then
    SSH="$WIN_SSH"
    note "this WSL has no entry or key for '$HOST_ALIAS', so the Windows OpenSSH client is used"
    return 0
  fi
  return 1
}

# Runs one Pi-side step. The files are concatenated (CRLF removed) and sent over ssh's stdin.
run_pi() {
  local name="$1"
  shift
  local f
  if [ "$DRY_RUN" = 1 ]; then
    note "[dry-run] Pi script '$name':"
    for f in "$@"; do
      tr -d '\r' < "$f" | grep '^step ' | sed -E 's/^step /      /' || true
    done
    return 0
  fi
  local out rc=0 remote
  out="$(mktemp)"
  # Staged under the home directory, not /tmp: some HPC systems restrict /tmp.
  remote="mkdir -p \"\$HOME/.cache/meridian-setup\" && cat > \"\$HOME/.cache/meridian-setup/pi-$name.sh\" && bash \"\$HOME/.cache/meridian-setup/pi-$name.sh\"; rc=\$?; rm -f \"\$HOME/.cache/meridian-setup/pi-$name.sh\"; exit \$rc"
  { for f in "$@"; do tr -d '\r' < "$f"; done; } |
    "$SSH" -o BatchMode=yes -o ConnectTimeout=15 "$HOST_ALIAS" "$remote" \
      >"$out" 2>&1 || rc=$?
  sed 's/^/    /' "$out"
  rm -f "$out"
  [ "$rc" = 0 ] || die "Pi step '$name' failed (exit $rc)"
}

copy_tree() {
  local src="$1" dest="$2" label="$3"
  step "copy $label to the Pi"
  if [ "$DRY_RUN" = 1 ]; then
    note "[dry-run] tar -C $src (caches, .git and .claude left out) | ssh unpacks into ~/$dest"
    return 0
  fi
  local remote="mkdir -p \"\$HOME/$dest\" && tar -C \"\$HOME/$dest\" -xf - && echo \"copied to $dest: \$(find \"\$HOME/$dest\" -type f | wc -l) files\""
  tar -C "$src" \
    --exclude=__pycache__ --exclude=.pytest_cache --exclude=.git --exclude=.claude \
    --exclude=.pixi --exclude=node_modules --exclude=.serena \
    --exclude=.meridian-code-index --exclude=.meridian-outputs-cache \
    -cf - . |
    "$SSH" -o BatchMode=yes -o ConnectTimeout=15 "$HOST_ALIAS" "$remote" 2>&1 | sed 's/^/    /'
}

register_entries() {
  step "Claude Code entries on this PC (user scope)"
  command -v claude >/dev/null 2>&1 || die "the claude CLI was not found on PATH"
  local listing=""
  if [ "$DRY_RUN" != 1 ]; then
    listing="$(claude mcp list 2>&1 || true)"
  fi
  local -a names=(
    "$NAME_PREFIX-outputs"
    "$NAME_PREFIX-serena"
    "$NAME_PREFIX-codebase-memory"
  )
  local -a remotes=(
    'cd $HOME/meridian-outputs && MERIDIAN_OUTPUTS_ROOTS=$HOME/outputs_roots.json exec $HOME/meridian-outputs-py312/.pixi/envs/default/bin/python -c "from meridian_outputs.server import main; main()"'
    'export PATH=$HOME/serena-py312/.pixi/envs/default/bin:$PATH; exec serena start-mcp-server --context claude-code --agent-interface tools --open-web-dashboard false --project $HOME/meridian-code-src'
    'exec $HOME/cbm/x/codebase-memory-mcp'
  )
  # A claude CLI reached through WSL interop (under /mnt/) launches the entries on Windows,
  # so the ssh client must be named with its Windows path there.
  local ssh_entry="$SSH"
  case "$(command -v claude)" in
    /mnt/*)
      case "$SSH" in
        /mnt/*) ssh_entry="$(wslpath -w "$SSH")" ;;
      esac
      ;;
  esac
  local i name remote
  for i in 0 1 2; do
    name="${names[$i]}"
    remote="${remotes[$i]}"
    if printf '%s\n' "$listing" | grep -q "^${name}:"; then
      note "$name is already registered; leaving it as it is"
      continue
    fi
    if [ "$DRY_RUN" = 1 ]; then
      note "[dry-run] would add $name"
      continue
    fi
    claude mcp add "$name" --scope user -- \
      "$ssh_entry" -T -o BatchMode=yes -o ConnectTimeout=10 "$HOST_ALIAS" "$remote" >/dev/null
    note "added $name"
  done
  note "check with: claude mcp list"
}

main() {
  for tool in tar sed grep tr; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is required"
  done
  [ -f "$EXT_DIR/meridian_outputs/server.py" ] || die "the outputs extension was not found at $EXT_DIR"
  [ -e "$REPO_DIR/.git" ] || die "the repository root was not found at $REPO_DIR"

  step "check the ssh alias '$HOST_ALIAS'"
  if resolve_ssh; then
    if [ "$DRY_RUN" = 1 ]; then
      note "[dry-run] ssh client: $SSH"
    else
      note "ssh alias works ($SSH)"
    fi
  elif [ "$DRY_RUN" = 1 ]; then
    SSH=ssh
    note "[dry-run] could not reach '$HOST_ALIAS' from here; a real run would stop with an error"
  else
    die "ssh to '$HOST_ALIAS' did not answer. Check the alias and its key (on WSL, the Windows alias is used when present)."
  fi

  if [ "$SYNC_ONLY" = 0 ]; then
    step "Pi tools: pixi, Python 3.12 env, Serena env, codebase-memory"
    run_pi tools "$PI_SETUP/pins.env" "$PI_SETUP/tools.sh"
  fi

  copy_tree "$EXT_DIR" meridian-outputs "the outputs extension"

  step "Pi: locked dependencies"
  run_pi deps "$PI_SETUP/deps.sh"

  copy_tree "$REPO_DIR" meridian-code-src "the repository working tree"

  step "Pi: outputs registry"
  run_pi registry "$PI_SETUP/registry.sh"

  if [ "$SYNC_ONLY" = 0 ] && [ "$SKIP_INDEX" = 0 ]; then
    step "Pi: codebase-memory index"
    run_pi index "$PI_SETUP/index.sh"
  fi

  if [ "$SYNC_ONLY" = 0 ] && [ "$SKIP_PC" = 0 ]; then
    register_entries
  fi

  step "done"
  note "Restart Claude Code, or start a new session, so the entries load."
  note "Re-run with --sync-only after changing the extension or the repository."
}

main "$@"
