---
name: herdr-collaboration
description: Coordinate existing context-bearing agents in Herdr using bounded tasks, versioned evidence and explicit acceptance. Use for requested Herdr collaboration in the inherited service or an explicitly designated existing local service; retain registered legacy task controllers.
---

# Herdr collaboration

When you start involving peers or receive a peer's `[TASK:...]`, run
`herdr-roster audit` in your Herdr session. Exit 4 lists missing names and
suggests the corresponding `herdr-roster quick-set` command. Check the actual
roles and duties, preview it with `--dry-run`, then apply it in the owning
session. A running CLI missing from Herdr's agent list needs process detection
before it can receive a short code.

Before sending, verify the original identity, registration and explicit `idle`
status. Immediately check `herdr-roster check-draft --session "$session" --pane "$pane"`.
Preserve drafts (exit 2) and unknown input (exit 3). Only an authorized message
with `empty` (exit 0) may go once via
`herdr --session "$session" agent prompt "$code" "$message"`. This check cannot
prevent a concurrent edit. If the checks fail, leave a shared handoff.

## Inspect a server and restore missing names

Keep requests inside the same Herdr server even across workspaces. For another
known Herdr server, select its exact `--session`. Use `cmux-agent` or a shared
handoff for plain cmux terminals or teams without Herdr. Remote Windows Mplus
jobs keep their existing remote receipts. Never type into a Herdr host surface.

Run these read-only commands from the checkout or the selected release root.

~~~sh
python3 -IB scripts/herdr_roster.py doctor --session "$session" --json
python3 -IB scripts/herdr_roster.py liveness --session "$session" --pane "$pane" --json
python3 -IB scripts/herdr_roster.py reconcile --session "$session" --dry-run --json
~~~

`ROSTER_UNINITIALIZED` blocks blind dispatch of a new `[TASK:`. Exact read-only
checks remain available. Doctor reports registration gaps, unknown processes,
socket, protocol, server version, free disk bytes and swap. For spatial labels
use audit. A shell, process hint or successful diagnostic grants no permission
to send. The client pins an existing Unix socket and requires a matching server.
A path of 104 bytes or more cannot fit the Darwin socket field with its NUL.
Never shorten it by changing HOME, making a link or starting another session.

### Check the sending process

On first use, after resume and after an upgrade, run this from the actual
sender's tool environment. Select its own Herdr session even when sending
across sessions. Use the regular doctor separately for the destination.

~~~sh
python3 -IB scripts/herdr_roster.py doctor --session "$session" --caller --json
~~~

The caller check reads the local Herdr lists, matches the cmux terminal's
workspace and surface UUIDs to the inherited IDs, checks PID 1 visibility
and tests the existing disk admission lock. It never creates the lock, cleans
leases, takes a capacity reservation or scans other panes' screens. A busy
lock is a separate result from denied access. Run the normal disk admission
tool for any planned write. Plain cmux terminals use the cmux identity path.

- Exit 0 means the four probes passed and the caller's identity and short
  name were verified. The full session audit is separate.
- Exit 3 means a capability, context or host check failed. Inspect each
  `checks` entry and `errors`. For `CALLER_ACCESS_DENIED` inspect the calling
  process's actual permissions. For `SOCKET_MISSING`, `CONNECTION_REFUSED` or
  `SERVER_NOT_RUNNING` check the pinned service with its owner.
- Exit 4 means the checks ran but registration needs attention. A missing
  native ID, unexpected terminal, duplicate name or mismatched Codex thread
  requires owner verification. Preserve all existing names.

For `MISSING_NAME` only, the owner of a verified Codex pane with an approved
pane label can preview its assigned short code. Set `code` to that exact code.

~~~sh
python3 -IB scripts/herdr_roster.py reconcile --session "$session" --ensure-caller-name "$code" --dry-run --json
~~~

