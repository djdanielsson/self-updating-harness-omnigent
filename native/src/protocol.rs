use anyhow::{bail, Context, Result};
use serde_json::{json, Value};
use std::io::{BufRead, Write};

pub const VERSION: u64 = 1;
const MAX_FRAME: usize = 16 * 1024 * 1024;

pub fn read(reader: &mut impl BufRead) -> Result<Option<Value>> {
    let mut bytes = Vec::new();
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            if bytes.is_empty() {
                return Ok(None);
            }
            bail!("Incomplete protocol frame");
        }
        let end = available.iter().position(|byte| *byte == b'\n');
        let count = end.map_or(available.len(), |offset| offset + 1);
        if bytes.len() + count > MAX_FRAME {
            bail!("Protocol frame exceeds the size limit");
        }
        bytes.extend_from_slice(&available[..count]);
        reader.consume(count);
        if end.is_some() {
            return serde_json::from_slice(&bytes)
                .context("Invalid protocol frame")
                .map(Some);
        }
    }
}

pub fn write(writer: &mut impl Write, frame: &Value) -> Result<()> {
    let bytes = serde_json::to_vec(frame)?;
    if bytes.len() >= MAX_FRAME {
        bail!("Protocol frame exceeds the size limit");
    }
    writer.write_all(&bytes)?;
    writer.write_all(b"\n")?;
    writer.flush()?;
    Ok(())
}

pub trait Host {
    fn request(&mut self, method: &str, params: Value) -> Result<Value>;
}

pub struct StdioHost<R, W> {
    pub reader: R,
    pub writer: W,
}

impl<R: BufRead, W: Write> Host for StdioHost<R, W> {
    fn request(&mut self, method: &str, params: Value) -> Result<Value> {
        write(
            &mut self.writer,
            &json!({"method": method, "params": params}),
        )?;
        let reply = read(&mut self.reader)?.context("Host disconnected during turn")?;
        reply
            .get("value")
            .cloned()
            .context("Host rejected the request")
    }
}
