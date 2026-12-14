# Shared collaboration contract

Use this contract for new tasks in either transport. Existing tasks keep their
registered controller, input attempts and acceptance contract. Reading a skill
does not enroll a task, start an agent, grant shared writes or enable a loop.

For a nested team of teams, apply [nested research coordination](nested-research-coordination.md).
It defines inward/outward responsibilities, four task modes, traceable handoffs,
60-second progress visibility, bidirectional conversation evidence, bounded review
and recovery. One shared contract serves both skill entries; task registration
and actual runtime observation remain separate from reading these instructions.

## Assign useful work

The supervisor owns scope, integration and final acceptance. An executor owns a
bounded deliverable; a reviewer evaluates named evidence. For each bounded work
package, choose zero, one or two executors based on independent work, not the
number of available panes. This is not a cap on a book's separate chapter teams.
Use the designated context-bearing sessions. Preserve their history and actual
drafts; communication trouble is not authority to reset, replace or switch them.

A substantive assignment records the objective, task ID, original participants,
input versions, allowed output paths, single writer for shared files, verification
and stopping condition. A short question need not become a formal file package.
For a new nested chapter/team assignment, use the
[nested research coordination layout](nested-research-coordination.md).
Maintenance is a separate assignment; it must not silently consume a dissertation
reviewer's scope. Explicitly assigned maintenance is not a model capability fault.

For a takeover, read the complete applicable authorization and later directions;
record the clause used and the observed reason. Distinguish executor failure,
transport failure, capacity/resource limits and an authorized efficiency choice.
More than one may apply. A refused maintenance notice does not establish failure
of every task channel; a working file mailbox does not establish formal dispatch.
Keep the failed attempt's time and scope: repeated observations of one probe are
not independent sends or API retries, and an earlier failure does not prove a
continuing outage. Use existing authority without adding an approval loop.

When an executor recovers, state who finishes an already started package and who
owns subsequent work. Record start, recovery, freeze and acceptance separately;
reuse accepted work at the handoff boundary. Preserve original sessions, output
ownership and resource limits. Label solo results as self-review.

Three continuity modes govern authorized degradation without silent role drift:
- `CODEX_DUAL_CLAUDE`: supervisor and two independent reviewers/executors operate on disjoint scopes or high-risk cross-checks.
- `CODEX_SINGLE_CLAUDE` / `CODEX_SOLO`: when one or both executors are terminally rate-limited or unavailable and user takeover authority applies, freeze the failed attempt, record a takeover manifest, keep any healthy peer on its own bounded work, and label unreviewed supervisor output `solo_self_review`.
- `CLAUDE_PEER`: when the supervisor is temporarily blocked, peers may complete only already-registered bounded file scopes without claiming whole-project acceptance or shared Word/Zotero leases.

TypeSafe JEV was tested in S0/S1 (`120/120` HTTP 200 on `jev-1.14.0` on 2026-10-25; unlimited budget `R499` authorized 2026-10-31) and in a small 2026-10-26 shadow check (`today_inbound_rule_coverage`: `25/31` inbound items needed no model, including `15` `ccc` `FIXED_NUDGE` messages), while the planned 15-pair / 192-sample efficiency comparison finished `0/15` (`j2`/`j3` timed out, `j5` stopped). Because evaluation was never completed and no end-to-end gain was demonstrated, JEV is discontinued from the collaboration base; deterministic local checks govern identity, locks, source truth and completion.
For multi-tab / multi-pane Herdr readability, apply [explicit spatial naming](herdr-explicit-naming.md) (`workspace/tab/pane/agent rename`) while keeping native session IDs authoritative.
For model-agnostic topology selection (`hub`, `blind-peer`, `spec-module`, `pipeline`), anti-anchoring blind drafts, granularity thresholds (`<50` lines done inline by the lead) and two-tier review severity (`BLOCKER` vs `ADVISORY`), see [collaboration modes & scenarios](collaboration-modes.md) and [Herdr fast-path](herdr-fast-path.md).
For multi-chapter handoffs, validate structural delta completeness offline with [`scripts/chapter_delta_validator.py`](../scripts/chapter_delta_validator.py).

### Executor-initiated requests

