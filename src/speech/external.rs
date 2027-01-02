use super::*;
use reqwest::multipart::{Form, Part};
use std::sync::{Arc, Weak};
use tokio::{
    fs,
    sync::{Mutex as AsyncMutex, OwnedMutexGuard},
};

const DIARIZE: &str = "gpt-4o-transcribe-diarize";
pub(super) const MAX_BYTES: usize = 25 * 1024 * 1024;
const MAX_RESPONSE: usize = 8 * 1024 * 1024;
const MAX_SEGMENTS: usize = 2000;
const MAX_SEGMENT_BYTES: usize = 256 * 1024;
const RETRY_SECONDS: i64 = 120;
const DAY: f64 = 86400.;

pub(super) type Key = (String, i64, i32, i64);
pub(super) type Uploads = HashMap<Key, Weak<AsyncMutex<()>>>;

// Explicit reads and background jobs use the same document cache key. The
// caller holds this guard from the final cache lookup through the cache write.
pub(super) async fn reserve(events: &Events, label: &str, r: Recording) -> OwnedMutexGuard<()> {
    let lock = {
        let mut uploads = events.speech().uploads.lock().unwrap();
        uploads.retain(|_, guard| guard.strong_count() > 0);
        let slot = uploads.entry(r.key(label)).or_default();
        slot.upgrade().unwrap_or_else(|| {
            let lock = Arc::new(AsyncMutex::new(()));
            *slot = Arc::downgrade(&lock);
            lock
        })
    };
    lock.lock_owned().await
}

pub(super) fn retry_remaining(app: &App, label: &str, r: Recording) -> Result<u64> {
    let key = crate::mirror::speech_key(label, r.chat, r.id, r.source);
    remaining(&*app.mirror.lock()?, &key)
}

pub(super) fn check_retry(app: &App, label: &str, r: Recording) -> Result<()> {
    check_window(retry_remaining(app, label, r)?)
}

fn remaining(db: &rusqlite::Connection, key: &str) -> Result<u64> {
    let seconds: Option<f64> = db.query_row(
        "SELECT unixepoch(updated_at,'subsec') - unixepoch('now','subsec') + ? FROM sync_state WHERE key=?",
        params![RETRY_SECONDS, key],
        |row| row.get(0),
    ).optional()?;
    Ok(seconds.unwrap_or_default().max(0.0).ceil() as u64)
}

fn check_window(seconds: u64) -> Result<()> {
    ensure!(
        seconds == 0,
        "TRANSCRIBE_RETRY_LATER: previous upload may have been billed, retry in {seconds} seconds"
    );
    Ok(())
}

fn segments(raw: &Value, offset: f64, model: &str) -> Vec<Value> {
    if !(0.0..=DAY).contains(&offset) {
        return vec![];
    }
    let mut list: Vec<_> = raw
        .as_array()
        .into_iter()
        .flatten()
        .take(5000)
        .filter_map(|s| {
            let (start, end) = (s["start"].as_f64()?, s["end"].as_f64()?);
            let text = s["text"].as_str()?;
            if start < 0. || end < start || end + offset > DAY || text.chars().count() > 8000 {
                return None;
            }
            let text = clean(text);
            if text.is_empty() || text.chars().count() > 2000 {
                return None;
            }
            let stamp = |t: f64| ((t + offset) * 1000.).round() / 1000.;
            let mut segment = json!({"start":stamp(start),"end":stamp(end),"text":text});
            if model == DIARIZE
                && let Some(s) = s["speaker"].as_str().filter(|s| s.chars().count() <= 8000)
            {
                let label: String = clean(s)
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ")
                    .chars()
                    .take(128)
                    .collect();
                if !label.is_empty() {
                    segment["speaker"] = json!(label)
                }
            }
            Some(segment)
        })
        .collect();
    list.sort_by(|a, b| {
        let cmp = |key: &str| {
            a[key]
                .as_f64()
                .unwrap()
                .total_cmp(&b[key].as_f64().unwrap())
        };
        cmp("start").then_with(|| cmp("end"))
    });
    let mut bytes = 2;
    list.truncate(MAX_SEGMENTS);
    list.into_iter()
        .take_while(|s| {
            bytes += s.to_string().len() + usize::from(bytes > 2);
            bytes <= MAX_SEGMENT_BYTES
        })
        .collect()
}

