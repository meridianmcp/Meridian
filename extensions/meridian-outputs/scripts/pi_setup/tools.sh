# Pi side: pixi, the Python 3.12 env, the Serena env, and codebase-memory-mcp.
# Runs on the Pi. The launcher puts pins.env (CBM_TAG, CBM_URL, CBM_SHA256, SERENA_VERSION) in front of this file.
set -eu
set -o pipefail
export PIXI_NO_TELEMETRY=1
step() { printf '== %s\n' "$1"; }
case "$(uname -m)" in
  aarch64) plat=linux-aarch64 ;;
  *) echo "this script supports aarch64 only: the pinned codebase-memory build is arm64"; exit 3 ;;
esac
PIXI="$HOME/.pixi/bin/pixi"
PY_ENV="$HOME/meridian-outputs-py312"
SER_ENV="$HOME/serena-py312"

make_env() {
  mkdir -p "$1"
  cd "$1"
  if [ ! -f pixi.toml ]; then
    "$PIXI" init --channel conda-forge --platform "$plat" >/dev/null 2>&1
  fi
  "$PIXI" add "python==3.12.*" pip >/dev/null 2>&1
}

step "pixi"
if [ ! -x "$PIXI" ]; then
  curl -fsSL https://pixi.sh/install.sh | bash >/dev/null 2>&1
fi
echo "pixi: $("$PIXI" --version)"

step "Python 3.12 env for the outputs extension"
if [ ! -x "$PY_ENV/.pixi/envs/default/bin/python" ]; then
  make_env "$PY_ENV"
fi
echo "python: $("$PY_ENV/.pixi/envs/default/bin/python" --version)"

step "Serena $SERENA_VERSION env (with uv)"
if [ ! -x "$SER_ENV/.pixi/envs/default/bin/serena" ]; then
  make_env "$SER_ENV"
  cd "$SER_ENV"
  "$PIXI" run pip install -q "serena-agent==$SERENA_VERSION" uv
fi
echo "serena: $("$SER_ENV/.pixi/envs/default/bin/serena" --version 2>/dev/null | head -1)"

step "codebase-memory-mcp $CBM_TAG (pinned, SHA-256 checked)"
CBM="$HOME/cbm/x/codebase-memory-mcp"
if [ ! -x "$CBM" ]; then
  mkdir -p "$HOME/cbm"
  cd "$HOME/cbm"
  curl -fsSL -o cbm.tar.gz "$CBM_URL"
  echo "$CBM_SHA256  cbm.tar.gz" | sha256sum -c -
  rm -rf x && mkdir x
  tar -xzf cbm.tar.gz -C x
  chmod +x "$CBM"
fi
echo "codebase-memory: $("$CBM" --version </dev/null 2>&1 | head -1)"
