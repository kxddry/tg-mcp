use serde_json::{Value, json};
use std::collections::BTreeSet;

// Compact repeated metadata only when it is constant within one response.
// In particular an account-scoped display name must not hide another identity.
fn authors(records: &mut [Value]) -> Option<Value> {
    let mut senders = json!({});
    if records.iter().any(|r| r.get("account").is_some()) {
        return None;
    }
    for r in records.iter() {
        let id = r["sender_id"].as_i64()?.to_string();
        let card: serde_json::Map<_, _> = ["sender", "sender_username"]
            .into_iter()
            .filter_map(|k| r.get(k).map(|v| (k.into(), v.clone())))
            .collect();
        if card.is_empty() {
            return None;
        }
        let entry = senders.as_object_mut()?.entry(id).or_insert(Value::Null);
        if entry.is_null() {
            *entry = Value::Object(card);
        } else if entry.as_object() != Some(&card) {
            return None;
        }
    }
    if senders.as_object()?.len() * 2 > records.len() {
        return None;
    }
    for row in records {
        let obj = row.as_object_mut()?;
        obj.remove("sender");
        obj.remove("sender_username");
    }
    Some(senders)
}

fn common_day(records: &mut [Value]) -> Option<String> {
    let day = records.first()?["date_utc"].as_str()?.get(..10)?.to_owned();
    for row in records.iter() {
        let iso = row["date_utc"].as_str()?;
        if iso.len() != 20
            || iso.get(..10) != Some(day.as_str())
            || !iso.ends_with('Z')
            || iso.as_bytes()[10] != b'T'
            || !iso.is_ascii()
            || row.get("time").is_some()
        {
            return None;
        }
    }
    for row in records {
        let date = row.as_object_mut()?.remove("date_utc")?;
        row["time"] = json!(&date.as_str()?[11..19]);
    }
    Some(day)
}

pub(super) fn pack(data: &mut Value, key: &str, select: Option<&[String]>) {
    let Some(input) = data.get(key).and_then(Value::as_array) else {
        return;
    };
    if input.iter().any(|r| !r.is_object()) {
        return;
    }
    let mut list = data.as_object_mut().unwrap().remove(key).unwrap();
    let records = list.as_array_mut().unwrap();
    if select.is_none() && records.len() > 1 {
        if key == "messages"
            && let Some(senders) = authors(records)
        {
            data["senders"] = senders;
        }
        if let Some(day) = common_day(records) {
            data["day_utc"] = json!(day);
        }
        if key == "events" {
            let mut common = json!({});
            for field in [
                "account",
                "kind",
                "chat_id",
                "chat_type",
                "chat_title",
                "chat_username",
                "sender_id",
                "sender_name",
                "sender_username",
                "sender_bot",
                "out",
                "service",
                "addressed",
            ] {
                if let Some(value) = records[0].get(field)
                    && records.iter().all(|r| r.get(field) == Some(value))
                {
                    common[field] = value.clone();
                    for r in records.iter_mut() {
                        r.as_object_mut().unwrap().remove(field);
                    }
                }
            }
            if !common.as_object().unwrap().is_empty() {
                data["common"] = common;
            }
        }
    }
    let mut names: BTreeSet<_> = records
        .iter()
        .flat_map(|r| r.as_object().unwrap().keys().cloned())
        .collect();
    let mut columns = Vec::new();
    if let Some(fields) = select {
        for key in fields {
            if !columns.contains(key) {
                columns.push(key.clone());
            }
            names.remove(key);
        }
    }
    for key in [
        "index",
        "account",
        "chat_id",
        "topic_id",
        "seq",
        "id",
        "msg_id",
        "date_utc",
        "time",
        "sender_id",
        "sender",
        "out",
        "reply_to",
        "text",
        "transcript",
        "media",
    ] {
        if names.remove(key) {
            columns.push(key.to_owned());
        }
    }
    columns.extend(names);
    for record in records {
        let obj = record.as_object_mut().unwrap();
        *record = Value::Array(
            columns
                .iter()
                .map(|k| obj.remove(k).unwrap_or_default())
                .collect(),
        );
    }
    data["columns"] = json!(columns);
    data["rows"] = list;
}
