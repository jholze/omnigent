# ADR: Local review mode (S1-REVIEW)

Status: Proposed. Tracking issue: jholze/omnigent#207. Base: `2391fcf029`.

## Context

A human wants to review a locally running web app inside the desktop browser
and hand several page comments to an agent as one batch. Today:

- Agents in any session hosted on this machine may open every loopback preview
  without asking (`allowsLocalhost` in `web/electron/src/main.js` accepts
  `hostIsThisMachine`). Sessions on other hosts need a managed-host context
  verified by main or an explicit per-host grant: SSH (`hostIsSshPreview`) or a
  trusted host saved in the desktop settings (`hostIsTrustedRemotePreview`).
- The address bar, opted-in chat/file links and the agent's tools share one IPC,
  and main applies the agent policy to all of them (`agent: true` in
  `browserIpc.js`), because a renderer flag cannot prove who navigated.
- Annotate and Draw (and Design Mode, their fallback in older shells) send each
  request as its own chat message, with no batch, route, viewport or build id.
- PR comments are already persisted with a bounded `anchor_metadata` JSON
  (`omnigent/entities/comment.py`, 1 024-byte cap on the stored, compressed
  value). `list_comments`, the default `GET …/comments` and
  `POST …/comments/send` serve only comments without an anchor.

## Decisions

1. **The review flag lives only in the Electron main process.** It is keyed by
   (window, conversation), defaults to off, is never persisted and is never
   stored on the server. Browser views are per tab, so main resolves a view id
   to its conversation first (`viewConversationId` in `browserTabs.js`). An
   agent call can be routed to a view in another window; the window that owns
   the view decides. The flag is set only after a native `dialog.showMessageBox`
   confirmation that names the session and origin, triggered by a renderer IPC
   with a recent user gesture from the pinned Omnigent origin. No server route,
   session field/label, agent tool, MCP tool, browser action, page script or
   deep link can set it (FR-S1-003). Rationale: anything the server or agent can
   write, a prompt-injected agent can write.
