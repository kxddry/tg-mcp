use crate::{
    Account, App,
    catalog::{Include, Media, Messages, Peer},
    events::Events,
    mirror::TranscriptScope,
    session,
};
use anyhow::{Context, Result, bail, ensure};
use grammers_client::{
    message::Message,
    session::types::{PeerId, PeerRef},
    tl,
};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap},
    sync::Mutex,
    time::Duration,
};
use tokio::{
    sync::broadcast,
    time::{Instant, timeout},
};

mod background;
mod external;
#[cfg(feature = "local-asr")]
mod local;
mod telegram;
pub use background::{health, worker};
pub use telegram::update;

pub(crate) const UNCONFIGURED: &str =
    "TRANSCRIBE_UNCONFIGURED: configure Voice transcription in 'tdotme setup'";

#[derive(Default)]
pub(crate) struct State {
    stats: Mutex<background::Stats>,
    flights: Mutex<telegram::Flights>,
    uploads: Mutex<external::Uploads>,
    #[cfg(feature = "local-asr")]
    engine: std::sync::Arc<tokio::sync::Mutex<Option<local::Engine>>>,
}

#[derive(Clone, Copy, Debug, Hash, PartialEq, Eq)]
enum Note {
    Voice,
    Round,
}

#[derive(Clone, Copy, Debug, Hash, PartialEq, Eq)]
pub(crate) struct Recording {
    chat: i64,
    id: i32,
    source: i64,
    topic: Option<i32>,
    note: Option<Note>,
}

fn kind(row: &Value) -> &str {
    row["media"]["kind"]
        .as_str()
        .or_else(|| row["media"]["type"].as_str())
        .unwrap_or("")
}
pub(crate) fn temporary(row: &Value) -> bool {
    ["ttl_seconds", "ttl_period", "expires_at", "ttl"]
        .iter()
        .any(|key| !row[*key].is_null() || !row["media"][*key].is_null())
}
impl Recording {
    /// Media verifies the live chat and topic and excludes temporary sources
    /// before requesting speech. A negative message ID identifies a story.
    pub(crate) fn document(chat: i64, id: i32, source: i64) -> Self {
        Self {
            chat,
            id,
            source,
            topic: None,
            note: None,
        }
    }

