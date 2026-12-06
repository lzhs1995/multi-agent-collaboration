# Pure Word transaction release candidate

This is an opt-in **development candidate**, not an installed executor. It does
not grant permission to operate on a user's active document. Native validation
must first use owned synthetic documents. Existing S39 tickets and execution
packages keep their original controller, attempts and six-zero contract.

The proposed `Broker.request(..., word_transaction=contract)` creates a new
ticket in the same `word-zotero` FIFO. It never upgrades an existing ticket.
The separate contract table leaves all historical ticket/resource rows intact.
`grant`, external locks and pending/PGID checks keep the same conflict domain.
An opted-in ticket allows one `run` invocation, with its original result stored.
`release` verifies the bound native receipt and frozen PDF instead of querying
Zotero. Legacy requests and releases retain the original behavior.

Contract schema `word-owned-transaction-v1` has exactly these keys:
`schema`, `run_id` (UUID), `owned_document` (absolute DOCX path),
`frozen_output` (absolute PDF path), `input_sha256` (64 lowercase hex digits).
For new prepared-export callers, use
`word_owned_worker.prepare_bound_export(service, source, output)` **before**
request/grant. It calls Office `prepare_pdf`, creates the actual private copy
and output claim, and returns `schema`, the pinned `manifest`, and `contract`.
Persist that return value with the new controller's inputs and request the
returned contract. After normal grant/actor/capacity checks, call
`run_prepared_export(service, prepared, task_id=..., ticket=..., token=...,
contract=approved_contract, runtime=original_runtime, focus_lock=...,
focus_identity=..., observer=...)`. This uses Office `export_prepared` and the
same run_id, copy, claim, source/output paths, worker and code identity.

The Office `native_executor(session)` extension wraps the existing native
phase with the worker's observations and focus lock. Source/copy adoption
hashing and the durable dispatch intent run before that wrapper acquires those
locks. The worker's native operation still calls the original `native_phase`
and shared Word lock. Unknown/failure retains the original intent and private
evidence; it never prepares again, generates a new run, or overwrites a result.
The caller receives the original native receipt only after service finalization
also confirms unchanged input. This is native closure, with offline QA still
outstanding; the controller retains responsibility for release.

The older `plan_contract` and fresh-session `run_bound_session` entry remain
available to their existing callers. `plan_contract` is a historical path-only
plan requiring its separate run_id constructor candidate; it does not prepare
a copy and is not the new pregrant entry. A prepared session cannot call
`run_bound_session` directly before Office consumes its dispatch intent.
Existing tickets and frozen launchers retain their original entry.

The native receipt schema `word-owned-native-v1` binds `task_id`,
`resource_lease` (`id`, `token`), `contract_sha256` (canonical JSON SHA256),
`run_id`, `owned_document`, `input_sha256`, `native_closed=true`, `pending=false`,
`pgid` and `output` (`path`, `bytes`, `sha256`). The receipt's `before` and `after`
are Word-only observations, each containing exactly `word_instance` (`pid`,
`birth`), `documents`, `windows`, `active_document`, `frontmost_bundle`, `modal`.
Each document contains `path`, `saved` and `text_sha256`; each window contains
`document`, `name`, `visible`, `state`. Unknown/incomplete observations refuse
release. Before and after must agree and exclude the owned target. They must be
captured under the existing Word and desktop-focus locks, with no Zotero call.

Equal endpoint observations do not prove absence of transient focus changes,
manual edits or changes to every Word object. The result expressly reports
`focus_continuity_verified=false`, `documents_verified=false` and
`zotero_internal_idle_verified=false`. It verifies the owned transaction's close
and frozen output, and equality of the recorded observations only. It must not
be labelled global six-zero, manuscript acceptance, or a no-interruption promise.

`word_owned_observer.observe` captures these Word observations;
`word_owned_worker.run_bound_session` binds the second observation to the first
instance, persists the receipt before worker termination, and returns its pin
for the launcher's stdout. The worker holds the original focus inode and the
same reentrant Word runtime lock as the export service. No production adapter
selects this candidate yet. The original controller still needs actor/capacity
validation and a fresh opt-in ticket in the existing FIFO; it cannot reuse or
change an old ticket.

The worker's successful return also includes optional `timing` metadata
(`word-owned-timing-v1`) beside the unchanged `native_receipt` pin. It uses one
process's `monotonic_ns` clock and is saved through the existing broker stdout;
no additional file is written while either lock is held. For each outer focus
and Word context, `enter_before_ns` / `entered_ns` bracket context entry, and
`exit_before_ns` / `exited_ns` bracket normal context exit. The interval from
`entered_ns` to `exit_before_ns` is a confirmed-held lower bound;
`enter_before_ns` to `exited_ns` is the enclosing upper bound including entry
waiting and exit overhead. These are context bounds, **not exact flock times**.
When the Office runtime supports the keyword-only `measurement` parameter,
the worker also reads its matched acquire and unlock observations for the outer
Word flock. `physical_hold_lower_ns` spans acquire return to unlock call and
`physical_hold_upper_ns` spans acquire call to unlock return. Both stay null
for older runtimes, reentrant ownership and incomplete observations.
`physical_flock_duration_ns` stays null because the kernel transitions occur
inside the calls. The worker emits timing after both contexts exit normally.
The native-operation interval excludes the before/after observations; a custom
operation is explicitly labelled and may contain more than `native_phase`.
The service's existing inner-context seconds are retained separately and never
renamed outer lock time. Logical reservation duration is null here: use the
original broker's grant/release record for the included ticket ID. Timestamps
from different processes or machines must not be subtracted. Timing is emitted
only after normal context exit and does not authorize release, change the
receipt schema, or replace any original failure/pending handling.

Native validation must use owned synthetic documents under normal admission.
The observation script uses application-name Apple Events: if Word exits between
the running check and the call, macOS may relaunch it. PID/birth checks detect
replacement but cannot prevent that race. This candidate therefore does not
promise non-launching observation or eligibility for a user's active document.
This remains an unresolved production-enablement limitation, not an extra
research or manuscript review requirement.

Keep native and offline-QA outcomes separate. An offline QA failure after a
known close can release; unknown close, pending, live child, changed observation
or changed frozen output cannot. Invocation intent is consumed before spawning;
a failed/unknown spawn is not refunded or replayed. No automatic closing,
retrying or pending clearing.