2. **Exact-origin binding.** While set, the agent policy allows only the bound
   scheme + loopback host (`localhost`, `127.0.0.1` or `[::1]`) + port. Today's
   boolean `allowLocalhost` cannot express this, so the bound origin goes to
   every policy check: navigation, popup, redirect, subresource, WebSocket and
   connection.
   - The connected address must be loopback and the route direct. The current
     exceptions that skip the address check for exact loopback hosts and accept
     a proxy's address do not apply to the bound origin. WebSocket upgrades
     report no address, so for them the direct-route check decides.
   - Every other loopback port, private, link-local, CGNAT, multicast and
     reserved address stays blocked; DNS and connected-address checks remain
     active for all other hosts.
   - Omnigent's own ports are refused as review origins, by port, for every
     loopback spelling and both schemes. They are the ports of every local
     Omnigent server the app knows (servers its windows are connected to, the
     local server's pidfile, live daemon records) and of local runner listeners.
     Main checks this before the dialog and again on each agent navigation.
   - The app has no source for runner ports today. In slice 1, local runners
     record their listener port and process ID in the local data directory. Main
     reads the records itself, never through the renderer, and ignores those of
     dead processes. The port of an older runner, or of one with another data
     directory, stays unknown and cannot be refused; that listener serves only
     token-gated WebSocket routes (`omnigent/runner/direct_attach.py`).
3. **Narrow upstream `hostIsThisMachine` (decision A).** Without the flag, agents
   in local-machine sessions are blocked from localhost again. This diverges from
   upstream and is accepted; isolation is kept in small modules (`reviewMode.js`)
   with minimal hooks in `main.js`/`browserViewRegistry.js` to ease upstream
   syncs. Managed-host contexts and the explicit SSH and trusted-host grants for
   other hosts are unchanged. Review mode is offered only to sessions on this
   machine. Main ignores SSH and trusted-host grants whenever the session's host
   ID is this machine's (`readLocalHostId`), even without a live daemon record,
   and neither asks for nor suggests such a grant there. So a grant can neither
   replace the flag nor widen the bound origin.
   - IDs are compared without the `host_` prefix, dashes and case, which is at
     least as loose as both grant stores.
   - The host IDs in live daemon records count as this machine's too, because
     `OMNIGENT_HOST_ID` can override the config file.
   - If neither source has an ID, grants apply as today. If the config file
     exists but cannot be read, main ignores the grants.
4. **Clearing.** The flag clears on review-off, host switch, window close, app
   restart and an 8 h TTL. Every view of the conversation in that window that
   shows the bound origin, also in a subframe, is revoked to `about:blank`,
   whoever opened it, except views with a human context (decision 6).
5. **Reuse the comments store.** Page comments use a new discriminated
   `PageReviewAnchor` (`kind: "page"`, `batch_id`, route with sensitive query
   values redacted, viewport/DPR/preset, element, build SHA or `unknown`,
   screenshot file ref) inside `anchor_metadata`, capped at 1 024 bytes with
   deterministic truncation. No migration unless the JSON column proves
   insufficient. Stored anchors without `kind` stay PR anchors. The store
   decodes every anchor as a PR anchor today, so slice 3 adds the decoding by
   `kind` before anything writes page anchors. `list_comments` and
   `GET …/comments` gain a `batch_id` filter that returns page comments.
   Without it their results are unchanged, so `include_pr_comments` must filter
   out page anchors. `list_comments` wraps free text as untrusted data. Both
   implementations change: `ListCommentsTool` and the runner's REST path
   (`_execute_comment_tool` in `tool_dispatch.py`). An older runner ignores
   `batch_id` and returns no page comments. An older server ignores it too and
   returns file comments, so the runner also filters the result by `batch_id`.
6. **Human address bar unchanged, by a separate human context.** Decision 3
   alone would also block the human, because both share one policy.
   - It exists only for sessions on this machine. Pages of sessions on other
     hosts keep today's behavior.
   - Main gives a view a human context only when a loopback URL is entered in the
     address bar, backed by a recent native key or mouse press in the app window
     that main observed itself and that is not agent input. One press allows one
     navigation. The renderer's word alone never suffices.
   - The context has two parts: wider requests (today's loopback access of local
     sessions) and a read lock against agents. The lock never ends before the
     wider requests do.
   - Navigations from loopback to loopback and reloads, by the human or the page,
     keep both parts and the history. When a main-frame navigation away from
     loopback or by an agent starts, the wider requests end and the agent policy
     applies.
   - The lock ends only when a new main-frame document that was loaded under the
     agent policy, or the awaited `about:blank` below, has committed. Starting a
     navigation is not enough, because it can leave the old page in place (blocked
     redirect, 204, download, slow load). When the lock ends, main clears the
     view's history, so no history step can restore the human's document.
   - The lock refuses every agent tool except opening a URL and closing the tab,
     also on the bound origin; back, forward and reload are refused too.
     `withAgentView` and the history actions check it.
   - An agent navigation is checked first; if it is refused, nothing changes.
     Otherwise main loads `about:blank` and waits for it, as `revokeAgentView`
     does, and then loads the URL under the agent policy, even if it is the same
     URL. If blanking fails, the navigation fails and the lock stays.
   - Slice 2 tests an internal link, a page reload, a blocked redirect, a 204, a
     slow load and agent history.
   - Chat and file links, restored tabs and everything else stay under the agent
     policy: an agent can write a link, so a click on it proves no intent.

## Alternatives rejected

- Server-side session flag: settable by agents/API; violates decision 1.
- "Any loopback" instead of exact origin: lets the agent capture Omnigent's
  own server or other local services.
- New comment table: duplicates an existing, tested store.

## Consequences

- Main-process changes need a desktop build from this fork or a from-source
  run; renderer and server changes ship through the server.
- In normal local sessions, agents and chat/file links lose today's localhost
  previews (intended). The human types the address instead, also after
  leaving loopback (Back no longer reaches the page) and for restored tabs.
- AC-S1-022 expects a plain `GET …/comments` to return page comments. That would
  change the results for existing clients, so slice 3 amends it to the
  `batch_id` filter.
- Rolling the server back past slice 3 breaks comment reads in sessions that
  hold page comments, because older code cannot decode their anchors.

## Slices

0 ADR · 1 store + native dialog · 2 policy hook · 3 server page comments ·
4 renderer toolbar/staging/send · 5 viewport presets · 6 GUI test + docs.
Each slice is one PR with the ACs of the tracking issue.