Only for a reviewed one-name plan, in an exclusive naming window, replace
`--dry-run` with `--apply --exclusive`. The caller mode fills just the missing
agent name, verifies it and records the binding. Re-run the caller check.
If the result is uncertain, inspect live metadata and the registry before
any further action. Other panes stay under their own owners.

All diagnostic results keep `delivery=UNTESTED`. Verify both directions with
distinct authorized markers, new native receipt records and matching replies.
Keep the original attempt on timeout. A queue entry alone cannot establish
that the peer handled the message. Never resend to obtain missing evidence.

### Record and restore approved names

Only the owner may record already approved names with
`python3 -IB scripts/herdr_roster.py record-registry --session "$session" --pane "$pane"`.
Repeat `--pane` for each named target. The default file is
`~/.local/state/multi-agent-collaboration/herdr/roster-registry.json`
(mode 0600 inside a private directory). Schema v1 records source, recording and
verification times, stale flags, desired names, CLI, revision and pinned identity.
Use display labels only. Keep prompts and credentials out of names. A record
never proves that a target is still present.

Preview is the default. Check the plan, then only in an owner-controlled
exclusive naming window use `reconcile --session "$session" --apply --exclusive`.
The flag acknowledges the window. Herdr has no atomic conditional rename.
The tool rechecks the endpoint, pane, terminal, native session and absence of
label conflicts at the same revision. Missing or ambiguous identity, stale data
or insufficient space (under 20 GB after reserves and peak) stops writes.
Only missing values can be restored. On partial failure inspect completed and
unconfirmed actions and re-read live metadata before deciding how to proceed.
No command above sends a prompt.

## Existing collaboration contract

For a new collaborative task, read the shared
[contract](../../references/collaboration-contract-core.md),
[modes & five scenarios](../../references/collaboration-modes.md),
[Herdr fast-path](../../references/herdr-fast-path.md), and
[profile rules](../../references/collaboration-profiles.md). An existing registered
task retains its controller and original attempts; moving inside Herdr does not
migrate it.

This is the inward skill for an existing team. For a chapter team inside a cmux
workspace, read [nested research coordination](../../references/nested-research-coordination.md):
the chapter supervisor delegates bounded work, consumes executor results and
reports chapter deltas to the senior supervisor through the
[outward skill](../cmux-collaboration/SKILL.md). It defines the four modes and the
five shared rules, including task-scoped 60-second progress visibility and a
three-round ceiling for ordinary revision. Do not duplicate that contract here.

1. For the inherited service, verify `HERDR_ENV=1` (or `python3 -B ../../scripts/herdr_roster.py caller-env` when a legacy Magpie launch passed `HERDR_ENV=0` while preserving `HERDR_PANE_ID` and a live `HERDR_SOCKET_PATH`). An outer caller may instead
   inspect an explicitly user-designated existing local service with a fixed
   `--session <name>` selector; never fabricate inherited environment or use a
   focused service by default. Read `herdr --skill` and check `herdr status` with
   that same selector when selected. The installed CLI is the command authority.
   Do not copy an online or newer command syntax.
2. Discover original participants through `herdr pane list` and `herdr agent list`.
   Pin the server endpoint, pane ID, terminal ID and `agent_session.value` with
   `kind=id` in the task evidence. If `agent list` omits a wrapped binary (such
   as `codex-aarch64-apple-darwin`) or reports `unknown`, cross-check
   `herdr pane process-info` and `pane read` before assuming the agent exited.
   Assign human-readable spatial labels (`[T<idx>·<pos>|<pID>] <ROLE>-<CLI> · <duty>`)
   and ASCII agent short codes via [`scripts/herdr_roster.py`](../../scripts/herdr_roster.py)
   following [explicit naming](../../references/herdr-explicit-naming.md); display
   names, focus and outer cmux surfaces never replace native session identity.
3. Before a message, recheck that identity and actual input state. Use the
   official `agent prompt` route. Never send `Tab` or `Enter` to a Codex
   target to submit or repair delivery. Preserve real
   drafts and dialogs. Existing user authorization applies to known approval
   questions; unknown questions remain pending. Never reset a peer to fix delivery.
