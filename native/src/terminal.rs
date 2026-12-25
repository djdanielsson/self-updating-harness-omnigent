use std::{
    collections::{BTreeMap, VecDeque},
    io::{self, BufReader, IsTerminal},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

use anyhow::{bail, Context, Result};
use crossterm::{
    event::{
        self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode, KeyEventKind,
        KeyModifiers,
    },
    execute,
    terminal::{disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen},
};
use ratatui::{
    backend::CrosstermBackend,
    layout::{Constraint, Layout},
    style::{Color, Modifier, Style},
    text::{Line, Span, Text},
    widgets::{Block, Borders, Clear, Paragraph, Wrap},
    Frame, Terminal,
};
use serde_json::{json, Value};
use tui_textarea::TextArea;

use crate::protocol;

const MESSAGE_LIMIT: usize = 600;
const LINE_LIMIT: usize = 16_000;
const ACCENT: Color = Color::Rgb(116, 216, 193);
const MUTED: Color = Color::Gray;

struct Screen;

impl Screen {
    fn enter() -> Result<Self> {
        enable_raw_mode()?;
        let screen = Self;
        execute!(io::stdout(), EnterAlternateScreen, EnableBracketedPaste)?;
        Ok(screen)
    }
}

impl Drop for Screen {
    fn drop(&mut self) {
        let _ = execute!(io::stdout(), DisableBracketedPaste, LeaveAlternateScreen);
        let _ = disable_raw_mode();
    }
}

fn safe(text: &str) -> String {
    text.chars()
        .filter(|ch| !ch.is_control() || matches!(ch, '\n' | '\t'))
        .take(LINE_LIMIT)
        .collect()
}

enum PickerKind {
    Resume,
    Model,
    Command,
}

struct Picker {
    kind: PickerKind,
    rows: Vec<(String, String)>,
}

#[derive(Default)]
struct View {
    ready: bool,
    messages: VecDeque<(String, String)>,
    editor: TextArea<'static>,
    activity: String,
    status: Value,
    delta: String,
    approval: bool,
    busy: bool,
    scroll_back: u16,
    workers: BTreeMap<String, (String, String)>,
    commands: Vec<String>,
    picker: Option<Picker>,
    selected: usize,
}

impl View {
    fn push(&mut self, style: &str, text: &str) {
        self.messages.push_back((style.to_owned(), safe(text)));
        if self.messages.len() > MESSAGE_LIMIT {
            self.messages.pop_front();
        }
    }

    fn receive(&mut self, event: Value) -> Result<()> {
        let text = event["text"].as_str().unwrap_or_default();
        match event["event"].as_str() {
            Some("hello") if event["version"].as_u64() == Some(protocol::VERSION) => {
                self.ready = true;
                self.commands = event["commands"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect();
            }
            Some("hello") => bail!("Incompatible Harness² terminal host"),
            Some("fatal") => bail!("{}", safe(text)),
            Some("reset") => {
                self.messages.clear();
                self.workers.clear();
                self.scroll_back = 0;
                self.delta.clear();
            }
            Some("status") => self.status = event,
            Some("sessions" | "models") => {
                let rows = event["items"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|item| {
                        Some((
                            item["id"].as_str()?.to_owned(),
                            safe(item["title"].as_str().unwrap_or_default()),
                        ))
                    })
                    .collect::<Vec<_>>();
                if rows.is_empty() {
                    self.push("note", "No saved conversations.");
                } else {
                    let kind = if event["event"] == "models" {
                        PickerKind::Model
                    } else {
                        PickerKind::Resume
                    };
                    self.selected = rows
                        .iter()
                        .position(|(id, _)| event["current"] == id.as_str())
                        .unwrap_or_default();
                    self.picker = Some(Picker { kind, rows });
                }
            }
            Some("worker") => {
                if let Some(id) = event["id"].as_str() {
                    self.workers.insert(
                        id.to_owned(),
                        (
                            event["status"].as_str().unwrap_or_default().to_owned(),
                            safe(text),
                        ),
                    );
                }
            }
            Some("shell") => self.push("tool", text),
            Some("prepend") => {
                if let Some(turns) = event["turns"].as_array() {
                    for turn in turns.iter().rev() {
                        self.messages.push_front((
                            "assistant".into(),
                            safe(turn["answer"].as_str().unwrap_or_default()),
                        ));
                        self.messages.push_front((
                            "user".into(),
                            safe(turn["prompt"].as_str().unwrap_or_default()),
                        ));
                    }
                    self.messages.truncate(MESSAGE_LIMIT);
                }
            }
            Some("busy") => {
                self.busy = event["active"].as_bool().unwrap_or_default();
                if !self.busy {
                    self.activity.clear();
                    self.delta.clear();
                }
            }
            Some("activity") => {
                self.activity = safe(text);
                self.delta.clear();
            }
            Some("delta") => {
                if self.delta.chars().count() < LINE_LIMIT {
                    self.delta.push_str(&safe(text));
                }
            }
            Some("line") => {
                let style = event["style"].as_str().unwrap_or("note");
                if style == "assistant" || style == "warning" {
                    self.delta.clear();
                }
                self.push(style, text);
            }
            Some("approval") => {
                self.approval = true;
                self.push("warning", text);
            }
            Some("approval_closed") => self.approval = false,
            _ => {}
        }
        Ok(())
    }

    fn render(&self, frame: &mut Frame) {
        let editor_height = (self.editor.lines().len().min(5) + 2) as u16;
        let todo = self.status["todo"].as_str().unwrap_or_default();
        let [header, scrollback, todos, info, editor, footer] = Layout::vertical([
            Constraint::Length(2),
            Constraint::Min(0),
            Constraint::Length(u16::from(!todo.is_empty())),
            Constraint::Length(1),
            Constraint::Length(editor_height),
            Constraint::Length(1),
        ])
        .areas(frame.area());
        let title = self.status["title"].as_str().unwrap_or("Harness²");
        let version = self.status["version_name"].as_str().unwrap_or_default();
        let mode = self.status["mode"].as_str().unwrap_or_default();
        frame.render_widget(
            Paragraph::new(Text::from(vec![
                Line::styled(
                    safe(title),
                    Style::default().fg(ACCENT).add_modifier(Modifier::BOLD),
                ),
                Line::styled(
                    safe(&format!("{version}  ·  {mode}")),
                    Style::default().fg(MUTED),
                ),
            ])),
            header,
        );

        let mut lines = Vec::new();
        for (style, message) in &self.messages {
            let (prefix, color) = match style.as_str() {
                "user" => ("› ", ACCENT),
                "warning" | "error" => ("  ", Color::LightYellow),
                "tool" => ("  ", MUTED),
                _ => ("  ", Color::White),
            };
            lines.extend(message.split('\n').map(|line| {
                Line::from(vec![
                    Span::raw(prefix),
                    Span::styled(line, Style::default().fg(color)),
                ])
            }));
            if style == "assistant" {
                lines.push(Line::default());
            }
        }
        if !self.delta.is_empty() {
            lines.extend(self.delta.split('\n').map(Line::from));
        }
        let paragraph = Paragraph::new(lines).wrap(Wrap { trim: false });
        let last = paragraph
            .line_count(scrollback.width)
            .saturating_sub(scrollback.height as usize);
        frame.render_widget(
            paragraph.scroll((
                (last.min(u16::MAX as usize) as u16).saturating_sub(self.scroll_back),
                0,
            )),
            scrollback,
        );
        frame.render_widget(
            Paragraph::new(safe(todo)).style(Style::default().fg(ACCENT)),
            todos,
        );
        let active_workers = self
            .workers
            .values()
            .filter(|(status, _)| status == "running")
            .count();
        let review = self
            .workers
            .values()
            .filter(|(status, _)| status == "review")
            .count();
        let working = if active_workers + review > 0 {
            format!(" · {active_workers} workers running · {review} to review")
        } else {
            String::new()
        };
        let help = if self.approval {
            "Enter allow to approve once · Esc denies".into()
        } else if self.busy {
            format!("{}{} · Esc stop", self.activity, working)
        } else if self.ready && self.status["hosted_footer"].is_string() {
            "Enter send · / Tab commands · /model · ! shell · /help · Ctrl+C quit".into()
        } else if self.ready {
            format!("Enter send · Ctrl+J newline · /help · Ctrl+C quit{working}")
        } else {
            "Opening session…".into()
        };
        frame.render_widget(Paragraph::new(help).style(Style::default().fg(MUTED)), info);
        frame.render_widget(&self.editor, editor);
        frame.render_widget(Paragraph::new(self.context_line()), footer);
        if let Some(picker) = &self.picker {
            let title = match picker.kind {
                PickerKind::Model => " Select model  ·  ↑ ↓  Enter  Esc ",
                PickerKind::Command => " Insert command  ·  ↑ ↓  Enter  Esc ",
                PickerKind::Resume => " Resume  ·  ↑ ↓  Enter  Esc ",
            };
            let popup = frame.area().inner(ratatui::layout::Margin {
                horizontal: 2,
                vertical: 2,
            });
            if popup.height < 4 || popup.width < 10 {
                return;
            }
            let page_size = usize::from(popup.height.saturating_sub(2));
            let start = self.selected.saturating_sub(page_size.saturating_sub(1));
            let lines = picker
                .rows
                .iter()
                .enumerate()
                .skip(start)
                .take(page_size)
                .map(|(index, (id, title))| {
                    Line::styled(
                        format!(
                            "{} {}  {}",
                            if index == self.selected { "›" } else { " " },
                            safe(id),
                            title
                        ),
                        Style::default().fg(if index == self.selected {
                            ACCENT
                        } else {
                            MUTED
                        }),
                    )
                })
                .collect::<Vec<_>>();
            frame.render_widget(Clear, popup);
            frame.render_widget(
                Paragraph::new(lines).block(Block::bordered().title(title)),
                popup,
            );
        }
    }

    fn complete(&mut self) {
        if let [prefix] = self.editor.lines() {
            if prefix.starts_with("/") && !prefix.contains(char::is_whitespace) {
                let matches: Vec<_> = self
                    .commands
                    .iter()
                    .filter(|name| name.starts_with(prefix))
                    .collect();
                if let [name] = matches.as_slice() {
                    self.editor = editor();
                    self.editor.insert_str(format!("{name} "));
                } else if !matches.is_empty() && self.status["hosted_footer"].is_string() {
                    self.selected = 0;
                    self.picker = Some(Picker {
                        kind: PickerKind::Command,
                        rows: matches
                            .into_iter()
                            .map(|name| (name.clone(), String::new()))
                            .collect(),
                    });
                }
            }
        }
    }

    fn context_line(&self) -> Line<'static> {
        if let Some(label) = self.status["hosted_footer"].as_str() {
            return Line::styled(safe(label), Style::default().fg(MUTED));
        }
        let model = safe(self.status["model"].as_str().unwrap_or_default());
        let reported = self.status["tokens"].as_u64();
        let payload = self.status["payload_bytes"].as_u64().unwrap_or_default();
        let tokens = reported.unwrap_or(payload.div_ceil(4));
        let (used, capacity, label) =
            if let Some(window) = self.status["window"].as_u64().filter(|n| *n > 0) {
                let prefix = if reported.is_some() { "" } else { "~" };
                (tokens, window, format!("Ctx {prefix}{tokens}/{window}"))
            } else {
                (payload, 256 * 1024, format!("Payload ~ · {tokens} tok"))
            };
        let percent = used.saturating_mul(100) / capacity;
        let filled = (percent.min(100) * 12).div_ceil(100) as usize;
        let color = match percent {
            90.. => Color::LightRed,
            70.. => Color::LightYellow,
            _ => ACCENT,
        };
        Line::from(vec![
            Span::styled(format!("{model}  "), Style::default().fg(MUTED)),
            Span::styled("▰".repeat(filled), Style::default().fg(color)),
            Span::styled("▱".repeat(12 - filled), Style::default().fg(MUTED)),
            Span::raw(format!("  {label}  {percent}%")),
        ])
    }
}

fn editor() -> TextArea<'static> {
    let mut editor = TextArea::default();
    editor.set_block(
        Block::default()
            .borders(Borders::TOP | Borders::BOTTOM)
            .title(" Prompt "),
    );
    editor.set_cursor_line_style(Style::default());
    editor.set_placeholder_text("Ask about this codebase or type /help");
    editor
}

