//! Single-account message history. Every mode passes through the same
//! peer/topic checks before enrichment, mirror ingestion or disclosure.
use crate::catalog::{History, Include, Messages, Peer as PeerArg};
use crate::{Account, App, Output, record, session};
use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, NaiveDate, NaiveDateTime, Utc};
use grammers_client::{
    peer::{Peer, User},
    session::types::{PeerKind, PeerRef},
    tl::{enums as e, functions as f, types as t},
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::time::Instant;

mod batch;
mod details;
mod pages;
#[cfg(test)]
mod tests;

// Per-app so the same offline source also works inside spawned MCP handlers.
#[cfg(test)]
pub(crate) type PageSource =
    std::sync::Arc<dyn Fn(&str, bool, i32, i32) -> Result<e::messages::Messages> + Send + Sync>;

const MAX_LIMIT: usize = 200;
const DEFAULT_LIMIT: usize = 30;
const DEFAULT_CONTEXT: usize = 5;
const MAX_CONTEXT: usize = 50;
const PAGE: usize = 100;
const MAX_SPECIAL_PAGES: usize = 5;

fn cid(p: PeerRef) -> i64 {
    p.id.bot_api_dialog_id_unchecked()
}

fn sent_at(m: &e::Message) -> Option<i32> {
    match m {
        e::Message::Message(x) => Some(x.date),
        e::Message::Service(x) => Some(x.date),
        e::Message::Empty(_) => None,
    }
}

impl Messages {
    pub(crate) fn limit(&self) -> usize {
        self.limit
            .map_or(DEFAULT_LIMIT, |n| n as usize)
            .clamp(1, MAX_LIMIT)
    }

    pub(crate) fn ascending(&self, after: Option<i32>) -> bool {
        self.reverse
            .unwrap_or(after.is_some() && self.before_id.unwrap_or(0) == 0)
    }

    pub(crate) fn includes(&self, section: Include) -> bool {
        self.include
            .as_ref()
            .is_some_and(|sections| sections.contains(&section))
    }
}

fn parse_date(value: Option<&str>, end: bool) -> Result<Option<DateTime<Utc>>> {
    let Some(s) = value.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    let dt = if let Ok(day) = NaiveDate::parse_from_str(s, "%Y-%m-%d") {
        day.and_time(if end {
            chrono::NaiveTime::from_hms_nano_opt(23, 59, 59, 999_999_999).unwrap()
        } else {
            chrono::NaiveTime::MIN
        })
        .and_utc()
    } else if let Ok(dt) = DateTime::parse_from_rfc3339(s) {
        dt.to_utc()
    } else {
        s.parse::<NaiveDateTime>()
            .or_else(|_| NaiveDateTime::parse_from_str(s, "%Y-%m-%d %H:%M:%S%.f"))
            .context("INVALID_DATE: expected YYYY-MM-DD or ISO-8601")?
            .and_utc()
    };
    Ok(Some(dt))
}

fn seconds(dt: DateTime<Utc>, end: bool) -> Result<i32> {
    let seconds = dt.timestamp() + i64::from(!end && dt.timestamp_subsec_nanos() != 0);
    seconds
        .try_into()
        .context("INVALID_DATE: outside Telegram date range")
}

pub(crate) fn date(value: Option<&str>, end: bool) -> Result<Option<i32>> {
    parse_date(value, end)?
        .map(|dt| seconds(dt, end))
        .transpose()
}

fn tag(v: &str) -> Result<e::Reaction> {
    let value = v.trim();
    ensure!(
        !value.is_empty(),
        "INVALID_ARGUMENT: provide a single saved reaction tag"
    );
    if let Some(raw) = value.strip_prefix("custom:") {
        let document_id = raw
            .trim()
            .parse::<i64>()
            .ok()
            .filter(|v| *v > 0)
            .context("INVALID_ARGUMENT: expected custom:<positive_document_id>")?;
        Ok(t::ReactionCustomEmoji { document_id }.into())
    } else {
        Ok(t::ReactionEmoji {
            emoticon: value.to_owned(),
        }
        .into())
    }
}

#[derive(Clone, Copy, Debug, Default)]
struct Window {
    before: Option<i32>,
    after: Option<i32>,
    from: Option<i32>,
    to: Option<i32>,
    topic: Option<i32>,
    ascending: bool,
    limit: usize,
}

impl Window {
    fn new(a: &Messages) -> Result<Self> {
        // Validate before rounding. A valid interval between two whole
        // seconds can contain no Telegram timestamps.
        let from = parse_date(a.from_date.as_deref(), false)?;
        let to = parse_date(a.to_date.as_deref(), true)?;
        ensure!(
            from.zip(to).is_none_or(|(l, r)| l <= r),
            "INVALID_DATE: from_date must precede to_date"
        );
        let window = Self {
            before: a.before_id.filter(|&id| id != 0),
            after: a.after_id,
            from: from.map(|dt| seconds(dt, false)).transpose()?,
            to: to.map(|dt| seconds(dt, true)).transpose()?,
            topic: a.topic_id,
            ascending: a.ascending(a.after_id),
            limit: a.limit(),
        };
        window.check_ids()?;
        Ok(window)
    }

    fn check_ids(&self) -> Result<()> {
        ensure!(
            self.before.is_none_or(|id| id > 0)
                && self.after.is_none_or(|id| id >= 0)
                && self.topic.is_none_or(|id| id > 0),
            "INVALID_ARGUMENT: invalid Telegram message or topic ID"
        );
        Ok(())
    }

    fn accepts(&self, mid: i32, date: i32) -> bool {
        mid > self.after.unwrap_or_default()
            && self.before.is_none_or(|n| mid < n)
            && self.from.is_none_or(|t| date >= t)
            && self.to.is_none_or(|t| date <= t)
    }
}

#[derive(Default)]
enum Mode {
    #[default]
    Ordinary,
    Scheduled,
    Calls,
    Comments(i32),
    Saved {
        source: Option<PeerRef>,
        tag: Option<e::Reaction>,
    },
}

impl Mode {
    fn special(&self) -> bool {
        matches!(self, Self::Calls | Self::Comments(_) | Self::Saved { .. })
    }
}

fn validate(a: &Messages, batch: bool) -> Result<()> {
    let kind = a.kind.unwrap_or(History::Normal);
    let calls = kind == History::Calls;
    let comments = a.comments_of.is_some();
    let saved = a.saved_peer.is_some() || a.saved_tag.is_some();
    ensure!(
        a.comments_of.is_none_or(|id| id > 0)
            && a.around_id.is_none_or(|id| id > 0)
            && a.ids
                .as_ref()
                .is_none_or(|ids| ids.iter().all(|&id| id > 0)),
        "INVALID_ARGUMENT: invalid Telegram message or topic ID"
    );
    ensure!(
        if batch {
            a.chat.is_none()
        } else {
            a.chat.is_some() || calls
        },
        "INVALID_ARGUMENT: provide one chat or chats/after_map, calls may omit chat"
    );
    if calls || comments || saved {
        let one_mode = matches!(
            (kind, comments, saved),
            (History::Calls, false, false)
                | (History::Normal, true, false)
                | (History::Normal, false, true)
        );
        ensure!(
            one_mode
                && !batch
                && a.account.as_deref() != Some("all")
                && a.topic_id.is_none()
                && a.ids.is_none()
                && a.around_id.is_none()
                && !a.unread_only.unwrap_or(false)
                && !a.reverse.unwrap_or(false)
                && a.query.as_deref().is_none_or(str::is_empty)
                && a.from_user.is_none()
                && (!calls || a.include.as_ref().is_none_or(Vec::is_empty)),
            "INVALID_ARGUMENT: special histories take one mode and account, ID or date bounds and limit. Calls do not support include"
        );
    }
    ensure!(
        a.ids.is_none() || a.around_id.is_none(),
        "INVALID_ARGUMENT: choose ids or around_id"
    );
    ensure!(
        !a.unread_only.unwrap_or(false)
            || (a.ids.is_none() && a.around_id.is_none() && kind != History::Scheduled),
        "INVALID_ARGUMENT: unread_only requires a history scan of delivered messages"
    );
    ensure!(
        kind != History::Scheduled || !(a.includes(Include::ReadBy) || a.includes(Include::Stats)),
        "INVALID_ARGUMENT: read_by and stats require delivered messages"
    );
    Ok(())
}

// A merged cursor belongs to the resolved identities as well as the request.
// In particular, a local alias may change between calls.
#[derive(Clone, Default)]
pub(crate) struct Offset {
    source: Option<(i64, Option<i64>, Option<i64>)>,
    pub(crate) bound: Option<i32>,
    pub(crate) last_date: Option<String>,
}

impl Offset {
    fn apply(&mut self, r: &Reader<'_>, w: &mut Window) -> Result<()> {
        let source = (r.account.user_id, r.peer.map(cid), r.from.map(cid));
        ensure!(
            self.source.is_none_or(|saved| saved == source),
            "INVALID_CURSOR: history source changed, restart without cursor"
        );
        self.source = Some(source);
        if let Some(id) = self.bound {
            // Preserve the original order and opposite bound.
            if w.ascending {
                w.after = Some(id);
            } else {
                w.before = Some(id);
            }
        }
        Ok(())
    }
}

pub(crate) async fn run(
    app: &App,
    account: &Account,
    args: &Messages,
    offset: &mut Offset,
) -> Result<Output> {
    validate(args, false)?;
    let window = Window::new(args)?;
    let (output, _) = single(app, account, args, args.chat.as_ref(), window, offset).await?;
    Ok(output)
}

pub(crate) async fn multi(app: &App, label: &str, args: &Messages) -> Result<Output> {
    validate(args, true)?;
    ensure!(
        label != "all" && args.account.as_deref() != Some("all"),
        "INVALID_ARGUMENT: choose an account for each batch entry"
    );
    batch::run(app, label, args).await
}

// Keep the verified Telegram identity for pagination and follow-up RPCs.
struct Row {
    chat_id: i64,
    topic: Option<i32>,
    id: i32,
    data: Value,
}

struct Reader<'a> {
    started: Instant,
    app: &'a App,
    account: &'a Account,
    args: &'a Messages,
    peer: Option<PeerRef>,
    from: Option<PeerRef>,
    mode: Mode,
    peers: HashMap<i64, Value>,
    data: Value,
    meta: Value,
    scanned: usize,
    truncated: bool,
}

