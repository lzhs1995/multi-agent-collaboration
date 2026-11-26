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
`word_owned_worker.plan_contract(source, output)` fixes the staging identity
before requesting the new ticket, without creating an evidence directory. The
Office constructor candidate accepts `run_id=contract['run_id']`; its session
must match the prebound contract exactly. Do not generate a different session
in the worker or bind a receipt after execution. The original constructor's
default behavior is unchanged.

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