pub fn run(mut command: Command) -> Result<()> {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        bail!("Ratatui needs a terminal. Use h2-native run for scripts.");
    }
    let mut child = command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null())
        .spawn().context("Launch the Harness² Python host. Set H2_NATIVE_PYTHON to the Python environment with Harness² installed")?;
    let input = child.stdin.take().context("Missing Python host input")?;
    let output = child.stdout.take().context("Missing Python host output")?;
    let result = interact(input, output);
    let deadline = Instant::now() + Duration::from_secs(5);
    while child.try_wait()?.is_none() {
        if Instant::now() >= deadline {
            child.kill()?;
            child.wait()?;
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }
    result
}

// Only the tmux pane process connects. No Python child, credentials or local session.
#[cfg(target_os = "linux")]
pub fn attach(path: &std::ffi::OsStr) -> Result<()> {
    use std::os::unix::net::UnixStream;
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        bail!("Omnigent attach requires a terminal");
    }
    let stream = UnixStream::connect(path).context("Connect to the Omnigent session")?;
    interact(stream.try_clone()?, stream)
}

fn interact(mut input: impl io::Write, output: impl io::Read + Send + 'static) -> Result<()> {
    let _screen = Screen::enter()?;
    let mut terminal = Terminal::new(CrosstermBackend::new(io::stdout()))?;
    let (tx, rx) = mpsc::sync_channel(64);
    let _reader = thread::spawn(move || {
        let mut output = BufReader::new(output);
        loop {
            match protocol::read(&mut output) {
                Ok(Some(frame)) => {
                    if tx.send(Ok(frame)).is_err() {
                        break;
                    }
                }
                Ok(None) => break,
                Err(error) => {
                    let _ = tx.send(Err(error));
                    break;
                }
            }
        }
    });

    let result = (|| {
        protocol::write(&mut input, &json!({"version":protocol::VERSION}))?;
        let mut view = View {
            editor: editor(),
            ..View::default()
        };
        let mut dirty = true;
        loop {
            for _ in 0..64 {
                match rx.try_recv() {
                    Ok(frame) => {
                        view.receive(frame?)?;
                        dirty = true;
                    }
                    Err(mpsc::TryRecvError::Empty) => break,
                    Err(mpsc::TryRecvError::Disconnected) => {
                        bail!("The Harness² terminal connection closed.")
                    }
                }
            }
            if dirty {
                terminal.draw(|frame| view.render(frame))?;
                dirty = false;
            }
            if !event::poll(Duration::from_millis(33))? {
                continue;
            }
            let event = event::read()?;
            dirty = true;
            if let Some(picker) = &view.picker {
                if let Event::Key(key) = event {
                    if key.kind == KeyEventKind::Release {
                        continue;
                    }
                    match key.code {
                        KeyCode::Up => view.selected = view.selected.saturating_sub(1),
                        KeyCode::Down => {
                            view.selected = (view.selected + 1).min(picker.rows.len() - 1)
                        }
                        KeyCode::Esc => view.picker = None,
                        KeyCode::Enter => {
                            let id = &picker.rows[view.selected].0;
                            let text = match picker.kind {
                                PickerKind::Model => format!("/model {id}"),
                                PickerKind::Resume => format!("/resume {id}"),
                                PickerKind::Command => {
                                    view.editor = editor();
                                    view.editor.insert_str(format!("{id} "));
                                    view.picker = None;
                                    continue;
                                }
                            };
                            protocol::write(&mut input, &json!({"action":"prompt","text":text}))?;
                            view.picker = None;
                        }
                        _ => {}
                    }
                }
                continue;
            }
            match event {
                Event::Resize(_, _) => {}
                Event::Paste(text) => {
                    view.editor.insert_str(safe(&text));
                }
                Event::Key(key) if key.kind != KeyEventKind::Release => {
                    match (key.code, key.modifiers) {
                        (KeyCode::Char('c'), KeyModifiers::CONTROL)
                        | (KeyCode::Char('d'), KeyModifiers::CONTROL) => break,
                        (KeyCode::Char('r'), KeyModifiers::CONTROL) if view.ready && !view.busy => {
                            protocol::write(
                                &mut input,
                                &json!({"action":"prompt","text":"/sessions"}),
                            )?;
                        }
                        (KeyCode::Char('n'), KeyModifiers::CONTROL) if view.ready && !view.busy => {
                            protocol::write(&mut input, &json!({"action":"prompt","text":"/new"}))?;
                        }
                        (KeyCode::Tab, _) if !view.approval => view.complete(),
                        (KeyCode::Esc, _) if view.approval => {
                            protocol::write(
                                &mut input,
                                &json!({"action":"approval","allow":false}),
                            )?;
                        }
                        (KeyCode::Esc, _) => {
                            protocol::write(&mut input, &json!({"action":"cancel"}))?
                        }
                        (KeyCode::PageUp, _) => {
                            view.scroll_back = view.scroll_back.saturating_add(12)
                        }
                        (KeyCode::PageDown, _) => {
                            view.scroll_back = view.scroll_back.saturating_sub(12)
                        }
                        (KeyCode::End, KeyModifiers::CONTROL) => view.scroll_back = 0,
                        (KeyCode::Char('j'), KeyModifiers::CONTROL)
                        | (KeyCode::Enter, KeyModifiers::SHIFT) => {
                            view.editor.insert_newline();
                        }
                        (KeyCode::Enter, _) if view.ready => {
                            let prompt = view.editor.lines().join("\n");
                            if view.status["hosted_footer"].is_string() && prompt.len() > 20000 {
                                view.push("warning", "Message too long for Omnigent Terminal. Send up to 20 KB at a time.");
                                continue;
                            }
                            if view.approval {
                                protocol::write(
                                    &mut input,
                                    &json!({"action":"approval","allow":prompt.trim()=="allow"}),
                                )?;
                            } else if prompt.trim() == "/quit" {
                                break;
                            } else if !prompt.trim().is_empty() {
                                protocol::write(
                                    &mut input,
                                    &json!({"action":"prompt","text":prompt}),
                                )?;
                            }
                            view.editor = editor();
                            view.scroll_back = 0;
                        }
                        _ => {
                            view.editor.input(key);
                        }
                    }
                }
                _ => {}
            }
        }
        Ok(())
    })();
    drop(rx);
    let _ = protocol::write(&mut input, &json!({"action":"quit"}));
    drop(input);
    drop(terminal);
    drop(_screen);
    result
}
