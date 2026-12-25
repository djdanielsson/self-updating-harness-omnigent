mod agent;
mod protocol;
mod terminal;

use std::{
    env, io,
    process::{Command, ExitCode},
};

use anyhow::{bail, Context, Result};
use serde_json::json;

fn main() -> ExitCode {
    match entry() {
        Ok(code) => code,
        Err(error) => {
            eprintln!("h2-native: {error:#}");
            ExitCode::FAILURE
        }
    }
}

fn entry() -> Result<ExitCode> {
    let args = env::args_os().skip(1).collect::<Vec<_>>();
    let mode = args.first().and_then(|arg| arg.to_str());
    if mode == Some("core") {
        return core();
    }
    #[cfg(target_os = "linux")]
    if mode == Some("omnigent") {
        if args.len() != 2 {
            bail!("Omnigent supplies the session socket when opening Terminal");
        }
        terminal::attach(&args[1])?;
        return Ok(ExitCode::SUCCESS);
    }
    if mode == Some("--version") {
        println!("h2-native {}", env!("CARGO_PKG_VERSION"));
        return Ok(ExitCode::SUCCESS);
    }
    let python = env::var_os("H2_NATIVE_PYTHON").unwrap_or_else(|| "python3".into());
    let executable = env::current_exe().context("Find h2-native executable")?;
    if mode == Some("run") {
        let status = Command::new(python)
            .args(["-c", "from harness2.cli import main; main()"])
            .args(args)
            .env("H2_NATIVE_CORE", executable)
            .status()
            .context("Run Harness² Python services")?;
        return Ok(ExitCode::from(status.code().unwrap_or(1) as u8));
    }
    let args = if mode == Some("tui") {
        &args[1..]
    } else {
        &args[..]
    };
    let mut host = Command::new(python);
    host.args(["-m", "harness2.native_terminal"])
        .args(args)
        .env("H2_NATIVE_CORE", executable);
    if args.iter().any(|arg| arg == "--help" || arg == "-h") {
        let status = host.status().context("Load Harness² command options")?;
        return Ok(ExitCode::from(status.code().unwrap_or(1) as u8));
    }
    terminal::run(host)?;
    Ok(ExitCode::SUCCESS)
}

fn core() -> Result<ExitCode> {
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    let hello = protocol::read(&mut input)?.context("Missing native protocol handshake")?;
    if hello["version"].as_u64() != Some(protocol::VERSION) {
        bail!("Unsupported native protocol version");
    }
    let turn = serde_json::from_value(hello["turn"].clone())?;
    let mut host = protocol::StdioHost {
        reader: input,
        writer: &mut output,
    };
    let result = agent::run(&mut host, turn)?;
    protocol::write(&mut output, &json!({"result": result}))?;
    Ok(ExitCode::SUCCESS)
}
