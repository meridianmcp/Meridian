# meridian-outputs

Standalone local MCP server for outputs indexing (CSV/JSON/NPY) — wave-1 stopgap.

Runs **fully locally** against a real `outputs_dir` on your machine.  No hosted
Meridian call is made.  The hosted-aware smart-routing layer is a separate later
item.

## Install

```bash
uvx --from "git+https://github.com/meridianmcp/Meridian.git#subdirectory=extensions/meridian-outputs" meridian-outputs-mcp
```

Or add to your MCP client config:

```json
{
  "mcpServers": {
    "meridian-outputs": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/meridianmcp/Meridian.git#subdirectory=extensions/meridian-outputs", "meridian-outputs-mcp"]
    }
  }
}
```

### Running it on a Raspberry Pi over SSH

Two launchers run the same steps. `scripts/setup_pi_search.ps1` is for Windows PowerShell. `scripts/setup_pi_search.sh` is for Linux, macOS and WSL (Ubuntu). Both share the Pi-side steps in `scripts/pi_setup/`. Each one sets up the search server on a Pi and registers it in Claude Code on this machine. They need an ssh alias for the Pi that logs in with a key (for example `meridian-pi` in `~/.ssh/config`). Each step re-checks itself, so it is safe to run again.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_pi_search.ps1 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_pi_search.ps1
```

```bash
bash scripts/setup_pi_search.sh --dry-run
bash scripts/setup_pi_search.sh
```

PowerShell switches: `-HostAlias` (default `meridian-pi`), `-NamePrefix` (default `pi`), `-SkipCodeIndex` (the codebase-memory index takes several minutes), `-SkipPcRegistration`, `-SyncOnly` (refresh the copies after a change). The bash launcher takes the same options as `--host-alias`, `--name-prefix`, `--skip-code-index`, `--skip-pc-registration` and `--sync-only`.

On WSL, the Linux `ssh` often has no entry or key for the Pi. The bash launcher then uses the Windows OpenSSH client (`/mnt/c/Windows/System32/OpenSSH/ssh.exe`), which reads the Windows `~/.ssh`. Entries registered from WSL launch that client by its Windows path. Set `SSH_BIN` to choose another client.

The scripts are tested on a Pi that already has everything in place, and the WSL launcher is tested through the Windows client. A fresh Pi has not been run through either launcher end to end.

Requirements: no root or sudo, anywhere. The bash launcher needs only ssh, tar, sed, grep, tr and mktemp on the machine you run it from. The claude CLI is needed only for the Claude Code entries; `--skip-pc-registration` leaves them out. On the Pi, the steps use the pixi Python rather than the system Python, and stage their scripts under `~/.cache/meridian-setup`. The Pi needs outbound internet for pixi (pixi.sh), conda-forge, PyPI, and GitHub (the codebase-memory release). A cluster without outbound access needs those mirrored first.

## Tools

### Search & indexing

| Tool | Description |
|------|-------------|
| `search_outputs` | BM25 full-text search over CSV/JSON/text/PDF files (body content) and NPZ archives (array names, shape tokens such as `100x3`, dtypes; headers only, stdlib, never unpickled), plus filename-only search over everything else (NPY etc.), with a literal-filename-match boost and an optional `subtree` scope. `content_extractors` in the response reports `pypdf_missing` when PDFs fall back to filename-only |
| `list_registered_roots` | List the pre-registered outputs roots (named directories from the JSON file named by `MERIDIAN_OUTPUTS_ROOTS`), with whether each directory exists on this host. Empty when no registry file is set |
| `search_registered` | The pre-registered mode of `search_outputs`: takes a root `name` instead of a directory, so the directory comes from the registry. Same response, plus `root`. An unknown or missing root returns `error` with empty `hits` and never searches |
| `search_code_registered` | BM25 search over the source code in a pre-registered root (takes a root `name`). Ranks source files such as `.py`, `.ts` and `.md` by keyword and returns up to three matching lines per file. Skips VCS data, caches, virtual environments and secret-shaped files. The index is stored in the root as `.meridian-code-index` and rebuilt only when files change. An unknown root returns `error` with empty `hits` |
| `inspect_log_registered` | Detects the format of a log or other text file under a registered root (`path` is relative and must stay inside the root) and reports how much of it parses: timestamp (normalised to ISO 8601), level, logger, thread, message, `key=value` fields and continuation lines. Keeps the raw lines. Files with no timestamps are read as one record per line. Returns `detection`, whole-file `coverage` and a sample. Rules in `meridian_outputs/log_format.py` |
| `register_output_paths` | Directly register a known list of output paths so they're searchable immediately, without waiting for the ambient walk |
| `get_convergence_state` | Read-only snapshot of how far the index walk has progressed (never triggers indexing) |
| `search_logs` | Disposable regex search over a log directory tree (ripgrep tier 0, pure-Python fallback, timestamp/JSON sniffing tier 1) |
| `classify_outputs` | Classify paths as canonical or archival (filename heuristics + two-stage SHA-256 byte-identity check) |
| `npy_metadata` | Read a `.npy` header (shape/dtype/size) without loading the array |
| `file_fingerprint` | Cheap content signature (CSV columns, JSON keys, generating-script hint) |

### Local file inspection router (item a4cb12bf)

`inspect_local_file` is one bounded local inspect/read workflow for a single
XML, JSON, CSV, XLSX, or DOCX file — without a tunnel and without a second
parser. It routes to whichever existing capability already understands the
file's format (`meridian-file-inspection`'s `inspect_file`/
`inspect_tabular_file`, or `meridian-docs`'s `document_outline`/
`read_document_snapshot`), spawning each as its own short-lived local MCP
stdio server rather than importing it directly (these are independently
`uvx`-installable packages — see `meridian_outputs/file_inspector.py`'s
module docstring for why a direct import isn't viable in production), and
normalizes every answer into one canonical envelope.

Every response carries `"local_only": true` (this tool never makes a
network/tunnel call of its own) and an `operation` tier — `"metadata"`
(identity/size/hash only), `"shape"` (default — structure without content
previews/samples), or `"preview"` (the full bounded response). When the
required sibling process can't even be reached, `state` is the new
`"unavailable"` value (distinct from `"failed"`, which means a sibling ran
and reported a real parse error) — never a raised exception, never a hang.
`search_outputs`/`register_output_paths` are untouched by this addition.

| Tool | Description |
|------|-------------|
| `inspect_local_file` | Route one file to the matching bounded inspector (XML/JSON/CSV/XLSX/DOCX) and return a single canonical envelope, with explicit `local_only`/`unavailable` state |

### Annotations & provenance

| Tool | Description |
|------|-------------|
| `annotate_outputs` | Add/update a human annotation for a file or directory |
| `record_provenance` | Attach machine-oriented reproducibility metadata (generating script, params, content hash, optional `run_id`) to one output file; every record also stores a `reproduction` block (Python version, platform, package version, installed versions of the direct runtime dependencies) |
| `get_provenance` | Exact-match lookup of one file's `record_provenance` record (ambiguous `None` on a miss — see `get_provenance_status`) |
| `get_provenance_status` | Richer, ranked per-file provenance answer: exact / directory-fallback / unregistered / unknown / stale-by-script, plus staleness, archival identity, and index-convergence awareness |
| `list_provenance` | List the latest `record_provenance` record for every path recorded under an outputs directory |
| `get_provenance_history` | Every retained `record_provenance` record for one file, oldest first with 1-based versions; re-recording keeps the newest 50 superseded records, written in the same atomic ledger update as the new one |
| `resolve_figure_output` | Forward resolution: a document figure's file path → its generating source (exact match, then relocation-tolerant basename fallback) |
| `find_outputs_by_source` | Reverse resolution: a script/data source path → the outputs it produced (one hop; `limit` ≤ 1000, `search_limit` ≤ 5000; a `truncated` block flags a saturated scan, a partial index, or capped outputs) |
| `trace_forward_outputs` | Bounded transitive forward trace: a source → every output depending on it through other outputs (BFS, `max_depth` 3 / `max_nodes` 200 by default; caps set a `truncated` flag and reason, never an error; `max_depth=1` equals `find_outputs_by_source`) |
| `bind_artifact_provenance` | Join a document's structural artifacts (figures/tables/equations) to authoritative per-file provenance, fail-closed |
| `tag_output` | Fingerprint an output and record it in a persistent ledger stamped with its generating script's content hash |
| `check_staleness` | Re-hash every ledger-tagged generating script and report which previously-tagged outputs are now stale |
| `find_stale_by_script` | All ledger-tagged output paths whose generating script's current content no longer matches the hash recorded at tag time |
| `script_content_hash` | SHA-256 of a generating script's current on-disk content (the primitive the three tools above use internally) |

### Hash / provenance tools

The tools an "Outputs hash/provenance check" (see `meridian.docx_integrity_gate.RECIPE_CHECK_REGISTRY`
in the core repo) resolves against:

| Tool | Description |
|------|-------------|
| `record_provenance` | Attach reproducibility metadata (generating script, params, sprint item/decision, run id, interpreter and dependency versions) to one output file |
| `get_provenance` | Exact-match lookup of one output file's recorded provenance; a bare `None` is ambiguous, prefer `get_provenance_status` |
| `get_provenance_status` | Richer, authoritative per-file provenance answer — exact record vs. directory-note fallback vs. unregistered vs. unknown, plus content-hash staleness |
| `list_provenance` | List the latest provenance record for every path recorded under an outputs directory |
| `find_outputs_by_source` | Reverse resolution: a script/data source path -> the outputs it produced |
| `bind_artifact_provenance` | Join a document's structural artifacts (figures/tables/equations) to authoritative provenance, fail-closed |
| `tag_output` | Fingerprint an output file and record it in a ledger, stamped with its generating script's content hash |
| `check_staleness` | Re-hash every ledger-tagged generating script and report which outputs are now stale |
| `find_stale_by_script` | All ledger-tagged outputs whose recorded hash no longer matches `script_path`'s current content |
| `script_content_hash` | SHA-256 of a generating script's current on-disk content |

### Typed research-evidence provenance envelope (item 0ea8fd3c)

`meridian_outputs.research_evidence` defines a canonical, lossless evidence
model — typed `EvidenceRecord`/`EvidenceLink` nodes (one per
claim/source/citation/dataset/code/run/output/figure/table/document/review),
each carrying identity, hashes/fingerprints, timestamps/revisions, and an
explicit six-state resolver (`verified`/`stale`/`held`/`ambiguous`/
`unavailable`/`degraded`) plus a confidence float — packaged into a
`ProvenanceEnvelope` that serializes losslessly to JSON *and* XML. Markdown
(`ProvenanceEnvelope.to_markdown()`) is only ever a read-only projection of
this typed data, never the source of truth, and a partial/unresolved record
or link is never rendered without a visible caveat.

`meridian_outputs.provenance_status` bridges this module's own per-file
`get_provenance_status()` answers into that typed model (see that module's
own docstring, "Typed research-evidence bridge", for the exact
`provenance_type` → resolver-status mapping table).

| Tool | Description |
|------|-------------|
| `get_provenance_status_envelope` | Build one typed, lossless `ProvenanceEnvelope` (canonical dict shape) from a batch of output paths, via `get_provenance_status` + the typed-evidence bridge |
| `serialize_provenance_envelope` | Serialize a canonical envelope dict to a JSON or XML string (both are lossless projections of the same data; either round-trips back through `parse_provenance_envelope`) |
| `parse_provenance_envelope` | Inverse of `serialize_provenance_envelope`: parse a JSON/XML envelope payload back into its canonical dict shape |
| `get_evidence_status_and_trusted_pointers` | MDE-5: the small, bounded `{status, trusted_pointers}` projection a handoff manifest embeds instead of the full envelope -- status counts by resolver state plus the subset of records safe to treat as already-verified without re-resolving |

`meridian/handoff.py` (meridian core) can also render an envelope built this
way as an additive "## Research Evidence" section of a `generate_handoff(...,
research_evidence_envelope=...)` call (`mode` in `{"full", "delta"}`) — that
integration is duck-typed (meridian core never imports this package; see
`_render_research_evidence_block`'s own docstring in `meridian/handoff.py`).

**Planned, not yet implemented:** `validate_output_semantics` is a separate,
not-yet-built output-semantic-validation capability, tracked under its own
sprint item. The artifact-registry gap noted above in earlier revisions of
this README was closed by item e1c979e3 — see the next section.

### Stable artifact registry (item e1c979e3)

`meridian_outputs.artifact_registry` is a durable, atomic JSON-ledger
registry (`<outputs_dir>/.meridian-outputs-cache/artifact_registry.json`)
that mints a **relocation-safe public `artifact_id`** from portable identity
signals only — content hash, generator/tool, and an explicit
`source_locator` — never from the absolute path. Re-registering the same
logical artifact after it has moved yields the identical id. The exact
on-disk path is stored ONLY inside a clearly-separated, redactable
`local_paths` bucket. Every resolution outcome is explicit
(`resolved`/`ambiguous`/`unresolved`/`orphaned`/`hash_mismatch`) — this
module never falls back to a basename/fuzzy guess the way
`resolve_figure_output`'s second tier does; multiple genuine candidates are
always surfaced together, never silently narrowed to one.

| Tool | Description |
|------|-------------|
| `register_artifact` | Bind (create or update) a stable public artifact identity; fails closed with no portable anchor or a contradicting hash |
| `resolve_artifact` | Resolve by public id or by local path (content-hash tier, then exact-path-sighting tier); explicit `ambiguous`/`unresolved`/`orphaned` outcomes, never a basename guess |
| `verify_artifact_hash` | Recompute an artifact's content hash from disk on demand and compare to what is on file; never silently "verified" with nothing to compare |
| `bind_artifact_source_edge` | Record a typed edge between a registered artifact and a source locator (idempotent) |
| `get_artifact_sources` | Artifact → its bound sources |
| `get_source_artifacts` | Source → the artifacts it produced |
| `get_output_lineage` | Joined lineage for one output: the union of registry source edges, the `record_provenance` generating script and the `tag_output` script, each tagged with its origin, each in-tree source joined to its own provenance record (out-of-tree ones marked `not_recorded_outside_outputs_dir`), a script-hash `stale` flag, and the run's inputs (`scope: "run"`); `complete` is false whenever anything is unresolved; one hop |
| `list_registered_artifacts` | All registered artifacts, optionally filtered by kind/lifecycle_state |
| `reconcile_legacy_artifact_outputs` | Migration/reconciliation report for legacy outputs (defaults to the `record_provenance` ledger); dry-run preview or real registration; ambiguous/unanchored entries are never silently registered |

### Canonical run manifest (item 37ce5537)

`meridian_outputs.run_manifest` composes this package's existing modules
behind one run-scoped receipt — it introduces exactly ONE new ledger
(`<outputs_dir>/.meridian-outputs-cache/run_manifest_ledger.json`, keyed by
`run_id`) and duplicates none of the state the sibling ledgers above already
own: hashes come from `fingerprint.script_content_hash`, artifact references
are validated (never re-derived) against `artifact_registry`, and the
convergence snapshot comes from `outputs_local.get_convergence_state`.

A run manifest binds, in one place: project/repo identity (including a
best-effort local `git_state` capture — this package cannot import
`meridian.executor_contract` across the package boundary, see the module's
own docstring), package/tool version, command identity, input/output file
hashes, the indexing bounds actually in effect (max workers, batch caps,
adaptive thresholds, DuckDB/Tantivy memory), every sibling ledger's on-disk
location, referenced artifact ids, and an explicit `phase`
(`in_progress`/`complete`/`failed`/`partial`).

`start_run_manifest` persists an `in_progress` receipt immediately — an
interrupted run's manifest is resumable, never lost. Its `manifest_hash` is
a deterministic identity fingerprint (excludes wall-clock and
lifecycle/outcome fields): identical identity inputs on unchanged
repo/runtime state hash identically every time, and a same-`run_id` call
with a genuinely different identity is refused rather than silently
overwritten — a new run needs a new `run_id`. `finalize_run_manifest`
re-hashes every declared output path and validates every declared artifact
id RIGHT NOW (fail-closed): anything that doesn't check out downgrades an
attempted `"complete"` to `"partial"` automatically, and `manifest_hash`
never changes across finalize. `get_run_manifest_envelope` represents the
finished (or still-partial) manifest as a `RUN`-kind `EvidenceRecord` — the
`EvidenceKind.RUN` slot `research_evidence.py` already reserved but nothing
populated until this item — so it round-trips through the exact same
lossless JSON/XML envelope machinery as every other provenance answer in
this package, with no second codec.

| Tool | Description |
|------|-------------|
| `start_run_manifest` | Persist an in-progress canonical run manifest: project/repo/package/command identity, input hashes, indexing bounds in effect, sibling-ledger locations, convergence snapshot. Idempotent; refuses a same-`run_id`/different-identity collision |
| `finalize_run_manifest` | Bind exact (re-hashed now) output paths and validated artifact-id references to a started run, and mark its final phase — fails closed to `partial` on anything unverified |
| `get_run_manifest` | Look up the current run-manifest record for a `run_id`, whatever phase it's in |
| `list_run_manifests` | List every run-manifest record started under an outputs directory |
| `check_input_staleness` | Report which of a run's inputs changed, went missing, or appeared since `start_run_manifest`, and the run's outputs that are therefore stale. Stat first, re-hash only on a size/mtime mismatch; `strict=True` re-hashes every input. `get_provenance_status` adds the same signal as `input_staleness` |
| `get_run_manifest_envelope` | Typed, lossless `RUN`-kind `ProvenanceEnvelope` for one run manifest |

### Ledger backup / export bundle (gap set C)

`meridian_outputs.bundle` writes the four ledgers above (provenance,
fingerprint, run manifest, artifact registry) plus an `index_meta` record
to ONE JSON file: `{"format": "meridian-outputs-bundle", "schema_version":
1, "members": {name: {sha256, size, payload}}, "bundle_digest"}`. Each
member's sha256 is over its canonical JSON; `bundle_digest` covers every
member digest bound to its name, so two exports of identical state have the
same digest. The file is written through a temp file and an atomic replace.
`index.duckdb` is not included (it is rebuildable), and registry
`local_only_path` values are stripped. Checksums detect corruption, not
deliberate tampering. Bundle paths must lie inside `outputs_dir`; the default
sits under `.meridian-outputs-cache/bundles/`, which the index walk skips.

| Tool | Description |
|------|-------------|
| `export_outputs_bundle` | Write every ledger plus index metadata to one checksummed bundle; refuses if a ledger file is empty or not valid JSON rather than backing it up as empty, if a file already exists at `bundle_path` (unless `overwrite`), or if the path is inside `.meridian-outputs-cache` outside its `bundles/` subdirectory |
| `verify_outputs_bundle` | Recompute every member digest and the bundle digest; reports `mismatches`, `missing`, `unexpected`, `malformed`, `errors` (read-only) |
| `import_outputs_bundle` | Verify, then merge a bundle into `outputs_dir`; dry run by default, refuses on any verification failure, hash-algorithm version mismatch (unless accepted), unreadable target ledger, or conflict (unless `overwrite`) |

### Derived-artifact cache & fast variant rendering (item 19917525)

`meridian_outputs.derived_cache` is a real, persisted, keyed cache from
`(source_path, variant, params)` to derived-artifact bytes — e.g. a
thumbnail, a resized preview, or a format conversion of a source output —
distinct from every other cache/ledger in this package: `OutputsFtsIndex`
caches search-index *instances*, not rendered bytes; `fingerprint`/
`annotate` track staleness/reproducibility *metadata* for one path, never
artifact bytes; and none of them let one source have many independently
cached *variants*.

Persisted under `<outputs_dir>/.meridian-outputs-cache/derived/` — the same
`.meridian-outputs-cache/` convention every sibling ledger already uses, so
`get_cache_quota_status` sees this cache's disk usage for free. A lookup
first checks the source file's CHEAP signature (size + mtime, one `stat`
call, no read) — an unchanged signature is a fast hit with no hash
computed; only a changed signature falls back to a real content-hash
comparison (reusing `fingerprint.script_content_hash`), so a copy/restore
that touches mtime without changing bytes is still correctly served from
cache. A genuinely changed or missing source is a confirmed miss — this
cache never serves bytes it cannot verify against the current source.
Eviction is real LRU by `last_accessed_at`, deleting on-disk artifact files
as it goes. `invalidate_stale_derived_variants` composes with
`fingerprint`'s existing script-staleness ledger rather than duplicating
it: a generating script's content change invalidates every derived variant
cached for outputs it tagged, even though the OUTPUT file's own bytes never
changed.

`derived_cache.get_or_render_variant` (Python-level only — it takes a
callback, which cannot cross the MCP boundary) is the primary "fast variant
rendering" primitive: it calls a caller-supplied `render_fn` exactly once
per distinct `(source, variant, params)` combination and serves every
subsequent request for that combination from cache. The MCP tools below
expose the same cache to a remote client via an explicit get/put pair
instead; bytes cross that boundary base64-encoded (JSON has no native
binary type).

`get_derived_cache_convergence_state` answers a different question than
`get_convergence_state` above: this cache has no background walk, so
"converged" means the on-disk manifest is genuinely readable AND every
artifact file it references actually exists — i.e. the persisted cache is
self-consistent, not merely present.

| Tool | Description |
|------|-------------|
| `get_cached_derived_variant` | Look up one cached derived variant, verified fresh against the source's current on-disk state; returns base64-encoded bytes on a hit |
| `put_cached_derived_variant` | Persist a rendered derived variant (base64-encoded bytes) to the cache, recording the source's signature and content hash at write time |
| `invalidate_derived_variant` | Explicitly purge one cached variant, or every cached variant for a source path |
| `invalidate_stale_derived_variants` | Purge every cached variant whose source is currently flagged stale by the existing `fingerprint` staleness ledger |
| `evict_derived_cache` | Real LRU eviction by `last_accessed_at` against an optional byte and/or file-count budget |
| `get_derived_cache_stats` | Aggregate entry/byte/hit counts and distinct variants currently persisted |
| `get_derived_cache_convergence_state` | Real, checkable self-consistency snapshot: manifest readable and every referenced artifact file present on disk |

## Security

- Secret files are excluded before indexing (`.env*`, `*.key`, `*secret*`,
  `*credential*`, `config.*`, `*.pem`, and many others).
- The local index cache is auto-added to `.gitignore` on first use.
- Concurrent index writes are serialised through `IndexFileLock`
  (threading + a cross-process atomic-create lease file, the same in every
  process whatever optional packages are installed).
- Provenance and fingerprint ledger writes hold the same cross-process
  `IndexFileLock` on the ledger file (`meridian_outputs.ledger_io`), write a
  unique fsynced temporary file, and replace the ledger atomically. A
  corrupt ledger is copied to `<ledger>.corrupt-<utc>` before it is
  rewritten and is never read as empty; lock contention past the timeout
  raises `IndexLockAcquireError` instead of dropping the write.
- Same inputs always produce the same results (deterministic path ordering,
  stable sort, no non-reproducible set/dict iteration in output paths).

## BM25/Tantivy dependency, cold-start, and fallback contract (MDE-6)

`search_outputs` normally ranks hits with a real BM25 engine (Tantivy). That
engine has two ways to be unavailable this call, and both are handled the
same way: **never crash, never silently return an empty result
indistinguishable from a genuine zero-hit answer.**

1. **Missing dependency.** `tantivy` (and `xxhash`, used for fast content
   hashing) are real, declared dependencies (see `pixi.toml`/
   `pyproject.toml`) — not soft/best-effort imports. `verify_search_
   dependencies()` in `outputs_local.py` confirms both are actually
   importable, once per process (cached), and logs a clear, actionable
   WARNING if not — never a bare, easy-to-miss `ImportError` several frames
   deep inside a broad `except Exception`.
2. **Cold-start / corrupted index.** Opening a Tantivy index directory that
   is missing, freshly created, or genuinely corrupted (a truncated
   `meta.json`, an incompatible on-disk format left by a Tantivy version
   change, filesystem damage) never crashes the server. A corrupted
   directory is quarantined (renamed aside, timestamped, never deleted) and
   a fresh empty index is opened at the original path — the same
   "self-heal without losing data" philosophy the write-lock and row-cache
   machinery elsewhere in this package already follow. Content that was
   only in the old Tantivy segments (never the DuckDB metadata table, which
   is unaffected) is simply re-added by the next incremental rebuild.

Whenever Tantivy can't serve a `search_outputs` call for either reason (or
any other uncaught error in the BM25 path), the call falls back to a
**deterministic, non-BM25 search**: a case-insensitive substring match
against the same indexed content/path columns, ordered by path ascending —
a fixed, reproducible order with no ranking ambiguity. This is a real,
correctness-first fallback, not a ranking engine — expect availability over
relevance quality.

Every `search_outputs` response carries a `backend` field so a caller (or
test) can tell which engine actually served the hits, without guessing from
the presence/absence of other fields:

- `backend` — always present: `tantivy` (BM25 ranking served this call) or
  `deterministic_fallback` (substring match did, for one of the reasons
  above).
- `backend_reason` — present alongside `backend: deterministic_fallback`;
  explains why.
- `tantivy_lock_warning` — present specifically for a single-writer lock
  conflict (self-heals once the other writer finishes).
- `tantivy_index_warning` — present for the OTHER two Tantivy failure modes
  (cold-start rebuild from corruption, or the dependency being unavailable)
  — distinct from a lock conflict, which does not necessarily self-heal on
  its own.

A fallback hit's `bm25` field is `None` (never a fabricated BM25-shaped
number) and its `score` is a fixed marker (1.0, halved for archival) —
never compare a fallback hit's score against a real BM25 score from a
healthy index.
