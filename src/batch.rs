use crate::{
    App, Output,
    catalog::{Batch, DraftAction, MediaAction, Request, Step},
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::{collections::HashSet, time::Duration};
use tokio::time::{Instant, timeout_at};

mod budget;
pub(crate) mod projection;
mod refs;
#[cfg(test)]
mod tests;
mod windows;

use budget::{Budget, trim};
use projection::{Projection, nonempty};
use refs::Scope;

const MAX_STEPS: usize = 8;
const MAX_ITEMS: usize = 15;
const MAX_IMAGES: usize = 2;
const MAX_EXPANSION: usize = 4 * 1024 * 1024;
const MIN_BYTES: u32 = 4096;
const DEFAULT_BYTES: u32 = 96_000;
const MAX_BYTES: u32 = 200_000;
const RETURN_MARGIN: Duration = Duration::from_millis(250);
const NEXT: [&str; 3] = ["next_cursor", "next_before_id", "next_after_id"];

// Count completed targets independently of the rows they returned. In
// particular, an empty chat succeeds, while a skipped chat is still unknown.
pub(crate) fn summary(requested: usize, succeeded: usize, failed: usize, truncated: bool) -> Value {
    let skipped = requested - succeeded - failed;
    let status = match (succeeded, failed, skipped) {
        (_, 0, 0) if truncated => "truncated",
        (_, 0, 0) => "complete",
        (0, 0, _) => "skipped",
        (0, _, _) => "failed",
        _ => "partial",
    };
    json!({"status":status,"requested":requested,"succeeded":succeeded,
        "failed":failed,"skipped":skipped})
}

// Bound argument echoes before copying potentially large queries or maps.
pub(crate) fn can_echo_args(args: &impl serde::Serialize) -> bool {
    const MAX_ECHO_BYTES: usize = 8192;
    serde_json::to_writer(&mut Budget(MAX_ECHO_BYTES), args).is_ok()
}

// A template can supply an action but never a tool name or an argument key.
// Check literal actions up front and canonicalize resolved actions before
// parsing any other fields, even when continue_on_error is set.
fn read_action(tool: &str, action: &Value) -> Result<&'static str> {
    let name = action
        .as_str()
        .context("BATCH_TOOL_FORBIDDEN: invalid action")?
        .trim();
    let allowed: &[&str] = match tool {
        "draft" => &[DraftAction::List.as_str()],
        "media" => &[
            MediaAction::Info.as_str(),
            MediaAction::Sheet.as_str(),
            MediaAction::Transcribe.as_str(),
        ],
        _ => bail!("BATCH_TOOL_FORBIDDEN: ineligible tool"),
    };
    allowed
        .iter()
        .copied()
        .find(|a| a.eq_ignore_ascii_case(name))
        .context("BATCH_TOOL_FORBIDDEN: write action")
}

fn guard(tool: &str, args: &Value) -> Result<()> {
    let fields = args
        .as_object()
        .context("INVALID_ARGUMENT: expected args object")?;
    if crate::presentation::supports(tool) {
        ensure!(
            !fields
                .keys()
                .any(|key| crate::presentation::supported_field(tool, key)),
            "INVALID_ARGUMENT: put select on the batch step and omit direct-only output options from args"
        );
    }
    match tool {
        "sql" | "chats" | "messages" | "search" | "people" => (),
        "health" => ensure!(
            fields.is_empty(),
            "INVALID_ARGUMENT: batch health takes no arguments"
        ),
        "media" | "draft" => {
            ensure!(
                fields.keys().all(|k| match tool {
                    "draft" => matches!(k.as_str(), "chat" | "account" | "action"),
                    _ => matches!(
                        k.as_str(),
                        "chat"
                            | "msg_id"
                            | "action"
                            | "account"
                            | "msg_ids"
                            | "story_id"
                            | "story_ids"
                            | "profile_photo_index"
                            | "targets"
                            | "from_date"
                            | "to_date"
                            | "topic_id"
                            | "limit"
                            | "cursor"
                    ),
                }),
                "INVALID_ARGUMENT: unsupported batch argument"
            );
            if let Some(action) = fields.get("action")
                && !action.as_str().is_some_and(refs::is_template)
            {
                read_action(tool, action)?;
            }
        }
        _ => bail!("BATCH_TOOL_FORBIDDEN: ineligible tool"),
    }
    Ok(())
}

