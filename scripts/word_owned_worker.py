"""Worker-side adapter for a prepared, explicitly bound pure Word session.

No CLI, queue mutation, application launch on import, or automatic retry. The
registered controller authenticates its actor and admits a fresh ticket before
calling this adapter. Its original locks and the service's own runtime module
must be passed; a different lock namespace is not a supported configuration.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import stat
import subprocess
import threading
import time
import uuid

from word_owned_release import digest, need, path, validate_contract, validate_observation


def pin(p):
    p = path(str(p)); raw = p.read_bytes()
    return dict(path=str(p), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def session_contract(session):
    contract = dict(schema='word-owned-transaction-v1', run_id=session.run_id,
                    owned_document=str(session.owned), frozen_output=str(session.frozen_pdf),
                    input_sha256=session.result['input_sha256'])
    validate_contract(contract)
    return contract


def plan_contract(source, output, *, run_id=None):
    """Local preparation before request; child must use the same run_id.

    Requires the separate Office constructor candidate accepting run_id. No
    evidence directory or application is created here. The worker checks the
    reconstructed session against this exact contract before any native work.
    """
    run_id = uuid.uuid4().hex if run_id is None else run_id
    need(isinstance(run_id, str) and uuid.UUID(run_id).hex == run_id,
         'CANONICAL_PREBOUND_RUN_ID_REQUIRED')
    output = path(str(output))
    source_pin = pin(path(str(source)))
    evidence = output.parent / (output.stem + '.word-run-' + run_id[:8])
    staging = Path.home() / 'Library/Containers/com.microsoft.Word/Data/Documents/wordrev-pdf' / run_id
    contract = dict(schema='word-owned-transaction-v1', run_id=run_id,
                    owned_document=str(staging / ('wordrev_' + run_id[:12] + '.docx')),
                    frozen_output=str(evidence / 'native-output.pdf'), input_sha256=source_pin['sha256'])
    validate_contract(contract)
    return contract


def prepare_bound_export(service, source, output, *, worker_id=None, worker_registry=None):
    """Prepare a real private copy before requesting a new resource ticket.

    Persist this return value unchanged in the new controller's input package;
    request its contract and later pass it to run_prepared_export. This performs
    no broker operation and never acquires Word/focus locks or starts Word.
    """
    prepared = service.prepare_pdf(source, output, worker_id=worker_id,
                                   worker_registry=worker_registry)
    need(prepared.get('code') == 'PREPARED' and prepared.get('native_calls') == 0,
         'PRIVATE_PREPARATION_REQUIRED')
    reference = prepared['manifest']
    session = service.ExportSession.from_prepared(reference['path'],
                manifest_sha256=reference['sha256'], worker_id=worker_id,
                worker_registry=worker_registry)
    need(session.worker['backend'] == 'word-applescript', 'MAC_WORD_SESSION_REQUIRED')
    return dict(schema='word-owned-prepared-v1', manifest=reference,
                contract=session_contract(session))


def run_prepared_export(service, prepared, *, task_id, ticket, token, contract, runtime,
                        focus_lock, focus_identity, observer, native_operation=None,
                        runner=subprocess.run, worker_id=None, worker_registry=None):
    """Adopt the pregrant copy after the original controller admits its ticket.

    This function does not grant, rebind or release a lease. The passed contract
    is the controller's original approved contract. All native work enters via
    export_prepared's durable one-use dispatch; failures retain that attempt.
    """
    need(isinstance(prepared, dict) and set(prepared) == {'schema', 'manifest', 'contract'}
         and prepared['schema'] == 'word-owned-prepared-v1', 'PREPARED_WORKER_INPUT_REQUIRED')
    validate_contract(contract)
    need(prepared['contract'] == contract, 'ORIGINAL_APPROVED_CONTRACT_REQUIRED')
    reference = prepared['manifest']
    need(pin(reference['path']) == reference, 'PREPARED_MANIFEST_PIN_CHANGED')
    receipt = None

    def native_executor(session):
        nonlocal receipt
        receipt = run_bound_session(session, task_id=task_id, ticket=ticket, token=token,
                    contract=contract, runtime=runtime, focus_lock=focus_lock,
                    focus_identity=focus_identity, observer=observer,
                    native_operation=native_operation)
        return dict(session.result)

    result = service.export_prepared(reference['path'], manifest_sha256=reference['sha256'],
                worker_id=worker_id, worker_registry=worker_registry, runner=runner,
                native_only=True, native_executor=native_executor)
    need(receipt is not None and result.get('code') == 'NATIVE_CLOSED_AWAITING_QA'
         and result.get('native_closed') is True and result.get('cleanup') == 'PASS'
         and result.get('input_unchanged') is True, 'PREPARED_NATIVE_RESULT_REQUIRED')
    return receipt


@contextmanager
def existing_focus_lock(lock_path, identity):
    """Never create a substitute lock or follow a changed configured path."""
    p = path(str(lock_path))
    need(p.resolve(strict=True) == p, 'ORIGINAL_FOCUS_LOCK_REQUIRED')
    fd = os.open(p, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        s = os.fstat(fd)
        need(stat.S_ISREG(s.st_mode) and [s.st_dev, s.st_ino] == identity,
             'ORIGINAL_FOCUS_LOCK_CHANGED')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = p.lstat()
        need([current.st_dev, current.st_ino] == identity and stat.S_ISREG(current.st_mode),
             'ORIGINAL_FOCUS_LOCK_CHANGED')
        yield
    finally:
        os.close(fd)


@contextmanager
def timed_context(context, boundaries, name):
    """Observe a context boundary in memory, not its underlying lock syscall."""
    marks = boundaries[name] = {'enter_before_ns': time.monotonic_ns()}
    with context:
        marks['entered_ns'] = time.monotonic_ns()
        try:
            yield
        finally:
            marks['exit_before_ns'] = time.monotonic_ns()
    marks['exited_ns'] = time.monotonic_ns()


def supports_measurement(lock):
    try:
        parameter = inspect.signature(lock).parameters.get('measurement')
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind == inspect.Parameter.KEYWORD_ONLY


def measured_word_lock(lock, owner, measurement):
    """Keep the old runtime call intact unless it explicitly accepts the sink."""
    if supports_measurement(lock):
        return lock(owner, measurement=measurement)
    return lock(owner)


def physical_bounds(measurement, context):
    """Accept only this process's successfully released outer flock interval."""
    if (measurement.get('schema') != 'word-lock-measurement-v1'
            or measurement.get('kind') != 'physical' or measurement.get('state') != 'RELEASED'
            or measurement.get('backend') != 'flock' or measurement.get('clock') != 'monotonic_ns'
            or measurement.get('pid') != os.getpid() or measurement.get('thread_id') != threading.get_ident()):
        return None, None
    ab, aa, rb, ra, lower, upper = (measurement.get(name) for name in (
        'acquire_before_ns', 'acquire_after_ns', 'release_before_ns', 'release_after_ns',
        'physical_hold_lower_ns', 'physical_hold_upper_ns'))
    if (all(type(value) is int for value in (ab, aa, rb, ra, lower, upper))
            and context['enter_before_ns'] <= ab <= aa <= context['entered_ns']
            <= context['exit_before_ns'] <= rb <= ra <= context['exited_ns']
            and lower == rb - aa and upper == ra - ab):
        return lower, upper
    return None, None


