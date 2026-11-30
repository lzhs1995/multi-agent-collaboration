"""Bounded, read-only Word endpoint observations for the opt-in release candidate.

Importing this module does nothing. Call observe only while holding the existing
Word and desktop-focus locks. It does not intentionally launch Word, change
focus, save/close a document, or query Zotero. The named AppleEvent address can
relaunch Word if it exits between the running check and the tell statement;
PID/birth checks then refuse the result. This candidate is not production enabled.
Equal results prove endpoint equality only.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import subprocess

from word_owned_release import need, path, validate_observation

MAX_TEXT_BYTES = 32 * 1024**2
MAX_WIRE_BYTES = 48 * 1024**2

SCRIPT = '''use framework "Foundation"
use scripting additions
on b64(v)
set s to current application's NSString's stringWithString:(v as text)
set d to s's dataUsingEncoding:(current application's NSUTF8StringEncoding)
return (d's base64EncodedStringWithOptions:0) as text
end b64
on wordProcess(thePID)
tell application "System Events"
set matches to every application process whose unix id is thePID
if (count matches) is not 1 then error "WORD_PROCESS_NOT_UNIQUE"
set p to item 1 of matches
if bundle identifier of p is not "com.microsoft.Word" then error "WORD_BUNDLE_MISMATCH"
return p
end tell
end wordProcess
on run argv
if (count argv) is not 1 then error "WORD_PID_REQUIRED"
set wp to (item 1 of argv) as integer
if not (application "Microsoft Word" is running) then error "WORD_NOT_RUNNING"
with timeout of 20 seconds
set procRef to my wordProcess(wp)
tell application "System Events"
set fronts to every application process whose frontmost is true
if (count fronts) is not 1 then error "FRONTMOST_PROCESS_UNKNOWN"
set frontBundle to bundle identifier of item 1 of fronts
if frontBundle is missing value or frontBundle is "" then error "FRONTMOST_BUNDLE_UNKNOWN"
end tell
tell application "Microsoft Word"
set dc to count documents
set wc to count windows
if dc > 200 or wc > 200 then error "WORD_OBSERVATION_BOUND_EXCEEDED"
set reportText to "WORD_OWNED_OBSERVATION_V1" & tab & dc & tab & wc & linefeed
set totalCharacters to 0
repeat with di from 1 to dc
set d to document di
set p to posix full name of d
set s to saved of d
set t to content of text object of d
if (class of p) is not text or (class of s) is not boolean or (class of t) is not text then error "WORD_DOCUMENT_UNKNOWN"
set textLength to count characters of t
set totalCharacters to totalCharacters + textLength
if textLength > 2097152 or totalCharacters > 8388608 then error "WORD_TEXT_BOUND_EXCEEDED"
if (posix full name of d) is not p or (saved of d) is not s then error "WORD_DOCUMENT_CHANGED"
set reportText to reportText & "DOC" & tab & di & tab & my b64(p) & tab & (s as text) & tab & my b64(t) & linefeed
end repeat
repeat with wi from 1 to wc
set w to window wi
set p to posix full name of document of w
set n to name of w
set v to visible of w
set rawWindowState to window state of w
if rawWindowState is missing value then error "WORD_WINDOW_STATE_UNKNOWN"
set windowStateValue to rawWindowState as text
if (class of p) is not text or (class of n) is not text or (class of v) is not boolean then error "WORD_WINDOW_UNKNOWN"
set reportText to reportText & "WIN" & tab & wi & tab & my b64(p) & tab & my b64(n) & tab & (v as text) & tab & my b64(windowStateValue) & linefeed
end repeat
if dc is 0 then
set activeValue to "-"
else
set activeValue to my b64(posix full name of active document)
end if
set reportText to reportText & "ACTIVE" & tab & activeValue & linefeed
if (count documents) is not dc or (count windows) is not wc then error "WORD_SET_CHANGED"
end tell
tell application "System Events"
tell procRef
set axCount to count windows
if axCount > 200 then error "WORD_AX_BOUND_EXCEEDED"
repeat with ai from 1 to axCount
set aw to window ai
set isModal to value of attribute "AXModal" of aw
if (class of isModal) is not boolean or isModal is not false or (count sheets of aw) is not 0 then error "WORD_MODAL_OR_SHEET_UNKNOWN"
end repeat
if (count windows) is not axCount then error "WORD_AX_SET_CHANGED"
end tell
set fronts to every application process whose frontmost is true
if (count fronts) is not 1 then error "FRONTMOST_PROCESS_UNKNOWN"
if (bundle identifier of item 1 of fronts) is not frontBundle then error "FRONTMOST_CHANGED_DURING_OBSERVATION"
end tell
set procRef to my wordProcess(wp)
return reportText & "FRONT" & tab & my b64(frontBundle) & linefeed & "MODAL" & tab & "false" & linefeed & "END"
end timeout
end run
'''


def _decoded(value):
    try:
        raw = base64.b64decode(value, validate=True)
        need(base64.b64encode(raw).decode('ascii') == value, 'NONCANONICAL_OBSERVATION_BASE64')
        return raw.decode('utf-8')
    except (binascii.Error, UnicodeError, ValueError) as exc:
        raise ValueError('INVALID_OBSERVATION_UTF8_BASE64') from exc


def parse(text, instance, owned_document):
    """Parse only the complete typed wire format; do not infer absent fields."""
    path(owned_document)
    need(isinstance(text, str) and len(text.encode('utf-8')) <= MAX_WIRE_BYTES,
         'BOUNDED_WORD_OBSERVATION_REQUIRED')
    lines = text.rstrip('\n').split('\n')
    need(len(lines) >= 5 and lines[-1] == 'END', 'COMPLETE_WORD_OBSERVATION_REQUIRED')
    header = lines[0].split('\t')
    need(len(header) == 3 and header[0] == 'WORD_OWNED_OBSERVATION_V1' and
         header[1].isdigit() and header[2].isdigit(), 'WORD_OBSERVATION_HEADER_REQUIRED')
    dc, wc = map(int, header[1:])
    need(dc <= 200 and wc <= 200 and len(lines) == dc + wc + 5,
         'WORD_OBSERVATION_COUNT_MISMATCH')
    docs = []; windows = []; total_bytes = 0
    offset = 1
    for i in range(1, dc + 1):
        f = lines[offset].split('\t'); offset += 1
        need(len(f) == 5 and f[:2] == ['DOC', str(i)] and f[3] in ('true', 'false'),
             'WORD_DOCUMENT_RECORD_REQUIRED')
        p, content = _decoded(f[2]), _decoded(f[4])
        raw = content.encode('utf-8'); total_bytes += len(raw)
        need(len(raw) <= 8 * 1024**2 and total_bytes <= MAX_TEXT_BYTES,
             'WORD_TEXT_BOUND_EXCEEDED')
        docs.append(dict(path=p, saved=f[3] == 'true', text_sha256=hashlib.sha256(raw).hexdigest()))
    for i in range(1, wc + 1):
        f = lines[offset].split('\t'); offset += 1
        need(len(f) == 6 and f[:2] == ['WIN', str(i)] and f[4] in ('true', 'false'),
             'WORD_WINDOW_RECORD_REQUIRED')
        windows.append(dict(document=_decoded(f[2]), name=_decoded(f[3]),
                            visible=f[4] == 'true', state=_decoded(f[5])))
    active = lines[offset].split('\t')
    front = lines[offset + 1].split('\t')
    modal = lines[offset + 2].split('\t')
    need(len(active) == 2 and active[0] == 'ACTIVE' and
         len(front) == 2 and front[0] == 'FRONT' and modal == ['MODAL', 'false'],
         'WORD_FOCUS_OR_MODAL_UNKNOWN')
    value = dict(word_instance=dict(instance), documents=docs, windows=windows,
                 active_document=None if active[1] == '-' else _decoded(active[1]),
                 frontmost_bundle=_decoded(front[1]), modal=False)
    validate_observation(value, owned_document)
    return value


class ObserverCommandError(ValueError):
    """Exact command failure diagnostics for the caller's original receipt."""

    def __init__(self, details):
        self.details = details
        super().__init__('WORD_OBSERVER_COMMAND_FAILED: ' + json.dumps(details, ensure_ascii=False))


