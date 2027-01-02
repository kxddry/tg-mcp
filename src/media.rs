use crate::catalog::{Media, MediaAction, MediaTarget, Peer};
use crate::preview::INPUT_LIMIT;
use crate::{Account, App, Output, session, speech};
use anyhow::{Context, Result, bail, ensure};
use grammers_client::{
    media::{Document, Downloadable, Media as Attachment},
    session::types::PeerId,
    tl,
};
use serde_json::{Value, json};
use std::{collections::VecDeque, time::Duration};
use tokio::time::{Instant, timeout_at};

mod cache;
pub(crate) use cache::VideoCache;
mod compact;
pub(crate) use compact::compact;
mod images;
mod sources;
const MIB: usize = 1024 * 1024;
const INVALID: &str = "INVALID_ARGUMENT: invalid media selection";
const NO_MEDIA: &str = "NO_MEDIA: no downloadable media";
const TOO_BIG: &str = "MEDIA_TOO_LARGE: preview input exceeds byte limit";
const TEMPORARY: &str = "TEMPORARY_MEDIA: disappearing media only supports local previews";

const SHEET_LIMIT: usize = 16;
pub(crate) const TRANSCRIBE_LIMIT: usize = 10;
const RETURN_MARGIN: Duration = Duration::from_millis(500);

impl Media {
    pub(crate) fn timed(&self) -> bool {
        self.timestamps == Some(true) || self.segments_only == Some(true)
    }

    fn document_controls(&self) -> bool {
        self.query.is_some() || self.pages.is_some() || self.excerpt_chars.is_some()
    }

    pub(crate) fn focused(&self) -> bool {
        self.at_sec.is_some()
            || self.start_sec.is_some()
            || self.end_sec.is_some()
            || self.frames.is_some()
    }

    fn selector_count(&self) -> usize {
        [
            self.msg_id.is_some(),
            self.story_id.is_some(),
            self.profile_photo_index.is_some(),
            self.msg_ids.is_some(),
            self.story_ids.is_some(),
            self.targets.is_some(),
        ]
        .into_iter()
        .filter(|selected| *selected)
        .count()
    }
}

fn validate(a: &Media) -> Result<MediaAction> {
    let act = a.action.unwrap_or(MediaAction::Info);
    let single = a.msg_id.is_some() || a.story_id.is_some();
    if a.focused() {
        ensure!(act == MediaAction::Inspect && single, INVALID);
        crate::preview::validate_video(a)?;
    }
    if a.document_controls() {
        ensure!(
            act == MediaAction::Inspect
                && single
                && !a.focused()
                && !a.timed()
                && a.force != Some(true),
            "INVALID_ARGUMENT: query, pages and excerpt_chars require a single document inspection"
        );
        crate::preview::validate_document(a)?;
    }
    if a.include_segments.is_some() {
        ensure!(
            a.focused(),
            "INVALID_ARGUMENT: include_segments requires visual inspection controls"
        );
    }
    if a.timed() {
        ensure!(
            single
                && !a.focused()
                && a.timestamps != Some(false)
                && matches!(act, MediaAction::Inspect | MediaAction::Transcribe),
            INVALID
        )
    }
    if a.force.unwrap_or(false) {
        ensure!(
            matches!(act, MediaAction::Inspect | MediaAction::Transcribe),
            INVALID
        )
    }
    ensure!(a.topic_id.is_none_or(|id| id > 0), INVALID);
    ensure!(a.subdir.is_none() || act == MediaAction::Download, INVALID);
    Ok(act)
}