fn parse(v: &Value, model: &str, timed: bool, offset: f64) -> Result<Value> {
    result(v, model, timed, offset, "external")
}

pub(super) fn result(
    v: &Value,
    model: &str,
    timed: bool,
    offset: f64,
    origin: &str,
) -> Result<Value> {
    let text = clean(v["text"].as_str().unwrap_or(""));
    ensure!(
        !text.is_empty(),
        "EMPTY_TRANSCRIPT: service returned no speech"
    );
    let segments = segments(&v["segments"], offset, model);
    ensure!(
        !timed || !segments.is_empty(),
        "TIMESTAMPS_UNAVAILABLE: no valid speech segments"
    );
    Ok(json!({"text":text,"origin":origin,"model":model,"segments":segments}))
}

pub(super) async fn extract(bytes: &[u8]) -> Result<(Vec<u8>, f64)> {
    let dir = tempfile::tempdir()?;
    let input = dir.path().join("video");
    let output = dir.path().join("audio.mp3");
    fs::write(&input, bytes).await?;
    let command = |name: &str| -> Result<_> {
        let mut cmd = crate::decoder::command(name)?;
        cmd.args([
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            "mov,matroska,webm,avi,flv,mpeg,mpegts,ogg,gif",
            "-max_streams",
            "16",
        ]);
        Ok(cmd)
    };
    let deadline = Duration::from_secs(15);
    let probe = timeout(
        deadline,
        command("ffprobe")?
            .args([
                "-show_entries",
                "stream=codec_type,width,height,start_time,duration:format=start_time,duration",
                "-of",
                "json",
            ])
            .arg(&input)
            .output(),
    )
    .await??;
    ensure!(probe.status.success(), "NO_AUDIO: invalid video");
    let data: Value = serde_json::from_slice(&probe.stdout)?;
    let streams = data["streams"].as_array().context("NO_AUDIO")?;
    let number = |v: &Value| {
        v.as_str()
            .and_then(|s| s.parse::<f64>().ok())
            .unwrap_or_default()
    };
    let duration = number(&data["format"]["duration"]);
    ensure!(
        (0.0..=DAY).contains(&duration)
            && streams
                .iter()
                .all(|s| s["width"].as_u64().unwrap_or(0) <= 4096
                    && s["height"].as_u64().unwrap_or(0) <= 2160),
        "MEDIA_TOO_LARGE: video bounds"
    );
    let audio = streams
        .iter()
        .find(|s| s["codec_type"] == "audio")
        .context("NO_AUDIO")?;
    let length = number(&audio["duration"]);
    ensure!(
        length <= 3600. && (length > 0. || duration <= 3600.),
        "MEDIA_TOO_LARGE: audio exceeds one hour"
    );
    let offset = (number(&audio["start_time"]) - number(&data["format"]["start_time"])).max(0.);
    let status = timeout(
        deadline,
        command("ffmpeg")?
            .args(["-nostdin", "-i"])
            .arg(&input)
            .args([
                "-map",
                "0:a:0",
                "-vn",
                "-t",
                "3600",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "48k",
                "-map_metadata",
                "-1",
            ])
            .arg(&output)
            .status(),
    )
    .await??;
    ensure!(
        status.success() && fs::metadata(&output).await?.len() <= MAX_BYTES as u64,
        "NO_AUDIO: extraction failed"
    );
    Ok((fs::read(output).await?, offset))
}

pub(super) fn video(bytes: &[u8], mime: &str) -> bool {
    mime.starts_with("video/")
        || bytes.get(4..8) == Some(b"ftyp")
        || bytes.starts_with(&[0x1a, 0x45, 0xdf, 0xa3])
}

pub(super) enum Mode {
    Explicit {
        timed: bool,
        force: bool,
        observed: std::time::Instant,
    },
    Background,
}

