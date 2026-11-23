<#
.SYNOPSIS
    Sets up the Pi search server: the Pi-side tools (over ssh) and the Claude Code entries on this PC.

.DESCRIPTION
    Pi side, over an ssh alias. Safe to re-run: each step checks before it changes anything.
      - pixi, from the official installer
      - a Python 3.12 pixi env with the outputs extension's locked dependencies
      - a copy of the outputs extension in ~/meridian-outputs
      - a Serena 2.1.0 pixi env with uv
      - codebase-memory-mcp 0.11.0, linux-arm64, checked against its SHA-256 pin
      - a copy of this repository's working tree in ~/meridian-code-src
      - the outputs registry (~/outputs_roots.json) with a meridian-code root
      - optionally, the codebase-memory index of that copy (several minutes)

    PC side: user-scope Claude Code entries <prefix>-outputs, <prefix>-serena and
    <prefix>-codebase-memory. Each one launches: ssh <alias> '<remote command>'.

    Needs: Windows OpenSSH (ssh, scp), tar, the claude CLI, and an ssh alias that logs in
    with a key and never prompts. The alias holds the login name, so this script never
    reads or prints it.

    Not covered: a fresh Pi with nothing installed has not been run end to end. The
    skip branches were tested on a Pi that already had everything in place.

.PARAMETER HostAlias
    ssh alias for the Pi. Default: meridian-pi.

.PARAMETER NamePrefix
    Prefix for the Claude Code entry names. Default: pi. Use a test prefix to try the
    add path without touching the real entries.

.PARAMETER SkipCodeIndex
    Do not build the codebase-memory index of the repository copy.

.PARAMETER SkipPcRegistration
    Do not touch Claude Code on this PC.

.PARAMETER SyncOnly
    Only refresh the extension and repository copies and the dependencies, then stop.

.PARAMETER DryRun
    Print what would run. Change nothing.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_pi_search.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$HostAlias = 'meridian-pi',
    [string]$NamePrefix = 'pi',
    [switch]$SkipCodeIndex,
    [switch]$SkipPcRegistration,
    [switch]$SyncOnly,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$ExtDir = Split-Path -Parent $PSScriptRoot
$RepoDir = Split-Path -Parent (Split-Path -Parent $ExtDir)
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# Pinned codebase-memory-mcp release: same tag and digest as meridian/tunnel_client.py.
$CbmTag = 'v0.11.0'
$CbmUrl = 'https://github.com/DeusData/codebase-memory-mcp/releases/download/v0.11.0/codebase-memory-mcp-linux-arm64-portable.tar.gz'
$CbmSha256 = 'd62eeb224d5ee3eba3070938ec62cf1033f10b041ec1c4b2fb67f7aef390cc7b'
$SerenaVersion = '2.1.0'

# Use the Windows binaries when they exist. Other tools on PATH (for example Git's GNU tar)
# read a drive letter such as C: as a remote host, which breaks local paths.
function Resolve-Tool([string]$Name, [string]$WindowsRelativePath) {
    $full = Join-Path $env:SystemRoot $WindowsRelativePath
    if (Test-Path $full) { return $full }
    return $Name
}
$TarExe = Resolve-Tool 'tar' 'System32\tar.exe'
$ScpExe = Resolve-Tool 'scp' 'System32\OpenSSH\scp.exe'
$SshExe = Resolve-Tool 'ssh' 'System32\OpenSSH\ssh.exe'

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "== $Text"
}

function Invoke-Native {
    # Runs an external command, or only prints it under -DryRun. Throws on a non-zero exit.
    param([string]$Exe, [string[]]$Arguments)
    $shown = ($Arguments | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }) -join ' '
    if ($DryRun) {
        Write-Host "  [dry-run] $Exe $shown"
        return @()
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $Exe @Arguments 2>&1
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($LASTEXITCODE -ne 0) {
        $output | ForEach-Object { Write-Host "    $_" }
        throw "$Exe exited with code $LASTEXITCODE"
    }
    return $output
}