fn targets(a: &Media, act: MediaAction) -> Result<(Vec<MediaTarget>, bool)> {
    ensure!(a.selector_count() == 1, INVALID);
    ensure!(
        act != MediaAction::Download || a.msg_ids.is_none(),
        "INVALID_ARGUMENT: download exports one file. For voice and video notes use action=transcribe with up to {TRANSCRIBE_LIMIT} msg_ids and omit subdir"
    );
    let check_len = |len| -> Result<()> {
        let limit = match act {
            MediaAction::Info => 30,
            MediaAction::Transcribe => TRANSCRIBE_LIMIT,
            MediaAction::Sheet => SHEET_LIMIT,
            _ => bail!("{INVALID}"),
        };
        ensure!((1..=limit).contains(&len), INVALID);
        Ok(())
    };
    let mut items = if let Some(targets) = &a.targets {
        check_len(targets.len())?;
        targets.clone()
    } else if let Some(ids) = &a.msg_ids {
        check_len(ids.len())?;
        ids.iter()
            .map(|&id| MediaTarget {
                msg_id: Some(id),
                ..Default::default()
            })
            .collect()
    } else if let Some(ids) = &a.story_ids {
        check_len(ids.len())?;
        ids.iter()
            .map(|&id| MediaTarget {
                story_id: Some(id),
                ..Default::default()
            })
            .collect()
    } else {
        vec![MediaTarget {
            msg_id: a.msg_id,
            story_id: a.story_id,
            profile_photo_index: a.profile_photo_index,
            ..Default::default()
        }]
    };
    for item in &mut items {
        if item.chat.is_none() {
            item.chat.clone_from(&a.chat);
        }
        ensure!(item.chat.is_some(), INVALID);
        ensure!(
            !matches!(item.account.as_deref(), Some("all" | "*" | "")),
            INVALID
        );
        if let Some(topic) = a.topic_id {
            ensure!(item.topic_id.is_none_or(|id| id == topic), INVALID);
            item.topic_id = Some(topic);
        }
        match (item.msg_id, item.story_id, item.profile_photo_index) {
            (Some(id), None, None) => {
                ensure!(id > 0 && item.topic_id.is_none_or(|t| t > 0), INVALID)
            }
            (None, Some(id), None) => ensure!(id > 0 && item.topic_id.is_none(), INVALID),
            (None, None, Some(index)) => ensure!(index >= 0 && item.topic_id.is_none(), INVALID),
            _ => bail!("{INVALID}"),
        }
    }
    let batch = a.targets.is_some() || a.msg_ids.is_some() || a.story_ids.is_some();
    Ok((items, batch))
}

struct Source {
    chat: i64,
    id: i32,
    observed: std::time::Instant,
    media: Attachment,
    info: Value,
}
fn document(m: &Attachment) -> Option<&Document> {
    match m {
        Attachment::Document(d) => Some(d),
        Attachment::Sticker(s) => Some(&s.document),
        _ => None,
    }
}
impl Source {
    fn temporary(&self) -> bool {
        !self.info["ttl_period"].is_null() || !self.info["ttl_seconds"].is_null()
    }

    fn new(chat: i64, id: i32, media: Attachment, caption: &str, mut info: Value) -> Result<Self> {
        let (target, index) = match id.cmp(&0) {
            std::cmp::Ordering::Less => ("story", json!(-id)),
            std::cmp::Ordering::Greater => ("message", json!(id)),
            _ => ("profile_photo", info["profile_photo_index"].clone()),
        };
        info["target_type"] = json!(target);
        info["target"] = json!(format!("{target}_{index}"));
        info["chat_id"] = json!(chat);
        if !caption.is_empty() {
            info["caption"] = json!(crate::record::text(caption))
        }
        if let Some(d) = document(&media) {
            let Some(tl::enums::Document::Document(raw)) = &d.raw.document else {
                bail!("{NO_MEDIA}")
            };
            ensure!(usize::try_from(raw.size).is_ok(), NO_MEDIA);
            crate::record::attachment_fields(&mut info, &d.raw, raw);
        } else if let Attachment::Photo(p) = &media {
            ensure!(
                matches!(p.raw.photo, Some(tl::enums::Photo::Photo(_))),
                "{NO_MEDIA}"
            );
            info["type"] = json!("photo");
            info["mime_type"] = json!("image/jpeg");
            if let Some(ttl) = p.ttl_seconds() {
                info["ttl_seconds"] = json!(ttl);
            } else if info["ttl_period"].is_null() && p.id() != 0 {
                info["source_id"] = json!(p.id());
            }
        } else {
            info["type"] = json!(match &media {
                Attachment::Poll(_) => "poll",
                Attachment::Contact(_) => "contact",
                Attachment::WebPage(_) => "webpage",
                Attachment::Dice(_) => "dice",
                Attachment::Venue(_) => "venue",
                _ => "geo",
            });
        }
        if let Some(size) = media.size() {
            info["size"] = json!(size)
        }
        Ok(Self {
            chat,
            id,
            observed: std::time::Instant::now(),
            media,
            info,
        })
    }
}
fn complete(size: usize, expected: Option<usize>) -> Result<()> {
    ensure!(
        size > 0 && expected.is_none_or(|n| size == n),
        "DOWNLOAD_FAILED: incomplete transfer"
    );
    Ok(())
}