// Recheck under the mirror's immediate transaction. The first lookup can
// predate a download, audio extraction or another process filling the cache.
fn begin_upload(app: &App, label: &str, r: Recording, mode: Mode) -> Result<Option<String>> {
    let key = crate::mirror::speech_key(label, r.chat, r.id, r.source);
    app.mirror.update(label, |db, _| {
        let (action, timed, force) = match mode {
            Mode::Explicit {
                observed,
                timed,
                force,
            } => {
                app.mirror
                    .check_recording(db, label, r.chat, r.id, r.source, observed)?;
                ("transcribe", timed, force)
            }
            Mode::Background => ("auto_transcribe", false, false),
        };
        if !force {
            if crate::mirror::Mirror::read_transcript(db, label, r.chat, r.id, r.source)?
                .and_then(|v| select(v, prefer(app), timed))
                .is_some()
            {
                return Ok(None);
            }
            check_window(remaining(db, &key)?)?;
        }
        db.execute(
            "DELETE FROM sync_state WHERE key GLOB 'speech:v1:*' AND
             unixepoch(updated_at,'subsec') <= unixepoch('now','subsec') - ?",
            [RETRY_SECONDS],
        )?;
        app.audit("media", label, r.chat, action)?;
        let attempt = uuid::Uuid::new_v4().to_string();
        db.execute(
            "INSERT OR REPLACE INTO sync_state(key,value,updated_at)
             VALUES(?,?,strftime('%Y-%m-%d %H:%M:%f','now'))",
            params![key, attempt],
        )?;
        Ok(Some(attempt))
    })
}

