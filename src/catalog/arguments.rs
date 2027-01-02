use std::collections::BTreeMap;

use schemars::{JsonSchema, Schema};
use serde::{
    Deserialize, Deserializer, Serialize, Serializer,
    de::{MapAccess, Visitor, value::MapAccessDeserializer},
};
use serde_json::{Value, json};

use super::options::*;

pub(crate) type Object = BTreeMap<String, Value>;

#[derive(Clone, Debug, Eq, Hash, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(untagged)]
pub(crate) enum Peer {
    Id(i64),
    Name(String),
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(untagged)]
pub(crate) enum Either<A, B> {
    First(A),
    Second(B),
}

// Serde accepts positional arrays for named structs. These entries must
// be objects, so pass only map inputs to each struct's derived field parser.
macro_rules! object_entries {
    ($($entry:ident),+) => {$(
        impl<'de> Deserialize<'de> for $entry {
            fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
                struct Entry;
                impl<'de> Visitor<'de> for Entry {
                    type Value = $entry;

                    fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                        f.write_str("an object")
                    }

                    fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Self::Value, M::Error> {
                        $entry::deserialize(MapAccessDeserializer::new(map))
                    }
                }
                d.deserialize_map(Entry)
            }
        }

        impl Serialize for $entry {
            fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
                $entry::serialize(self, serializer)
            }
        }
    )+};
}