impl<'a> Reader<'a> {
    fn new(app: &'a App, account: &'a Account, args: &'a Messages) -> Self {
        Self {
            started: Instant::now(),
            app,
            account,
            args,
            peer: None,
            from: None,
            mode: Mode::Ordinary,
            peers: HashMap::new(),
            data: json!({}),
            meta: json!({}),
            scanned: 0,
            truncated: false,
        }
    }

    fn charge(&self, category: &str) -> Result<()> {
        self.app
            .charge(&self.account.label, category, self.peer.map(cid))
    }

    fn remember(&mut self, p: Peer) {
        if let Some(id) = p.id().bot_api_dialog_id() {
            let mut card = record::peer(&p);
            card["is_saved_messages"] = json!(id == self.account.user_id);
            self.peers.insert(id, card);
        }
    }

    async fn entities(&mut self, chats: Vec<e::Chat>, users: Vec<e::User>) -> Result<()> {
        session::warm(self.app, self.account, &chats, &users).await?;
        for chat in chats {
            self.remember(Peer::from_raw(&self.account.client, chat));
        }
        for user in users {
            if matches!(user, e::User::User(_)) {
                self.remember(Peer::User(User::from_raw(&self.account.client, user)));
            }
        }
        Ok(())
    }

    async fn discussion(&mut self, channel: PeerRef, post: i32) -> Result<()> {
        ensure!(
            channel.id.kind() == PeerKind::Channel,
            "INVALID_ARGUMENT: comments_of needs a broadcast channel"
        );
        self.charge("history")?;
        let e::messages::DiscussionMessage::Message(res) = self
            .account
            .client
            .invoke(&f::messages::GetDiscussionMessage {
                peer: channel.into(),
                msg_id: post,
            })
            .await?;
        let source = cid(channel);
        let broadcast = res.chats.iter().any(|c| {
            matches!(c, e::Chat::Channel(c) if c.broadcast && Some(c.id) == channel.id.bare_id())
        });
        ensure!(
            broadcast,
            "NO_DISCUSSION: broadcast channel missing from discussion"
        );
        let original = res
            .messages
            .iter()
            .any(|m| m.id() == post && record::chat_id(m) == Some(source));
        for m in res.messages.iter().rev() {
            let e::Message::Message(root) = m else {
                continue;
            };
            let group = record::signed(&root.peer_id);
            if group == source || root.id <= 0 || !discussion_source(root, source, post, original) {
                continue;
            }
            let Some(chat) = res.chats.iter().find(|c| {
                matches!(c, e::Chat::Channel(c) if c.megagroup && !c.broadcast && cid(PeerRef::from(c)) == group)
            }) else {continue};
            self.app.config.require(group, None)?;
            let peer = Peer::from_raw(&self.account.client, chat.clone())
                .to_ref()
                .await
                .map_err(anyhow::Error::from_boxed)?
                .context("NO_DISCUSSION: missing discussion group access hash")?;
            self.peer = Some(peer);
            self.mode = Mode::Comments(m.id());
            self.data = json!({"channel_id":source,"comments_of":post,"thread_id":m.id()});
            self.entities(res.chats, res.users).await?;
            return Ok(());
        }
        bail!("NO_DISCUSSION: no linked discussion thread was returned")
    }