function Invoke-PiScript {
    # Sends a bash script to the Pi as a file with LF line endings, runs it, then removes it.
    param([string]$Name, [string]$Body)
    $text = $Body -replace "`r`n", "`n"
    $stepLines = @($text -split "`n" | Where-Object { $_ -match '^step ' })
    if ($DryRun) {
        Write-Host "  [dry-run] Pi script '$Name' with $($stepLines.Count) step(s):"
        foreach ($line in $stepLines) { Write-Host ('      ' + ($line -replace '^step ', '')) }
        return
    }
    $local = Join-Path $env:TEMP ('pi-' + $Name + '-' + [guid]::NewGuid().ToString('N') + '.sh')
    [System.IO.File]::WriteAllText($local, $text, $Utf8NoBom)
    $remote = '/tmp/pi-' + $Name + '.sh'
    try {
        Invoke-Native -Exe $ScpExe -Arguments @('-q', '-o', 'BatchMode=yes', $local, ($HostAlias + ':' + $remote)) | Out-Null
        $out = Invoke-Native -Exe $SshExe -Arguments @(
            '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', $HostAlias,
            ('bash ' + $remote + '; rc=$?; rm -f ' + $remote + '; exit $rc'))
        foreach ($line in $out) { Write-Host "    $line" }
    } finally {
        Remove-Item -Force -ErrorAction SilentlyContinue $local
    }
}

function Copy-Tree {
    # Packs a directory on this PC (without caches, VCS data or the Claude worktrees) and unpacks it on the Pi.
    param([string]$Source, [string]$Dest, [string]$Label)
    Write-Step "copy $Label to the Pi"
    $tar = Join-Path $env:TEMP ('pi-copy-' + [guid]::NewGuid().ToString('N') + '.tar')
    $excludes = @(
        '--exclude=__pycache__', '--exclude=.pytest_cache', '--exclude=.git', '--exclude=.claude',
        '--exclude=.pixi', '--exclude=node_modules', '--exclude=.serena',
        '--exclude=.meridian-code-index', '--exclude=.meridian-outputs-cache')
    try {
        Invoke-Native -Exe $TarExe -Arguments (@('-C', $Source) + $excludes + @('-cf', $tar, '.')) | Out-Null
        Invoke-Native -Exe $ScpExe -Arguments @('-q', '-o', 'BatchMode=yes', $tar, ($HostAlias + ':/tmp/pi-copy.tar')) | Out-Null
        $body = "DEST='" + $Dest + "'`n" + @'
set -eu
mkdir -p "$HOME/$DEST"
tar -C "$HOME/$DEST" -xf /tmp/pi-copy.tar
rm -f /tmp/pi-copy.tar
echo "copied to $DEST: $(find "$HOME/$DEST" -type f | wc -l) files"
'@
        Invoke-PiScript -Name 'copy' -Body $body
    } finally {
        Remove-Item -Force -ErrorAction SilentlyContinue $tar
    }
}

function Get-ToolsScript {
    return "CBM_TAG='$CbmTag'`nCBM_URL='$CbmUrl'`nCBM_SHA256='$CbmSha256'`nSERENA_VERSION='$SerenaVersion'`n" + @'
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
'@
}

function Get-DepsScript {
    return @'
set -eu
export PIXI_NO_TELEMETRY=1
PIXI="$HOME/.pixi/bin/pixi"
step() { printf '== %s\n' "$1"; }

step "outputs extension dependencies (locked)"
cd "$HOME/meridian-outputs-py312"
"$PIXI" run pip install -q -r "$HOME/meridian-outputs/requirements-lock.txt" pytest
echo "dependencies installed"
'@
}

function Get-RegistryScript {
    return @'
set -eu
step() { printf '== %s\n' "$1"; }

step "outputs registry (meridian-code root)"
python3 - <<'PY'
import json, os
path = os.path.expanduser("~/outputs_roots.json")
roots = json.load(open(path)) if os.path.exists(path) else {}
roots["meridian-code"] = os.path.expanduser("~/meridian-code-src")
json.dump(roots, open(path, "w"), indent=2)
print("registry roots:", ", ".join(sorted(roots)))
PY
'@
}