def run_bound_session(session, *, task_id, ticket, token, contract, runtime,
                      focus_lock, focus_identity, observer, native_operation=None):
    """Close/freeze then write one native receipt; offline QA remains outside."""
    validate_contract(contract)
    need(session_contract(session) == contract, 'PREBOUND_SESSION_IDENTITY_REQUIRED')
    need(session.worker['backend'] == 'word-applescript', 'MAC_WORD_SESSION_REQUIRED')
    need(session.native_phase.__func__.__globals__.get('word_lock') is runtime.word_lock,
         'EXACT_SERVICE_RUNTIME_REQUIRED')
    prepared = getattr(session, '_prepared_manifest', None) is not None
    need(session.result.get('native_closed') is False and
         (prepared or not session.events), 'FRESH_SESSION_REQUIRED')
    if prepared:
        need(getattr(session, '_prepared_dispatch', None) is not None,
             'PREPARED_EXPORT_ENTRY_REQUIRED')
    need(isinstance(task_id, str) and bool(task_id) and isinstance(ticket, str) and bool(ticket)
         and isinstance(token, str) and bool(token), 'OWNED_LEASE_REQUIRED')
    receipt_path = session.evidence / 'owned-native-receipt.json'
    need(not os.path.lexists(receipt_path), 'ORIGINAL_RECEIPT_ALREADY_EXISTS')
    if not prepared:
        session.prepare()
    boundaries = {}
    # Use the same imported word_runtime instance as ExportSession; its Word
    # lock is reentrant. The caller already validated its original lock mapping.
    measurement = {}
    with timed_context(existing_focus_lock(focus_lock, focus_identity), boundaries, 'focus'), \
            timed_context(measured_word_lock(runtime.word_lock, 'word-owned:' + session.run_id, measurement),
                          boundaries, 'word'):
        if prepared:
            # Check the bound copy before even the first observer Apple Event,
            # then let native_phase check again at its original native boundary.
            session._prepared_before_native()
        before = observer(str(session.owned))
        validate_observation(before, str(session.owned))
        # A pinned task-local synthetic operation may include opening, checking
        # and closing its own sentinel around this same session.native_phase.
        # It is executable source, never a command supplied by an input receipt.
        native_started_ns = time.monotonic_ns()
        native = session.native_phase() if native_operation is None else native_operation(session)
        native_returned_ns = time.monotonic_ns()
        need(native.get('native_closed') is True and native.get('cleanup') == 'PASS' and
             native.get('input_sha256') == contract['input_sha256'] and
             native.get('frozen_pdf') == contract['frozen_output'], 'OWNED_NATIVE_CLOSE_UNKNOWN')
        after = observer(str(session.owned), expected_instance=before['word_instance'])
        validate_observation(after, str(session.owned))
        need(before == after, 'UNRELATED_WORD_OBSERVATION_CHANGED')
        need(not os.path.lexists(runtime.word_pending_path()), 'WORD_PENDING_REQUIRES_RECONCILIATION')
        output = pin(session.frozen_pdf)
        need(output['sha256'] == native.get('frozen_pdf_sha256'), 'NATIVE_OUTPUT_CHANGED')
        receipt = dict(schema='word-owned-native-v1', task_id=task_id,
                       resource_lease=dict(id=ticket, token=token), contract_sha256=digest(contract),
                       run_id=contract['run_id'], owned_document=contract['owned_document'],
                       input_sha256=contract['input_sha256'], native_closed=True, pending=False,
                       pgid=os.getpgrp(), output=output, before=before, after=after)
        with receipt_path.open('x') as f:
            json.dump(receipt, f, ensure_ascii=False, indent=2)
            f.write('\n'); f.flush(); os.fsync(f.fileno())
    # Finish the optional observation only after both contexts exit normally.
    # No added disk I/O under either lock; the existing broker stores stdout.
    for marks in boundaries.values():
        marks['held_lower_bound_ns'] = marks['exit_before_ns'] - marks['entered_ns']
        marks['enclosing_upper_bound_ns'] = marks['exited_ns'] - marks['enter_before_ns']
    lower, upper = physical_bounds(measurement, boundaries['word'])
    timing = dict(schema='word-owned-timing-v1', clock='process_monotonic_ns',
                  pid=os.getpid(), run_id=session.run_id, contexts=boundaries,
                  physical_flock_duration_ns=None, physical_hold_lower_ns=lower, physical_hold_upper_ns=upper,
                  native_operation=dict(kind='native_phase' if native_operation is None else 'custom_native_operation',
                      started_ns=native_started_ns, returned_ns=native_returned_ns,
                      elapsed_ns=native_returned_ns - native_started_ns),
                  service_inner_context_seconds=dict(wait=native.get('os_lock_wait_seconds'),
                                                     held=native.get('os_lock_held_seconds')),
                  logical_reservation=dict(ticket_id=ticket, duration_ns=None,
                                           source='original_broker_required'))
    # The registered launcher prints this value exactly; Broker.run persists it.
    # This is not business acceptance and does not itself release any resource.
    return {'native_receipt': pin(receipt_path), 'timing': timing}
