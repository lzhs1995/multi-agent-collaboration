<div align="center">

<img src="assets/logo.svg" alt="Multi-Agent Collaboration — bounded work and shared evidence" width="720">

# Multi-Agent Collaboration

**Rules and local tools for running existing Codex and Claude Code sessions as a team, keeping sent, received, produced and accepted work as separate, checkable facts.**

[![Offline Checks](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-39744b)](LICENSE)
![Live transport: macOS](https://img.shields.io/badge/live_transport-macOS-555)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-356484)

English · [繁體中文](README.zh-TW.md)

[Watch the demo](#demo) · [Versions](#published-versions-and-transports) · [Start](#start-with-an-inspection) · [Verify](#verify-and-maintain)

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

## Choose the right layer

| Repository | Responsibility |
|---|---|
| **This project** | Agent identity, task ownership, communication, handoffs and review boundaries |
| [Thesis Refiner](https://github.com/lzhs1995/thesis-refiner) | Research questions, source-grounded NotebookLM review and local adjudication |
| [Office Word Revision](https://github.com/lzhs1995/officecli-word-revision) | DOCX editing, Word rendering, Zotero fields and document verification |

<img src="assets/workflow.svg" alt="Scope and identify participants; delegate; review evidence; accept and hand off" width="1112">

The supervisor owns scope and acceptance. Executors own separate deliverables. Use independent reviewers for named questions, record unresolved claims, and carry forward accepted work. Parallel file analysis is useful; shared application writes still require their resource contract.

## Published versions and transports

Recorded on **2026-12-05** from the GitHub repository:

| Reference | Identity | What it is |
|---|---|---|
| `v0.5.2` | `f7c8a84` (2026-12-05) | Code on the default branch `main` when this page was written. Includes the Herdr integration merged in [#110](https://github.com/lzhs1995/multi-agent-collaboration/pull/110), [#111](https://github.com/lzhs1995/multi-agent-collaboration/pull/111) and [#115](https://github.com/lzhs1995/multi-agent-collaboration/pull/115): Herdr within a terminal, cmux across terminals and chapter-team coordination |
| Latest GitHub Release | [`v0.5.0`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.5.0), `7409ebf` (2026-11-27) | Herdr and cmux collaboration. Tags `v0.5.1` and `v0.5.2` have no GitHub Release of their own |
| Transport version | `VERSION` = `0.4.79` | Kept on the v0.5 line on purpose; see the top of [CHANGELOG.md](CHANGELOG.md) |
| Earlier cmux line | [`v0.4.79`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.79), `d1f7848` | macOS cmux transport before the Herdr integration |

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

- [cross-device-remote](https://github.com/lzhs1995/cross-device-remote): runs authorized work on a Windows PC from a Mac agent and brings back verified results.
- [agent-ops-skills-public](https://github.com/lzhs1995/agent-ops-skills-public): verified Baidu Netdisk transfers and bounded local disk maintenance.
- [runtime-recovery-kit](https://github.com/lzhs1995/runtime-recovery-kit): synthetic recovery checks and bounded diagnostics for agent runtimes.
- [ccc](https://github.com/lzhs1995/ccc): continues stalled Codex or Claude Code sessions in the same terminal.

## Public data and license

Use synthetic tasks and terminal fixtures in public changes. Keep credentials, native conversation logs, research files and installation backups private. The current-tree scan and fixture cleanup do not certify all Git history, issues or external copies as sanitized.

Code and original [SVG artwork](assets/README.md) use the [MIT license](LICENSE). cmux, Herdr, Codex and Claude Code are separate products; the illustrations are this project's own marks.