    fn from_row(row: &Value) -> Option<Self> {
        let source = row["media"]["source_id"].as_i64()?;
        let id = i32::try_from(row["id"].as_i64().or_else(|| row["msg_id"].as_i64())?).ok()?;
        let chat = row["chat_id"].as_i64()?;
        PeerId::from_bot_api_dialog_id(chat)?;
        if id <= 0 || source == 0 || temporary(row) || row["is_deleted"] == true {
            return None;
        }
        let topic = match &row["topic_id"] {
            Value::Null => None,
            t => Some(i32::try_from(t.as_i64()?).ok().filter(|id| *id > 0)?),
        };
        Some(Self {
            chat,
            id,
            source,
            topic,
            note: match kind(row) {
                "voice" => Some(Note::Voice),
                "video_note" => Some(Note::Round),
                _ => None,
            },
        })
    }
    // History may have lost a race with a deletion, move or edit. A read
    // without sync may legitimately have no local row at all.
    fn current(self, app: &App, label: &str, required: bool, incoming: bool) -> Result<()> {
        app.config.require(self.chat, self.topic)?;
        let row = app
            .mirror
            .lock()?
            .query_row(
                "SELECT media_json,topic_id,out,is_deleted FROM messages
             WHERE account=? AND chat_id=? AND msg_id=?",
                params![label, self.chat, self.id],
                |r| {
                    Ok(json!({
                        "chat_id":self.chat,"id":self.id,"media":r.get::<_,Option<Value>>(0)?,
                        "topic_id":r.get::<_,Option<i32>>(1)?,"out":r.get::<_,bool>(2)?,
                        "is_deleted":r.get::<_,bool>(3)?
                    }))
                },
            )
            .optional()?;
        ensure!(
            row.as_ref()
                .map_or(!required, |row| { self.matches(row, incoming) }),
            "STALE_RECORDING: recording changed"
        );
        Ok(())
    }
    fn matches(self, row: &Value, incoming: bool) -> bool {
        Recording::from_row(row) == Some(self) && (!incoming || row["out"] == false)
    }
    async fn verify(self, app: &App, a: &Account, incoming: bool) -> Result<(PeerRef, Message)> {
        let peer = session::resolve(app, a, &Peer::Id(self.chat)).await?;
        let msg = session::verified(app, a, peer, self.id, self.topic).await?;
        ensure!(
            self.note.is_some() && self.matches(&crate::record::message(&msg), incoming),
            "STALE_RECORDING: recording changed"
        );
        self.current(app, &a.label, incoming, incoming)?;
        Ok((peer, msg))
    }
    fn cached(self, app: &App, a: &Account) -> Result<Option<Value>> {
        app.mirror
            .transcript(&a.label, self.chat, self.id, self.source)
    }
    fn key(self, label: &str) -> external::Key {
        (label.to_owned(), self.chat, self.id, self.source)
    }
    fn check_document(self, app: &App, label: &str, observed: std::time::Instant) -> Result<()> {
        app.mirror.check_recording(
            &*app.mirror.lock()?,
            label,
            self.chat,
            self.id,
            self.source,
            observed,
        )
    }
    fn for_read(self, app: &App, a: &Account, timed: bool) -> Result<Option<Value>> {
        Ok(self
            .cached(app, a)?
            .and_then(|data| select(data, prefer(app), timed)))
    }
    pub(crate) fn cached_media(
        self,
        app: &App,
        account: &Account,
        args: &Media,
    ) -> Result<Option<Value>> {
        ensure!(app.enabled("media"), "TOOL_DISABLED: media");
        ensure!(self.source != 0, "INVALID_MEDIA: missing document identity");
        let focused = args.focused();
        if args.force == Some(true) || (focused && args.include_segments == Some(false)) {
            return Ok(None);
        }
        let timed = focused || args.timed();
        let Some(mut data) = self.for_read(app, account, timed)? else {
            return Ok(None);
        };
        // The visual preview filters segments to its requested time window.
        // Do not expose the full transcript as part of that response.
        if focused {
            let mut preview = json!({});
            preview["segments"] = data["segments"].take();
            return Ok(Some(preview));
        }
        Ok(Some(media_fields(data, true, args)))
    }
    fn save_auto(self, app: &App, label: &str, data: &Value, incoming: bool) -> Result<()> {
        app.config.require(self.chat, self.topic)?;
        app.mirror.save_auto_transcript(
            label,
            self.chat,
            self.id,
            self.source,
            TranscriptScope {
                topic_id: self.topic,
                incoming_only: incoming,
            },
            data,
        )
    }
}
fn clean(s: &str) -> String {
    s.chars().filter(|c| matches!(c,'\n'|'\t') || !(c.is_control() || matches!(c,'\u{061c}'|'\u{200b}'..='\u{200f}'|'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'|'\u{feff}'))).collect::<String>().trim().to_owned()
}

fn select(data: Value, prefer_telegram: bool, timed: bool) -> Option<Value> {
    let primary = data["text"].as_str().unwrap_or("").trim();
    let alternate = data["telegram_text"].as_str().unwrap_or("").trim();
    if !timed && (prefer_telegram || primary.is_empty()) && !alternate.is_empty() {
        return Some(json!({"text":alternate,"origin":"telegram","model":"telegram"}));
    }
    if primary.is_empty() || (timed && !data["segments"].as_array().is_some_and(|s| !s.is_empty()))
    {
        return None;
    }
    Some(data)
}
fn prefer(app: &App) -> bool {
    app.config.get("TELEGRAM_TRANSCRIBE_PRIORITY") == Some("telegram")
}

fn media_fields(mut data: Value, cached: bool, args: &Media) -> Value {
    let model = data
        .get("model")
        .filter(|v| !v.is_null())
        .unwrap_or(&data["origin"]);
    let mut out = json!({"cached": cached, "model": model});
    if args.segments_only == Some(true) {
        // Providers can return partial timings, and the segment list has its own
        // storage limit. Only claim coverage when it reproduces the saved text.
        let text = data["text"].as_str().unwrap_or_default();
        let words = data["segments"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s["text"].as_str())
            .flat_map(str::split_whitespace);
        out["segments_complete"] = json!(!text.is_empty() && words.eq(text.split_whitespace()));
    } else {
        out["transcript"] = data["text"].take();
    }
    if args.timed() {
        out["segments"] = data["segments"].take();
    }
    out
}