4. Send a concrete question directly. For an explicitly required formal artifact,
   send its task ID and pinned input/assignment path; the receiver reads the body.
   Ordinary chat does not require a report file. Use the official history fallback
   only if a completed response cannot otherwise be recovered.
5. Follow [Herdr liveness](../../references/collaboration-contract-core.md#herdr-liveness)
   within the original deadline. For a registered working peer, wait in segments
   of up to 30 seconds. Stop waiting on `idle`, `done` or `blocked`. Verify the
   actual result. On a missed observation window or early idle without the
   expected result, run the read-only diagnosis once.

   `herdr --session "$session" agent wait "$code" --until idle --until done --until blocked --timeout 30000`

   `herdr-roster liveness --session "$session" --pane "$pane" --json`

   API errors, retries, human gates and exits stop automatic contact. Record
   the cause and report `[PEER_STALLED]` once. Never use raw terminal input for
   an unregistered or busy peer, a draft or an uncertain state.
6. Confirm the original receiver's new native message when claiming reception;
   read its response or output before integrating it. The supervisor records
   the actual scoped decision, outstanding items and next dependency. No ACK loop.

7. Only the original controller can reserve either of the two shared
   `[CHECKIN]` / `[REASK]` slots before an authorized idle inquiry. Follow the
   [timing and reservation rules](../../references/collaboration-contract-core.md#herdr-liveness).
   Answer with work status only. Child `[DONE]` closes that task. Request a next
   item only under an authorized, open parent task.

Keep the actual native representation: a queue enqueue, rendered mid-turn
attachment and independent user turn are different records. If a client renders
a prompt as a queued-command system reminder, record that evidence separately;
do not label it a legacy native-user receipt or replay the prompt to manufacture
one. A discovered file plus a substantive reply can establish body reading and
result availability without proving the original notification was received.

For inner Claude callers, read the [observed caller boundary](../../references/herdr-caller-boundary.md).
Receiver pinning and a completed main-session tool result do not authenticate a
future sender. Preserve unknown branch identity; PID, session ID and inherited
environment alone are insufficient.

`python3 -B scripts/collaboration_profile.py check-herdr --target <absolute-json>` from the
complete MAC source performs a read-only check. Target fields are `endpoint`
(`transport=herdr`, absolute `socket`), `pane_id`, `terminal_id`, and
`native_session_id`. It sends nothing and does not make check-and-send atomic.
Add `--session <name>` for a designated existing local service, including an
authorized caller outside Herdr. The helper checks actual status socket/session
and compatibility before the agent list; every command keeps the selector.
Without a selector, inherited `HERDR_ENV` and socket remain required. This helper
does not implement remote `--machine` forwarding. For that separate capability,
use the official supported selector and preserve machine plus endpoint identity.

Cross-workspace on one server can stay in Herdr. Across servers preserve the
explicit endpoint/selector, not just a pane name. For independent terminals use
the [cmux profile](../../references/cmux-collaboration-profile.md). Never type a
peer message into the outer cmux terminal hosting Herdr.

In scientific work, read the domain skill as well. Assign chapter ownership,
validate structured chapter handoffs offline with [`scripts/chapter_delta_validator.py`](../../scripts/chapter_delta_validator.py),
share milestone deltas through chapter supervisors, and serialize global
Word/Zotero writes. Do not wire external probabilistic APIs (such as JEV) into
identity, source truth, locks or completion checks.

For inward task allocation, reuse and normal closure of finished owned panes, read
[team capacity and panel lifecycle](../../references/team-capacity-and-panel-lifecycle.md).

## Deterministic Orchestrator Plane (mac-orch v0.6.0)

Keep single-turn `<50 line` edits in the current pane. Apply the same audit, identity, idle and draft checks to lightweight questions and `blind-peer` reviews.

Switch to `python3 <repo_or_release>/scripts/mac_orch.py` (`~/.local/bin/mac-orch` is available after explicit user-approved `python3 <repo_or_release>/scripts/install_mac_orch.py --apply`) when parallel slices edit overlapping repositories or contend for `stata-workbench:17485`, `rstudio-clauder:default`, `word-zotero`, or local ports:

- **Driver selection & worktree-local `PreToolUse` guard**: select `driver: "claude_stream_json"` (`mg cc <station> -- -p --input-format stream-json --output-format stream-json --verbose --replay-user-messages`) for headless Claude slices without screen-scraping or `check-draft`, `driver: "herdr"` for interactive human-shared Herdr panes (interrupt sends `C-c` only when check-draft is `empty` and the pane still carries the slice's agent name; `draft` and `unknown` are left untouched), and opt-in `driver: "acp"` only for native ACP adapters such as `agentclientprotocol/codex-acp` (`zed-industries/codex-acp` is archived). Each `git_worktree` slice writes worktree-local `<worktree>/.claude/settings.local.json` wiring `PreToolUse` (`Edit|Write|MultiEdit|NotebookEdit|Bash`) to `write_boundary_guard.py` (excluded via git `info/exclude`) without modifying global `~/.claude/settings.json`. Inside a slice the guard fails closed when its spec or hook payload is unreadable; ordinary sessions exit 0 immediately.
- **Single-instance desktop/statistical leases & strict ticket ownership**: singleton host tools (`word-zotero`, `stata-workbench:17485`, `rstudio-clauder:default`) extend beyond Erwin Part 2's container/worktree model. Standard resource registration (`register-resources` / `register-standard`) is explicit; agents may ONLY `unlock` or `cancel` their own task's tickets (3-tuple / `token` verified), NEVER other tasks' in-flight tickets. `--force` needs a typed `CONFIRM <id8>` on a terminal without agent environment markers; a disposition file is recorded as evidence but never authorizes by itself, and `nlm-account:*` / Word-owned tickets stay protected even under `--force`. A busy resource makes `mac-orch up` withdraw its own queued ticket instead of leaving it in the v0.5.2 queue.
- **Observability & non-blocking agent queries**: `mac-orch top` is interactive human TTY only; agents MUST use `mac-orch status --json` or `mac-orch locks --json` (or `mac-orch top --iterations 1`), plus `init-spec`, `up`, and `merge`. Existing registered tasks retain their original controller and receipts.
- **Hook Trust Governance**: Hook trust dialogs (`Hooks need review`) are strictly human security decisions; agents must report and wait for human authorization, never auto-bypass.
- **Disk floor**: `mac-orch up` asks `agent-goal-disk` for every slice checkout plus the merge `_integration` checkout, sized from the tracked tree. A missing gate binary fails closed; `--skip-disk-gate` works only with `MAC_ORCH_ALLOW_MISSING_DISK_GATE=1` in isolated tests.

## Pane references and role split

Use [`herdr-ref`](../herdr-ref/SKILL.md) to turn what the user pastes or types into exact panes. When a message contains `@herdr-targets[...]{...}`, a `@pC [... pane=w1:pC ...]` line, or short codes such as `@pB`, `@LU`, `@t2-codex`, run `herdr-ref resolve <tokens> --json` first and echo the resolved `session`, `pane_id` and agent name in your first sentence; a ref that names another session (`session=stata`, `stata/w1:p1`) resolves there. Position codes (`@LU`, `@RD`, …) are scoped to the current tab; on exit 3 (not found or ambiguous) ask the user instead of guessing.

When the user assigns roles this way, an AGY seat often supervises dispatch, acceptance and the user summary. A Claude seat handles the main implementation and final review. Codex seats take bounded single-turn checks whose inputs are already on disk (about five minutes at most, no open-ended polling or `/goal`). Each executor reports `[DONE:<task_id> ...]` once through the checks above or leaves the result file for the supervisor to collect.