    async fn prepare(&mut self, chat: Option<&PeerArg>, window: &mut Window) -> Result<()> {
        let a = self.args;
        let saved_tag = a.saved_tag.as_deref().map(tag).transpose()?;
        let saved = a.saved_peer.is_some() || saved_tag.is_some();
        if let Some(chat) = chat {
            let p = session::resolve(self.app, self.account, chat).await?;
            self.peer = Some(p);
            if window.topic.is_some()
                || a.comments_of.is_some()
                || a.kind == Some(History::Calls)
                || saved
            {
                self.app.config.require(cid(p), window.topic)?;
            }
        }
        if let Some(user) = &a.from_user
            && !matches!(user, PeerArg::Name(s) if s.trim().is_empty())
        {
            self.from = Some(session::resolve(self.app, self.account, user).await?);
        }
        if a.kind == Some(History::Calls) {
            self.mode = Mode::Calls;
        } else if let Some(post) = a.comments_of {
            self.discussion(
                self.peer.context("INVALID_ARGUMENT: channel required")?,
                post,
            )
            .await?;
        } else if saved {
            ensure!(
                self.peer.map(cid) == Some(self.account.user_id),
                "INVALID_ARGUMENT: saved_peer and saved_tag require Saved Messages (chat='me')"
            );
            let source = if let Some(source) = &a.saved_peer {
                let p = session::resolve(self.app, self.account, source).await?;
                self.app.config.require(cid(p), None)?;
                self.data["saved_peer_id"] = json!(cid(p));
                Some(p)
            } else {
                None
            };
            self.mode = Mode::Saved {
                source,
                tag: saved_tag,
            };
        } else if a.kind == Some(History::Scheduled) {
            self.mode = Mode::Scheduled;
        }
        if self.mode.special() {
            window.ascending = false;
        }
        self.data["chat_id"] = json!(self.peer.map(cid));
        Ok(())
    }