async fn recognize(
    app: &App,
    account: &Account,
    r: Recording,
    bytes: &[u8],
    mime: &str,
    mode: external::Mode,
) -> Result<Option<Value>> {
    let provider = app.config.speech_provider();
    ensure!(provider != "off", UNCONFIGURED);
    ensure!(bytes.len() <= external::MAX_BYTES, "MEDIA_TOO_LARGE");
    ensure!(!bytes.is_empty(), "NO_AUDIO");
    let mime = mime
        .split(';')
        .next()
        .unwrap_or(mime)
        .trim()
        .to_ascii_lowercase();
    match provider {
        "external" => {
            app.audited(external::recognize(app, account, r, bytes, &mime, mode))
                .await
        }
        #[cfg(feature = "local-asr")]
        "local" => {
            let timed = matches!(mode, external::Mode::Explicit { timed: true, .. });
            local::recognize(app, bytes, &mime, timed).await.map(Some)
        }
        #[cfg(not(feature = "local-asr"))]
        "local" => bail!(crate::LOCAL_ASR_UNAVAILABLE),
        _ => bail!(UNCONFIGURED),
    }
}

pub(crate) async fn transcribe(
    app: &App,
    account: &Account,
    r: Recording,
    observed: std::time::Instant,
    load: impl Future<Output = Result<Vec<u8>>>,
    mime: &str,
    args: &Media,
) -> Result<Value> {
    ensure!(!args.focused(), "NO_AUDIO: visual_only");
    let _upload = external::reserve(&app.events, &account.label, r).await;
    // Another upload may have filled the cache while we waited.
    if let Some(hit) = r.cached_media(app, account, args)? {
        return Ok(hit);
    }
    r.check_document(app, &account.label, observed)?;
    let force = args.force.unwrap_or(false);
    if !force && app.config.speech_provider() == "external" {
        external::check_retry(app, &account.label, r)?;
    }
    let timed = args.timed();
    let mode = external::Mode::Explicit {
        timed,
        force,
        observed,
    };
    let bytes = load.await?;
    let Some(data) = recognize(app, account, r, &bytes, mime, mode).await? else {
        return r
            .cached_media(app, account, args)?
            .context("TRANSCRIBE_FAILED");
    };
    app.mirror
        .save_recording(&account.label, r.chat, r.id, r.source, observed, &data)?;
    Ok(media_fields(data, false, args))
}

const READ_REQUESTS: usize = 5;
const READ_WAIT: Duration = Duration::from_secs(5);
const RESPONSE_RESERVE: Duration = Duration::from_secs(1);

struct Budget {
    started: Instant,
    deadline: Option<Instant>,
    used: usize,
}
impl Budget {
    fn remaining(&mut self, timeout: Duration) -> Option<Duration> {
        if self.used >= READ_REQUESTS {
            return None;
        }
        let now = Instant::now();
        let deadline = self.deadline.get_or_insert_with(|| {
            (now + READ_WAIT).min(self.started + timeout.saturating_sub(RESPONSE_RESERVE))
        });
        if *deadline <= now {
            return None;
        }
        self.used += 1;
        Some(*deadline - now)
    }
}
tokio::task_local! { static READ:Mutex<Budget>; }
pub async fn read_scope<T>(f: impl Future<Output = T>) -> T {
    let budget = Budget {
        started: Instant::now(),
        deadline: None,
        used: 0,
    };
    READ.scope(Mutex::new(budget), f).await
}

async fn recognize_on_read(
    app: &App,
    account: &Account,
    r: Recording,
    sync: bool,
) -> Result<Value, Value> {
    // Keep this flight available to other readers until the verified result
    // is in the mirror. Polling Shared consumes the polled handle.
    let flight = telegram::request(app, account, r, false);
    let response = flight.clone().await?;
    let result: Result<Value> = async {
        if let Some(text) = response {
            r.verify(app, account, false).await?;
            let data = json!({"text":text,"origin":"telegram","model":"telegram"});
            if !sync {
                return Ok(data);
            }
            r.save_auto(app, &account.label, &data, false)?;
        }
        r.for_read(app, account, false)?
            .context("STALE_RECORDING: recording changed")
    }
    .await;
    result.map_err(|e| {
        app.rpc_error(account, &e);
        crate::failure(&e)["error"].take()
    })
}

fn read_error(error: &Value) -> Option<&str> {
    match error["code"].as_str() {
        Some("PREMIUM_REQUIRED" | "PREMIUM_ACCOUNT_REQUIRED") => None,
        Some(code) if code == "STALE_RECORDING" || error["retry_after_sec"].is_number() => {
            Some(code)
        }
        _ => Some("TRANSCRIBE_FAILED"),
    }
}

