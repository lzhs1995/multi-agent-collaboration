<div align="center">

<img src="assets/logo.svg" alt="Multi-Agent Collaboration — bounded work and shared evidence" width="720">

# Multi-Agent Collaboration

**Rules and local tools for running existing Codex and Claude Code sessions as a team, keeping sent, received, produced and accepted work as separate, checkable facts.**

[![Offline Checks](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-39744b)](LICENSE)
![Live transport: macOS](https://img.shields.io/badge/live_transport-macOS-555)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-356484)

English · [繁體中文](README.zh-TW.md)

[Watch the demo](#demo) · [Features](#features) · [Architecture](#architecture) · [Versions](#published-versions-and-transports) · [Start](#start-with-an-inspection) · [Verify](#verify-and-maintain) · [Related projects](#related-projects) · [Changelog](#changelog) · [Citation](#citation) · [Star History](#star-history)

</div>

[Agent quickstart](docs/agent-quickstart.md) · [Skill contract](SKILL.md) · [Version history](CHANGELOG.md)

Coordinate existing Codex and Claude Code sessions with bounded assignments, traceable handoffs and independent review. Keep each agent's context and distinguish sending a task, receiving it, producing a result and accepting that result.

This repository provides collaboration rules, task records and local helpers. Agent subscriptions, model credentials and the terminal applications are separate dependencies.

## Demo

<a href="https://youtu.be/wdnxgLSzQDc"><img src="https://i.ytimg.com/vi/wdnxgLSzQDc/maxresdefault.jpg" alt="Handoffs with evidence" width="400"></a>
<br><sub>English / 繁體中文 captions · synthetic fixtures</sub>

- [Handoffs with evidence (0:30)](https://youtu.be/wdnxgLSzQDc)
- [Six offline transport tests (3:03)](https://youtu.be/TQ26dOofnvs)

Six offline tests of the actual transport code with synthetic terminal and transcript fixtures. These examples cover sending and receiving, not a live two-agent handoff or the later reading, reporting and acceptance stages. Both videos are silent and edited, with burned-in Traditional Chinese and English captions.

## Features

<p align="center"><img src="assets/features-overview.png" width="100%" alt="Figure 1: six numbered terminal frames of the offline transport tests. 1 resend gives RECEIPT_EXISTS and an edited body BINDING_CHANGED; 2 a lost paste acknowledgement gives ATTEMPT_EXISTS, then a read-only reconcile; 3 an exact native user record returns read-only evidence; 4 assistant or tool echoes are rejected; 5 a draft or dialog is refused before paste with PROMPT_NOT_EMPTY; 6 a queued paste gets no extra Enter and a recovery key is refused with BUDGET_UNAVAILABLE; each test prints OK"></p>
<p align="center">Figure 1. Six offline transport tests on synthetic fixtures (frames of the <a href="https://youtu.be/TQ26dOofnvs">walkthrough</a>)</p>

The frames are only cropped, scaled and marked. A script typed the commands. Each test is the real test from public commit `ffe6e00` and uses synthetic terminal and transcript fixtures. The six tests span three files. All three files are unchanged at `992b448`, where all six tests pass. They cover sending and receipt, not a live two-agent handoff or the later reading, reporting and acceptance stages.

1. **A confirmed send is not repeated.** After one confirmed send, the same body stops with `RECEIPT_EXISTS` and an edited body stops with `BINDING_CHANGED`. The fixture records one paste and one key press in total.
2. **A lost acknowledgement is not retried.** When the paste reply is lost, a second call stops with `ATTEMPT_EXISTS`, with no repaste and no key. Once a native user record appears, the call reconciles read-only and records `input_operations` 0.
3. **Receipt needs the native user record.** An exactly matching user record in the transcript returns read-only evidence (path, line and record), and the files are unchanged.
4. **Echoes are not receipts.** The same record with the role `assistant` or `tool` is rejected as receipt evidence.
5. **Someone else's draft blocks input.** If the composer holds a draft or a dialog is open, the send is refused before any paste with `PROMPT_NOT_EMPTY`; no events and no keys are sent.
6. **A queued paste gets no extra Enter.** When the host reports the paste as queued, the send is not confirmed and no extra Enter is sent. A later recovery key is refused with `BUDGET_UNAVAILABLE`.

## Architecture

<p align="center"><a href="assets/architecture.svg"><img src="assets/architecture.png" width="100%" alt="Figure 2: messaging and evidence scripts 1 collaboration_profile.py, 2 herdr_roster.py, 3 chapter_delta_validator.py and 4 cmux_bridge.py with its input, journal and receipt modules; optional mac-orch 0.6.1 with 5 mac_orch.py, 6 the engine and drivers, 7 the write-boundary hook, 8 worktrees and the merge queue, and 9 resource_broker.py; outside the repository, Herdr, cmux, agent transcripts, Herdr panes for slices, the Git repository and shared applications"></a></p>
<p align="center">Figure 2. Messaging scripts, the optional mac-orch and what stays outside (main 992b448)</p>

Solid arrows run a program or send input; dashed arrows read. The numbers match the boxes. File names are relative to [`scripts/`](scripts/).

- **Messaging and evidence (1–4).** `collaboration_profile.py route` reads the task registration, the receiver and the caller and says whether to use Herdr or cmux; it never sends (1). In Herdr, `herdr_roster.py` names workspaces, tabs and panes and reads the target pane to check that its prompt is empty before an agent sends with `herdr agent prompt` (2). `chapter_delta_validator.py` checks a handoff's delta fields and acceptance state offline (3). For cmux, `cmux_bridge.py` binds the workspace and surface by UUID, `cmux_direct_input.py` pastes once and presses Enter once, `cmux_message_journal.py` refuses a resend or an edited body, and `delivery_receipts.py` reads native user records from the agent transcript without writing (4).
- **mac-orch 0.6.1, optional (5–9).** `mac_orch.py up` runs the slices of a `run.json` plan (5). The engine gives each slice a Herdr turn or runs a local command; `max_turns` defaults to 1 (6). A PreToolUse hook blocks writes outside the slice (7). Each slice gets its own git worktree and ports, and the merge queue rebases, runs the gate and fast-forwards one slice at a time (8). `resource_broker.py` keeps leases for Word/Zotero, Stata, RStudio and ports in `queue.sqlite3` (9).

## Choose the right layer

| Repository | Responsibility |
|---|---|
| **This project** | Agent identity, task ownership, communication, handoffs and review boundaries |
| [Thesis Refiner](https://github.com/lzhs1995/thesis-refiner) | Research questions, source-grounded NotebookLM review and local adjudication |
| [Office Word Revision](https://github.com/lzhs1995/officecli-word-revision) | DOCX editing, Word rendering, Zotero fields and document verification |

<img src="assets/workflow.svg" alt="Scope and identify participants; delegate; review evidence; accept and hand off" width="1112">

The supervisor owns scope and acceptance. Executors own separate deliverables. Use independent reviewers for named questions, record unresolved claims, and carry forward accepted work. Parallel file analysis is useful; shared application writes still require their resource contract.

## Published versions and transports

**Checked on 2026-12-16.** The inspection steps below use `v0.5.2`. Figure 1 shows the recorded tests. Figures 2 and 3 use the December 8 snapshot.

| Reference | Identity | What it is |
|---|---|---|
| `main` snapshot | [`18a3c4cb`](https://github.com/lzhs1995/multi-agent-collaboration/commit/18a3c4cb5c7b4a74372749febde089a119c69218) | The repository [`VERSION`](https://github.com/lzhs1995/multi-agent-collaboration/blob/18a3c4cb5c7b4a74372749febde089a119c69218/VERSION) is `0.6.0`. The optional [`mac-orch`](https://github.com/lzhs1995/multi-agent-collaboration/blob/18a3c4cb5c7b4a74372749febde089a119c69218/scripts/mac_orch.py) is `0.6.1`. GitHub Releases do not yet include these changes. |
| Latest GitHub Release | [`v0.5.0`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.5.0), `7409ebf` (2026-11-27) | Herdr and cmux collaboration. Tags `v0.5.1` and `v0.5.2` have no GitHub Release of their own |
| `v0.5.2` | `f7c8a84` (2026-12-05) | The inspection below uses this tag. It includes the Herdr integration merged in [#110](https://github.com/lzhs1995/multi-agent-collaboration/pull/110), [#111](https://github.com/lzhs1995/multi-agent-collaboration/pull/111) and [#115](https://github.com/lzhs1995/multi-agent-collaboration/pull/115). Herdr coordinates work within a terminal and cmux across terminals. The integration also covers chapter teams. |
| Transport in `v0.5.2` | [`VERSION`](https://github.com/lzhs1995/multi-agent-collaboration/blob/f7c8a84a63b11112dd7cdf9896001a86f767711f/VERSION) = `0.4.79` | This tag retains the earlier cmux message transport version. |
| Earlier cmux line | [`v0.4.79`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.79), `d1f7848` | macOS cmux transport before the Herdr integration |

Figures 2 and 3 describe [`992b448`](https://github.com/lzhs1995/multi-agent-collaboration/commit/992b4482785d07379706237338619053c01349d7) (2026-12-08). [#127](https://github.com/lzhs1995/multi-agent-collaboration/pull/127), [#128](https://github.com/lzhs1995/multi-agent-collaboration/pull/128) and [#124](https://github.com/lzhs1995/multi-agent-collaboration/pull/124) added mac-orch 0.6.0, the `herdr-ref` skill and new broker queues. [#129](https://github.com/lzhs1995/multi-agent-collaboration/pull/129) updated mac-orch to 0.6.1 and kept the message transport unchanged. [#126](https://github.com/lzhs1995/multi-agent-collaboration/pull/126) added reporting of Word lock hold times. See the [changelog](CHANGELOG.md).

The Herdr development branch linked by earlier versions of this page has been merged through #111. An existing task keeps its registered version, controller and original attempts even when its terminal moves.

## Start with an inspection

On macOS, use Herdr for existing sessions in a Herdr team and cmux for independent terminal surfaces. The inspection commands below require Git and Python 3.10+. They clone and inspect the package; they do not send an agent a task or install hooks:

```sh
git clone https://github.com/lzhs1995/multi-agent-collaboration.git
cd multi-agent-collaboration
git checkout --detach f7c8a84a63b11112dd7cdf9896001a86f767711f
git rev-parse HEAD
python3 scripts/manage_install.py install
python3 scripts/mac_harness.py --help
```

Record the full `git rev-parse HEAD` output with the task. New tasks pin the reviewed commit `f7c8a84a63b11112dd7cdf9896001a86f767711f` shown above. The README in that checkout predates this page. To reproduce the earlier cmux line instead, check out `d1f78482909fe9828b854e42e66651b932449156` (0.4.79). Existing tasks keep their original controller; do not upgrade an active controller implicitly.

`install` defaults to a dry run. Read [SKILL.md](SKILL.md), confirm the existing executor and inspect the proposed changes. When you intend to install:

```sh
python3 scripts/manage_install.py install --apply
python3 scripts/manage_install.py doctor
```

The installer links this checkout into supported clients and merges project-owned hooks. Keep that checkout in place. Existing shared installations require the documented immutable-release and upgrade process; this basic installer is not a whole-installation transaction. `doctor` checks configuration and benign hook execution, not live receipt or active-client loading.

For the first assignment, tell the supervisor the goal, designated existing executor, allowed files and acceptance criteria. Both participants read the same skill. Do not reset a session to solve a communication failure. Reconcile uncertain input before sending again.

## Other agents and platforms

Any agent able to read Markdown can start at [AGENTS.md](AGENTS.md) and follow the contract manually. [CLAUDE.md](CLAUDE.md) and [GEMINI.md](GEMINI.md) are thin navigation files. Their presence does not prove a client automatically loaded them. The package provides an inner Herdr workflow and protected cmux delivery for supported Codex and Claude Code sessions on macOS. CI runs the offline tests on Ubuntu and macOS; Linux supports offline tests only. This release does not provide Windows/tmux/ACP transport or certify every CLI agent. See [agent quickstart](docs/agent-quickstart.md).

## Verify and maintain

```sh
python3 scripts/test_all.py
```

Tests use isolated files and mocked terminals. They do not send live prompts. Test success, notification receipt, body reading, business acceptance and resource release are different facts.

[Operational history](docs/MAINTENANCE-NOTES.md) · [Delivery contract](references/verified-compose-delivery.md) · [Lessons](references/lessons.md) · [Security](SECURITY.md)

## Related projects

This repository is not a GitHub fork and copies no code from the projects below. The two transports call Herdr and cmux, which you install separately. Codex and Claude Code are separate products; the package works with sessions you already run.

<p align="center"><a href="assets/related-projects.svg"><img src="assets/related-projects.png" width="100%" alt="Figure 3: thesis-refiner uses this package's resource broker; officecli-word-revision is the Word and Zotero layer; ccc bundles a copy of version 0.4.58; herdrdev/herdr and manaflow-ai/cmux are runtime dependencies of the Herdr and cmux transports"></a></p>
<p align="center">Figure 3. Herdr, cmux and the author's other projects (checked 2026-12-09)</p>

| Project | Relationship | License | ★ / last commit (UTC) | Used here | Differences |
| --- | --- | --- | --- | --- | --- |
| [herdrdev/herdr](https://github.com/herdrdev/herdr) | Transport dependency, installed separately | Apache-2.0 | 54,823 / 2026-12-05 | `herdr_roster.py` reads panes with `herdr pane read`; agents and `orch/drivers.py` send with [`herdr agent prompt`](https://github.com/herdrdev/herdr/blob/fc0f99a5c54e40e60270c4f91c20ebaef03bb924/src/cli/agent/bindings.rs#L262) | Herdr runs the terminal workspaces, tabs and panes the agents live in. This package adds naming, empty-prompt checks, task records and receipts on top |
| [manaflow-ai/cmux](https://github.com/manaflow-ai/cmux) | Transport dependency, installed separately (macOS app) | GPL-3.0-or-later for the app and CLI; GitHub shows `NOASSERTION` because some server directories are BUSL-1.1 | 29,117 / 2026-12-08 | `cmux_bridge.py` calls [`paste`](https://github.com/manaflow-ai/cmux/blob/147d4c258e8e84248561bdd814b271d5bdfc8ef1/CLI/CMUXCLI%2BPaste.swift#L81), `send-key` and [`read-screen`](https://github.com/manaflow-ai/cmux/blob/147d4c258e8e84248561bdd814b271d5bdfc8ef1/CLI/CMUXCLI%2BSurfaceSelection.swift#L185) | cmux is a Ghostty-based terminal app for coding agents. This package binds each send to a workspace and surface UUID, sends one paste and one Enter, and keeps a journal so an uncertain send is reconciled read-only |

Stars, licenses and last commits were read from the GitHub API on 2026-12-09 at 03:17 Taipei time; the last commit is the newest one on the default branch. The cmux license comes from its [LICENSE](https://github.com/manaflow-ai/cmux/blob/147d4c258e8e84248561bdd814b271d5bdfc8ef1/LICENSE) file. See [NOTICE](NOTICE).

By the same author: [Thesis Refiner](https://github.com/lzhs1995/thesis-refiner) pins this package's `scripts/resource_broker.py` for shared NotebookLM account leases, and [Office Word Revision](https://github.com/lzhs1995/officecli-word-revision) is the Word and Zotero layer in [Choose the right layer](#choose-the-right-layer). [ccc](https://github.com/lzhs1995/ccc), which continues stalled Codex or Claude Code sessions in the same terminal, bundles a copy of this package at version 0.4.58 (commit `366ac76`) in `integrations/herdr/runtime/mac/source/`; its [NOTICE](https://github.com/lzhs1995/ccc/blob/main/NOTICE) lists the files it changed. The projects below are also by the same author and share no code with this one:

- [cross-device-remote](https://github.com/lzhs1995/cross-device-remote): runs authorized work on a Windows PC from a Mac agent and brings back verified results.
- [agent-ops-skills-public](https://github.com/lzhs1995/agent-ops-skills-public): verified Baidu Netdisk transfers and bounded local disk maintenance.
- [runtime-recovery-kit](https://github.com/lzhs1995/runtime-recovery-kit): synthetic recovery checks and bounded diagnostics for agent runtimes.

## Changelog

| Version | Changes | Release Date |
| --- | --- | --- |
| main (`mac-orch` 0.6.1 / `VERSION` 0.6.0) | Herdr slices require verified turn start before completion; `max_turns` follow-up routing; gateway-outage fail-closed stops with `mac-orch resume`; cross-session `herdr-ref` picker. | Unreleased |
| [0.5.0](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.5.0) | Spatial Herdr pane names, compact cmux tab status, read-only compose check, chapter delta validator and continuity guidance; transport driver stays at 0.4.79. | 2026-11-27 |
| [0.4.79](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.79) | Protected terminal preflight recognizes measured Claude 2.1.303 ultracode empty input frames. | 2026-10-29 |
| [0.4.78](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.78) | Opt-in read-only observer verifying sequential Claude model-context consumption across consecutive requests. | 2026-10-29 |
| [0.4.77](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.77) | Optional dual-view semantic contract for newly approved owned Word revision jobs. | 2026-10-28 |
| [0.4.76](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.76) | Read-only Claude model-context observer, original-actor closeout for failed Word revision jobs and canonical mailbox creation. | 2026-10-27 |
| [0.4.75](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.75) | `consume-resumed` lets a resumed original Claude session preview and consume one exact ANSWERED file reply. | 2026-10-27 |
| [0.4.74](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.74) | Indexed Word AX window inventory with stability checks and exact-SHA restricted pre-input closeout. | 2026-10-26 |
| [0.4.73](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.73) | Exact PRE timeout recovery and unresolved display references for unsaved Word documents. | 2026-10-26 |

Full history: [CHANGELOG.md](CHANGELOG.md) and [Releases](https://github.com/lzhs1995/multi-agent-collaboration/releases).

## Citation

If multi-agent-collaboration contributes to published work, please cite it:

```text
Lu, R. (2026). multi-agent-collaboration (Version 0.5.0) [Computer software]. https://github.com/lzhs1995/multi-agent-collaboration
```

```bibtex
@software{Lu_multi-agent-collaboration_2026,
author = {Lu, Ruipeng},
license = {MIT},
month = nov,
title = {{multi-agent-collaboration}},
url = {https://github.com/lzhs1995/multi-agent-collaboration},
version = {0.5.0},
year = {2026}
}
```

GitHub's "Cite this repository" button in the sidebar produces the same APA and BibTeX entries from [CITATION.cff](CITATION.cff).

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=lzhs1995/multi-agent-collaboration&type=Date)](https://star-history.com/#lzhs1995/multi-agent-collaboration&Date)

## Public data and license

Use synthetic tasks and terminal fixtures in public changes. Keep credentials, native conversation logs, research files and installation backups private. The current-tree scan and fixture cleanup do not certify all Git history, issues or external copies as sanitized.

Code and original [SVG artwork](assets/README.md) use the [MIT license](LICENSE). cmux, Herdr, Codex and Claude Code are separate products; the illustrations are this project's own marks.
