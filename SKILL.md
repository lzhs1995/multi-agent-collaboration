---
name: multi-agent-collaboration
description: Coordinate existing CLI agents through a shared evidence contract, Herdr task profiles or native cmux delivery. Preserve original sessions and registered controllers; not a general-purpose parallel-agent launcher.
---

# Multi-Agent Collaboration

Start with the [shared contract](references/collaboration-contract-core.md),
[four modes & five scenarios](references/collaboration-modes.md), and
[task profile selection](references/collaboration-profiles.md).

- Existing task: retain its registered controller, original attempts and evidence.
- New Herdr task: read [Herdr collaboration](skills/herdr-collaboration/SKILL.md) and use the [Herdr fast-path](references/herdr-fast-path.md) (`herdr agent prompt` after checking for an empty compose prompt).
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

No environment variable enrolls a task or changes old hooks. Do not switch the
global CURRENT merely to enable Herdr. Source changes, installation, client
loading, native reception and business acceptance are separate evidence.

The Herdr profile adds no periodic reask, ACK loop or required three-round
consensus. New nested tasks use the requested 60-second progress visibility
and bounded review rules in the nested coordination reference; a progress
observation does not resend a prompt or wake a model. Existing explicitly
registered workflows retain their contracts.
Use only useful independent review, preserve drafts and original sessions, and
continue independent authorized work during finite observations.

Read-only profile helper: `python3 -B scripts/collaboration_profile.py route`.
Herdr identity helper: `python3 -B scripts/collaboration_profile.py check-herdr --target /absolute/target.json`.
Explicit Herdr topology & UI naming helper: `python3 -B scripts/herdr_roster.py map --all` (see [explicit naming](references/herdr-explicit-naming.md)).
Offline chapter delta validator: `python3 -B scripts/chapter_delta_validator.py /absolute/delta.json` (graduated from the archived `multi-agent-collaboration-upgrade` sandbox; this repository is the single canonical collaboration skill line).
These helpers send nothing, enroll nothing and do not make check-and-send atomic.

For task-driven expansion, session reuse and returning idle owned panels, read
[team capacity and panel lifecycle](references/team-capacity-and-panel-lifecycle.md).

## Deterministic Orchestrator Plane (mac-orch v0.6.0)

Use `~/.local/bin/mac-orch` (`scripts/mac_orch.py`) when a multi-file engineering or empirical workflow needs physical Git worktree isolation, collision-free ports, shared runtime resource queuing (`stata-workbench:17485`, `rstudio-clauder:default`, `word-zotero`), and deterministic `gate_cmd` merge gates without burning LLM tokens on coordinator chatter:

- **Single-turn `<50 line` tightly coupled edits**: do them directly in the active session; do not spawn an orchestrated run.
- **Control-plane driver split (`claude_stream_json` vs `herdr` vs optional `acp`)**:
  - Use `driver: "claude_stream_json"` (`ClaudeStreamJsonDriver` via `mg cc <station> [-k <key>] -- -p --input-format stream-json --output-format stream-json --verbose --replay-user-messages`) for headless deterministic Claude slices with zero terminal screen-scraping and zero `check-draft` dependency; use `driver: "herdr"` (`HerdrNativeDriver`) for interactive human-shared panes, and `driver: "codex_rpc"` / startup-prompt `mg cx` for Codex.
  - Keep `driver: "acp"` (`OptionalAcpStdioDriver`) strictly opt-in for native `--acp` adapters such as `agentclientprotocol/codex-acp` (note that `zed-industries/codex-acp` is archived).
- **Single-instance desktop & statistical runtime leases beyond Erwin Part 2**: unlike stateless code containers where Git worktrees alone suffice, host-singleton empirical runtimes (`word-zotero`, `stata-workbench:17485`, `rstudio-clauder:default`) cannot be duplicated per worktree and must be serialized through `Broker` FIFO leases + read-only runtime idle probes (`mac-orch locks` / `mac-orch acquire` / `mac-orch reap` / `mac-orch unlock`).
- **Multi-slice parallel implementation & observability**: generate a spec (`mac-orch init-spec --output run.json`), run (`mac-orch up --spec run.json`), merge serially (`mac-orch merge --run <run_id>`), monitor via `mac-orch status` / `mac-orch top`, halt via `mac-orch interrupt --run <run_id> [--slice <slice_id>]`, or inspect rollback commands via `mac-orch rollback-info`.
- **Release Promotion Upgrade Checklist (Codex Hook Trust)**: Whenever `~/.codex/hooks.json` paths change on release promotion, immediately prompt/assist the user to confirm Codex's `Hooks need review -> 2. Trust all and continue` dialog so headless/spawned Codex slices do not stall.
- Existing in-flight tasks keep their registered controllers, original attempts, and receipts unchanged.