struct Prepared<'a> {
    step: &'a Step,
    tool: &'a str,
    projection: Projection<'a>,
}

fn preflight<'a>(app: &App, batch: &'a Batch) -> Result<Vec<Prepared<'a>>> {
    ensure!(
        (1..=MAX_STEPS).contains(&batch.steps.len()),
        "INVALID_ARGUMENT: expected 1-{MAX_STEPS} steps"
    );
    let mut ids = HashSet::new();
    let mut prepared = Vec::with_capacity(batch.steps.len());
    for step in &batch.steps {
        let id = step.id.as_str();
        ensure!(
            (1..=64).contains(&id.len())
                && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                && !matches!(id, "item" | "index"),
            "INVALID_ARGUMENT: invalid step id"
        );
        ensure!(ids.insert(id), "INVALID_ARGUMENT: duplicate id");
        let tool = if app.enabled(&step.tool) {
            &step.tool
        } else {
            step.tool
                .strip_prefix(&app.config.prefix)
                .unwrap_or(&step.tool)
        };
        ensure!(app.enabled(tool), "BATCH_TOOL_FORBIDDEN: tool disabled");
        guard(tool, step.args.as_ref().unwrap_or(&json!({})))?;
        ensure!(
            step.for_each
                .as_ref()
                .is_none_or(|s| refs::EXACT.is_match(s)),
            "INVALID_ARGUMENT: invalid for_each"
        );
        if step.dedup == Some(true) {
            ensure!(
                tool == "messages"
                    && step.for_each.is_some()
                    && step
                        .args
                        .as_ref()
                        .is_some_and(|args| !args["chat"].is_null()
                            && !args["around_id"].is_null()
                            && args["account"] != "all"
                            && args["chats"].is_null()
                            && args["after_map"].is_null()),
                windows::INVALID
            );
        }
        let projection = Projection::new(&step.filter, step.select.as_deref())?;
        prepared.push(Prepared {
            step,
            tool,
            projection,
        });
    }
    Ok(prepared)
}

fn rate_limited(detail: &Value) -> bool {
    matches!(detail["code"].as_str(), Some("RATE_LIMITED" | "FLOOD_WAIT"))
        || detail["retry_after_sec"].is_number()
}

fn collect(mut out: Output, meta: &mut Value, images: &mut Vec<Vec<u8>>) -> Value {
    let remaining = MAX_IMAGES - images.len();
    if out.images.len() > remaining {
        meta["images_truncated"] = json!(true);
        meta["truncated"] = json!(true);
    }
    images.extend(out.images.into_iter().take(remaining));
    if out.meta["truncated"] == true {
        meta["truncated"] = json!(true);
    }
    // Keep source counts even after a projection. Resume arguments belong
    // to direct calls only, since the batch byte budget can trim strings.
    if out.meta["summary"].is_object() {
        out.data["summary"] = out.meta["summary"].take();
    }
    // History records skipped targets in metadata. Media returns the last
    // failed target together with the items that preceded the rate limit.
    let limit = if nonempty(&out.meta["skipped_rate_limited"])
        || out.meta["stopped_reason"] == "rate_limited"
    {
        Some(&out.meta)
    } else {
        out.data["errors"]
            .as_array()
            .and_then(|errors| errors.last())
            .and_then(|last| last.get("error"))
            .filter(|e| rate_limited(e))
    };
    if let Some(detail) = limit {
        meta["stopped_reason"] = json!("rate_limited");
        if detail["retry_after_sec"].is_number() {
            meta["retry_after_sec"] = detail["retry_after_sec"].clone();
        }
    }
    out.data
}

