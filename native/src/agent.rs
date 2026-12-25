use std::collections::{HashMap, HashSet};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::protocol::Host;

const MAX_CONTEXT_BYTES: usize = 256 * 1024;
const MAX_CONTEXT_MESSAGES: usize = 60;

type Group = Vec<Value>;

#[derive(Deserialize)]
pub struct Turn {
    pub prompt: Value,
    pub images: Vec<Value>,
    pub history: Vec<Group>,
    pub recovery: Vec<Group>,
    pub schemas: Vec<Value>,
    pub max_turns: Option<usize>,
    pub budget_bytes: usize,
}

#[derive(Deserialize)]
struct Policy {
    digest: String,
    limit: usize,
    plan_first: bool,
    initial: Vec<Value>,
}

#[derive(Deserialize)]
struct Inference {
    assistant: Option<Value>,
    error: Option<String>,
    steered: Option<String>,
}

#[derive(Deserialize)]
struct Receipt {
    name: String,
    ok: bool,
    exit_code: Option<i64>,
    max_retries: usize,
}

fn blocked(text: impl AsRef<str>, turns: usize) -> Value {
    json!({"status": "blocked", "text": text.as_ref(), "turns": turns})
}

fn append_steering(work: &mut Vec<Group>, steering: &Value) -> bool {
    if let Some(text) = steering.as_str().filter(|text| !text.is_empty()) {
        work.push(vec![json!({"role": "user", "content": text})]);
        true
    } else {
        false
    }
}

// Match the Python provider boundary's compact, ASCII-escaped JSON budget.
fn json_size(value: &(impl Serialize + ?Sized)) -> usize {
    serde_json::to_string(value)
        .expect("JSON message")
        .chars()
        .map(|character| match character as u32 {
            0..=126 => 1,
            127..=65_535 => 6,
            _ => 12,
        })
        .sum()
}

// Use the JSON transport's size. Keep assistant/tool exchanges together and
// allocate the most recent work before the earlier conversation.
fn recent<'a>(
    groups: &'a [Group],
    remaining_messages: &mut usize,
    remaining_bytes: &mut usize,
) -> &'a [Group] {
    let mut start = groups.len();
    for group in groups.iter().rev() {
        let size = json_size(group);
        if group.len() > *remaining_messages || size > *remaining_bytes {
            break;
        }
        *remaining_messages -= group.len();
        *remaining_bytes -= size;
        start -= 1;
    }
    &groups[start..]
}

fn context(
    initial: &[Value],
    prompt: &Value,
    history: &[Group],
    work: &[Group],
    mut limit: usize,
    budget_bytes: usize,
) -> Option<(Vec<Value>, usize)> {
    let base_size = json_size(initial) + json_size(prompt);
    let mut budget = budget_bytes.checked_sub(base_size)?;
    let recent_work = recent(work, &mut limit, &mut budget);
    if !work.is_empty() && recent_work.is_empty() {
        return None;
    }
    let old = recent(history, &mut limit, &mut budget);
    let mut messages = initial.to_vec();
    messages.extend(old.iter().flatten().cloned());
    let prompt_index = messages.len();
    messages.push(prompt.clone());
    messages.extend(recent_work.iter().flatten().cloned());
    (json_size(&messages) <= budget_bytes).then_some((messages, prompt_index))
}

fn summary(receipts: &[Receipt]) -> String {
    receipts
        .iter()
        .map(|receipt| {
            let status = receipt
                .exit_code
                .map_or_else(|| "no exit status".into(), |code| format!("exit {code}"));
            format!("{} ({status})", receipt.name)
        })
        .collect::<Vec<_>>()
        .join(", ")
}

fn event(host: &mut impl Host, payload: Value) -> Result<()> {
    host.request("event", payload)?;
    Ok(())
}