    fn serialize(&self, m: &e::Message, w: Window) -> Option<Row> {
        let actual = record::chat_id(m)?;
        if self.peer.is_some_and(|p| cid(p) != actual)
            || (self.peer.is_none() && !matches!(self.mode, Mode::Calls))
        {
            return None;
        }
        let date = sent_at(m)?;
        let chat = self.peers.get(&actual);
        let topic = record::topic_in(m, chat.is_some_and(|p| p["is_forum"] == true));
        if !w.accepts(m.id(), date)
            || w.topic.is_some_and(|t| Some(t) != topic)
            || !self.app.config.allows(actual, topic)
        {
            return None;
        }
        match self.mode {
            Mode::Calls
                if !self.app.config.allows(actual, None)
                    || !matches!(m,e::Message::Service(s) if matches!(s.action,e::MessageAction::PhoneCall(_))) =>
            {
                return None;
            }
            Mode::Comments(root) if m.id() == root || !in_discussion(m, root, actual) => {
                return None;
            }
            _ => {}
        }
        let mut row = record::contextual(m, chat, Some(self.account.user_id));
        if matches!(self.mode, Mode::Scheduled) {
            // A live link with this ID could point to a different message.
            if let Some(fields) = row.as_object_mut() {
                fields.remove("link");
            }
            row["scheduled_id"] = json!(m.id());
            row["delivery_state"] = json!("scheduled");
        }
        if self.from.is_some_and(|p| row["sender_id"] != cid(p)) {
            return None;
        }
        if let Mode::Saved { source, tag } = &self.mode {
            if let Some(source) = source {
                let origin = row["saved_peer_id"]
                    .as_i64()
                    .or_else(|| row["forwarded_from"]["saved_from_peer"].as_i64());
                if origin != Some(cid(*source))
                    && !(origin.is_none()
                        && cid(*source) == actual
                        && row["forwarded_from"].is_null())
                {
                    return None;
                }
            }
            if let Some(tag) = tag
                && let Some(tags) = row["saved_tags"].as_array()
                && !tags.contains(&Value::String(record::reaction(tag)))
            {
                return None;
            }
        }
        // By-ID and scheduled RPCs have no query or media filters.
        let by_id = self.args.ids.is_some() || self.args.around_id.is_some();
        if (matches!(self.mode, Mode::Scheduled) || by_id)
            && self.args.query.as_deref().is_some_and(|q| {
                !row["text"]
                    .as_str()
                    .unwrap_or_default()
                    .to_lowercase()
                    .contains(&q.to_lowercase())
            })
        {
            return None;
        }
        let kind = self.args.kind.unwrap_or(History::Normal);
        if by_id || kind == History::Pinned {
            let matches = match kind {
                History::Pinned => row["pinned"] == true,
                History::Photos => row["media"]["type"] == "photo",
                History::Files => row["media"]["type"] == "document",
                History::Voice => {
                    matches!(row["media"]["type"].as_str(), Some("voice" | "video_note"))
                }
                History::Links => row["links"].as_array().is_some_and(|v| !v.is_empty()),
                History::Normal | History::Scheduled | History::Calls => true,
            };
            if !matches {
                return None;
            }
        }
        Some(Row {
            chat_id: actual,
            topic,
            id: m.id(),
            data: row,
        })
    }