// Keep pagination outside the projected data used by $step references.
// Hidden steps still report gaps and target failures without echoing args.
fn progress(out: &Output, step: &Step, i: usize) -> Option<Value> {
    let mut page = json!({});
    for key in NEXT.into_iter().chain([
        "next_index",
        "retry_page",
        "stopped_reason",
        "retry_after_sec",
    ]) {
        if !out.meta[key].is_null() {
            page[key] = out.meta[key].clone();
        }
    }
    if let Some(from) = out.meta["resume"]["from_index"].as_u64() {
        page["resume"] = json!({"from_index":from});
    }
    if out.meta["truncated"] == true && !nonempty(&page) {
        page["truncated"] = json!(true);
    }
    if step.emit == Some(false) {
        for key in [
            "summary",
            "account_errors",
            "account_retry_after_sec",
            "skipped_accounts",
            "partial",
        ] {
            if nonempty(&out.meta[key]) {
                page[key] = out.meta[key].clone();
            }
        }
        if nonempty(&out.data["errors"]) {
            page["errors"] = out.data["errors"].clone();
        }
        if let Some(chats) = out.data["chats"].as_array() {
            let bounds: Vec<_> = chats
                .iter()
                .filter(|chat| chat["truncated"] == true)
                .map(|chat| {
                    let mut bound = json!({});
                    for key in [
                        "index",
                        "account",
                        "chat_id",
                        "topic_id",
                        "next_after_id",
                        "next_before_id",
                    ] {
                        if let Some(v) = chat.get(key) {
                            bound[key] = v.clone();
                        }
                    }
                    bound
                })
                .collect();
            if !bounds.is_empty() {
                page["chats"] = Value::Array(bounds);
            }
        }
    }
    if !nonempty(&page) {
        return None;
    }
    page["step_id"] = json!(step.id);
    if step.for_each.is_some() {
        page["index"] = json!(i);
    }
    Some(page)
}

// A visible single call already has an unambiguous step key. Put its
// continuation alongside the list, as for individual chats in a multi-read.
fn attach_pages(env: &mut Value, pages: &mut Vec<Value>) {
    pages.retain_mut(|page| {
        let Some(result) = page["step_id"]
            .as_str()
            .and_then(|id| env.get_mut(id))
            .filter(|result| result.is_object() && page.get("index").is_none())
        else {
            return true;
        };
        let fields = page.as_object_mut().unwrap();
        for key in NEXT {
            if let Some(v) = fields.remove(key) {
                result[key] = v;
            }
        }
        fields.len() > 1
    });
}

