//! Cache derived frames only. Access is checked before constructing the key.
use super::*;
use std::{
    collections::VecDeque,
    sync::Mutex,
    time::{Duration, Instant},
};
const CAP: usize = 8 * MIB;
const MIN: usize = 128 * 1024;
const TTL: Duration = Duration::from_secs(300);

#[derive(Clone, Debug, PartialEq)]
struct Key {
    account: String,
    user_id: i64,
    chat: i64,
    id: i32,
    source: i64,
    frames: Option<u32>,
    at_sec: Option<f64>,
    start_sec: Option<f64>,
    end_sec: Option<f64>,
}

impl Key {
    fn new(account: &Account, chat: i64, id: i32, source: i64, args: &Media) -> Self {
        Self {
            account: account.label.clone(),
            user_id: account.user_id,
            chat,
            id,
            source,
            frames: args.frames,
            at_sec: args.at_sec,
            start_sec: args.start_sec,
            end_sec: args.end_sec,
        }
    }
}

struct Entry {
    key: Key,
    created: Instant,
    cost: usize,
    data: Value,
    meta: Value,
    images: Vec<Vec<u8>>,
}
#[derive(Default)]
struct Cache(VecDeque<Entry>);
impl Cache {
    fn get(&mut self, key: &Key) -> Option<Output> {
        self.0.retain(|e| e.created.elapsed() < TTL);
        self.0.iter().find(|e| &e.key == key).map(|e| Output {
            data: e.data.clone(),
            meta: e.meta.clone(),
            images: e.images.clone(),
        })
    }
    fn put(&mut self, key: Key, p: &Output) {
        let cost = p.images.iter().map(Vec::len).sum::<usize>().max(MIN);
        if cost > CAP || p.images.is_empty() {
            return;
        }
        self.0.retain(|e| e.key != key && e.created.elapsed() < TTL);
        let mut used = self.0.iter().map(|e| e.cost).sum::<usize>();
        while used + cost > CAP {
            if let Some(old) = self.0.pop_front() {
                used -= old.cost;
            }
        }
        self.0.push_back(Entry {
            key,
            created: Instant::now(),
            cost,
            data: p.data.clone(),
            meta: p.meta.clone(),
            images: p.images.clone(),
        });
    }
}
pub(crate) struct VideoCache {
    cache: Mutex<Cache>,
    // Bound the number of simultaneous downloads and coalesce identical requests.
    locks: [tokio::sync::Mutex<()>; CAP / MIN],
}
impl Default for VideoCache {
    fn default() -> Self {
        Self {
            cache: Mutex::default(),
            locks: std::array::from_fn(|_| tokio::sync::Mutex::new(())),
        }
    }
}
impl VideoCache {
    pub(crate) fn stats(&self) -> Value {
        let mut cache = self.cache.lock().unwrap();
        cache.0.retain(|e| e.created.elapsed() < TTL);
        json!({"entries":cache.0.len(),"bytes":cache.0.iter().map(|e|e.cost).sum::<usize>(),"max_bytes":CAP,"max_entries":CAP/MIN,"ttl_sec":TTL.as_secs()})
    }
}
pub(super) async fn video(
    app: &App,
    account: &Account,
    s: &Source,
    a: &Media,
    source: i64,
    need_audio: bool,
) -> Result<(Output, Vec<u8>, bool)> {
    let key = Key::new(account, s.chat, s.id, source, a);
    let locks = &app.video.locks;
    let _guard = locks[source as usize % locks.len()].lock().await;
    let hit = if s.temporary() || a.force.unwrap_or(false) {
        None
    } else {
        app.video.cache.lock().unwrap().get(&key)
    };
    if let Some(preview) = hit {
        let buf = if need_audio && preview.data["has_audio"] == true {
            bytes(account, &s.media, INPUT_LIMIT).await?
        } else {
            vec![]
        };
        return Ok((preview, buf, true));
    }
    let buf = bytes(account, &s.media, INPUT_LIMIT).await?;
    let _permit = app.decoder.acquire().await?;
    let preview = crate::preview::video(&buf, a).await?;
    if !s.temporary() {
        app.video.cache.lock().unwrap().put(key, &preview);
    }
    Ok((preview, buf, false))
}
#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn video_key_includes_identity_and_all_visual_controls() -> Result<()> {
        let account = Account::offline("a", 7);
        let base = Media::default();
        let key = Key::new(&account, 8, 9, 10, &base);
        for other in [
            Key::new(&Account::offline("b", 7), 8, 9, 10, &base),
            Key::new(&Account::offline("a", 77), 8, 9, 10, &base),
            Key::new(&account, 18, 9, 10, &base),
            Key::new(&account, 8, -9, 10, &base),
            Key::new(&account, 8, 9, 11, &base),
        ] {
            assert_ne!(other, key);
        }
        let mut keys = vec![key];
        for args in [
            json!({"at_sec":0}),
            json!({"at_sec":2}),
            json!({"start_sec":0}),
            json!({"start_sec":2}),
            json!({"end_sec":2}),
            json!({"frames":2}),
        ] {
            let args = serde_json::from_value(args)?;
            let other = Key::new(&account, 8, 9, 10, &args);
            assert!(!keys.contains(&other));
            keys.push(other);
        }
        Ok(())
    }

    #[tokio::test]
    async fn temporary_and_forced_video_bypass_warm_frames() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let cfg = crate::Config::from_values(Default::default(), &dir.path().join("test.env"))?;
        let app = App::start(cfg, true).await?;
        let account = Account::offline("default", 77);
        let args = Media::default();
        let key = Key::new(&account, 10, 42, 55, &args);
        let mut preview = Output::new(json!({"has_audio":false}));
        preview.images.push(vec![1]);
        app.video.cache.lock().unwrap().put(key, &preview);
        for (ttl, info, force) in [
            (Some(1), json!({}), false),
            (None, json!({"ttl_period":1}), false),
            (None, json!({}), true),
        ] {
            let source = crate::media::tests::recording(ttl, info, true)?;
            let args = Media {
                force: Some(force),
                ..Default::default()
            };
            let err = video(&app, &account, &source, &args, 55, false)
                .await
                .err()
                .unwrap();
            assert_eq!(err.to_string(), TOO_BIG);
        }
        Ok(())
    }

    #[tokio::test]
    async fn focused_video_returns_only_overlapping_cached_segments() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let cfg = crate::Config::from_values(Default::default(), &dir.path().join("test.env"))?;
        let app = App::start(cfg, true).await?;
        let account = Account::offline("default", 77);
        let segments = json!([
            {"start":0,"end":1,"text":"first"}, {"start":1,"end":2,"text":"second"},
            {"start":2,"end":3,"text":"third"}
        ]);
        app.mirror.save_transcript(
            &account.label,
            10,
            42,
            55,
            &json!({"text":"full transcript","segments":segments}),
        )?;
        let mut preview = Output::new(json!({"has_audio":true}));
        preview.images.push(vec![1]);
        for (controls, expected) in [
            (json!({"at_sec":1}), json!([segments[1]])),
            (json!({"start_sec":1,"end_sec":2}), json!([segments[1]])),
            (json!({"start_sec":1.5}), json!([segments[1], segments[2]])),
            (json!({"end_sec":1}), json!([segments[0]])),
            (json!({"frames":2}), segments.clone()),
            (json!({"frames":2,"include_segments":false}), Value::Null),
            (
                json!({"frames":2,"include_segments":true}),
                segments.clone(),
            ),
            (json!({"at_sec":3}), Value::Null),
        ] {
            let mut args: Media = serde_json::from_value(controls)?;
            args.action = Some(MediaAction::Inspect);
            args.msg_id = Some(42);
            let key = Key::new(&account, 10, 42, 55, &args);
            app.video.cache.lock().unwrap().put(key, &preview);
            let source = crate::media::tests::recording(None, json!({"msg_id":42}), true)?;
            let out = process(&app, &account, source, &args, validate(&args)?).await?;
            assert_eq!(out.data["video_cached"], true);
            assert_eq!(out.data["transcribe_skipped"], "visual_only");
            assert_eq!(out.data["segments"], expected);
            assert_eq!(out.data["cached"] == true, !expected.is_null());
            assert!(out.data.get("transcript").is_none());
            assert_eq!(out.images, preview.images);
        }
        Ok(())
    }

    #[tokio::test]
    async fn profiles_do_not_share_frames_or_activity() {
        let first = VideoCache::default();
        let second = VideoCache::default();
        let mut output = Output::new(json!({}));
        output.images.push(vec![1]);
        let account = Account::offline("a", 7);
        let key = Key::new(&account, 8, 9, 10, &Media::default());
        first.cache.lock().unwrap().put(key.clone(), &output);
        assert_eq!(first.stats()["entries"], 1);
        assert_eq!(second.stats()["entries"], 0);
        assert!(second.cache.lock().unwrap().get(&key).is_none());
    }
    #[tokio::test]
    async fn bounded_and_expiring() {
        let mut c = Cache::default();
        let account = Account::offline("a", 7);
        let key = |id| Key::new(&account, 8, id, 10, &Media::default());
        let mut output = Output::new(json!({}));
        output.images.push(vec![1]);
        for i in 0..=CAP / MIN {
            c.put(key(i as i32), &output)
        }
        assert!(c.get(&key(0)).is_none());
        assert!(c.get(&key(1)).is_some());
        c.0.front_mut().unwrap().created -= TTL;
        assert!(c.get(&key(1)).is_none());
    }
}