    async fn finish(mut self, mut rows: Vec<Row>) -> Result<(Output, Value)> {
        let title = self
            .peer
            .and_then(|p| self.peers.get(&cid(p)))
            .map(|p| p["title"].clone())
            .unwrap_or_default();
        self.details(&mut rows).await?;
        let sync = !matches!(self.mode, Mode::Scheduled) && self.args.sync_to_db.unwrap_or(true);
        if sync {
            let mut ids: HashSet<_> = rows.iter().map(|m| m.chat_id).collect();
            if !matches!(self.mode, Mode::Calls)
                && let Some(p) = self.peer
            {
                ids.insert(cid(p));
            }
            for id in ids {
                if let Some(chat) = self.peers.get(&id) {
                    self.app.mirror.upsert_chat(&self.account.label, chat)?;
                }
            }
        }
        let mut rows: Vec<_> = rows.into_iter().map(|row| row.data).collect();
        // A merged scan still contains speculative rows from other pages.
        // finish_merged handles the snapshot and speech after global sorting.
        let deferred = self.args.account.as_deref() == Some("all") && self.args.merged_scan();
        if !deferred && sync && !rows.is_empty() {
            self.app
                .mirror
                .upsert_snapshot(&self.account.label, &rows, self.started)?;
        }
        let transcripts = !self.args.skip_transcripts
            && !matches!(self.mode, Mode::Scheduled | Mode::Calls)
            && self.app.config.flag("TELEGRAM_INCLUDE_TRANSCRIPTS", true);
        if !deferred {
            for row in &mut rows {
                if transcripts && !row["media"].is_null() {
                    crate::speech::enrich(self.app, self.account, row, self.args).await;
                }
                project(row, self.args);
            }
        }
        self.meta["returned"] = json!(rows.len());
        // Account-wide call pages and topic filtering may have examined
        // private messages. Batch summaries consume this scoped count too.
        self.meta["scanned"] = json!(if self.app.config.restricted() {
            rows.len()
        } else {
            self.scanned
        });
        self.meta["truncated"] = json!(self.truncated);
        self.data["messages"] = Value::Array(rows);
        Ok((Output::new(self.data).with_meta(self.meta), title))
    }
}