Within an explicitly assigned collaboration whose overall task remains active,
an executor prepares one concrete request for its designated supervisor
when it has delivered or frozen its assigned work and can take a bounded next
item, when it has no assigned work within that active scope, or when a specific
question needs the supervisor's decision. State the delivered result and any
open items, then the proposed next item or exact question. Send it through the
authorized channel when eligible. For Herdr follow [the inquiry rules](#herdr-liveness)
under the open parent task. A child delivery notice remains a separate result.
Reuse the original artifact version/hash for formal
deliverables; an ordinary question needs no new report or fingerprint file.
Continue authorized independent work while the answer is pending.

Observe an unconfirmed request through its original attempt; do not resend it.
A mere receipt does not answer the question. A substantive answer, including
“no new work”, closes that request; no ACK of that answer is required. Once the
overall task is complete, cancelled or stopped, do not keep requesting work or
invent new scope. Reopen only for a relevant new assignment or direction, an
unresolved dependency or material new problem within existing authority, or an
explicit cadence for an overall task that is still active. Ordinary clock ticks,
supervisor milestones and unrelated state changes are not new requests.

For the same non-urgent request and unchanged state, space any authorized repeat
reminders at least 60 seconds apart. [Herdr liveness](#herdr-liveness) requires
at least 180 seconds between its two inquiries. Elapsed time alone never
authorizes a message.
Report a material new blocker, authorization withdrawal or immediate write risk
promptly, without this delay. Keep any unknown earlier operation separately
unresolved. This behavioral duty is shared by Herdr and cmux; only the transport
differs. The legacy enrolled reask runner remains a separately authorized
mechanism under its original task and controller.

Installing or reading this rule, SessionStart and Stop reminders do not enroll
a task, start a timer, send a request or prevent turn end. A completed overall
task with no remaining assignment is closed idle for this scope. Existing
independent tasks and their actual outstanding items remain separate. Do not
modify or disable their hooks or schedules as a consequence of this rule.

## Evidence and outcomes

Keep submission, native reception, full body reading, produced artifact,
supervisor acceptance and resource release distinct. An ACK, lifecycle state,
hash match or file existence establishes only the fact it actually checks.
Bind substantive handoffs to input/output fingerprints (version or hash), the
decision they implement, task ID and exact participants; preserve that binding
through acceptance. Child packages also identify their parent task and chapter.
Do not introduce an ACK of an ACK. Read and integrate a finished result before
dispatching dependent work. Preserve unanswered or unknown items in the ledger.

The reviewer chooses its own verdict from the supported outcomes. Keep any
requested outcome separate from the actual reviewer decision; do not prefill or
report the requested outcome as the reviewer's judgment.

A write audit states its inspected paths and time window. A clean package-root
diff says nothing about outside maintenance or memory writes. Record relevant
outside writes with their existing authority; add post-freeze activity separately
instead of changing a frozen report. A missing authorization check remains
unverified, rather than becoming a claim of unauthorized action.

For related packages, carry forward the agreed audit scope and cutoff instead of
silently reducing them when a checker changes. Cover the task's actual write
channels: direct tools, shell redirection, generators and their relevant outputs;
include memory, temporary or maintenance paths when those channels use them.
Record exclusions. Validate a new or changed checker against a known positive
case; do not create real out-of-scope writes as a test or mandate a whole-machine
scan on every package. A supervisor's caveat does not repair missing coverage.

Bind review claims to object ID, paragraph/page or other locator, short supporting
quotation and input version/hash. Check that the quote supports the claim, not
merely that it occurs somewhere. Verify objects, negation, qualifications, model
names and completion status as well as numbers. State the denominator and stage
for every count; proposed adoption is not an applied or accepted change.

Validate one real input/output example before a batch. Save each completed batch
before reading the next. Reuse accepted decisions against unchanged evidence;
review only changed scope and unresolved issues. New review tasks default to one
pass; add corrections only when needed, with at most three review/correction
rounds in total. Do not add reciprocal reviews to fill a round quota. Unresolved
scientific questions remain explicitly unresolved; exhausted time, token or round
budgets never turn them into PASS. Scheduler steps and message hops are not review
rounds. Existing registered review contracts remain unchanged.

## Bounded communication

New Herdr tasks use the official lifecycle primitives with finite timeouts;
new cmux tasks use their selected supported transport. Registered older tasks
retain their original cadence. Environment alone never overrides registration.
Do not add polling, repeated continuation prompts or stop-hook loops by default.
Preserve the original attempt on timeout, stalled or ambiguous delivery. Inspect
before further action; those outcomes never authorize blind resubmission.
Continue independent work while observing the pending result.

During active work, provide a brief factual progress update at least every
60 seconds and persist completed batches or changed state in the checkpoint.
Notify the relevant coordinator once when work stops or a blocker changes.
This is a progress obligation, not a new minute-by-minute ACK demand, wake-up
service or recurring prompt loop. A durable file alone cannot wake its reader.
Send substantive task-ready, result-ready, blocked or changed-decision events
once with a stable event ID and the original body/artifact reference. An observer
may report stale progress, but silence alone is not proof of executor failure.

Within already authorized collaboration, either side may offer a relevant
clarification or correction while work continues. Preserve drafts and avoid
interruptions. Use the registered transport. For Herdr, leave a shared handoff
when the recipient is busy or any of the checks below fail.
Reception, body reading and acceptance remain separate, including for queued
messages. A request for acknowledgement must not become an ACK-of-ACK chain.

### Herdr liveness

The original controller observes an outstanding assignment or decision under
its registered task and attempt. Keep the deadline, prior observations and
message history across restarts. Ordinary sessions stay outside this policy.
Never start a timer, new controller or continuation loop to check a peer.

**Wait for a result.** Check the original receipt and agreed output first.
While a registered peer is working, use the following native wait in segments
of at most 30 seconds (the CLI takes milliseconds). Shorten the last segment
to the remaining time.

`herdr --session "$session" agent wait "$code" --until idle --until done --until blocked --timeout 30000`

Use observation windows of 90, 180 and 300 seconds as work continues. Stop at
the earlier of the original deadline and 20 minutes from the start of observation.
On an early state change, check the result immediately. Never repeat a wait
that returns immediately or poll with a loop combining `sleep` and a pane or
agent read in either order. An unregistered peer can only be diagnosed.

**Diagnose once** at a missed window or early idle with an outstanding result.
Use `herdr-roster liveness --session "$session" --pane "$pane" --json` with a
verified wrapper, or run the matching source from the repository root.

```sh
python3 -B scripts/herdr_roster.py liveness --session "$session" --pane "$pane" --json
```

For a file deliverable add `--artifact /absolute/file --task-started-at RFC3339`.
For a notification only, omit both. The controller can supply its previous
report via `--baseline /absolute/previous.json` (up to 16 KiB) for the same
task, attempt, peer identities, working turn and expected output. Discard the
comparison if the socket, pane, terminal, native session, foreground PID or
process group changes, or the clock goes backwards. Carry forward the last
real progress time. Animations, timers and revision counters do not reset it.

The read-only command returns `herdr-roster-liveness-v1` JSON. It samples one
visible frame using an 8-second total limit, up to 128 KiB of screen data and
1 MiB per roster response. It writes nothing, sends no keys and omits screen
text. Exit 0 includes explicit faults. Exit 3 indicates insufficient evidence
and exit 2 indicates invalid arguments. No exit code authorizes delivery.

| Observed state | Controller action |
| --- | --- |
| `UNKNOWN` | Verify the target and evidence. If unresolved, leave the handoff and stop. |
| `DEAD_SHELL_ONLY`, `NEEDS_HUMAN_GATE` or `API_RETRY_OR_ABORTED` | Stop all automatic contact immediately, even if status says `working`. Record the cause on the original attempt. |
| `ARTIFACT_READY_NOTICE_MISSING` | Inspect the expected version, hash, contents and original receipt. A fresh nonempty file is only a candidate. Check it independently even when a fault takes priority. |
| `STALE_WORKING_SUSPECT` | Stop waiting after comparable observations show no meaningful progress for at least 180 seconds (default and minimum `--stale-after-seconds`). Report the evidence without restarting or replacing the peer. |
| `HEALTHY_WORKING` | Keep working independently. Retain the first sample as a baseline and wait within the remaining budget. |
| `SILENT_IDLE_OR_RECOVERABLE` | Check the outstanding result and the inquiry rules below. |

An API error, retry, human gate or exit stays recorded even after the error
scrolls away or a launcher reports `idle` again. Only the original owner can
clear that stop after verifying human recovery. Never change a gateway, resume
a peer or send even a single automated inquiry on a stopped attempt.

**Bound idle inquiries.** Only use these for an authorized, still-open task
with a missing result or decision and a verified idle recipient.

1. Wait at least 90 seconds for the first `[CHECKIN]`. Name the one missing
   file, receipt or decision. A project-authorized `[REASK]` may start after
   60 seconds without a new assignment or answer. Propose exactly one concrete
   next item with its target file or check. A second inquiry of either kind
   requires at least 180 seconds since the first and continuing authorization.
2. Before sending, the original controller must durably reserve a sequence
   number against `(task_id, attempt, unordered_peer_pair)`. Both directions
   and both message kinds share **at most two** reservations. Serialize them.
   Without a reliable record, send nothing. Record the outcome. If uncertain,
   reconcile the same attempt and never retry blindly or reclaim the slot.
3. Immediately recheck registration, the original identity, explicit `idle`
   and `herdr-roster check-draft --session "$session" --pane "$pane"`. Require
   `empty` and exit 0. Send once via `herdr --session "$session" agent prompt "$code" "$message"`.
   The check and send are separate. For a draft, busy or unregistered peer,
   identity change or unknown input, leave a shared handoff. Never substitute
   raw terminal input, queued keys or a Codex Tab.
4. Reply to `[CHECKIN:...]` or `[REASK:...]` with business status only. Never
   trigger a reciprocal inquiry. A child `[DONE]` ends its observation. Only an
   open parent task with its own authority can request another item.

On a fault, stalled work, exhausted budget or deadline, finish independent
work and report `[PEER_STALLED]` or `[SUPERVISOR_STALLED]` once through the
original reporting channel. If unavailable, leave a shared checkpoint and
report to the user. With no event source or remaining work, end the turn.

### Task withdrawal and the write boundary

Cancellation, pause, withdrawal and narrowing of authorization are task control
events. Record them separately from the ordinary-message backlog in the original
task's journal or checkpoint, with task ID, authorized issuer, original instruction
evidence, control revision and current permitted scope. Surface the latest control
record independently of older ordinary messages; do not make its discovery or
consumption wait for that backlog to drain. Use an existing supported priority
route where available. Preserve drafts and evidence, and keep independently
authorized tasks running. This is an execution rule, not a claim that the runtime
can preempt an active turn or atomically stop an in-flight operation. Submission,
receipt and consumption remain separate; record unconfirmed consumption as such.

Before a mutating operation, record its intent with target, scope and original
attempt ID in the task journal or checkpoint; then retain its actual result and
evidence. Keep this proportional to the operation, without a new approval cycle.
Immediately before each irreversible write or remote submission, the executor
must read back the task's latest control record and effective authorization scope,
checking the target, operation and resource owner. Record the observed revision,
time and submission or refusal with the original attempt. An old authorization
hash, request_revision, lease or input pin does not establish current authority;
a launch-time check does not cover later writes inside that process. This readback
adds no approval or ACK loop when the authorization remains unchanged.

Withdrawal blocks new unsubmitted writes within its scope. It does not establish
that a remotely accepted request was cancelled; check/use races remain unless the
actual submission path provides a stronger guarantee. Resource-ticket withdrawal
limited to a WAITING ticket is not task withdrawal. An UNKNOWN result requires
reconciliation of that original attempt before repeating the operation or making
a dependent write; never release its resource or replay it merely to manufacture
a definite outcome. Independent work continues.

Serialize input to the actual terminal being written, not every inner pane in
one outer surface. Shared Word/Zotero and account resources keep their original
single-writer/lease contracts across chapters and servers. Task timeout does not
release a resource or prove a process stopped.

## Measure the useful result

Measure matched send/receipt/read/acceptance intervals with task IDs, sample counts,
missing observations and overlapping work. Agent uptime, keyword buckets, tool
gaps, compaction counts and test totals cannot establish model speed, productive
hours or the cause of delays. Report output quality and verified closure first.

Evidence handling details: [handoffs](collaboration-evidence-and-handoffs.md).
Transport selection: [profiles](collaboration-profiles.md).

Owned idle panels are returned after actual duties are accepted and settled; see
[team capacity and panel lifecycle](team-capacity-and-panel-lifecycle.md) for identity,
normal shutdown, recovery and measured-benefit boundaries.
