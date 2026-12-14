---
name: cmux-collaboration
description: Coordinate independent terminal agents or chapter supervisors across cmux workspaces, including workspaces hosting Herdr teams. Use the original task controller and the receiver's actual native endpoint; retain pure cmux workflows.
---

# cmux outward collaboration

Use cmux to locate and coordinate independent terminal teams. For a nested
research project, each chapter has a cmux workspace containing its Herdr team;
chapter supervisors report to one senior supervisor. Pure cmux teams remain
supported and do not need Herdr installed.

Route by server identity even across workspaces. Use the inner Herdr route
for the same server and an exact `--session` for a different known Herdr
server. `ROSTER_UNINITIALIZED` prevents blind new task dispatch while exact
`herdr-roster liveness` remains read-only. See the [diagnostic and recovery
procedure](../herdr-collaboration/SKILL.md#inspect-a-server-and-restore-missing-names).
For a plain terminal without Herdr use `cmux-agent` or a shared handoff. For
remote Windows Mplus work, retain the original remote receipts. Never use the
outer cmux surface to type into a Herdr team.

Read the [common contract](../../references/collaboration-contract-core.md),
[modes & five scenarios](../../references/collaboration-modes.md), and
[profile rules](../../references/collaboration-profiles.md). For multiple teams,
also read [nested coordination](../../references/nested-research-coordination.md)
for the four modes, 60-second progress visibility and five collaboration rules.
For official Codex startup or caller failures, read
[official client compatibility](../../references/official-codex-caller.md).
Keep installation selection, foreground authentication and task acceptance separate.

1. Resolve the existing task and participants before dispatch. Pin workspace,
   pane, surface and original native session for an independent terminal. For a
   Herdr team, also pin the service selector/endpoint and inner supervisor's pane,
   terminal and native session. An outer surface identifies a container, not its
   current inner recipient.
2. Coordinate chapter milestones, interface questions, resource conflicts and
   accepted deltas through supervisors. The senior supervisor owns whole-project
   integration; chapter supervisors retain their chapter outputs. Direct peer
   discussion is useful when scoped, but does not silently reassign ownership.
3. Select delivery for the actual recipient. Independent native cmux terminals
   use the [cmux profile](../../references/cmux-collaboration-profile.md) and
   [verified delivery](../../references/verified-compose-delivery.md). For an
   inner Herdr supervisor, use the [Herdr skill](../herdr-collaboration/SKILL.md)
   with its explicit service selector. Never type into the outer multiplexer
   and assume the intended inner pane receives the message.
4. Preserve drafts and original attempts. Both directions need actual native
   reception/body-reading evidence; a file mailbox or queued notice alone does
   not prove that an idle agent woke or consumed the task. Observe the original
   attempt after an uncertain result; do not resend it to manufacture a receipt.
5. Read and decide on a chapter's versioned deliverable (optionally pre-checked
   with [`scripts/chapter_delta_validator.py`](../../scripts/chapter_delta_validator.py))
   before dispatching dependent integration work. Keep inner Herdr panes labelled
   per [explicit naming](../../references/herdr-explicit-naming.md) so sidebar
   status pills stay readable across workspaces. Return the scoped decision and
   remaining issues; do not require an ACK of that decision. Global Word/Zotero
   and account leases remain shared across workspaces and Herdr services.

6. Executors follow the same shared executor-initiated request rule and its
   active-scope and stopping conditions. An explicitly enrolled reask runner is
   one implementation, not automatic permission to start repeated inquiries.

New task guidance does not migrate an existing cmux controller, callback or
continuing registration. Use the [complete cmux guidance](../../references/cmux-legacy-entry.md)
only for the applicable protocol. Reading this entry does not enroll teams,
start agents, install hooks or authorize changes to another team's files.

For outward team capacity, owned-container boundaries and recovery-preserving closeout, read
[team capacity and panel lifecycle](../../references/team-capacity-and-panel-lifecycle.md).


## Explicit local controller for a new pure cmux task

The local `cmux-agent` wrapper supports an explicit installed controller source.
For a newly assigned task using the installed unified release, inspect its CLI
without sending a message:

```sh
/Users/lzhs/.local/bin/cmux-agent --controller-source /Users/lzhs/.local/share/multi-agent-collaboration/releases/herdr-20261124-f3d8b9ac920a/source --help
```

Use the same prefix before `self`, `ask`, `send`, `broadcast`, or `reconcile`.
Record that source with the new task and retain it for its later attempts.
The local wrapper accepts only the installed unified release above and the
historical `0.4.79-72cadd8be8d0/source`, not arbitrary executable source paths.
Calls without this option keep their existing historical route. Existing tasks
must use their original controller; this option does not migrate old intents,
registrations, callbacks, or resource leases. A successful help invocation
verifies CLI loading only; actual delivery still requires native reception.