async fn bytes(account: &Account, media: &impl Downloadable, cap: usize) -> Result<Vec<u8>> {
    let expected = media.size();
    ensure!(expected.is_none_or(|n| n <= cap), "{TOO_BIG}");
    if let Some(data) = media.to_data() {
        ensure!(data.len() <= cap, TOO_BIG);
        complete(data.len(), expected)?;
        return Ok(data);
    }
    ensure!(media.to_raw_input_location().is_some(), NO_MEDIA);
    let mut it = account.client.iter_download(media);
    let mut buf = Vec::with_capacity(expected.unwrap_or_default());
    while let Some(chunk) = it.next().await? {
        ensure!(chunk.len() <= cap - buf.len(), "{TOO_BIG}");
        buf.extend_from_slice(&chunk);
    }
    complete(buf.len(), expected)?;
    Ok(buf)
}

#[cfg(any(unix, windows))]
async fn download(app: &App, account: &Account, s: &Source, a: &Media) -> Result<Output> {
    use tokio::io::AsyncWriteExt;
    ensure!(s.media.to_raw_input_location().is_some(), "{NO_MEDIA}");
    let expected = s
        .media
        .size()
        .filter(|&size| size > 0)
        .context("DOWNLOAD_FAILED: missing media size")?;
    let ext = mime_guess::get_mime_extensions_str(s.info["mime_type"].as_str().unwrap_or(""))
        .and_then(|xs| xs.first())
        .copied()
        .unwrap_or("bin");
    let fallback = format!("media.{ext}");
    let name: String = s.info["filename"]
        .as_str()
        .unwrap_or(&fallback)
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || ".-_".contains(c) {
                c
            } else {
                '_'
            }
        })
        .take(140)
        .collect();
    let name = format!(
        "{}_{}_{}",
        s.chat,
        s.info["target"].as_str().context(INVALID)?,
        name
    );
    app.audit("media", &account.label, s.chat, "download")?;
    let stage = crate::transfer::Stage::new(&app.config, a.subdir.as_deref().unwrap_or(""), &name)?;
    let mut file = tokio::fs::File::from_std(stage.file.try_clone()?);
    let mut it = account.client.iter_download(&s.media);
    let mut size = 0usize;
    while let Some(chunk) = it.next().await? {
        size = size
            .checked_add(chunk.len())
            .context("DOWNLOAD_FAILED: size overflow")?;
        ensure!(size <= expected, "DOWNLOAD_FAILED: inconsistent size");
        file.write_all(&chunk).await?;
    }
    file.flush().await?;
    drop(file);
    complete(size, Some(expected))?;
    let cfg = app.config.clone();
    let path = tokio::task::spawn_blocking(move || stage.commit(&cfg)).await??;
    Ok(Output::new(json!({"path":path,"size":size,"media":s.info})))
}
fn merge(to: &mut Value, from: Value) {
    if let Value::Object(fields) = from {
        to.as_object_mut().unwrap().extend(fields);
    }
}
async fn process(
    app: &App,
    account: &Account,
    s: Source,
    a: &Media,
    act: MediaAction,
) -> Result<Output> {
    process_with(app, account, s, a, act, async |media, cap| {
        bytes(account, media, cap).await
    })
    .await
}