def _diagnostic_text(value):
    if value is None:
        return ''
    return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value


def _run(runner, argv, timeout, stage):
    details = dict(stage=stage, argv=list(argv), returncode=None, stdout='', stderr='',
                   timeout=timeout, timed_out=False)
    try:
        result = runner(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        details.update(stdout=_diagnostic_text(exc.stdout), stderr=_diagnostic_text(exc.stderr),
                       timed_out=True, error_type=type(exc).__name__)
        raise ObserverCommandError(details) from exc
    except OSError as exc:
        details.update(stderr=str(exc), error_type=type(exc).__name__)
        raise ObserverCommandError(details) from exc
    details.update(returncode=result.returncode, stdout=_diagnostic_text(result.stdout),
                   stderr=_diagnostic_text(result.stderr))
    if result.returncode != 0 or result.stderr != '':
        raise ObserverCommandError(details)
    return result.stdout


def _instance(runner):
    pids = _run(runner, ['/usr/bin/pgrep', '-x', 'Microsoft Word'], 5, 'WORD_PID').split()
    need(len(pids) == 1 and pids[0].isdigit(), 'UNIQUE_RUNNING_WORD_REQUIRED')
    pid = int(pids[0])
    need(pid > 0, 'POSITIVE_WORD_PID_REQUIRED')
    line = _run(runner, ['/bin/ps', '-p', str(pid), '-o', 'uid=,lstart='], 5, 'WORD_BIRTH').strip()
    parts = line.split(maxsplit=1)
    need(len(parts) == 2 and parts[0] == str(os.getuid()) and len(parts[1].split()) == 5,
         'WORD_PROCESS_BIRTH_REQUIRED')
    return dict(pid=pid, birth=parts[1])


def observe(owned_document, *, expected_instance=None, runner=subprocess.run):
    """Observe once under caller-held locks; no retry, fallback or state changes."""
    path(owned_document)
    before = _instance(runner)
    need(expected_instance is None or before == expected_instance, 'WORD_INSTANCE_CHANGED')
    raw = _run(runner, ['/usr/bin/osascript', '-e', SCRIPT, str(before['pid'])], 25, 'WORD_OBSERVATION')
    after = _instance(runner)
    need(before == after, 'WORD_INSTANCE_CHANGED')
    return parse(raw, before, owned_document)
