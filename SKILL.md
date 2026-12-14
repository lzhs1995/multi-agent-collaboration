---
name: multi-agent-collaboration
description: Coordinate existing CLI agents through a shared evidence contract, Herdr task profiles or native cmux delivery. Preserve original sessions and registered controllers; not a general-purpose parallel-agent launcher.
---

# Multi-Agent Collaboration

Start with the [shared contract](references/collaboration-contract-core.md),
[four modes & five scenarios](references/collaboration-modes.md), and
[task profile selection](references/collaboration-profiles.md).

- Existing task: retain its registered controller, original attempts and evidence.
- For a new Herdr task, read [Herdr collaboration](skills/herdr-collaboration/SKILL.md) and apply its identity, idle and draft checks before using the [Herdr fast-path](references/herdr-fast-path.md).
- New plain cmux or independent terminal task: read the
  [cmux collaboration skill](skills/cmux-collaboration/SKILL.md) (uses same-release `official_codex` identity checks for `codex-aarch64-apple-darwin`).
- Availability continuity across three runtime states (see [shared contract](references/collaboration-contract-core.md)):
  1. All peers healthy (`CODEX_DUAL_CLAUDE` / multi-CLI): dispatch bounded scopes under the selected mode (`hub`, `blind-peer`, `spec-module`, `pipeline`).
  2. Peer unavailable (`CODEX_SOLO` / `solo_self_review`): local transport hiccups are not API outages; after bounded verification under takeover authority, freeze the failed attempt and continue from a safe checkpoint labeled `solo_self_review`.
  3. Supervisor paused or unavailable (`CLAUDE_PEER`): peers advance already-registered bounded deliverables together without seizing global leases or waiting idly.
- Nested teams, such as chapter teams in separate cmux workspaces: read
  [nested research coordination](references/nested-research-coordination.md).
  Herdr organizes work inside each team; cmux organizes coordination between
  terminal teams. Both entries share one task and evidence contract.
  Check referenced actors, chapter ownership, routes and shared review budgets
  with [federation declaration validation](references/federated-declaration-validation.md).
  A consistent declaration does not establish live identity or delivery.