async fn process_with(
    app: &App,
    account: &Account,
    s: Source,
    a: &Media,
    act: MediaAction,
    load: impl AsyncFnOnce(&Attachment, usize) -> Result<Vec<u8>>,
) -> Result<Output> {
    if act == MediaAction::Info {
        return Ok(Output::new(s.info));
    }
    if act == MediaAction::Download {
        ensure!(!s.temporary(), TEMPORARY);
        #[cfg(any(unix, windows))]
        return download(app, account, &s, a).await;
        #[cfg(not(any(unix, windows)))]
        bail!("DOWNLOAD_DISABLED: descriptor sandbox unavailable");
    }
    let kind = s.info["type"].as_str().context(NO_MEDIA)?;
    let mime = s.info["mime_type"].as_str().context(NO_MEDIA)?.to_owned();
    let video = mime.starts_with("video/")
        || mime == "image/gif"
        || matches!(kind, "video" | "video_note" | "animation");
    let speech = video || matches!(kind, "audio" | "voice");
    let timestamps = a.timed();
    // A request to search a document must never start recognition on a video.
    ensure!(
        !a.document_controls() || (!speech && !mime.starts_with("image/")),
        "INVALID_ARGUMENT: document controls require a text document"
    );
    ensure!(!a.focused() || video, INVALID);
    ensure!(
        speech || !(act == MediaAction::Transcribe || timestamps),
        "{INVALID}"
    );
    let mut out = Output::new(s.info.clone());
    if act == MediaAction::View || (!speech && mime.starts_with("image/")) {
        ensure!(
            mime.starts_with("image/"),
            "NOT_IMAGE: use inspect for video"
        );
        let buf = load(&s.media, 20 * MIB).await?;
        let (jpeg, w, h) = images::preview(app, buf).await?;
        out.data["media"] = s.info;
        out.data["width"] = json!(w);
        out.data["height"] = json!(h);
        out.data["bytes"] = json!(jpeg.len());
        out.images.push(jpeg);
        return Ok(out);
    }
    let source = document(&s.media).context(NO_MEDIA)?.id();
    ensure!(source != 0, NO_MEDIA);
    let grid = act == MediaAction::Inspect && video;
    let temporary = s.temporary();
    ensure!(!temporary || !speech || (grid && !timestamps), TEMPORARY);
    let recording = speech::Recording::document(s.chat, s.id, source);
    let cached = if speech && !temporary {
        recording.cached_media(app, account, a)?
    } else {
        None
    };
    if speech && !grid && cached.is_none() {
        ensure!(app.config.speech_provider() != "off", speech::UNCONFIGURED);
    }
    let preview_bytes = if grid {
        let need_audio =
            !temporary && !a.focused() && cached.is_none() && app.config.speech_provider() != "off";
        let (preview, buf, hit) = match cache::video(app, account, &s, a, source, need_audio).await
        {
            Ok(value) => value,
            Err(error) if !a.focused() && !timestamps => {
                let detail = crate::failure(&error)["error"].clone();
                if !matches!(
                    detail["code"].as_str(),
                    Some(
                        "FFMPEG_UNAVAILABLE"
                            | "VIDEO_UNSUPPORTED"
                            | "VIDEO_DECODE_FAILED"
                            | "VIDEO_FRAME_UNAVAILABLE"
                    )
                ) {
                    return Err(error);
                }
                let Some(thumb) = document(&s.media)
                    .and_then(|d| d.thumbs().into_iter().max_by_key(|t| t.size()))
                else {
                    return Err(error);
                };
                let buf = bytes(account, &thumb, 15 * MIB).await?;
                let (jpeg, w, h) = images::preview(app, buf).await?;
                out.images.push(jpeg);
                out.data["video_frames_skipped"] = detail;
                out.data["thumbnail"] = json!({"width":w,"height":h});
                out.meta["truncated"] = json!(true);
                return Ok(out);
            }
            Err(e) => return Err(e),
        };
        merge(&mut out.data, preview.data);
        out.data["video_cached"] = json!(hit);
        out.images = preview.images;
        out.meta = preview.meta;
        Some(buf)
    } else {
        None
    };
    if !speech {
        let buf = load(&s.media, INPUT_LIMIT).await?;
        let name = s.info["filename"].as_str().unwrap_or("").to_owned();
        let permit = app.decoder.clone().acquire_owned().await?;
        let selection = crate::preview::Selection::new(a)?;
        let mut doc = tokio::task::spawn_blocking(move || {
            let _permit = permit;
            crate::preview::document(&buf, &name, &mime, &selection)
        })
        .await??;
        if let Some(truncated) = doc.as_object_mut().and_then(|o| o.remove("truncated")) {
            out.meta["truncated"] = truncated;
        }
        merge(&mut out.data, doc);
    } else if temporary {
        out.data["transcribe_skipped"] = json!("temporary_media");
    } else if grid && out.data["has_audio"] == false {
        out.data["transcribe_skipped"] = json!("no_audio");
    } else if a.focused() {
        out.data["transcribe_skipped"] = json!("visual_only");
        if let Some(t) = cached
            && let Some(segments) = t["segments"].as_array()
        {
            let start = a.at_sec.or(a.start_sec).unwrap_or_default();
            let end = a.end_sec.unwrap_or(f64::INFINITY);
            let selected: Vec<_> = segments
                .iter()
                .filter(|v| {
                    v["end"].as_f64().is_some_and(|e| e > start)
                        && v["start"].as_f64().is_some_and(|b| {
                            if a.at_sec.is_some() {
                                b <= start
                            } else {
                                b < end
                            }
                        })
                })
                .collect();
            if !selected.is_empty() {
                out.data["segments"] = json!(selected);
                out.data["cached"] = json!(true);
            }
        }
    } else if let Some(t) = cached {
        merge(&mut out.data, t);
    } else {
        // Let the document lock and cache lookup precede the audio download.
        let audio = async {
            match preview_bytes {
                Some(buf) => Ok(buf),
                None => load(&s.media, INPUT_LIMIT).await,
            }
        };
        match speech::transcribe(app, account, recording, s.observed, audio, &mime, a).await {
            Ok(t) => merge(&mut out.data, t),
            Err(e) if grid => out.data["transcribe_error"] = crate::failure(&e)["error"].clone(),
            Err(e) => return Err(e),
        }
    }
    Ok(out)
}

