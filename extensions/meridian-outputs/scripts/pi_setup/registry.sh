# Pi side: the outputs registry (~/outputs_roots.json) with a meridian-code root.
set -eu
step() { printf '== %s\n' "$1"; }

step "outputs registry (meridian-code root)"
"$HOME/meridian-outputs-py312/.pixi/envs/default/bin/python" - <<'PY'
import json, os
path = os.path.expanduser("~/outputs_roots.json")
roots = json.load(open(path)) if os.path.exists(path) else {}
roots["meridian-code"] = os.path.expanduser("~/meridian-code-src")
json.dump(roots, open(path, "w"), indent=2)
print("registry roots:", ", ".join(sorted(roots)))
PY
