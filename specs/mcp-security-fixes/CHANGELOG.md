# MCP security fixes — changelog

Non-breaking-first security fixes from the MCP audit of 2026-12-08
(`gms-audit-20261208/REPORT.md`, "Fix first" items 1, 2, 5, 6) on
`omnigent/server/mcp_endpoint.py`, `mcp_extensions.py`, and `mcp_chat.py`
schemas. Out of scope here: confirm-token preview binding (finding 3),
untrusted foreign-text marking (finding 4), annotations, read-only mode.

Acceptance criteria:

- **AC-MSF-001** — Central argument validation: `_perform_call` refuses
  argument keys outside the called tool's declared `inputSchema.properties`
  (core, extension, chat, automation, onboarding) before any side effect,
  with tool error code `invalid_arguments` and message
  `invalid arguments for <tool>: unknown argument a, b`. `confirm` and
  `wait` must be JSON booleans when present; `"true"` is refused, not
  silently false. Unknown tool names keep their current error. The audit
  row records `error_code=invalid_arguments`.
- **AC-MSF-002** — A watched turn (`send_message`/`answer_elicitation` with
  `wait`) whose observed status is `failed` returns `isError: true`, keeping
  the structured fields and the reply. `timed_out` stays a normal result
  and gains `"next": "poll get_session_items"`.
- **AC-MSF-003** — Sanitized errors: an inner REST error without a
  structured message (raw non-JSON body) returns a generic next-step line
  with method, path, and HTTP status; the raw body is logged server-side
  (truncated). httpx exception text is logged, never returned. Structured
  `error.message` (and server-authored route `detail`) passes unchanged.
- **AC-MSF-004** — `session_github` `attach_pr` validates `pr_action`
  against the REST route's accepted actions (`attach`, `remove`), declared
  as an enum in the tool schema; other values are `invalid_arguments` and
  the preview `effect` text follows the action.

| Version | Date | AC | Change | Reason | Approved by |
| --- | --- | --- | --- | --- | --- |
| 0.1 | 2026-12-08 | AC-MSF-001 [NEW v0.1 2026-12-08: Jens, MCP audit first cut] | Central `validate_tool_arguments` in `_perform_call` refuses unknown keys and non-boolean `confirm`/`wait` before `reject_blocked_write`/`_call_tool`; `_automation_args` delegates to it | Audit finding 2: schemas promised `additionalProperties:false` but 22 of 29 tools silently dropped stray args and ran the write anyway | Spec |
| 0.1 | 2026-12-08 | AC-MSF-002 [NEW v0.1 2026-12-08: Jens, MCP audit first cut] | `_TurnState.to_result` flags a failed turn; `_perform_call` returns it with `isError:true`; timed-out watches gain `next: poll get_session_items` | Audit finding 5: a client checking `isError` read a failed watched turn as delivered | Spec |
| 0.1 | 2026-12-08 | AC-MSF-003 [NEW v0.1 2026-12-08: Jens, MCP audit first cut] | `_Api` error path replaces raw non-JSON bodies and httpx exception text with a generic next-step line; raw text logged server-side; structured messages unchanged | Audit finding 6: 1,500 raw chars of inner bodies and transport exception text leaked internals to the model | Spec |
| 0.1 | 2026-12-08 | AC-MSF-004 [NEW v0.1 2026-12-08: Jens, MCP audit first cut] | `pr_action` is an `attach`/`remove` enum in the schema, validated before the body is built; preview `effect` follows the action | Audit finding 1: any `pr_action` string was forwarded while the preview always described attach | Spec |
| 0.2 | 2026-12-08 | AC-MSF-001, AC-MSF-003 | Review-1 fixes: `validate_tool_arguments` fails closed for dispatchable-but-undeclared names (live handler registries); `_assert_upstream` requires the exact structured detail or generic line and plants a raw-body marker that must be absent; parametrized stray-arg tests for approvals_pending, bot_push_*, chat, onboarding | Review 1: fail-open gap for patched-in handlers; sanitization helper had weakened to a tautology; family coverage unpinned | Spec |
