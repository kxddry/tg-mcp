use super::projection::Projection;
use crate::{
    Output,
    catalog::{History, Request},
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::BTreeMap;

pub(super) const INVALID: &str =
    "INVALID_ARGUMENT: dedup requires for_each with messages, one account, chat and around_id";

pub(super) struct Target {
    index: usize,
    around_id: i32,
    topic: Option<i32>,
    scheduled: bool,
}

impl Target {
    pub(super) fn resolve(request: &Request, index: usize) -> Result<Self> {
        let Request::Messages(args) = request else {
            anyhow::bail!(INVALID);
        };
        ensure!(
            args.chat.is_some()
                && args.account.as_deref() != Some("all")
                && args.chats.is_none()
                && args.after_map.is_none(),
            INVALID
        );
        Ok(Self {
            index,
            around_id: args.around_id.context(INVALID)?,
            topic: args.topic_id,
            scheduled: args.kind == Some(History::Scheduled),
        })
    }

    // Capture identities separately. A select that omits id still has to omit
    // it for later references, while the final hit map needs stable IDs.
    pub(super) fn capture(self, output: &Output, projection: &Projection<'_>) -> Result<Window> {
        let rows = output.data["messages"].as_array().context(INVALID)?;
        let topic = rows
            .iter()
            .find(|row| row["id"] == self.around_id)
            .and_then(|row| row["topic_id"].as_i64())
            .or(self.topic.map(i64::from));
        let mut scope = json!({
            "account":output.meta["account"],
            "chat_id":output.data["chat_id"]
        });
        if let Some(topic) = topic {
            scope["topic_id"] = json!(topic);
        }
        if self.scheduled {
            scope["kind"] = json!("scheduled");
        }
        let ids = rows
            .iter()
            .filter(|row| projection.keeps(row))
            .map(|row| row["id"].as_i64().context(INVALID))
            .collect::<Result<Vec<_>>>()?;
        Ok(Window {
            scope,
            index: self.index,
            around_id: self.around_id,
            ids,
        })
    }
}

pub(super) struct Window {
    scope: Value,
    index: usize,
    around_id: i32,
    ids: Vec<i64>,
}

#[derive(Default)]
struct Group {
    scope: Value,
    hits: Vec<Value>,
    messages: BTreeMap<i64, Value>,
}

// Only rewrite the public result after all $step references have resolved.
// An edit between reads must not replace the version seen by another hit.
pub(super) fn merge(result: &mut Value, windows: Vec<Window>) -> Result<()> {
    let rows = result.as_array_mut().context(INVALID)?;
    ensure!(rows.len() == windows.len(), INVALID);
    let mut groups = Vec::<Group>::new();
    for (mut row, window) in rows.drain(..).zip(windows) {
        let messages = row["messages"]
            .as_array_mut()
            .context("INVALID_ARGUMENT: dedup selection must retain messages")?;
        let ids = window.ids;
        ensure!(messages.len() == ids.len(), INVALID);
        for (id, msg) in ids.iter().zip(messages.iter_mut()) {
            msg["id"] = json!(id);
        }
        let group = groups.iter_mut().find(|group| {
            group.scope == window.scope
                && ids
                    .iter()
                    .zip(messages.iter())
                    .all(|(id, msg)| group.messages.get(id).is_none_or(|old| old == msg))
        });
        let group = if let Some(group) = group {
            group
        } else {
            groups.push(Group {
                scope: window.scope,
                ..Default::default()
            });
            groups.last_mut().unwrap()
        };
        group
            .hits
            .push(json!({"index":window.index,"around_id":window.around_id,"ids":ids}));
        group
            .messages
            .extend(ids.into_iter().zip(messages.drain(..)));
    }
    for mut group in groups {
        group.scope["hits"] = Value::Array(group.hits);
        group.scope["messages"] = Value::Array(group.messages.into_values().collect());
        rows.push(group.scope);
    }
    Ok(())
}