pub(super) async fn recognize(
    app: &App,
    a: &Account,
    r: Recording,
    bytes: &[u8],
    mime: &str,
    mode: Mode,
) -> Result<Option<Value>> {
    let timed = matches!(mode, Mode::Explicit { timed: true, .. });
    let cfg = &app.config;
    let key = cfg
        .get("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY")
        .context("TRANSCRIBE_UNCONFIGURED: missing speech key")?;
    let ordinary = cfg
        .get("TELEGRAM_TRANSCRIBE_OPENAI_MODEL")
        .unwrap_or("whisper-1");
    let model = if timed {
        cfg.get("TELEGRAM_TRANSCRIBE_TIMED_MODEL")
            .or_else(|| matches!(ordinary, "whisper-1" | DIARIZE).then_some(ordinary))
            .context("TIMESTAMPS_UNAVAILABLE: configure a timed model")?
    } else {
        ordinary
    };
    let (audio, mime, offset) = if video(bytes, mime) {
        let _permit = app.decoder.acquire().await?;
        let (audio, offset) = extract(bytes).await?;
        (audio, "audio/mpeg", offset)
    } else {
        ensure!(mime.starts_with("audio/"), "NO_AUDIO: unknown audio format");
        (bytes.to_vec(), mime, 0.)
    };
    let ext = match mime {
        "audio/mpeg" => "mp3",
        "audio/ogg" => "ogg",
        "audio/wav" | "audio/x-wav" => "wav",
        "audio/flac" => "flac",
        "audio/aac" => "aac",
        _ => "audio",
    };
    let part = Part::bytes(audio)
        .file_name(format!("speech.{ext}"))
        .mime_str(mime)?;
    let mut form = Form::new()
        .text("model", model.to_owned())
        .part("file", part);
    if model == DIARIZE {
        form = form
            .text("response_format", "diarized_json")
            .text("chunking_strategy", "auto")
    } else if timed {
        form = form
            .text("response_format", "verbose_json")
            .text("timestamp_granularities[]", "segment")
    }
    let base = cfg
        .get("TELEGRAM_TRANSCRIBE_OPENAI_URL")
        .unwrap_or("https://api.openai.com/v1")
        .trim_end_matches('/');
    let http_error =
        |_: reqwest::Error| anyhow::anyhow!("TRANSCRIBE_HTTP_ERROR: speech endpoint unavailable");
    let req = app
        .http
        .post(format!("{base}/audio/transcriptions"))
        .bearer_auth(key)
        .multipart(form)
        .timeout(Duration::from_secs(120))
        .build()
        .map_err(http_error)?;
    if matches!(mode, Mode::Background) {
        ensure!(
            background::allowed(app, &a.label, r, false),
            "ACCESS_DENIED"
        );
        r.verify(app, a, true).await?;
    }
    // A dropped request may already have reached the billing endpoint.
    let Some(attempt) = begin_upload(app, &a.label, r, mode)? else {
        return Ok(None);
    };
    let mut resp = app.http.execute(req).await.map_err(http_error)?;
    ensure!(
        resp.status().is_success(),
        "TRANSCRIBE_HTTP_ERROR: HTTP {}",
        resp.status().as_u16()
    );
    let content = resp
        .headers()
        .get("content-type")
        .map(|v| v.to_str().unwrap_or("invalid"))
        .unwrap_or("")
        .to_ascii_lowercase();
    let mut body = Vec::new();
    while let Some(chunk) = resp.chunk().await.map_err(http_error)? {
        ensure!(
            body.len() + chunk.len() <= MAX_RESPONSE,
            "TRANSCRIBE_INVALID_RESPONSE: oversized response"
        );
        body.extend_from_slice(&chunk)
    }
    let payload = if content.contains("json") {
        serde_json::from_slice(&body).context("TRANSCRIBE_INVALID_RESPONSE: invalid JSON")?
    } else if content.is_empty() || content.starts_with("text/plain") {
        json!({"text":std::str::from_utf8(&body).context("TRANSCRIBE_INVALID_RESPONSE")?})
    } else {
        bail!("TRANSCRIBE_INVALID_RESPONSE: expected JSON or text")
    };
    let mut result = parse(&payload, model, timed, offset)?;
    result["upload_attempt"] = json!(attempt);
    Ok(Some(result))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::process::Command;
    #[tokio::test]
    async fn video_extracts_only_audio_with_offset() -> Result<()> {
        for tool in ["ffmpeg", "ffprobe"] {
            if Command::new(tool).arg("-version").output().await.is_err() {
                return Ok(());
            }
        }
        let dir = tempfile::tempdir()?;
        let movie = dir.path().join("sample.mp4");
        let status = Command::new("ffmpeg")
            .args([
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=16x16:duration=1",
                "-itsoffset",
                "0.25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=300:duration=0.5",
                "-c:v",
                "mpeg4",
                "-c:a",
                "aac",
            ])
            .arg(&movie)
            .status()
            .await?;
        assert!(status.success());
        let (mp3, offset) = extract(&fs::read(movie).await?).await?;
        assert!(mp3.starts_with(b"ID3") && mp3.len() > 1000);
        assert!((0.2..0.3).contains(&offset));
        Ok(())
    }
    #[test]
    fn validates_offsets_speakers_and_order() {
        let data = json!({"text":" hello ","segments":[
            {"start":4,"end":6,"text":"two","speaker":"B"},
            {"start":0.0004,"end":1,"text":" one ","speaker":"A\u{202e}"},
            {"start":false,"end":1,"text":"bad"},
            {"start":5,"end":3,"text":"bad"},
            {"start":1,"end":86400,"text":"bad"},
            {"start":-1,"end":0,"text":"bad"},
            {"start":0,"end":1,"text":"  "}
        ]});
        let v = parse(&data, DIARIZE, true, 1.25).unwrap();
        assert_eq!(v["text"], "hello");
        assert_eq!(
            v["segments"],
            json!([
                {"start":1.25,"end":2.25,"text":"one","speaker":"A"},
                {"start":5.25,"end":7.25,"text":"two","speaker":"B"}
            ])
        );
        assert!(
            parse(&data, "whisper-1", true, 0.).unwrap()["segments"][0]
                .get("speaker")
                .is_none()
        );
    }
    #[test]
    fn rejects_blank_or_untimed_responses() {
        assert!(
            parse(&json!({"text":"\t "}), DIARIZE, false, 0.)
                .unwrap_err()
                .to_string()
                .starts_with("EMPTY_TRANSCRIPT")
        );
        assert!(
            parse(&json!({"text":"ok"}), DIARIZE, true, 0.)
                .unwrap_err()
                .to_string()
                .starts_with("TIMESTAMPS_UNAVAILABLE")
        );
        assert!(parse(&json!({"text":"ok"}), DIARIZE, false, 0.).is_ok());
    }
    #[test]
    fn bounds_encoded_size_and_count() {
        let small = json!({"text":"a","start":1,"end":2});
        assert_eq!(
            segments(&Value::Array(vec![small; 2200]), 0., "").len(),
            MAX_SEGMENTS
        );
        let large = json!({"text":"я".repeat(2000),"start":1,"end":2});
        let values = segments(&Value::Array(vec![large; 100]), 0., "");
        assert!(!values.is_empty() && values.len() < 100);
        assert!(serde_json::to_vec(&values).unwrap().len() <= MAX_SEGMENT_BYTES);
    }
}
