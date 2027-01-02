use super::projection::primary;
use anyhow::{Result, bail};
use serde_json::{Value, json};
use std::io::{self, Write};

// Count compact JSON bytes, stopping before a large intermediate result is
// copied into a reference or serialized into a second, unbounded buffer.
pub(super) struct Budget(pub(super) usize);

impl Write for Budget {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.0 = self
            .0
            .checked_sub(buf.len())
            .ok_or(io::ErrorKind::WriteZero)?;
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Budget {
    pub(super) fn fits(&mut self, value: &Value) -> bool {
        value.as_str().is_none_or(|s| s.len() <= self.0)
            && serde_json::to_writer(self, value).is_ok()
    }
}

// Space for the enclosing response and timing metadata added by App::call.
const RESERVE: usize = 256;

fn fits(data: &Value, meta: &Value, max: usize) -> bool {
    let mut budget = Budget(max.saturating_sub(RESERVE));
    budget.fits(meta) && budget.fits(data)
}

fn shorten(v: &mut Value, limit: usize) {
    match v {
        Value::Array(a) => a.iter_mut().for_each(|v| shorten(v, limit)),
        Value::Object(o) => {
            if o.get("text")
                .and_then(Value::as_str)
                .is_some_and(|s| s.len() > limit)
            {
                o.remove("code");
                o.remove("custom_emojis");
                o.insert("text_truncated".into(), json!(true));
            }
            if o.get("transcript")
                .and_then(Value::as_str)
                .is_some_and(|s| s.len() > limit)
            {
                o.insert("transcript_truncated".into(), json!(true));
            }
            for (key, value) in o {
                if (value.is_array() && !matches!(key.as_str(), "columns" | "rows"))
                    || value.is_object()
                    || matches!(
                        key.as_str(),
                        "text" | "transcript" | "reply_quote" | "message"
                    )
                {
                    shorten(value, limit);
                }
            }
        }
        Value::String(s) if s.len() > limit => {
            s.truncate(s.floor_char_boundary(limit));
            s.push_str("…[truncated]");
        }
        _ => (),
    }
}

fn diagnostic(key: &str, value: &Value) -> bool {
    matches!(
        key,
        "summary"
            | "errors"
            | "account_errors"
            | "account_retry_after_sec"
            | "skipped_accounts"
            | "partial"
            | "retry_after_sec"
    ) && super::projection::nonempty(value)
}

fn has_diagnostics(v: &Value) -> bool {
    v.as_object()
        .is_some_and(|o| o.iter().any(|(key, value)| diagnostic(key, value)))
}

fn keep_diagnostics(v: &mut Value) -> bool {
    if let Some(items) = v.as_array_mut() {
        let mut keep = false;
        for item in items {
            if keep_diagnostics(item) {
                keep = true;
            } else {
                *item = json!({});
            }
        }
        return keep;
    }
    if !has_diagnostics(v) {
        return false;
    }
    v.as_object_mut()
        .unwrap()
        .retain(|k, v| k == "account" || diagnostic(k, v));
    true
}

fn shrink(value: &mut Value) -> bool {
    // Loop results are positional. Never drop a failed target or shift an
    // earlier result past it to make room.
    if let Some(iterations) = value.as_array_mut() {
        if iterations.last_mut().is_some_and(shrink) {
            return true;
        }
        if iterations.len() > 1 && !iterations.last().is_some_and(has_diagnostics) {
            iterations.pop();
            return true;
        }
        return iterations.iter_mut().rev().any(shrink);
    }
    let Some(key) = primary(value) else {
        return false;
    };
    let center = value["hits"][0]["around_id"].as_i64();
    let rows = value[key].as_array_mut().unwrap();
    if key == "chats" && rows.iter().any(|chat| chat["messages"].is_array()) {
        return rows.iter_mut().rev().any(shrink);
    }
    if rows.len() <= 1 {
        return false;
    }
    let keep = rows.len() - 1.max(rows.len() / 4);
    if let Some(center) = center {
        // Keep the first anchor in view even when it is near the end. IDs
        // inside hit maps always point at rows that actually survived.
        let pos = rows
            .iter()
            .position(|row| row["id"] == center)
            .unwrap_or_default();
        let start = pos.saturating_sub(keep / 2).min(rows.len() - keep);
        rows.truncate(start + keep);
        rows.drain(..start);
        let ids: std::collections::HashSet<_> =
            rows.iter().filter_map(|row| row["id"].as_i64()).collect();
        for hit in value["hits"].as_array_mut().unwrap() {
            let refs = hit["ids"].as_array_mut().unwrap();
            let old = refs.len();
            refs.retain(|id| id.as_i64().is_some_and(|id| ids.contains(&id)));
            if refs.len() != old {
                hit["truncated"] = json!(true);
            }
        }
    } else {
        rows.truncate(keep);
        if key == "messages" && value.get("index").is_some() {
            // A multi-chat page stores its continuation on the chat itself.
            invalidate(value);
        }
    }
    true
}

fn invalidate(page: &mut Value) {
    let fields = page.as_object_mut().unwrap();
    for key in super::NEXT {
        fields.remove(key);
    }
    page["trimmed"] = json!(true);
    page["truncated"] = json!(true);
}

pub(super) fn trim(data: &mut Value, order: &[&str], meta: &mut Value, max: usize) -> Result<()> {
    if fits(data, meta, max) {
        return Ok(());
    }
    meta["truncated"] = json!(true);
    meta["trimmed_for_max_bytes"] = json!(true);
    meta["trimmed_steps"] = json!([]);
    // Most pipelines culminate in the last step. Spend the budget there
    // before keeping intermediate data that has already served its purpose.
    for &id in order {
        if fits(data, meta, max) {
            return Ok(());
        }
        if !super::projection::nonempty(&data["results"][id]) {
            continue;
        }
        meta["trimmed_steps"]
            .as_array_mut()
            .unwrap()
            .push(json!(id));
        if super::NEXT
            .iter()
            .any(|key| data["results"][id].get(key).is_some())
        {
            invalidate(&mut data["results"][id]);
        }
        if let Some(pages) = data.get_mut("progress").and_then(Value::as_array_mut) {
            for page in pages.iter_mut().filter(|page| page["step_id"] == id) {
                invalidate(page);
            }
        }
        while shrink(&mut data["results"][id]) {
            if fits(data, meta, max) {
                return Ok(());
            }
        }
        for limit in [512, 160, 48] {
            shorten(&mut data["results"][id], limit);
            if fits(data, meta, max) {
                return Ok(());
            }
        }
        if !keep_diagnostics(&mut data["results"][id]) {
            data["results"].as_object_mut().unwrap().remove(id);
        }
    }
    // A pathological number of individual failures can exceed the whole
    // envelope. Report any lost diagnostics explicitly and retain rate state.
    if !fits(data, meta, max) {
        shorten(data, 48);
    }
    while !fits(data, meta, max) {
        if data
            .get_mut("progress")
            .and_then(Value::as_array_mut)
            .and_then(Vec::pop)
            .is_some()
        {
            meta["omitted_progress"] = json!(meta["omitted_progress"].as_u64().unwrap_or(0) + 1);
        } else if data
            .get_mut("errors")
            .and_then(Value::as_array_mut)
            .and_then(Vec::pop)
            .is_some()
        {
            meta["omitted_errors"] = json!(meta["omitted_errors"].as_u64().unwrap_or(0) + 1);
        } else if let Some(&id) = order.iter().find(|id| data["results"].get(**id).is_some()) {
            data["results"].as_object_mut().unwrap().remove(id);
            meta["omitted_diagnostics"] = json!(true);
        } else {
            bail!("BATCH_LIMIT: response too large")
        }
    }
    Ok(())
}
