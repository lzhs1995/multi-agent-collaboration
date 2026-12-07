---
name: herdr-ref
description: "Resolve pasted Herdr pane references and short codes to exact panes. Use for @herdr-targets blocks, @pC [...] lines, @pB/@pD codes, @LU/@LD/@RU/@RD position codes, or @t2-codex/@t2-claude role groups."
---

# Herdr Ref

`herdr-ref` (`scripts/herdr_ref.py`, linked as `~/.local/bin/herdr-ref`) lets the user point at Herdr panes without typing labels such as `[T2·LU|pB] SUP-CX(S40)`. It only reads `herdr pane list`, `agent list` and `tab list`; it never sends input to a pane.

## What the user gives you

- **One pane** (from `prefix+y`, which runs `herdr-ref copy --notify` on the focused pane):

  ```text
  @pC [session=c4-multiagent tab=w1:t6 pane=w1:pC pos=RU cli=claude agent=t2-rev-cc4297 label="[T2·RU|pC] REV-CC(4297) · Upgrade顾问"]
  ```

- **Several panes** (from `prefix+m`, the `herdr-ref pick` popup):

  ```text
  @herdr-targets[session=c4-multiagent]{
    w1:pB | pos=LU | codex  | t2-sup-s40    | [T2·LU|pB] SUP-CX(S40) · MAC生产维护
    w1:pC | pos=RU | claude | t2-rev-cc4297 | [T2·RU|pC] REV-CC(4297) · Upgrade顾问
  }
  ```

- **Typed short codes**: `@pB` (pane code), `@LU` (position in the current tab), `@t2-codex` / `@t2-claude` / `@t2-agy` (every pane of that CLI whose label starts `[T2·`), a full pane id `w1:pB`, or an agent name such as `t2-sup-s40`.

## Workflow

1. Before acting on such a message, run:

   ```sh
   herdr-ref --session <session> resolve --tab <tab_id> <tokens or the pasted block> --json
   ```

   `--session` defaults to `HERDR_SESSION` or the inherited Herdr socket; `--tab` defaults to `HERDR_TAB_ID`.
2. Exit 0: use the returned `pane_id` and `agent` for every later `herdr-compose-check` and `herdr agent prompt`. Echo them in your first sentence, for example "目标：w1:pB（t2-sup-s40, codex）".
3. Exit 3: a token matched nothing or more than one pane. The JSON `errors[].candidates` lists the options. Ask the user; do not pick one yourself.
4. Exit 2: Herdr could not be read. Report it; do not fall back to label guessing.

A resolved pane is a routing target, not a delivery receipt. Delivery still follows [herdr-collaboration](../herdr-collaboration/SKILL.md): check the composer, send once, verify the receiver's record.

## Commands

| Command | Use |
|---|---|
| `herdr-ref copy [--pane w1:pC] [--notify]` | One-line reference; `HERDR_ACTIVE_PANE_ID` is used when `--pane` is omitted |
| `herdr-ref pick [--all-tabs] [--tab T]` | Popup multi-select: `1`–`9` or Space toggle, ↑/↓ move, `a` all tabs, Enter copy, Esc/`q` cancel |
| `herdr-ref pick --non-interactive --select 1,3` | Same block without the UI (scripts and tests) |
| `herdr-ref resolve <tokens...> [--json]` | Resolve refs and short codes |

`copy` and `pick` print the text and also put it on the macOS clipboard (`pbcopy`); `--no-clipboard` prints only.

## Herdr key bindings

`~/.config/herdr/config.toml` holds the bindings (validate with `herdr config check`, apply with `herdr --session <s> server reload-config`):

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
