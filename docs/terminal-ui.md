# Terminal interface

Type `@` in a prompt to find workspace files. Enter part of a path or a few letters from its name, move through the results with ↑ and ↓, and press Tab to insert the selected file. Paths with spaces are quoted automatically. File references use the same workspace access and context limits as manually entered `@path` references.

Tool calls appear as collapsed rows. Click a row or focus it and press Enter to inspect its output. Ctrl+O expands or collapses all tool rows. Use `/tools` to inspect the latest task's journaled tool results after resuming.

The footer's context meter uses filled segments for used space and outlined segments for free space. It turns amber at 70% and red at 90%. Set `H2_CONTEXT_WINDOW` to show input tokens against the model's window. A `~` marks an estimate from recent conversation material and streamed text when provider usage is unavailable. When the window is unspecified, `Payload` shows an estimate against the harness's request byte limit. The footer also shows the latest task cost when available and space allows. Use `/context` for the full breakdown. [Provider settings](providers.md)

![Harness² terminal showing /context and a 75% amber meter with sample provider counts](context-meter.png)

## Track todos

You and the model share one checklist per session. The built-in `todo` tool works in coding and planning modes, including sessions without `--write`. As soon as there’s a task, a line above the prompt shows how many are done and the first active or next pending task. Type `/todo` to inspect the whole list, even while the model is working.

```text
/todo add Reproduce the empty invoice bug
/todo add Fix the total after reload
/todo add Add a regression test
/todo done 1
/todo start 2
/todo
```

![Sample terminal session with a shared checklist and live todo progress above the editor](todo-tracker.png)

Use `/todo edit 2 Fix the invoice total after reload` to rename an item, `/todo open 1` to reopen it or `/todo remove 1` to delete it. Removal renumbers later items. `/todo clear` removes all items. Make edits between turns. The `/tasks` alias and `/worker --item N` use these same numbers.

The list survives compression and resume. A new session starts empty. `/clear` clears the list along with chat. A checkmark records progress and completion checks still run independently. With `h2 run --json`, a nonempty list appears under `todos` with a completed count and item statuses. Each session can hold up to 32 items of 240 printable characters each.

## Paste a clipboard image

With the prompt focused, press Ctrl+V to attach a clipboard PNG or JPEG up to 4 MiB. The image indicator remains visible until the next prompt consumes the attachment. Clipboard access uses `wl-paste` on Wayland, `xclip` on X11, or `pngpaste` on macOS. `/image path/to/image.png` also attaches a file. For text from the system clipboard, use your terminal's paste shortcut.

## Configure the theme and shortcuts

Create `${XDG_CONFIG_HOME:-$HOME/.config}/harness2/tui.toml` and restart the terminal interface. Themes include `harness-dark`, `textual-light`, `nord`, and `gruvbox`. Set only the shortcuts you want to change. Use commas for alternative keys for one action.

```toml
theme = "nord"

[shortcuts]
paste_image = "ctrl+shift+v"
toggle_tools = "f4"
newline = "ctrl+j,shift+enter"
```

Configurable actions include `submit`, `newline`, `complete`, `interrupt`, `close`, `sessions`, `new`, `page_up`, `page_down`, `latest`, `toggle_tools`, and `paste_image`. `/help` lists the active shortcuts.
