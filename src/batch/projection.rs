use crate::Output;
use anyhow::{Context, Result, ensure};
use serde_json::{Map, Value};

type Filter = Map<String, Value>;

pub(super) struct Projection<'a> {
    filter: Option<&'a Filter>,
    fields: Vec<&'a str>,
}

impl<'a> Projection<'a> {
    pub(super) fn new(filter: &'a Value, select: Option<&'a [String]>) -> Result<Self> {
        let fields: Vec<_> = select.into_iter().flatten().map(|s| s.trim()).collect();
        ensure!(
            select.is_none() || (!fields.is_empty() && fields.iter().all(|k| !k.is_empty())),
            "INVALID_ARGUMENT: invalid select"
        );
        let filter = match filter {
            Value::Null => None,
            Value::Object(o) if o.is_empty() => None,
            filter => Some(
                filter
                    .as_object()
                    .context("INVALID_ARGUMENT: expected where object")?,
            ),
        };
        if let Some(fields) = filter {
            for (k, c) in fields {
                ensure!(!k.trim().is_empty(), "INVALID_ARGUMENT: empty field");
                if let Some(ops) = c.as_object() {
                    ensure!(
                        !ops.is_empty()
                            && ops.iter().all(|(k, v)| match k.as_str() {
                                "exists" => v.is_boolean(),
                                "in" => v.is_array(),
                                "gt" | "gte" | "lt" | "lte" | "ne" | "contains" => true,
                                _ => false,
                            }),
                        "INVALID_ARGUMENT: invalid where operator"
                    );
                }
            }
        }
        Ok(Self { filter, fields })
    }

    // A predicate naming source columns applies before the fan-out cap.
    // Otherwise leave it for the output of each call.
    pub(super) fn source<'r>(&mut self, rows: &'r [Value], limit: usize) -> Vec<Option<&'r Value>> {
        let pre = self.filter.take_if(|fields| {
            fields.keys().all(|k| {
                let root = k.split_once('.').map_or(k.as_str(), |(root, _)| root);
                rows.iter()
                    .any(|r| r.get(k).is_some() || r.get(root).is_some())
            })
        });
        rows.iter()
            .filter(|r| pre.is_none_or(|f| r.is_object() && matches(r, f)))
            .take(limit + 1)
            .map(Some)
            .collect()
    }
}

fn field<'a>(row: &'a Value, k: &str) -> Option<&'a Value> {
    row.get(k)
        .or_else(|| k.split('.').try_fold(row, |v, p| v.get(p)))
}
fn matches(row: &Value, fields: &Filter) -> bool {
    fields.iter().all(|(k, cond)| {
        let found = field(row, k);
        let x = found.unwrap_or(&Value::Null);
        let Some(ops) = cond.as_object() else {
            return x == cond;
        };
        ops.iter().all(|(op, y)| match op.as_str() {
            "exists" => y == &Value::Bool(!x.is_null()),
            "ne" => found.is_none() || x != y,
            "in" => found.is_some() && y.as_array().is_some_and(|a| a.contains(x)),
            "contains" => match x {
                Value::String(s) => s.to_lowercase().contains(
                    &y.as_str()
                        .map(str::to_owned)
                        .unwrap_or_else(|| y.to_string())
                        .to_lowercase(),
                ),
                Value::Array(a) => a.contains(y),
                _ => false,
            },
            _ => {
                let cmp = if let (Some(a), Some(b)) = (x.as_i64(), y.as_i64()) {
                    Some(a.cmp(&b))
                } else if let (Some(a), Some(b)) = (x.as_f64(), y.as_f64()) {
                    a.partial_cmp(&b)
                } else {
                    x.as_str().zip(y.as_str()).map(|(a, b)| a.cmp(b))
                };
                cmp.is_some_and(|c| match op.as_str() {
                    "gt" => c.is_gt(),
                    "gte" => c.is_ge(),
                    "lt" => c.is_lt(),
                    "lte" => c.is_le(),
                    _ => false,
                })
            }
        })
    })
}
pub(crate) fn primary(v: &Value) -> Option<&'static str> {
    [
        "messages",
        "chats",
        "results",
        "drafts",
        "contacts",
        "aliases",
        "photos",
        "stories",
        "viewers",
        "rows",
        "items",
        "topics",
        "participants",
        "admins",
        "banned",
        "saved_dialogs",
        "saved_tags",
        "folders",
    ]
    .into_iter()
    .find(|k| v[*k].is_array())
}
pub(crate) fn project(row: &mut Value, fields: &[&str]) -> Result<()> {
    // Keep top-level selections (including entire SQL results) in place.
    // Flatten dotted paths before discarding their parent objects.
    let mut nested = Map::new();
    for &key in fields {
        if key.contains('.')
            && row.get(key).is_none()
            && let Some(v) = field(row, key)
        {
            nested.insert(key.to_owned(), v.clone());
        }
    }
    let object = row
        .as_object_mut()
        .context("INVALID_ARGUMENT: select requires object fields")?;
    object.retain(|key, value| {
        fields.contains(&key.as_str())
            || (key == "errors" && nonempty(value))
            || (key == "reply_to_peer_id" && fields.contains(&"reply_to"))
    });
    object.extend(nested);
    Ok(())
}