pub(crate) async fn finish_merged(
    app: &App,
    args: &Messages,
    sources: &BTreeMap<String, Account>,
    started: Instant,
    output: &mut Output,
) -> Result<()> {
    let rows = output.data["messages"]
        .as_array_mut()
        .context("INVALID_RESPONSE: missing history")?;
    if args.sync_to_db.unwrap_or(true) {
        // Borrow the full rows before projection, one transaction per label.
        let mut groups = BTreeMap::<_, Vec<_>>::new();
        for row in rows.iter() {
            let label = row["account"]
                .as_str()
                .context("INVALID_RESPONSE: missing history source")?;
            groups.entry(label).or_default().push(row);
        }
        for (label, items) in groups {
            app.mirror.snapshot_rows(label, items, started)?;
        }
    }
    // The speech budget belongs to the whole call. Spend it in output order.
    for row in rows {
        if !args.skip_transcripts && !row["media"].is_null() {
            let account = row["account"]
                .as_str()
                .and_then(|label| sources.get(label))
                .context("INVALID_RESPONSE: missing history source")?;
            crate::speech::enrich(app, account, row, args).await;
        }
        project(row, args);
    }
    Ok(())
}

fn discussion_source(m: &t::Message, channel: i64, post: i32, original: bool) -> bool {
    let Some(e::MessageFwdHeader::Header(h)) = &m.fwd_from else {
        return original;
    };
    if let Some(peer) = &h.saved_from_peer {
        return record::signed(peer) == channel && h.saved_from_msg_id == Some(post);
    }
    h.from_id.as_ref().map(record::signed) == Some(channel) && h.channel_post == Some(post)
}

fn in_discussion(m: &e::Message, root: i32, chat: i64) -> bool {
    let Some(e::MessageReplyHeader::Header(h)) = record::reply(m) else {
        return false;
    };
    if let Some(top) = h.reply_to_top_id {
        return top == root;
    }
    h.reply_to_msg_id == Some(root)
        && h.reply_to_peer_id
            .as_ref()
            .is_none_or(|peer| record::signed(peer) == chat)
}

fn project(row: &mut Value, args: &Messages) {
    if let Some(obj) = row.as_object_mut() {
        if !args.includes(Include::Reactions) {
            obj.remove("reactions");
            obj.remove("recent_reactions");
        }
        if !args.includes(Include::Buttons) {
            obj.remove("buttons");
            obj.remove("keyboard");
        }
    }
}

async fn single(
    app: &App,
    account: &Account,
    args: &Messages,
    chat: Option<&PeerArg>,
    mut window: Window,
    offset: &mut Offset,
) -> Result<(Output, Value)> {
    let mut reader = Reader::new(app, account, args);
    reader.prepare(chat, &mut window).await?;
    offset.apply(&reader, &mut window)?;
    if let (Some(p), Some(chat), Some(map)) = (reader.peer, chat, &args.after_map)
        && window.after.is_none()
    {
        batch::apply_after(&mut reader, p, chat, &mut window, map).await?;
    }
    let rows = if let Some(ids) = &args.ids {
        reader.ids(ids, window).await?
    } else if let Some(center) = args.around_id {
        reader.meta["order"] = json!("asc");
        reader.context(center, window).await?
    } else {
        reader.history(window).await?
    };
    if args.save_position {
        // Use the effective per-topic bound, including offsets resolved from
        // aliases. An empty poll must not forget an existing subscription.
        let next = rows
            .iter()
            .map(|m| m.id)
            .max()
            .or_else(|| reader.meta["next_after_id"].as_i64().map(|n| n as i32))
            .or(window.after)
            .or_else(|| (!reader.truncated).then_some(0));
        if let Some(after) = next {
            let mut mark =
                json!({"account":account.label,"chat":reader.data["chat_id"],"after_id":after});
            if let Some(topic) = window.topic {
                mark["topic_id"] = json!(topic);
            }
            reader.meta["checkpoint"] = mark;
        }
    }
    reader.finish(rows).await
}
