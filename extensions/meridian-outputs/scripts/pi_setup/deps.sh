# Pi side: the outputs extension's locked dependencies, plus pytest.
set -eu
export PIXI_NO_TELEMETRY=1
PIXI="$HOME/.pixi/bin/pixi"
step() { printf '== %s\n' "$1"; }

step "outputs extension dependencies (locked)"
cd "$HOME/meridian-outputs-py312"
"$PIXI" run pip install -q -r "$HOME/meridian-outputs/requirements-lock.txt" pytest
echo "dependencies installed"
