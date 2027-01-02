//! Output selection is applied after authorization, history snapshots, cursor
//! construction and batch references. Only the final JSON seen by the client changes.
use crate::{
    Config, Output,
    batch::projection::{primary, project},
    catalog::{Batch, BatchFormat, Format, History, MediaAction, Request, View},
};
use anyhow::{Context, Result, ensure};
use regex::Regex;
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

mod compact;
mod rows;
#[cfg(test)]
mod tests;

const BRIEF_CHARS: u32 = 180;
const MAX_PREVIEW: u32 = 4096;
const MAX_FIELDS: usize = 128;
const MAX_PATH_BYTES: usize = 256;

#[derive(Default, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Options {
    format: Option<Format>,
    #[schemars(length(min = 1, max = MAX_FIELDS))]
    select: Option<Vec<String>>,
    view: Option<View>,
    #[schemars(range(min = 1, max = MAX_PREVIEW))]
    preview_chars: Option<u32>,
    checkpoint: Option<bool>,
}

pub(crate) fn supports(tool: &str) -> bool {
    matches!(
        tool,
        "messages" | "search" | "chats" | "people" | "media" | "wait"
    )
}

pub(crate) fn supported_field(tool: &str, key: &str) -> bool {
    match key {
        "view" | "preview_chars" => matches!(tool, "messages" | "search" | "chats"),
        "checkpoint" => tool == "messages",
        "format" | "select" => true,
        _ => false,
    }
}

pub(crate) struct Plan {
    options: Options,
    query: Option<Regex>,
}

impl Options {
    // Separate direct-call options from the typed request. Batch step args
    // are parsed without these options, so references keep their original types.
    pub(crate) fn take(tool: &str, args: &mut Value) -> Result<Self> {
        if !supports(tool) {
            return Ok(Self::default());
        }
        let fields = args
            .as_object_mut()
            .context("INVALID_ARGUMENT: expected an object")?;
        let mut options = serde_json::Map::new();
        for key in ["format", "select", "view", "preview_chars", "checkpoint"] {
            if supported_field(tool, key)
                && let Some(v) = fields.remove(key)
            {
                options.insert(key.into(), v);
            }
        }
        serde_json::from_value(Value::Object(options))
            .map_err(|_| anyhow::anyhow!("INVALID_ARGUMENT: invalid output options"))
    }

    pub(crate) fn prepare(mut self, request: &mut Request) -> Result<Plan> {
        if let Some(fields) = self.select.as_mut() {
            ensure!(self.view.is_none(), "INVALID_ARGUMENT: use select or view");
            for field in fields.iter_mut() {
                *field = field.trim().into();
            }
            ensure!(
                (1..=MAX_FIELDS).contains(&fields.len())
                    && fields
                        .iter()
                        .all(|s| !s.is_empty() && s.len() <= MAX_PATH_BYTES),
                "INVALID_ARGUMENT: select requires 1..{MAX_FIELDS} nonempty paths up to {MAX_PATH_BYTES} bytes each"
            );
        }
        if self.view == Some(View::Brief) {
            self.preview_chars.get_or_insert(BRIEF_CHARS);
        }
        ensure!(
            self.preview_chars
                .is_none_or(|n| (1..=MAX_PREVIEW).contains(&n)),
            "INVALID_ARGUMENT: preview_chars must be 1..{MAX_PREVIEW}"
        );
        let needle = match request {
            Request::Health(a) => {
                if a.format == Some(BatchFormat::Full) || a.check_updates == Some(true) {
                    self.format = Some(Format::Full);
                }
                None
            }
            Request::Messages(a) => {
                a.save_position = self.checkpoint == Some(true);
                a.skip_transcripts = matches!(self.view, Some(View::Ids | View::Files))
                    || self.select.as_ref().is_some_and(|fields| {
                        !fields
                            .iter()
                            .any(|key| key.starts_with("transcri") || key == "retry_in_sec")
                    });
                if self.checkpoint == Some(true) {
                    ensure!(
                        a.account.as_deref() != Some("all")
                            && a.kind.unwrap_or(History::Normal) == History::Normal
                            && a.around_id.is_none()
                            && a.ids.is_none()
                            && a.comments_of.is_none()
                            && a.saved_tag.is_none()
                            && a.saved_peer.is_none()
                            && a.before_id.is_none()
                            && a.to_date.is_none()
                            && a.reverse != Some(false)
                            && a.unread_only != Some(true)
                            && a.query.is_none()
                            && a.from_user.is_none(),
                        "INVALID_ARGUMENT: checkpoint requires a normal, unfiltered history without an upper bound"
                    );
                }
                a.query.as_deref()
            }
            Request::Search(a) => Some(a.query.as_str()),
            Request::Chats(a) => {
                ensure!(
                    !matches!(self.view, Some(View::Conversation | View::Files)),
                    "INVALID_ARGUMENT: chats supports ids or brief"
                );
                if self.preview_chars.is_some() {
                    a.include_last_message.get_or_insert(true);
                }
                None
            }
            Request::Media(a) => {
                ensure!(
                    a.action != Some(MediaAction::Download) || self.select.is_none(),
                    "INVALID_ARGUMENT: download returns a file receipt"
                );
                if a.focused()
                    && self.format != Some(Format::Full)
                    && !self
                        .select
                        .as_ref()
                        .is_some_and(|s| s.iter().any(|k| k == "segments"))
                {
                    a.include_segments.get_or_insert(false);
                }
                None
            }
            _ => None,
        };
        let query = if self.preview_chars.is_some() {
            needle
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| {
                    regex::RegexBuilder::new(&regex::escape(s))
                        .case_insensitive(true)
                        .build()
                        .context("INVALID_ARGUMENT: preview query too long")
                })
                .transpose()?
        } else {
            None
        };
        Ok(Plan {
            options: self,
            query,
        })
    }
}