Choose the transport by the live endpoint. Stay inside Herdr across workspaces
on one server. For another known Herdr server use its exact `--session`. Pure
cmux terminals and environments without Herdr use `cmux-agent` or shared files.
Keep remote Windows Mplus jobs on the existing remote receipt path.
`ROSTER_UNINITIALIZED` blocks blind new task dispatch. Read-only `doctor` and
exact `liveness` checks remain available. Follow the [Herdr inspection and
name recovery steps](skills/herdr-collaboration/SKILL.md#inspect-a-server-and-restore-missing-names).

No environment variable enrolls a task or changes old hooks. Do not switch the
global CURRENT merely to enable Herdr. Source changes, installation, client
loading, native reception and business acceptance are separate evidence.

For an outstanding Herdr result, follow the [bounded observation rules](references/collaboration-contract-core.md#herdr-liveness).
While a registered peer works, use `herdr agent wait "$code" --until idle --until done --until blocked --timeout 30000`
in segments of up to 30 seconds. At a missed window, run `herdr-roster liveness` once.
On an API error, retry, human gate or exit, stop automatic contact and report
`[PEER_STALLED]` once. Only the original controller may reserve an authorized
`[CHECKIN]` or `[REASK]` for a verified idle peer. Both directions share two
slots per attempt. Never answer one with another or fall back to terminal input.
Ordinary sessions have no periodic reask or ACK loop. Use independent review
where useful, with no required three-round consensus. Preserve drafts and
original sessions and continue independent work. Nested teams keep their
60-second progress visibility and bounded review rules.

Read-only profile helper: `python3 -B scripts/collaboration_profile.py route`.
Herdr identity helper: `python3 -B scripts/collaboration_profile.py check-herdr --target /absolute/target.json`.
Explicit Herdr topology & UI naming helper: `python3 -B scripts/herdr_roster.py map --all` (see [explicit naming](references/herdr-explicit-naming.md)).
Offline chapter delta validator: `python3 -B scripts/chapter_delta_validator.py /absolute/delta.json` (graduated from the archived `multi-agent-collaboration-upgrade` sandbox; this repository is the single canonical collaboration skill line).
These helpers send nothing, enroll nothing and do not make check-and-send atomic.

For task-driven expansion, session reuse and returning idle owned panels, read
[team capacity and panel lifecycle](references/team-capacity-and-panel-lifecycle.md).

## Deterministic Orchestrator Plane (mac-orch v0.6.1)

Invoke `python3 <repo_or_release>/scripts/mac_orch.py` (an optional `~/.local/bin/mac-orch` wrapper is available only after explicit user-approved `python3 <repo_or_release>/scripts/install_mac_orch.py --apply`) when a multi-file engineering or empirical workflow needs physical Git worktree isolation, collision-free ports, shared runtime resource queuing (`stata-workbench:17485`, `rstudio-clauder:default`, `word-zotero`), and deterministic `gate_cmd` merge gates without burning LLM tokens on coordinator chatter:

- **Single-turn `<50 line` tightly coupled edits**: do them directly in the active session; do not spawn an orchestrated run.
- **Control-plane driver split (`claude_stream_json` vs `herdr` vs optional `acp`)**:
  - Use `driver: "claude_stream_json"` (`ClaudeStreamJsonDriver` via `mg cc <station> [-k <key>] -- -p --input-format stream-json --output-format stream-json --verbose --replay-user-messages`) for headless deterministic Claude slices with zero terminal screen-scraping and zero `check-draft` dependency; each `git_worktree` slice automatically wires worktree-local `<worktree>/.claude/settings.local.json` `PreToolUse` (`Edit|Write|MultiEdit|NotebookEdit`) to `write_boundary_guard.py` without touching global `~/.claude/settings.json`. Use `driver: "herdr"` (`HerdrNativeDriver`) for interactive human-shared panes, and `driver: "codex_rpc"` / startup-prompt `mg cx` for Codex.
  - Keep `driver: "acp"` (`OptionalAcpStdioDriver`) strictly opt-in for native `--acp` adapters such as `agentclientprotocol/codex-acp` (note that `zed-industries/codex-acp` is archived).
- **Single-instance desktop & statistical runtime leases beyond Erwin Part 2**: unlike stateless code containers where Git worktrees alone suffice, host-singleton empirical runtimes (`word-zotero`, `stata-workbench:17485`, `rstudio-clauder:default`) cannot be duplicated per worktree. Standard resources must be registered explicitly (`mac-orch register-resources` / `resource_broker.py register-standard`, never implicitly on `acquire` or `up`). Agents may ONLY `unlock` or `cancel` their own task's tickets (verified by exact 3-tuple `(task_id, workspace_uuid, surface_uuid)` or lease `token`), NEVER another task's in-flight tickets; `--force` is strictly human-only.
- **Observability & TTY boundary**: `mac-orch top` is for interactive human TTYs only; agents MUST use `mac-orch status --json` or `mac-orch locks --json` (or bounded `mac-orch top --iterations 1`), plus `init-spec`, `up`, `merge`, `interrupt`, `resume`, and `rollback-info`.
- **Turns, outages and resume (v0.6.1)**: a Herdr slice counts as finished only after its turn was seen to start (`working` or new transcript records) and then settled; no start within `turn_start_grace_sec` (120 s) fails as `TURN_NOT_STARTED`. `max_turns` defaults to 1; a spec that sets more sends a failed gate's output back to the same agent (not possible for Codex TUI panes or `local_cmd` slices). A gateway outage (502/503/504) is never re-sent automatically: the slice stops as `blocked`/`GATEWAY_OUTAGE` with its locks released and its worktree kept, and a human continues it with `mac-orch resume --run <run_id> [--slice <id>]`, which skips done and ready_to_merge slices. The merge queue skips its gate when the rebased tree equals the tree that already passed the same gate in this run.
- **Hook Trust Governance**: Hook trust dialogs (`Hooks need review`) are strictly human security decisions; agents must report and wait for human authorization, never auto-bypass.
- Existing in-flight tasks keep their registered controllers, original attempts, and receipts unchanged.
