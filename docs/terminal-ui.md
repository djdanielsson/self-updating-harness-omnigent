# Terminal interface

Type `@` in a prompt to find workspace files. Enter part of a path or a few letters from its name, move through the results with ↑ and ↓, and press Tab to insert the selected file. Paths with spaces are quoted automatically. File references use the same workspace access and context limits as manually entered `@path` references.

Tool calls appear as collapsed rows. Click a row or focus it and press Enter to inspect its output. Ctrl+O expands or collapses all tool rows. Use `/tools` to inspect the latest task's journaled tool results after resuming.

The footer's context meter uses filled segments for used space and outlined segments for free space. It turns amber at 70% and red at 90%. Set `H2_CONTEXT_WINDOW` to show input tokens against the model's window. A `~` marks an estimate from recent conversation material and streamed text when provider usage is unavailable. When the window is unspecified, `Payload` shows an estimate against the harness's request byte limit. The footer also shows the latest task cost when available and space allows. Use `/context` for the full breakdown. [Provider settings](providers.md)

![Harness² terminal showing /context and a 75% amber meter with sample provider counts](context-meter.png)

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