fn suggest(app: &App, account: &Account, row: &mut Value, r: Recording) {
    let provider = app.config.speech_provider();
    if provider == "off" {
        row["transcript_skipped"] = json!("unconfigured");
        return;
    }
    if provider == "external" {
        match external::retry_remaining(app, &account.label, r) {
            Ok(0) => (),
            Ok(seconds) => {
                row["transcript_skipped"] = json!("retry_later");
                row["retry_in_sec"] = json!(seconds);
                return;
            }
            Err(_) => {
                row["transcript_error"] = json!("TRANSCRIPT_CACHE_FAILED");
                return;
            }
        }
    }
    let mut args =
        json!({"action":"transcribe","account":account.label,"chat":r.chat,"msg_id":r.id});
    if let Some(topic) = r.topic {
        args["topic_id"] = json!(topic);
    }
    row["transcribe"] = json!({
        "tool":format!("{}media",app.config.prefix), "args":args,
        "provider":provider, "uploads_audio":provider=="external"
    });
}

// Only direct history results have their final set of rows here. A nested
// batch step can still filter, project or truncate messages before returning.
pub(crate) fn suggest_batches(data: &mut Value) {
    let mut groups = BTreeMap::new();
    let chats = std::iter::once(&*data).chain(data["chats"].as_array().into_iter().flatten());
    for chat in chats {
        for row in chat["messages"].as_array().into_iter().flatten() {
            let Some(hint) = row.get("transcribe") else {
                continue;
            };
            let args = &hint["args"];
            let (Some(account), Some(chat), Some(id)) = (
                args["account"].as_str(),
                args["chat"].as_i64(),
                args["msg_id"].as_i64(),
            ) else {
                continue;
            };
            let scope = (account, chat, args["topic_id"].as_i64());
            let (_, ids) = groups.entry(scope).or_insert_with(|| (hint, Vec::new()));
            if !ids.contains(&id) {
                ids.push(id);
            }
        }
    }
    let mut calls = Vec::new();
    for (hint, ids) in groups.into_values() {
        for chunk in ids.chunks(crate::media::TRANSCRIBE_LIMIT) {
            let mut call = hint.clone();
            let args = call["args"].as_object_mut().unwrap();
            args.remove("msg_id");
            args.insert("msg_ids".into(), json!(chunk));
            calls.push(call);
        }
    }
    if !calls.is_empty() {
        data["batch_transcribe"] = Value::Array(calls);
    }
}

pub(crate) async fn enrich(app: &App, account: &Account, row: &mut Value, args: &Messages) {
    if !app.config.flag("TELEGRAM_INCLUDE_TRANSCRIPTS", true)
        || !matches!(
            kind(row),
            "voice" | "video_note" | "audio" | "video" | "animation"
        )
    {
        return;
    }
    let Some(r) = Recording::from_row(row) else {
        return;
    };
    if !app.config.allows(r.chat, r.topic) {
        return;
    }
    let sync = args.sync_to_db.unwrap_or(true);
    let current = || r.current(app, &account.label, sync, false);
    let mut data = match r.for_read(app, account, false) {
        Ok(Some(data)) => data,
        Err(_) => {
            row["transcript_error"] = json!("TRANSCRIPT_CACHE_FAILED");
            return;
        }
        Ok(None) => {
            if r.note.is_none() || !app.enabled("messages") || !app.enabled("media") {
                return;
            }
            if current().is_err() {
                row["transcript_error"] = json!("STALE_RECORDING");
                return;
            }
            if r.note != Some(Note::Voice) || !app.config.flag("TELEGRAM_TRANSCRIBE_ON_READ", false)
            {
                suggest(app, account, row, r);
                return;
            }
            let tool_timeout =
                Duration::from_secs(app.config.number("TELEGRAM_TOOL_TIMEOUT_SECONDS", 55) as u64);
            let Some(left) = READ
                .try_with(|b| b.lock().unwrap().remaining(tool_timeout))
                .ok()
                .flatten()
            else {
                row["transcript_skipped"] = json!("limit");
                suggest(app, account, row, r);
                return;
            };
            match timeout(left, recognize_on_read(app, account, r, sync)).await {
                Ok(Ok(data)) => data,
                Ok(Err(error)) => {
                    if error["code"] != "STALE_RECORDING" && current().is_ok() {
                        suggest(app, account, row, r);
                    }
                    if let Some(code) = read_error(&error) {
                        row["transcript_error"] = json!(code);
                    }
                    return;
                }
                Err(_) => {
                    row["transcript_skipped"] = json!("timeout");
                    if current().is_ok() {
                        suggest(app, account, row, r);
                    }
                    return;
                }
            }
        }
    };
    if current().is_err() {
        row["transcript_error"] = json!("STALE_RECORDING");
        return;
    }
    row["transcript"] = data["text"].take();
    if args.includes(Include::TranscriptSource) {
        row["transcript_source"] = data["origin"].take();
    }
}

#[cfg(test)]
mod tests;