object_entries!(ChatTarget, MediaTarget, Step);

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Health {
    pub(crate) check_updates: Option<bool>,
    pub(crate) format: Option<BatchFormat>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Sql {
    pub(crate) sql: String,
    pub(crate) params: Option<Either<Vec<Value>, Object>>,
    pub(crate) max_rows: Option<u32>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Chats {
    pub(crate) chat: Option<Peer>,
    pub(crate) account: Option<String>,
    pub(crate) chat_type: Option<ChatType>,
    pub(crate) unread_only: Option<bool>,
    pub(crate) unmuted_only: Option<bool>,
    pub(crate) archived: Option<bool>,
    pub(crate) folder: Option<Peer>,
    pub(crate) include: Option<Vec<ChatInfo>>,
    pub(crate) include_last_message: Option<bool>,
    pub(crate) limit: Option<u32>,
    pub(crate) cursor: Option<String>,
    pub(crate) sync_to_db: Option<bool>,
}

// Omitting the filter selects the main folder. Explicit null selects both.
impl Default for Chats {
    fn default() -> Self {
        Self {
            chat: None,
            account: None,
            chat_type: None,
            unread_only: None,
            unmuted_only: None,
            archived: Some(false),
            folder: None,
            include: None,
            include_last_message: None,
            limit: None,
            cursor: None,
            sync_to_db: None,
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Messages {
    // Computed at the direct read boundary, never accepted from MCP.
    #[serde(skip)]
    pub(crate) skip_transcripts: bool,
    #[serde(skip)]
    pub(crate) save_position: bool,
    pub(crate) chat: Option<Peer>,
    pub(crate) chats: Option<Vec<Either<Peer, ChatTarget>>>,
    pub(crate) after_map: Option<BTreeMap<String, i32>>,
    pub(crate) account: Option<String>,
    /// meta.next_cursor from the same account=all normal chat scan.
    pub(crate) cursor: Option<String>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) ids: Option<Vec<i32>>,
    pub(crate) after_id: Option<i32>,
    pub(crate) before_id: Option<i32>,
    pub(crate) around_id: Option<i32>,
    pub(crate) comments_of: Option<i32>,
    pub(crate) saved_peer: Option<Peer>,
    pub(crate) saved_tag: Option<String>,
    pub(crate) context_size: Option<u32>,
    pub(crate) query: Option<String>,
    pub(crate) from_user: Option<Peer>,
    pub(crate) from_date: Option<String>,
    pub(crate) to_date: Option<String>,
    pub(crate) unread_only: Option<bool>,
    pub(crate) kind: Option<History>,
    pub(crate) include: Option<Vec<Include>>,
    pub(crate) reverse: Option<bool>,
    pub(crate) limit: Option<u32>,
    pub(crate) sync_to_db: Option<bool>,
}

// The outer Option records whether the entry overrides the enclosing request.
// A present null can clear a bound but is never a valid account name.
fn present<'de, T: Deserialize<'de>, D: Deserializer<'de>>(d: D) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

// Schemars only lists the canonical field. Serde accepts one spelling per entry.
fn chat_aliases(schema: &mut Schema) {
    let names = ["chat", "chat_id", "id"];
    let fields = schema.get_mut("properties").expect("ChatTarget properties");
    for alias in &names[1..] {
        fields[*alias] = fields["chat"].clone();
    }
    schema.remove("required");
    let choices = names.map(|key| json!({"required": [key]}));
    schema.insert("oneOf".into(), choices.into());
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(remote = "Self", deny_unknown_fields)]
#[schemars(transform = chat_aliases)]
pub(crate) struct ChatTarget {
    #[serde(alias = "chat_id", alias = "id")]
    pub(crate) chat: Peer,
    #[serde(
        default,
        deserialize_with = "present",
        skip_serializing_if = "Option::is_none"
    )]
    #[schemars(with = "String")]
    pub(crate) account: Option<String>,
    #[serde(
        default,
        deserialize_with = "present",
        skip_serializing_if = "Option::is_none"
    )]
    pub(crate) topic_id: Option<Option<i32>>,
    #[serde(
        default,
        deserialize_with = "present",
        skip_serializing_if = "Option::is_none"
    )]
    pub(crate) after_id: Option<Option<i32>>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Search {
    pub(crate) query: String,
    pub(crate) scope: Option<Scope>,
    pub(crate) account: Option<String>,
    pub(crate) limit: Option<u32>,
    pub(crate) cursor: Option<String>,
    pub(crate) check_only: Option<bool>,
    pub(crate) chat_type: Option<ChatType>,
    pub(crate) exclude_channels: Option<bool>,
    pub(crate) unmuted_only: Option<bool>,
    pub(crate) folder: Option<Peer>,
    pub(crate) from_date: Option<String>,
    pub(crate) to_date: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct People {
    pub(crate) action: Option<Person>,
    pub(crate) query: Option<String>,
    pub(crate) account: Option<String>,
    pub(crate) story_scope: Option<Stories>,
    /// For story_viewers, use your own stories[].id and an explicit account.
    pub(crate) story_id: Option<i32>,
    /// meta.next_cursor for contacts or the same story_viewers request.
    pub(crate) cursor: Option<String>,
    pub(crate) limit: Option<u32>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Media {
    pub(crate) query: Option<String>,
    #[schemars(inner(range(min = 1)))]
    pub(crate) pages: Option<Vec<u32>>,
    pub(crate) excerpt_chars: Option<u32>,
    pub(crate) segments_only: Option<bool>,
    pub(crate) include_segments: Option<bool>,
    pub(crate) chat: Option<Peer>,
    pub(crate) msg_id: Option<i32>,
    pub(crate) action: Option<MediaAction>,
    pub(crate) account: Option<String>,
    pub(crate) subdir: Option<String>,
    pub(crate) force: Option<bool>,
    pub(crate) start_sec: Option<f64>,
    pub(crate) end_sec: Option<f64>,
    pub(crate) frames: Option<u32>,
    pub(crate) at_sec: Option<f64>,
    pub(crate) timestamps: Option<bool>,
    pub(crate) msg_ids: Option<Vec<i32>>,
    pub(crate) story_id: Option<i32>,
    pub(crate) story_ids: Option<Vec<i32>>,
    pub(crate) profile_photo_index: Option<i32>,
    pub(crate) targets: Option<Vec<MediaTarget>>,
    pub(crate) from_date: Option<String>,
    pub(crate) to_date: Option<String>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) limit: Option<u32>,
    pub(crate) cursor: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(remote = "Self", deny_unknown_fields)]
pub(crate) struct MediaTarget {
    pub(crate) chat: Option<Peer>,
    pub(crate) account: Option<String>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) msg_id: Option<i32>,
    pub(crate) story_id: Option<i32>,
    pub(crate) profile_photo_index: Option<i32>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Wait {
    pub(crate) account: Option<String>,
    pub(crate) chat: Option<Peer>,
    pub(crate) kinds: Option<Vec<Event>>,
    pub(crate) after_seq: Option<i64>,
    pub(crate) boot_id: Option<String>,
    pub(crate) settle_sec: Option<f64>,
    pub(crate) timeout: Option<f64>,
    pub(crate) limit: Option<u32>,
    pub(crate) include_text: Option<bool>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Batch {
    pub(crate) steps: Vec<Step>,
    pub(crate) max_bytes: Option<u32>,
    pub(crate) format: Option<BatchFormat>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(remote = "Self", deny_unknown_fields)]
pub(crate) struct Step {
    pub(crate) id: String,
    pub(crate) tool: String,
    #[schemars(with = "Option<Object>")]
    pub(crate) args: Option<Value>,
    pub(crate) for_each: Option<String>,
    pub(crate) limit: Option<i64>,
    #[serde(default, rename = "where")]
    #[schemars(with = "Option<Object>")]
    pub(crate) filter: Value,
    pub(crate) select: Option<Vec<String>>,
    pub(crate) continue_on_error: Option<bool>,
    pub(crate) emit: Option<bool>,
    pub(crate) dedup: Option<bool>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Draft {
    pub(crate) action: Option<DraftAction>,
    pub(crate) account: Option<String>,
    pub(crate) chat: Option<Peer>,
    pub(crate) text: Option<String>,
    pub(crate) reply_to: Option<i32>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) parse_mode: Option<Parse>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Send {
    pub(crate) chat: Peer,
    pub(crate) text: Option<String>,
    pub(crate) file_path: Option<String>,
    pub(crate) file_paths: Option<Vec<String>>,
    pub(crate) file_mode: Option<FileMode>,
    pub(crate) upload_id: Option<String>,
    pub(crate) voice_note: Option<bool>,
    pub(crate) quote: Option<String>,
    pub(crate) quote_offset: Option<i32>,
    pub(crate) reply_story_id: Option<i32>,
    /// Publish one story as chat="me". Use only the expressly approved audience.
    #[serde(
        default,
        deserialize_with = "present",
        skip_serializing_if = "Option::is_none"
    )]
    #[schemars(with = "StoryAudience")]
    pub(crate) story_audience: Option<StoryAudience>,
    pub(crate) link_preview: Option<bool>,
    pub(crate) account: Option<String>,
    pub(crate) parse_mode: Option<Parse>,
    pub(crate) reply_to: Option<i32>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) silent: Option<bool>,
    pub(crate) schedule_at: Option<String>,
    pub(crate) clear_draft: Option<bool>,
    pub(crate) msg_id: Option<i32>,
    pub(crate) reaction: Option<Either<String, Vec<String>>>,
    pub(crate) big: Option<bool>,
    pub(crate) remove_reaction: Option<bool>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Forward {
    pub(crate) chat: Peer,
    pub(crate) to_chat: Peer,
    pub(crate) msg_id: Option<i32>,
    pub(crate) msg_ids: Option<Vec<i32>>,
    pub(crate) hide_author: Option<bool>,
    pub(crate) hide_caption: Option<bool>,
    pub(crate) account: Option<String>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) to_topic_id: Option<i32>,
    pub(crate) silent: Option<bool>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct MessageAction {
    pub(crate) action: Action,
    pub(crate) chat: Peer,
    pub(crate) account: Option<String>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) scheduled_id: Option<i32>,
    pub(crate) msg_id: Option<i32>,
    pub(crate) msg_ids: Option<Vec<i32>>,
    pub(crate) text: Option<String>,
    pub(crate) parse_mode: Option<Parse>,
    pub(crate) link_preview: Option<bool>,
    pub(crate) to_chat: Option<Peer>,
    pub(crate) to_topic_id: Option<i32>,
    pub(crate) hide_author: Option<bool>,
    pub(crate) hide_caption: Option<bool>,
    pub(crate) silent: Option<bool>,
    pub(crate) revoke: Option<bool>,
    pub(crate) button: Option<String>,
    pub(crate) callback_data: Option<String>,
    pub(crate) callback_hex: Option<String>,
    pub(crate) options: Option<Vec<String>>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Triage {
    pub(crate) action: TriageAction,
    pub(crate) chat: Option<Peer>,
    pub(crate) account: Option<String>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) max_id: Option<i32>,
    pub(crate) what: Option<Vec<What>>,
    pub(crate) enabled: Option<bool>,
    pub(crate) until: Option<String>,
    pub(crate) folder_id: Option<i32>,
    pub(crate) title: Option<String>,
    pub(crate) alias: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(crate) struct Watch {
    pub(crate) action: Option<WatchAction>,
    pub(crate) watch_id: Option<String>,
    pub(crate) name: Option<String>,
    pub(crate) webhook_url: Option<String>,
    pub(crate) account: Option<String>,
    pub(crate) chat: Option<Peer>,
    pub(crate) topic_id: Option<i32>,
    pub(crate) sender: Option<Peer>,
    pub(crate) direction: Option<Direction>,
    pub(crate) kinds: Option<Vec<Event>>,
    pub(crate) contains: Option<String>,
    pub(crate) settle_sec: Option<f64>,
    pub(crate) one_shot: Option<bool>,
    pub(crate) ttl_sec: Option<u32>,
    pub(crate) secret: Option<String>,
    pub(crate) include_disabled: Option<bool>,
}