pub fn run(host: &mut impl Host, turn: Turn) -> Result<Value> {
    let mut work = turn.recovery;
    let mut previous_digest = None;
    let mut planned = false;
    let mut pending = Vec::new();
    let mut retries = HashMap::<String, usize>::new();
    let mut diagnostics = Value::Null;
    let mut prompt_with_images = turn.prompt.clone();
    if !turn.images.is_empty() {
        let mut parts = vec![json!({"type": "text", "text": turn.prompt["content"]})];
        parts.extend(turn.images);
        prompt_with_images["content"] = json!(parts);
    }

    let mut number = 0;
    loop {
        if turn.max_turns == Some(number) {
            return Ok(blocked(
                format!(
                    "Harness² reached the model response limit for this request ({number}/{number}). \
                     Tool rounds count even when context remains. Completion is unverified."
                ),
                number,
            ));
        }
        number += 1;
        let prepared = host.request(
            "prepare",
            json!({
                "turn": number, "planned": planned, "pending": summary(&pending),
                "diagnostics": diagnostics
            }),
        )?;
        if let Some(error) = prepared.get("error").and_then(Value::as_str) {
            return Ok(blocked(error, number - 1));
        }
        let policy: Policy = serde_json::from_value(prepared)?;
        if previous_digest
            .as_ref()
            .is_some_and(|digest| digest != &policy.digest)
        {
            event(host, json!({"type": "policy", "digest": policy.digest}))?;
        }
        previous_digest = Some(policy.digest);
        append_steering(&mut work, &host.request("steer", Value::Null)?);
        let Some((mut messages, prompt_index)) = context(
            &policy.initial,
            &turn.prompt,
            &turn.history,
            &work,
            policy.limit,
            turn.budget_bytes,
        ) else {
            return Ok(blocked("The current exchange exceeds the model context budget. Reduce the task or choose a larger context.", number - 1));
        };
        messages[prompt_index] = prompt_with_images.clone();

        let planning = policy.plan_first && !planned;
        let schemas = if planning { &[][..] } else { &turn.schemas };
        let reply: Inference = serde_json::from_value(host.request(
            "infer",
            json!({"messages": messages, "schemas": schemas, "turn": number}),
        )?)?;
        if let Some(error) = reply.error {
            return Ok(blocked(error, number));
        }
        if let Some(text) = reply.steered {
            work.push(vec![json!({"role": "user", "content": text})]);
            event(host, json!({"type": "steering"}))?;
            continue;
        }
        let assistant = reply
            .assistant
            .context("Host omitted the assistant response")?;
        let calls = assistant.get("tool_calls").and_then(Value::as_array);
        if planning {
            if calls.is_some() {
                return Ok(blocked(
                    "Inference model called tools during planning.",
                    number,
                ));
            }
            planned = true;
            event(
                host,
                json!({"type": "planning", "text": assistant["content"]}),
            )?;
            work.push(vec![assistant]);
            continue;
        }
        if let Some(calls) = calls {
            let dispatched = host.request("tools", json!(calls))?;
            let outputs = dispatched["outputs"]
                .as_array()
                .context("Missing tool outputs")?;
            if outputs.len() != calls.len() {
                anyhow::bail!("Tool batch returned the wrong number of outputs");
            }
            let mut exchange = vec![assistant];
            exchange.extend(outputs.iter().cloned());
            work.push(exchange);
            append_steering(&mut work, &dispatched["steered"]);
            let mut messages_left = MAX_CONTEXT_MESSAGES;
            let mut bytes_left = MAX_CONTEXT_BYTES;
            let trimmed = recent(&work, &mut messages_left, &mut bytes_left);
            let drop_count = work.len() - trimmed.len();
            work.drain(..drop_count);
            continue;
        }
        let feedback = host.request("before_finish", Value::Null)?;
        if append_steering(&mut work, &feedback) {
            continue;
        }

        let verified = host.request("verify", Value::Null)?;
        if let Some(error) = verified.get("error").and_then(Value::as_str) {
            return Ok(blocked(error, number));
        }
        diagnostics = verified["diagnostics"].clone();
        let receipts: Vec<Receipt> = serde_json::from_value(verified["receipts"].clone())?;
        let names = receipts
            .iter()
            .map(|receipt| &receipt.name)
            .collect::<HashSet<_>>();
        let mut missing = pending
            .iter()
            .filter(|receipt| !names.contains(&receipt.name))
            .map(|receipt| receipt.name.as_str())
            .collect::<Vec<_>>();
        if !missing.is_empty() {
            missing.sort_unstable();
            return Ok(blocked(
                format!(
                    "Required repair checks are missing: {}.",
                    missing.join(", ")
                ),
                number,
            ));
        }

        let correction = append_steering(&mut work, &host.request("steer", Value::Null)?);
        pending = receipts.into_iter().filter(|receipt| !receipt.ok).collect();
        if pending.is_empty() {
            if correction {
                continue;
            }
            return Ok(
                json!({"status": "completed", "text": assistant["content"], "turns": number}),
            );
        }
        if turn.max_turns == Some(number)
            || pending.iter().any(|receipt| {
                retries.get(&receipt.name).copied().unwrap_or(0) >= receipt.max_retries
            })
        {
            host.request(
                "rollback",
                json!(pending
                    .iter()
                    .map(|receipt| &receipt.name)
                    .collect::<Vec<_>>()),
            )?;
            return Ok(blocked(
                format!("Completion checks failed: {}.", summary(&pending)),
                number,
            ));
        }
        for receipt in &pending {
            *retries.entry(receipt.name.clone()).or_default() += 1;
        }
        event(
            host,
            json!({"type": "repair", "checks": pending.iter().map(|receipt| &receipt.name).collect::<Vec<_>>()}),
        )?;
        work.push(vec![assistant]);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn context_keeps_complete_exchanges_and_prioritizes_current_work() {
        let prompt = json!({"role":"user","content":"new task"});
        let history = vec![vec![json!({"role":"user","content":"old task"})]];
        let work = vec![vec![
            json!({"role":"assistant","tool_calls":[{"id":"call"}]}),
            json!({"role":"tool","tool_call_id":"call","content":"result"}),
        ]];
        assert!(context(&[], &prompt, &history, &work, 1, 4096).is_none());
        let kept = context(&[], &prompt, &history, &work, 2, 4096).unwrap().0;
        assert_eq!(kept, [prompt, work[0][0].clone(), work[0][1].clone()]);
    }
}