function Get-IndexScript {
    return @'
set -eu
step() { printf '== %s\n' "$1"; }

step "codebase-memory index of the repository copy (several minutes)"
python3 - <<'PY'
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
'@
}

function Register-PcEntries {
    Write-Step "Claude Code entries on this PC (user scope)"
    if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
        throw 'the claude CLI was not found on PATH'
    }
    $listing = ''
    if (-not $DryRun) {
        $listing = (& claude mcp list 2>&1 | Out-String)
    }
    $entries = [ordered]@{}
    $entries["$NamePrefix-outputs"] = 'cd $HOME/meridian-outputs && MERIDIAN_OUTPUTS_ROOTS=$HOME/outputs_roots.json exec $HOME/meridian-outputs-py312/.pixi/envs/default/bin/python -c ''from meridian_outputs.server import main; main()'''
    $entries["$NamePrefix-serena"] = 'export PATH=$HOME/serena-py312/.pixi/envs/default/bin:$PATH; exec serena start-mcp-server --context claude-code --agent-interface tools --open-web-dashboard false --project $HOME/meridian-code-src'
    $entries["$NamePrefix-codebase-memory"] = 'exec $HOME/cbm/x/codebase-memory-mcp'
    foreach ($name in $entries.Keys) {
        if ($listing -match ('(?m)^' + [regex]::Escape($name) + ':')) {
            Write-Host "  $name is already registered; leaving it as it is"
            continue
        }
        $remote = $entries[$name]
        Invoke-Native -Exe 'claude' -Arguments @(
            'mcp', 'add', $name, '--scope', 'user', '--',
            'ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', $HostAlias, $remote) | Out-Null
        if ($DryRun) { Write-Host "  [dry-run] would add $name" } else { Write-Host "  added $name" }
    }
    Write-Host "  check with: claude mcp list"
}

# ---- main ----
if (-not (Test-Path (Join-Path $ExtDir 'meridian_outputs\server.py'))) {
    throw "the outputs extension was not found at $ExtDir"
}
if (-not (Test-Path (Join-Path $RepoDir '.git'))) {
    throw "the repository root was not found at $RepoDir"
}

Write-Step "check the ssh alias '$HostAlias'"
if ($DryRun) {
    Write-Host "  [dry-run] ssh $HostAlias 'echo alias-ok'"
} else {
    $check = Invoke-Native -Exe $SshExe -Arguments @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', $HostAlias, 'echo alias-ok')
    if ((@($check) -join ' ') -notmatch 'alias-ok') {
        throw "ssh to '$HostAlias' did not answer. Check the alias and its key."
    }
    Write-Host '  ssh alias works'
}

if (-not $SyncOnly) {
    Write-Step "Pi tools: pixi, Python 3.12 env, Serena env, codebase-memory"
    Invoke-PiScript -Name 'tools' -Body (Get-ToolsScript)
}

Copy-Tree -Source $ExtDir -Dest 'meridian-outputs' -Label 'the outputs extension'

Write-Step "Pi: locked dependencies"
Invoke-PiScript -Name 'deps' -Body (Get-DepsScript)

Copy-Tree -Source $RepoDir -Dest 'meridian-code-src' -Label 'the repository working tree'

Write-Step "Pi: outputs registry"
Invoke-PiScript -Name 'registry' -Body (Get-RegistryScript)

if (-not $SyncOnly -and -not $SkipCodeIndex) {
    Write-Step "Pi: codebase-memory index"
    Invoke-PiScript -Name 'index' -Body (Get-IndexScript)
}

if (-not $SyncOnly -and -not $SkipPcRegistration) {
    Register-PcEntries
}

Write-Step "done"
Write-Host '  Restart Claude Code, or start a new session, so the entries load.'
Write-Host '  Re-run with -SyncOnly after changing the extension or the repository.'
