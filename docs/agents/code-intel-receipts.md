# Prospecting receipts (a8c0f3b7)

Covers: meridian/code_intel_receipt.py, .claude/hooks/code_intel_guard.*

> Moved out of AGENTS.md to keep the shared file under the Codex 32 KiB instruction cap. The text below is unchanged. AGENTS.md keeps a summary and points here.

### Prospecting receipts — auditable, not just advisory (a8c0f3b7)

The code-intel guidance above (and `claim_sprint_item`'s own `code_context.hint`
field: "Prospect before editing: run the listed code-intel calls") is
**prose guidance, not enforcement** — this section is documentation only; the
actual check lives in `meridian/code_intel_receipt.py` and is described there,
not here, so the two never drift apart.

In short: `prospect_symbol` / `search_graph` / `find_symbol` / the other
code-intel tools each write a durable, server-side receipt (reusing
`action_audit_log`) the instant you call them — that's automatic, not
something you do yourself. `complete_sprint_item` checks for that receipt
**only for a project that explicitly opted in** via
`set_capability_manifest(capabilities=[{id: "code_intel_prospecting", ...}])`
— an ordinary project with no such capability declared sees zero behavior
change. When a project HAS opted in and an item declared `touches_resources`
(a real prospecting candidate, no `prospect_bypass`), completing it without a
matching receipt is refused (`CODE_INTEL_RECEIPT_MISSING`) if the capability's
`availability_policy` is `required`; `optional`/`degraded_ok` projects get a
`code_intel_receipt_warning` on the completed item instead of a block. If
code-intel itself is unavailable and `required`, completion fails closed
(`CODE_INTEL_UNAVAILABLE`) rather than silently treating "unavailable" as
"skip the check." An explicit `override_code_intel_receipt=true` +
non-empty `override_reason` acknowledges and completes anyway — audited, same
pattern as `override_strict_evidence`.

Practical implication: a Read-tool-only pass, a raw `git show`/PowerShell
`Get-Content` read, or a spawned sub-agent that never calls a code-intel tool
through this MCP connection leaves no receipt — if you're working a project
that has opted into this capability, route your prospecting through
`prospect_symbol` (or the other code-intel tools) so the receipt actually
gets written, rather than assuming the existing prose guidance above is
enough.
