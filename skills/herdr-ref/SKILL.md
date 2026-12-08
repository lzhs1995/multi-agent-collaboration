---
name: herdr-ref
description: "Resolve pasted Herdr pane references and short codes to exact panes across all running Herdr sessions. Use for @herdr-targets blocks, @pC [...] lines, @pB/@pD codes, @LU/@LD/@RU/@RD/@CM/@FULL position codes, @t2-codex/@t2-claude role groups, or cross-session ids such as stata/w1:p1."
---

# Herdr Ref

`herdr-ref` (`scripts/herdr_ref.py`, linked as `~/.local/bin/herdr-ref`) lets the user point at Herdr panes in any running Herdr session without typing labels such as `[T2·LU|pB] SUP-CX(S40)`. It only reads `herdr session list`, `pane list`, `agent list` and `tab list`; it never sends input to a pane. The one write it does is `reload-all`, which reloads Herdr config.

## What the user gives you

- **One pane** (from `prefix+y`, which runs `herdr-ref copy --notify` on the focused pane of whichever Herdr session the key was pressed in):

  ```text
  @pC [session=c4-multiagent tab=w1:t6 pane=w1:pC pos=RU cli=claude agent=t2-rev-cc4297 label="[T2·RU|pC] REV-CC(4297) · Upgrade顾问"]
  ```

- **Several panes** (from `prefix+m`, the `herdr-ref pick` popup). Panes from one session give a plain block; picks from several sessions give `session=multi` and `session/pane` ids:

  ```text
  @herdr-targets[session=c4-multiagent]{
    w1:pB | pos=LU | codex  | t2-sup-s40    | [T2·LU|pB] SUP-CX(S40) · MAC生产维护
    w1:pC | pos=RU | claude | t2-rev-cc4297 | [T2·RU|pC] REV-CC(4297) · Upgrade顾问
  }

  @herdr-targets[session=multi]{
    c4-multiagent/w1:pC | pos=RU   | claude | t2-rev-cc4297 | [T2·RU|pC] REV-CC(4297) · Upgrade顾问
    stata/w1:p1         | pos=LU   | codex  | t1-sup-cx1    | [T1·LU|p1] SUP-CX1 · Workbench主线
  }
  ```

- **Typed short codes**: `@pB` (pane code), `@LU` / `@LD` / `@RU` / `@RD` / `@CM` / `@FULL` (position in the current tab), `@t2-codex` / `@t2-claude` / `@t2-agy` (every pane of that CLI whose label starts `[T2·`), a full pane id `w1:pB`, a cross-session id `stata/w1:p1`, or an agent name such as `t2-sup-s40`.

## Workflow

1. Before acting on such a message, run:

   ```sh
   herdr-ref --session <session> resolve --tab <tab_id> <tokens or the pasted block> --json
   ```

   `--session` defaults to `HERDR_SESSION` or the inherited Herdr socket (the default socket maps to session `default`); `--tab` defaults to `HERDR_TAB_ID`. A pasted line or block that names `session=<other>` or `<other>/w1:pX` is looked up in that session.
2. Exit 0: use the returned `session`, `pane_id` and `agent` for every later `herdr-compose-check --session <S> --pane <P>` and `herdr --session <S> agent prompt`. Echo them in your first sentence, for example "目标：c4-multiagent w1:pB（t2-sup-s40, codex）".
3. Exit 3: a token matched nothing or more than one pane. The JSON `errors[].candidates` lists the options with their sessions. Ask the user; do not pick one yourself.
4. Exit 2: Herdr could not be read. Report it; do not fall back to label guessing.

A resolved pane is a routing target, not a delivery receipt. Delivery still follows [herdr-collaboration](../herdr-collaboration/SKILL.md): check the composer, send once, verify the receiver's record.

## Commands

| Command | Use |
|---|---|
| `herdr-ref copy [--pane w1:pC] [--notify]` | One-line reference; `HERDR_ACTIVE_PANE_ID` is used when `--pane` is omitted |
| `herdr-ref pick [--tab-only] [--all-sessions] [--tab T]` | Popup multi-select. Default list: every tab of the current session, current tab first (`*`). Keys: `1`–`9` or Space toggle, ↑/↓ or `j`/`k` move, `t` current tab only, `g` all running Herdr sessions, `a` select/clear all, Enter copy (the highlighted row if nothing is ticked), Esc/`q` cancel |
| `herdr-ref pick --non-interactive --select 1,3` | Same block without the UI (scripts and tests) |
| `herdr-ref resolve <tokens...> [--json]` | Resolve refs and short codes |
| `herdr-ref reload-all [--json]` | `herdr config check`, then `server reload-config` in every running session; exit 2 if any session did not apply |

`copy` and `pick` print the text and also put it on the macOS clipboard (`pbcopy`); `--no-clipboard` prints only.

## Herdr key bindings

`~/.config/herdr/config.toml` holds the bindings for every session:

```toml
[[keys.command]]
key = "prefix+y"
type = "shell"
command = "/Users/lzhs/.local/bin/herdr-ref copy --notify"

[[keys.command]]
key = "prefix+m"
type = "popup"
command = "/Users/lzhs/.local/bin/herdr-ref pick"
width = "76%"
height = "60%"
```

After any change to `config.toml`, run `herdr-ref reload-all --json` and check that `reloaded_count` equals `total_running`. Reloading only the current session leaves the keys dead in every other Herdr window.