impl Plan {
    pub(crate) fn apply(&self, tool: &str, out: &mut Output) -> Result<()> {
        let o = &self.options;
        if tool == "health" && o.format != Some(Format::Full) {
            compact::health(&mut out.data);
        }
        if !supports(tool) {
            return Ok(());
        }
        if let Some(resume) = out.meta.get_mut("resume")
            && let Some(args) = resume.get_mut("args").and_then(Value::as_object_mut)
        {
            let Value::Object(options) = json!(o) else {
                unreachable!()
            };
            args.extend(options.into_iter().filter(|(_, v)| !v.is_null()));
            if !crate::batch::can_echo_args(args) {
                resume.as_object_mut().unwrap().remove("args");
                resume["args_omitted"] = json!("size");
            }
        }
        if tool == "messages" && out.data["chats"].is_array() {
            for chat in out.data["chats"].as_array_mut().unwrap() {
                self.group(tool, chat)?;
            }
        } else {
            self.group(tool, &mut out.data)?;
        }
        Ok(())
    }

    fn group(&self, tool: &str, data: &mut Value) -> Result<()> {
        let o = &self.options;
        let key = match tool {
            "wait" => Some("events"),
            "chats" if data.get("id").is_some() => None,
            "media" if data["items"].is_array() => Some("items"),
            "media" => None,
            _ => primary(data),
        };
        if let Some(max) = o.preview_chars {
            if let Some(list) = key
                .and_then(|k| data.get_mut(k))
                .and_then(Value::as_array_mut)
            {
                for row in list {
                    self.preview(row, max as usize);
                }
            } else {
                self.preview(data, max as usize);
            }
        }
        if let Some(fields) = &o.select {
            let names = fields.iter().map(String::as_str).collect::<Vec<_>>();
            let scoped = data["chat_id"].is_number();
            if let Some(list) = key
                .and_then(|k| data.get_mut(k))
                .and_then(Value::as_array_mut)
            {
                for row in list {
                    if row.is_object() {
                        select(row, &names, scoped)?;
                    }
                }
            } else if key.is_none() {
                select(data, &names, false)?;
            }
        } else {
            if o.format != Some(Format::Full) || o.view.is_some() {
                compact::apply(tool, data, true);
            }
            if let Some(view) = o.view {
                if let Some(list) = key
                    .and_then(|k| data.get_mut(k))
                    .and_then(Value::as_array_mut)
                {
                    for row in list {
                        compact::view(row, view, tool);
                    }
                } else if key.is_none() {
                    compact::view(data, view, tool);
                }
            }
        }
        if o.format == Some(Format::Rows)
            && let Some(key) = key
        {
            rows::pack(data, key, o.select.as_deref());
        }
        Ok(())
    }

    fn preview(&self, row: &mut Value, max: usize) {
        if let Some(last) = row.get_mut("last_message") {
            self.preview(last, max);
        }
        for key in ["text", "transcript"] {
            let Some(text) = row[key].as_str() else {
                continue;
            };
            if text.chars().nth(max).is_none() {
                continue;
            }
            let hit = self.query.as_ref().and_then(|q| q.find(text));
            let (lo, hi) = hit.map_or((0, 0), |m| (m.start(), m.end()));
            let remaining = max.saturating_sub(text[lo..hi].chars().count());
            let start = text[..lo]
                .char_indices()
                .rev()
                .nth(remaining / 2)
                .map_or(0, |(i, c)| i + c.len_utf8());
            let end = text[start..]
                .char_indices()
                .nth(max)
                .map_or(text.len(), |(i, _)| start + i);
            row[key] = json!(&text[start..end]);
            row[format!("{key}_truncated")] = json!(true);
            if let Some(fields) = row.as_object_mut()
                && key == "text"
            {
                fields.remove("code");
                fields.remove("custom_emojis");
            }
        }
    }
}

fn select(row: &mut Value, names: &[&str], scoped: bool) -> Result<()> {
    // Keep source, delivery state and diagnostics even for narrow projections.
    let mut keys = names.to_vec();
    if !scoped {
        keys.push("chat_id");
    }
    if !row["topic_id"].is_null() {
        keys.push("topic_id");
    }
    if names.iter().any(|k| k.starts_with("last_message.")) {
        keys.extend([
            "last_message.text_truncated",
            "last_message.transcript_truncated",
        ]);
    }
    keys.extend([
        "account",
        "msg_id",
        "peer_id",
        "story_id",
        "profile_photo_index",
        "kind",
        "index",
        "seq",
        "scheduled_id",
        "delivery_state",
        "text_truncated",
        "transcript_truncated",
        "transcript_error",
        "transcript_skipped",
        "retry_in_sec",
        "error",
        "partial",
        "reply_to_peer_id",
        "segments_complete",
        "transcribe_error",
        "transcribe_skipped",
        "video_frames_skipped",
        "unread_unverified",
        "retry_after_sec",
        "from_scheduled",
        "tile",
    ]);
    project(row, &keys)
}

pub(crate) fn batch(data: &mut Value, args: &Batch, cfg: &Config) {
    if args.format == Some(BatchFormat::Full) {
        return;
    }
    for step in &args.steps {
        if step.select.is_some() {
            continue;
        }
        let Some(result) = data["results"].get_mut(&step.id) else {
            continue;
        };
        let tool = if cfg.tools.contains(&step.tool) {
            &step.tool
        } else {
            step.tool.strip_prefix(&cfg.prefix).unwrap_or(&step.tool)
        };
        if let Some(list) = result.as_array_mut() {
            for entry in list {
                compact::apply(tool, entry, false);
            }
        } else {
            compact::apply(tool, result, false);
        }
    }
}