pub(crate) async fn run(app: &App, args: &Batch) -> Result<Output> {
    let steps = preflight(app, args)?;
    let max = args
        .max_bytes
        .unwrap_or(DEFAULT_BYTES)
        .clamp(MIN_BYTES, MAX_BYTES) as usize;
    let budget = Duration::from_secs(app.config.number("TELEGRAM_TOOL_TIMEOUT_SECONDS", 55) as u64);
    let deadline = Instant::now() + budget - RETURN_MARGIN;
    let mut meta = json!({"steps_total":steps.len(),"truncated":false});
    let mut env = json!({});
    let mut errors = vec![];
    let mut images = vec![];
    let mut order = vec![];
    let mut windows = vec![];
    let mut pages = vec![];
    let mut image_steps = vec![];
    for Prepared {
        step,
        tool,
        mut projection,
    } in steps
    {
        let each = step.for_each.is_some();
        let hidden = step.emit == Some(false);
        let mut hits = vec![];
        let base = Scope {
            results: &env,
            item: None,
            index: Value::Null,
        };
        let mut items = vec![None];
        if let Some(source) = &step.for_each {
            let src = base
                .lookup(&source[1..])?
                    .context("BATCH_REF_ERROR: missing list. Reference search via $step.results, history via $step.messages or SQL via $step.rows")?;
            let rows = if src.is_null() {
                &[][..]
            } else {
                src.as_array()
                    .context("INVALID_ARGUMENT: source must be a list")?
                    .as_slice()
            };
            let limit = step
                .limit
                .unwrap_or(MAX_ITEMS as i64)
                .clamp(1, MAX_ITEMS as i64) as usize;
            items = projection.source(rows, limit);
            if items.len() > limit {
                items.pop();
                meta["truncated"] = json!(true);
            }
        }
        let mut results = vec![];
        for (i, item) in items.into_iter().enumerate() {
            let mut input = step.args.clone().unwrap_or_else(|| json!({}));
            Scope {
                results: &env,
                item,
                index: json!(i),
            }
            .resolve(&mut input, &mut Budget(MAX_EXPANSION))?;
            if matches!(tool, "media" | "draft")
                && let Some(action) = input.get_mut("action")
            {
                *action = Value::String(read_action(tool, action)?.to_owned());
            }
            let call = async {
                let request = Request::parse(tool, input)?;
                let target = (step.dedup == Some(true))
                    .then(|| windows::Target::resolve(&request, i))
                    .transpose()?;
                let mut out = app.execute(request).await?;
                let window = target
                    .filter(|_| !hidden)
                    .map(|target| target.capture(&out, &projection))
                    .transpose()?;
                projection.apply(&mut out, each)?;
                if let Some(window) = window {
                    ensure!(
                        out.data["messages"].is_array(),
                        "INVALID_ARGUMENT: dedup selection must retain messages"
                    );
                    hits.push(window);
                }
                Ok::<_, anyhow::Error>(out)
            };
            let Ok(result) = timeout_at(deadline, call).await else {
                ensure!(
                    !order.is_empty() || !results.is_empty(),
                    "TIMEOUT: no batch step finished before the deadline"
                );
                meta["stopped_reason"] = json!("timeout_budget");
                break;
            };
            match result {
                Err(e) => {
                    let failure = crate::failure(&e);
                    let detail = &failure["error"];
                    let code = detail["code"].as_str().unwrap_or("SUBTOOL_ERROR");
                    let message = detail["message"].as_str().unwrap_or("Subtool failed");
                    let mut err = json!({"step_id":step.id,"code":code,"message":message.trim()});
                    if each {
                        err["index"] = json!(i)
                    }
                    if rate_limited(detail) {
                        if !each && order.is_empty() {
                            return Err(e);
                        }
                        meta["stopped_reason"] = json!("rate_limited");
                        if detail["retry_after_sec"].is_number() {
                            meta["retry_after_sec"] = detail["retry_after_sec"].clone();
                            err["retry_after_sec"] = detail["retry_after_sec"].clone();
                        }
                        errors.push(err);
                        break;
                    }
                    if !step.continue_on_error.unwrap_or(each)
                        || matches!(
                            code,
                            "BATCH_TOOL_FORBIDDEN" | "SQL_DISABLED_WITH_CHAT_ALLOWLIST"
                        )
                    {
                        return Err(e);
                    }
                    errors.push(err)
                }
                Ok(mut out) => {
                    pages.extend(progress(&out, step, i));
                    if hidden {
                        out.images.clear();
                    } else if !out.images.is_empty() && images.len() < MAX_IMAGES {
                        image_steps.push(step.id.as_str());
                    }
                    results.push(collect(out, &mut meta, &mut images));
                    if !meta["stopped_reason"].is_null() {
                        break;
                    }
                }
            }
        }
        let stop = !meta["stopped_reason"].is_null();
        if stop {
            meta["truncated"] = json!(true)
        }
        if !stop || each || !results.is_empty() {
            env[&step.id] = if each {
                Value::Array(results)
            } else {
                results.pop().unwrap_or_default()
            };
            order.push(step.id.as_str());
            if !hits.is_empty() {
                windows.push((&step.id, hits));
            }
        }
        if stop {
            break;
        }
    }
    meta["steps_completed"] = json!(order.len());
    for step in &args.steps {
        if step.emit == Some(false) {
            env.as_object_mut().unwrap().remove(&step.id);
        }
    }
    order.retain(|id| env.get(*id).is_some());
    for (id, hits) in windows {
        windows::merge(&mut env[id], hits)?;
    }
    attach_pages(&mut env, &mut pages);
    meta["returned"] = json!(order.len());
    if !images.is_empty() {
        meta["images_returned"] = json!(images.len())
    }
    let mut data = json!({});
    data["results"] = env;
    data["errors"] = Value::Array(errors);
    if !pages.is_empty() {
        data["progress"] = Value::Array(pages);
    }
    crate::presentation::batch(&mut data, args, &app.config);
    trim(&mut data, &order, &mut meta, max)?;
    if image_steps.iter().any(|id| {
        meta["trimmed_steps"]
            .as_array()
            .is_some_and(|steps| steps.iter().any(|step| step == *id))
    }) {
        // Never attach a contact sheet with a partial or missing manifest.
        images.clear();
        meta["images_returned"] = json!(0);
        meta["images_truncated"] = json!(true);
    }
    meta["returned"] = json!(data["results"].as_object().unwrap().len());
    Ok(Output { data, meta, images })
}