fn group_failure(error: anyhow::Error, count: usize) -> Vec<Result<Source>> {
    // Keep the original error for rate-limit accounting and retry_after_sec.
    // Subsequent items only need the public details of a non-rate-limit error.
    let detail = crate::failure(&error)["error"].take();
    let code = detail["code"].as_str().unwrap_or("REQUEST_FAILED");
    let message = detail["message"].as_str().unwrap_or_default();
    std::iter::once(Err(error))
        .chain((1..count).map(|_| Err(anyhow::anyhow!("{code}: {message}"))))
        .collect()
}

// A grouped read keeps its original account, even if a session is replaced
// before the remaining items are processed.
struct Job {
    target: MediaTarget,
    ready: Option<(Account, Result<Source>)>,
}

async fn fetch(
    app: &App,
    account: &Account,
    default: &str,
    t: &MediaTarget,
    pending: &mut VecDeque<Job>,
) -> Result<Source> {
    let mut group = vec![t];
    let mut slots = Vec::new();
    if t.profile_photo_index.is_none() {
        for Job {
            target: other,
            ready,
        } in pending
        {
            if ready.is_none()
                && other.account.as_deref().unwrap_or(default) == account.label
                && other.chat == t.chat
                && other.profile_photo_index.is_none()
                && other.msg_id.is_some() == t.msg_id.is_some()
            {
                group.push(other);
                slots.push(ready);
            }
        }
    }
    if slots.is_empty() {
        return sources::fetch(app, account, t).await;
    }
    let results = match sources::group(app, account, &group).await {
        Ok(results) => results,
        Err(e) => group_failure(e, group.len()),
    };
    let mut results = results.into_iter();
    let first = results.next().context(NO_MEDIA)?;
    for (slot, result) in slots.into_iter().zip(results) {
        *slot = Some((account.clone(), result));
    }
    first
}

