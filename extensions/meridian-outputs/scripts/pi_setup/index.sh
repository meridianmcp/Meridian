# Pi side: the codebase-memory index of the repository copy (several minutes).
# Talks to the server over stdio with the Python standard library, and prints only the status.
set -eu
step() { printf '== %s\n' "$1"; }

step "codebase-memory index of the repository copy (several minutes)"
"$HOME/meridian-outputs-py312/.pixi/envs/default/bin/python" - <<'PY'
import json, os, subprocess
binary = os.path.expanduser("~/cbm/x/codebase-memory-mcp")
repo = os.path.expanduser("~/meridian-code-src")
proc = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True)

def send(message):
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()

send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2024-11-05", "capabilities": {},
    "clientInfo": {"name": "setup", "version": "0.1"}}})
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
    "name": "index_repository", "arguments": {"repo_path": repo}}})
for line in proc.stdout:
    try:
        message = json.loads(line)
    except ValueError:
        continue
    if message.get("id") == 2:
        text = "".join(part.get("text", "") for part in message.get("result", {}).get("content", []))
        try:
            status = json.loads(text).get("status", "unknown")
        except ValueError:
            status = "unparsed"
        print("index status:", status)
        break
proc.stdin.close()
proc.wait(timeout=120)
PY