// A multi-chat page is a list of independent histories. Keep their boundaries
// even if a projection only asks for fields inside each message.
fn project_chat(chat: &mut Value, fields: &[&str]) -> Result<()> {
    const BOUNDS: &[&str] = &[
        "index",
        "account",
        "chat_id",
        "topic_id",
        "count",
        "next_after_id",
        "next_before_id",
        "truncated",
        "unread_state_unavailable",
        "unread_mark_fallback",
    ];
    let nested = fields.iter().any(|key| {
        !BOUNDS.contains(key)
            && !matches!(
                *key,
                "messages" | "chat_title" | "read_inbox_max_id" | "unread_mark"
            )
    });
    if nested {
        for row in chat["messages"].as_array_mut().unwrap() {
            project(row, fields)?;
        }
    }
    chat.as_object_mut().unwrap().retain(|key, _| {
        fields.contains(&key.as_str())
            || (nested && key == "messages")
            || BOUNDS.contains(&key.as_str())
    });
    Ok(())
}
pub(super) fn nonempty(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        Value::Bool(b) => *b,
        _ => true,
    }
}
impl Projection<'_> {
    pub(super) fn keeps(&self, row: &Value) -> bool {
        self.filter.is_none_or(|fields| matches(row, fields))
    }

    pub(super) fn apply(&self, out: &mut Output, each: bool) -> Result<()> {
        let Output { data, meta, images } = out;
        let fields = &self.fields;
        let key = primary(data);
        let wrapper = key.is_some() && fields.iter().all(|k| field(data, k).is_some());
        // SQL rows stay positional, even on an empty page. Column labels
        // may themselves contain query text, so never fall back to the wrapper.
        if key == Some("rows") && data["columns"].is_array() {
            ensure!(
                self.filter.is_none() && wrapper,
                "INVALID_ARGUMENT: filter or project positional rows in SQL"
            );
        }
        let list = if let Some(k) = key {
            data[k].as_array_mut()
        } else {
            data.as_array_mut()
        };
        if let Some(rows) = list {
            if self.filter.is_some() {
                ensure!(
                    rows.iter().all(Value::is_object),
                    "INVALID_ARGUMENT: where requires object rows"
                );
                let original = rows.len();
                rows.retain(|r| self.keeps(r));
                // A sheet still contains every tile even when its manifest is filtered.
                ensure!(
                    images.is_empty() || rows.len() == original,
                    "INVALID_ARGUMENT: where cannot filter an image sheet"
                );
            }
            if !wrapper && !fields.is_empty() {
                for row in rows {
                    if key == Some("chats") && row["messages"].is_array() {
                        project_chat(row, fields)?;
                    } else {
                        project(row, fields)?;
                    }
                }
            }
        } else {
            ensure!(
                self.filter.is_none(),
                "INVALID_ARGUMENT: where requires a list of objects"
            );
        }
        if !fields.is_empty() && (wrapper || (key.is_none() && !data.is_array())) {
            project(data, fields)?
        }
        if data.is_object() {
            for k in [
                "account_errors",
                "account_retry_after_sec",
                "skipped_accounts",
                "partial",
            ] {
                if nonempty(&meta[k]) {
                    data[k] = meta[k].clone()
                }
            }
            if nonempty(&meta["account_errors"]) && !meta["retry_after_sec"].is_null() {
                data["retry_after_sec"] = meta["retry_after_sec"].clone()
            }
            if each
                && data.get("account").is_none()
                && meta["account"].is_string()
                && (fields.is_empty() || primary(data).is_some())
            {
                data["account"] = meta["account"].clone()
            }
        }
        Ok(())
    }
}