#[derive(Default)]
struct Batch {
    items: Vec<Value>,
    errors: Vec<Value>,
    tiles: Vec<image::RgbImage>,
    limited: bool,
    timed_out: bool,
}

// Leave time to return successful items before the outer tool timeout. The
// provider may have accepted the interrupted upload. Its retry hold remains.
async fn attempt(
    deadline: Option<Instant>,
    request: impl Future<Output = Result<Output>>,
) -> Result<Output> {
    let Some(end) = deadline else {
        return request.await;
    };
    timeout_at(end, request).await.context(
        "TRANSCRIBE_UNCONFIRMED: speech request timed out. Check cached text before retrying. The provider may have billed the upload."
    )?
}

impl Batch {
    async fn process(
        &mut self,
        app: &App,
        account: &Account,
        s: Source,
        a: &Media,
        act: MediaAction,
    ) -> Result<Output> {
        if act != MediaAction::Sheet {
            return process(app, account, s, a, act).await;
        }
        self.tiles.push(images::tile(app, account, &s).await?);
        let mut out = Output::new(s.info);
        out.data["tile"] = json!(self.tiles.len());
        Ok(out)
    }

    fn push(
        &mut self,
        label: &str,
        result: Result<Output>,
        describe: impl FnOnce() -> Value,
    ) -> bool {
        let index = self.items.len() + self.errors.len();
        match result {
            Ok(mut out) => {
                out.data["account"] = json!(label);
                out.data["index"] = json!(index);
                self.items.push(out.data);
                true
            }
            Err(err) => {
                let mut detail = describe();
                detail["account"] = json!(label);
                detail["index"] = json!(index);
                detail["error"] = crate::failure(&err)["error"].take();
                self.limited = crate::rate::is_flood_wait(&err) || err.is::<crate::rate::Limited>();
                self.timed_out = detail["error"]["code"] == "TRANSCRIBE_UNCONFIRMED";
                self.errors.push(detail);
                !self.limited && !self.timed_out
            }
        }
    }

    async fn finish(
        self,
        app: &App,
        label: &str,
        act: MediaAction,
        total: usize,
        page: Option<sources::Page<'_>>,
    ) -> Result<Output> {
        let scanned = self.items.len() + self.errors.len();
        let source = page.as_ref().map_or("targets", |page| page.name);
        let retry_page = self.limited && page.is_some();
        let cursor = page.and_then(|page| {
            if retry_page {
                page.current.map(str::to_owned)
            } else {
                page.next
                    .map(|next| app.save_media_position(next.scope, next.offset))
            }
        });
        let truncated = cursor.is_some() || scanned < total || retry_page || self.timed_out;
        let summary = crate::batch::summary(total, self.items.len(), self.errors.len(), truncated);
        let mut out = Output::new(json!({
            "action":act, "source":source, "count":self.items.len(), "items":self.items,
            "errors":self.errors, "rate_limited_remaining":if self.limited {total-scanned} else {0},
        }))
        .with_meta(json!({
            "account":label, "returned":self.items.len(), "scanned":scanned,
            "truncated":truncated, "summary":summary,
        }));
        if self.timed_out {
            out.meta["stopped_reason"] = json!("timeout_budget");
            if scanned < total {
                out.meta["next_index"] = json!(scanned);
            }
        } else if self.limited {
            out.meta["stopped_reason"] = json!("rate_limited");
            if let Some(last) = self.errors.last()
                && last["error"]["retry_after_sec"].is_number()
            {
                out.meta["retry_after_sec"] = last["error"]["retry_after_sec"].clone();
            }
        }
        if retry_page {
            out.meta["retry_page"] = json!(true);
        }
        if let Some(next) = cursor {
            out.meta["next_cursor"] = json!(next)
        }
        if !self.tiles.is_empty() {
            images::sheet(app, &mut out, self.tiles).await?
        }
        Ok(out)
    }
}

