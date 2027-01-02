use crate::{batch::projection::primary, catalog::View};
use serde_json::{Value, json};

pub(super) fn health(data: &mut Value) {
    if let Some(fields) = data.as_object_mut() {
        for key in ["video_cache", "syncer"] {
            fields.remove(key);
        }
        if fields.get("prefix").and_then(Value::as_str) == Some("") {
            fields.remove("prefix");
        }
        if let Some(speech) = fields.get_mut("speech").and_then(Value::as_object_mut) {
            speech.retain(|_, v| !v.is_null());
        }
        if let Some(accounts) = fields.get_mut("accounts").and_then(Value::as_array_mut) {
            for entry in accounts {
                if entry["error"].is_null() {
                    entry.as_object_mut().unwrap().remove("error");
                }
            }
        }
    }
}

fn attachment(value: &mut Value) {
    if let Some(m) = value.as_object_mut() {
        for (alias, canonical) in [
            ("kind", "type"),
            ("size", "file_size"),
            ("mime", "mime_type"),
        ] {
            if m.contains_key(canonical) && m.get(alias) == m.get(canonical) {
                m.remove(alias);
            }
        }
    }
}

// Code text is usually an exact slice of the sanitized message. Only replace
// unambiguous spans. Offsets in this view count Unicode scalar values.
fn code_spans(row: &mut Value) {
    let Some(map) = row.as_object_mut() else {
        return;
    };
    let Some(Value::Array(mut blocks)) = map.remove("code") else {
        return;
    };
    if let Some(text) = map.get("text").and_then(Value::as_str) {
        for block in &mut blocks {
            let Some(code) = block["text"].as_str().filter(|s| !s.is_empty()) else {
                continue;
            };
            let Some(start) = text.find(code) else {
                continue;
            };
            if text.rfind(code) != Some(start) {
                continue;
            }
            let length = code.chars().count();
            block.as_object_mut().unwrap().remove("text");
            block["offset"] = json!(text[..start].chars().count());
            block["length"] = json!(length);
        }
    }
    map.insert("code".into(), Value::Array(blocks));
}

fn message(row: &mut Value, chat: Option<i64>, grouped: bool) {
    if row.get("code").is_some() {
        code_spans(row);
    }
    let Some(m) = row.as_object_mut() else { return };
    if chat.is_some() && m.get("chat_id").and_then(Value::as_i64) == chat {
        m.remove("chat_id");
    }
    if m.contains_key("date_utc") && m.get("date") == m.get("date_utc") {
        m.remove("date");
    }
    if grouped {
        m.remove("transcribe");
    }
    if let Some(media) = m.get_mut("media") {
        attachment(media);
    }
    m.retain(|k, v| match k.as_str() {
        "media" | "reply_to" | "topic_id" | "sender_username" | "views" | "forwards"
        | "chat_username" => !v.is_null(),
        "pinned" => v != false,
        "links" | "custom_emojis" | "reactions" | "buttons" => {
            !v.as_array().is_some_and(Vec::is_empty)
        }
        "sender" => v != "",
        _ => true,
    });
}

fn card(value: &mut Value) {
    let id = value["id"].as_i64();
    let Some(m) = value.as_object_mut() else {
        return;
    };
    if m.contains_key("type") && m.get("type") == m.get("chat_type") {
        m.remove("chat_type");
    }
    if m.get("is_bot") == m.get("bot") {
        m.remove("bot");
    }
    if m.contains_key("title") && m.get("name") == m.get("title") {
        m.remove("name");
    }
    m.retain(|k, v| match k.as_str() {
        "is_forum"
        | "is_monoforum"
        | "is_saved_messages"
        | "is_contact"
        | "premium"
        | "is_bot"
        | "is_pinned"
        | "is_archived"
        | "unread_mark"
        | "view_forum_as_messages" => v != false,
        "unread_mentions_count" | "unread_reactions_count" => v != 0,
        "username" | "phone" | "caption" | "views" => !v.is_null(),
        _ => true,
    });
    if let Some(last) = m.get_mut("last_message") {
        message(last, id, false);
    }
    for k in [
        "topics",
        "participants",
        "admins",
        "banned",
        "common_chats",
        "saved_dialogs",
    ] {
        if let Some(entries) = m.get_mut(k).and_then(Value::as_array_mut) {
            for entry in entries {
                card(entry);
            }
        }
    }
}

pub(super) fn apply(tool: &str, data: &mut Value, direct: bool) {
    if !data.is_object() {
        return;
    }
    match tool {
        "health" => health(data),
        "media" => crate::media::compact(data),
        "messages" => {
            let chat = data["chat_id"].as_i64();
            if let Some(chats) = data.get_mut("chats").and_then(Value::as_array_mut) {
                for group in chats {
                    apply(tool, group, direct);
                }
            }
            if let Some(rows) = data.get_mut("messages").and_then(Value::as_array_mut) {
                for row in rows {
                    message(row, chat, direct);
                }
            }
        }
        "search" | "chats" | "people" => {
            if let Some(k) = primary(data)
                && data.get("id").is_none()
            {
                for row in data[k].as_array_mut().unwrap() {
                    if tool == "search" && row.get("chat_id").is_some() {
                        message(row, None, false);
                    } else {
                        card(row);
                    }
                }
            } else {
                card(data);
            }
        }
        _ => {}
    }
}

pub(super) fn view(row: &mut Value, view: View, tool: &str) {
    let Some(map) = row.as_object_mut() else {
        return;
    };
    map.retain(|k, _| match k.as_str() {
        "id"
        | "account"
        | "chat_id"
        | "topic_id"
        | "scheduled_id"
        | "delivery_state"
        | "from_scheduled"
        | "reply_to_peer_id"
        | "text_truncated"
        | "transcript_truncated"
        | "transcript_error"
        | "transcript_skipped"
        | "retry_in_sec"
        | "unread_unverified"
        | "coverage" => true,
        _ if view == View::Ids => false,
        "title" | "chat_title" | "type" | "date_utc" | "sender" | "out" | "text" | "media"
        | "link" => true,
        "unread_count"
        | "unread_mark"
        | "unread_mentions_count"
        | "last_msg_at"
        | "last_msg_id"
        | "last_message"
        | "is_muted"
        | "is_pinned"
        | "is_forum"
        | "username" => tool == "chats" || tool == "search",
        "transcript" | "reply_to" | "sender_id" | "action" => view != View::Files,
        "forwarded_from"
        | "reply_quote"
        | "edit_date"
        | "links"
        | "anchors"
        | "mentioned"
        | "post_author"
        | "reply_story_id"
        | "reply_story_peer_id"
        | "sender_username"
        | "reactions"
        | "recent_reactions"
        | "buttons"
        | "keyboard"
        | "read_by"
        | "stats"
        | "transcript_source" => view == View::Conversation,
        _ => k.ends_with("_error"),
    });
    if let Some(last) = map.get_mut("last_message") {
        self::view(last, View::Brief, "messages");
    }
    if let Some(media) = map.get_mut("media").and_then(Value::as_object_mut) {
        media.retain(|k, _| {
            matches!(
                k.as_str(),
                "type"
                    | "filename"
                    | "file_size"
                    | "duration"
                    | "mime_type"
                    | "ttl_seconds"
                    | "title"
                    | "question"
                    | "emoji"
                    | "url"
            ) || view == View::Conversation
        });
    }
}