pub(crate) async fn run(app: &App, default: &str, a: &Media) -> Result<Output> {
    let act = validate(a)?;
    ensure!(
        act != MediaAction::Download || app.config.allow_download,
        "DOWNLOAD_DISABLED: explicit media grant required"
    );
    let mut batch = Batch::default();
    if let Some(listing) = sources::Listing::select(a, act)? {
        let account = app.account(default)?;
        let (items, page) = listing
            .load(app, &account, a)
            .await
            .inspect_err(|error| app.rpc_error(&account, error))?;
        let total = items.len();
        for s in items {
            let info = s.info.clone();
            let result = batch
                .process(app, &account, s, a, act)
                .await
                .inspect_err(|error| app.rpc_error(&account, error));
            if !batch.push(default, result, || info) {
                break;
            }
        }
        return batch.finish(app, default, act, total, Some(page)).await;
    }

    ensure!(a.cursor.is_none() && a.limit.is_none(), INVALID);
    let (items, multiple) = targets(a, act)?;
    let deadline = (multiple
        && act == MediaAction::Transcribe
        && app.config.speech_provider() == "external")
        .then(|| {
            let budget =
                Duration::from_secs(app.config.number("TELEGRAM_TOOL_TIMEOUT_SECONDS", 55) as u64);
            Instant::now() + budget.saturating_sub(RETURN_MARGIN)
        });
    let total = items.len();
    let mut labels = items
        .iter()
        .map(|t| t.account.as_deref().unwrap_or(default));
    let first = labels.next().context(INVALID)?;
    let result_label = if labels.all(|label| label == first) {
        first
    } else {
        "multi"
    }
    .to_owned();
    let mut pending = items
        .into_iter()
        .map(|target| Job {
            target,
            ready: None,
        })
        .collect::<VecDeque<_>>();
    while let Some(Job { target, ready }) = pending.pop_front() {
        if deadline.is_some_and(|end| Instant::now() >= end) {
            batch.timed_out = true;
            break;
        }
        let label = target.account.as_deref().unwrap_or(default);
        let result = attempt(deadline, async {
            let (account, source) = match ready {
                Some(loaded) => loaded,
                None => {
                    let account = app.account(label)?;
                    let result = fetch(app, &account, default, &target, &mut pending).await;
                    (account, result)
                }
            };
            match source {
                Ok(s) => batch.process(app, &account, s, a, act).await,
                Err(error) => Err(error),
            }
            .inspect_err(|error| app.rpc_error(&account, error))
        })
        .await;
        if !multiple && act != MediaAction::Sheet {
            let mut out = result?;
            out.meta["account"] = json!(label);
            return Ok(out);
        }
        if !batch.push(label, result, || {
            let mut detail = json!(target);
            if let Some(fields) = detail.as_object_mut() {
                fields.retain(|_, v| !v.is_null());
            }
            detail
        }) {
            break;
        }
    }
    batch.finish(app, &result_label, act, total, None).await
}

#[cfg(test)]
mod tests;
