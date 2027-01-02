use super::*;
use crate::catalog::MediaAction;
use futures::FutureExt;

async fn transcribe(
    app: &App,
    account: &Account,
    r: Recording,
    bytes: &[u8],
    mime: &str,
    args: &Media,
) -> Result<Value> {
    super::transcribe(
        app,
        account,
        r,
        std::time::Instant::now(),
        async { Ok(bytes.to_vec()) },
        mime,
        args,
    )
    .await
}

async fn offline(settings: &[(&str, &str)]) -> Result<(tempfile::TempDir, App, Account)> {
    let dir = tempfile::tempdir()?;
    let values = settings
        .iter()
        .map(|&(k, v)| (k.into(), v.into()))
        .collect();
    let cfg = crate::Config::from_values(values, &dir.path().join(".env"))?;
    Ok((
        dir,
        App::start(cfg, true).await?,
        Account::offline("default", 7),
    ))
}

#[tokio::test]
async fn history_groups_only_eligible_notes_in_their_original_scope() -> Result<()> {
    let (_dir, app, account) = offline(&[
        ("TG_TOOL_PREFIX", "test_"),
        ("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", "fixture"),
    ])
    .await?;
    let mut rows = vec![
        json!({"chat_id":37,"id":17,"media":{"type":"voice","source_id":77}}),
        json!({"chat_id":37,"id":16,"media":{"type":"video_note","source_id":76}}),
        json!({"chat_id":37,"id":15,"text":"hello"}),
        json!({"chat_id":37,"id":14,"media":{"type":"video_note","source_id":74}}),
        json!({"chat_id":37,"id":13,"media":{"type":"voice","source_id":73,"ttl_seconds":1}}),
    ];
    let args = Messages {
        sync_to_db: Some(false),
        ..Default::default()
    };
    for row in &mut rows {
        enrich(&app, &account, row, &args).await;
    }
    let mut result = json!({"messages":rows});
    suggest_batches(&mut result);
    assert_eq!(
        result["batch_transcribe"],
        json!([{
            "tool":"test_media","provider":"external","uploads_audio":true,
            "args":{"action":"transcribe","account":"default","chat":37,"msg_ids":[17,16,14]}
        }])
    );
    assert_eq!(result["messages"][0]["transcribe"]["args"]["msg_id"], 17);

    let mut chats = Vec::new();
    for (label, chat, topic, count) in [
        ("default", 37, 7, 13),
        ("default", 37, 8, 1),
        ("default", 38, 7, 1),
        ("work", 37, 7, 1),
    ] {
        let account = Account::offline(label, 7);
        let mut messages = Vec::new();
        for id in 1..=count {
            let mut row = json!({"chat_id":chat,"topic_id":topic,"id":id,
                "media":{"kind":"voice","source_id":id}});
            enrich(&app, &account, &mut row, &args).await;
            messages.push(row);
        }
        chats.push(json!({"messages":messages}));
    }
    chats.push(chats[0].clone());
    let mut result = json!({"chats":chats});
    suggest_batches(&mut result);
    let calls = result["batch_transcribe"].as_array().unwrap();
    assert_eq!(calls.len(), 5);
    for (call, (label, chat, topic, ids)) in calls.iter().zip([
        ("default", 37, 7, (1..=10).collect::<Vec<_>>()),
        ("default", 37, 7, vec![11, 12, 13]),
        ("default", 37, 8, vec![1]),
        ("default", 38, 7, vec![1]),
        ("work", 37, 7, vec![1]),
    ]) {
        assert_eq!(
            call["args"],
            json!({"action":"transcribe","account":label,
            "chat":chat,"topic_id":topic,"msg_ids":ids})
        );
    }
    Ok(())
}

#[tokio::test]
async fn cached_media_respects_priority_timing_and_force() -> Result<()> {
    let (_dir, app, account) = offline(&[("TELEGRAM_TRANSCRIBE_PRIORITY", "telegram")]).await?;
    let recording = Recording::document(37, 4, 6);
    let mut args = Media {
        action: Some(MediaAction::Transcribe),
        ..Default::default()
    };
    let segments = json!([{"start":0, "end":1, "text":"external"}]);
    app.mirror.save_transcript(
        &account.label,
        37,
        4,
        6,
        &json!({"origin":"external", "model":"timed", "text":"external", "segments":segments}),
    )?;
    app.mirror.save_transcript(
        &account.label,
        37,
        4,
        6,
        &json!({"origin":"telegram", "text":"telegram"}),
    )?;

    for (timed, expected) in [
        (
            None,
            json!({"cached":true,"model":"telegram","transcript":"telegram"}),
        ),
        (
            Some(true),
            json!({"cached":true,"model":"timed","transcript":"external","segments":segments}),
        ),
    ] {
        args.timestamps = timed;
        assert_eq!(
            recording.cached_media(&app, &account, &args)?.unwrap(),
            expected
        );
        assert_eq!(
            transcribe(&app, &account, recording, &[], "audio/ogg", &args).await?,
            expected
        );
    }

    args.force = Some(true);
    assert!(recording.cached_media(&app, &account, &args)?.is_none());
    let err = transcribe(&app, &account, recording, &[], "audio/ogg", &args)
        .await
        .unwrap_err();
    assert!(err.to_string().starts_with("TRANSCRIBE_UNCONFIGURED:"));
    Ok(())
}

#[tokio::test]
async fn segments_only_checks_coverage_without_changing_cached_text() -> Result<()> {
    let (_dir, app, account) = offline(&[]).await?;
    let r = Recording::document(37, 4, 6);
    let args = Media {
        action: Some(MediaAction::Transcribe),
        segments_only: Some(true),
        ..Default::default()
    };
    let segments = json!([{"start":0,"end":1,"text":"Есть"},{"start":1,"end":2,"text":"ответ"}]);
    for (text, complete) in [("Есть\nответ", true), ("Есть ответ и пояснение", false)]
    {
        app.mirror.save_transcript(
            &account.label,
            37,
            4,
            6,
            &json!({"origin":"external", "model":"fixture","text":text,"segments":segments}),
        )?;
        let out = r.cached_media(&app, &account, &args)?.unwrap();
        assert!(out.get("transcript").is_none());
        assert_eq!(out["segments_complete"], complete);
        assert_eq!(out["segments"], segments);
        assert_eq!(
            r.cached_media(&app, &account, &Media::default())?.unwrap()["transcript"],
            text
        );
    }
    Ok(())
}

#[tokio::test]
async fn focused_inspection_only_supplies_cached_segments() -> Result<()> {
    let (_dir, app, account) = offline(&[]).await?;
    let recording = Recording::document(37, -4, 6);
    let segments = json!([{"start":0,"end":1,"text":"segment"}]);
    app.mirror.save_transcript(
        &account.label,
        37,
        -4,
        6,
        &json!({"text":"full transcript","segments":segments}),
    )?;
    for key in ["at_sec", "start_sec", "end_sec", "frames"] {
        let args: Media = serde_json::from_value(json!({"action":"inspect","story_id":4,(key):1}))?;
        assert_eq!(
            recording.cached_media(&app, &account, &args)?,
            Some(json!({"segments":segments}))
        );
        let err = transcribe(&app, &account, recording, &[], "video/mp4", &args)
            .await
            .unwrap_err();
        assert_eq!(err.to_string(), "NO_AUDIO: visual_only");
    }
    Ok(())
}

#[tokio::test]
async fn media_cache_is_scoped_to_account_chat_message_and_document() -> Result<()> {
    let (_dir, app, account) = offline(&[]).await?;
    let args = Media {
        action: Some(MediaAction::Transcribe),
        ..Default::default()
    };
    app.mirror
        .save_transcript(&account.label, 37, 4, 6, &json!({"text":"message"}))?;
    let recording = Recording::document(37, 4, 6);
    assert_eq!(
        recording.cached_media(&app, &account, &args)?.unwrap()["transcript"],
        "message"
    );
    for other in [
        Recording::document(38, 4, 6),
        Recording::document(37, 5, 6),
        Recording::document(37, -4, 6),
        Recording::document(37, 4, 7),
    ] {
        assert!(other.cached_media(&app, &account, &args)?.is_none());
    }
    let other = Account::offline("other", 8);
    assert!(recording.cached_media(&app, &other, &args)?.is_none());
    let invalid = Recording::document(37, 4, 0);
    assert!(invalid.cached_media(&app, &account, &args).is_err());
    Ok(())
}

#[tokio::test]
async fn waiting_request_reuses_the_completed_upload() -> Result<()> {
    let (_dir, app, account) = offline(&[]).await?;
    let args = Media {
        action: Some(MediaAction::Transcribe),
        ..Default::default()
    };
    let recording = Recording::document(37, 4, 6);
    let guard = external::reserve(&app.events, &account.label, recording).await;
    let request = transcribe(&app, &account, recording, &[], "audio/ogg", &args);
    tokio::pin!(request);
    assert!(futures::poll!(&mut request).is_pending());
    app.mirror.save_transcript(
        &account.label,
        37,
        4,
        6,
        &json!({"text":"completed","model":"fixture"}),
    )?;
    drop(guard);
    assert_eq!(
        request.await?,
        json!({"cached":true,"model":"fixture","transcript":"completed"})
    );
    Ok(())
}

#[tokio::test]
async fn disabled_media_blocks_explicit_and_on_read_recognition() -> Result<()> {
    let (_dir, app, account) = offline(&[
        ("TELEGRAM_EXPOSED_TOOLS", "messages"),
        ("TELEGRAM_TRANSCRIBE_ON_READ", "true"),
    ])
    .await?;
    let args = Media {
        action: Some(MediaAction::Transcribe),
        ..Default::default()
    };
    let recording = Recording::document(37, 4, 6);
    let err = transcribe(&app, &account, recording, &[], "audio/ogg", &args)
        .await
        .unwrap_err();
    assert_eq!(err.to_string(), "TOOL_DISABLED: media");

    let original = json!({"chat_id":37,"id":4,"media":{"kind":"voice","source_id":6}});
    let mut row = original.clone();
    let args = Messages {
        sync_to_db: Some(false),
        ..Default::default()
    };
    read_scope(enrich(&app, &account, &mut row, &args)).await;
    assert_eq!(row, original);
    Ok(())
}

#[tokio::test]
async fn history_preserves_sync_default_and_requires_opt_in_for_source() -> Result<()> {
    let (_dir, app, account) = offline(&[("TELEGRAM_ALLOWED_CHAT_IDS", "37:7")]).await?;
    let original = json!({"chat_id":37,"id":4,"topic_id":7,"media":{"kind":"voice","source_id":6}});
    app.mirror.save_transcript(
        &account.label,
        37,
        4,
        6,
        &json!({"text":"cached","origin":"telegram"}),
    )?;
    let mut args = Messages::default();
    let mut missing = original.clone();
    enrich(&app, &account, &mut missing, &args).await;
    assert_eq!(missing["transcript_error"], "STALE_RECORDING");
    assert!(missing.get("transcript").is_none());

    args.sync_to_db = Some(false);
    let mut unsynced = original.clone();
    enrich(&app, &account, &mut unsynced, &args).await;
    assert_eq!(unsynced["transcript"], "cached");
    assert!(unsynced.get("transcript_source").is_none());
    args.include = Some(vec![Include::TranscriptSource]);
    let mut requested = original.clone();
    enrich(&app, &account, &mut requested, &args).await;
    assert_eq!(requested["transcript_source"], "telegram");

    for (field, value) in [
        ("topic_id", json!(8)),
        ("ttl_period", json!(30)),
        ("is_deleted", json!(true)),
    ] {
        let mut hidden = original.clone();
        hidden[field] = value;
        let expected = hidden.clone();
        enrich(&app, &account, &mut hidden, &args).await;
        assert_eq!(hidden, expected);
    }
    Ok(())
}

#[tokio::test]
async fn uploads_share_only_the_same_document_and_account() {
    let events = Events::new();
    let r = Recording::from_row(
        &json!({"chat_id":37,"id":4,"topic_id":7,"media":{"kind":"voice","source_id":6}}),
    )
    .unwrap();
    let first = external::reserve(&events, "a", r).await;
    let explicit = Recording {
        note: None,
        topic: None,
        ..r
    };
    assert!(
        external::reserve(&events, "a", explicit)
            .now_or_never()
            .is_none()
    );
    assert!(external::reserve(&events, "b", r).now_or_never().is_some());
    assert!(
        external::reserve(&events, "a", Recording { source: 7, ..r })
            .now_or_never()
            .is_some()
    );
    drop(first);
    assert!(
        external::reserve(&events, "a", explicit)
            .now_or_never()
            .is_some()
    );
}
#[test]
fn timed_cache_never_substitutes_telegram() {
    let data = json!({"text":"external","origin":"external","telegram_text":"alternate","segments":[{"start":0,"end":1,"text":"external"}]});
    assert_eq!(
        select(data.clone(), true, false).unwrap()["text"],
        "alternate"
    );
    assert_eq!(
        select(data.clone(), false, false).unwrap()["text"],
        "external"
    );
    assert_eq!(select(data, true, true).unwrap()["text"], "external");
    assert!(select(json!({"text":"ok","origin":"telegram"}), true, true).is_none());
}
#[test]
fn skips_ephemeral_and_missing_documents() {
    let mut row = json!({"id":4,"chat_id":37,"media":{"type":"voice","source_id":6}});
    assert!(Recording::from_row(&row).is_some());
    row["media"]["ttl_seconds"] = json!(30);
    assert!(Recording::from_row(&row).is_none());
    row["media"] = json!({"type":"voice"});
    assert!(Recording::from_row(&row).is_none());
}
#[tokio::test]
async fn budget_is_scoped_to_one_read() {
    for _ in 0..2 {
        read_scope(async {
            let timeout = Duration::from_secs(55);
            for _ in 0..READ_REQUESTS {
                assert!(
                    READ.with(|b| b.lock().unwrap().remaining(timeout))
                        .is_some()
                )
            }
            assert!(
                READ.with(|b| b.lock().unwrap().remaining(timeout))
                    .is_none()
            );
        })
        .await;
    }
    read_scope(async {
        assert!(
            READ.with(|b| b.lock().unwrap().remaining(RESPONSE_RESERVE))
                .is_none()
        );
    })
    .await;
}
#[tokio::test]
async fn stale_records_cannot_supply_or_store_recognition() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = crate::Config::from_values(Default::default(), &dir.path().join(".env"))?;
    let app = App::start(cfg, true).await?;
    let mut row = json!({"chat_id":37,"id":4,"topic_id":7,"out":false,"media":{"kind":"voice","source_id":6}});
    let r = Recording::from_row(&row).unwrap();
    let data = json!({"text":"never","origin":"telegram"});
    assert!(r.current(&app, "a", true, true).is_err());
    r.current(&app, "a", false, false)?;
    app.mirror.upsert_messages("a", &[row.clone()])?;
    r.current(&app, "a", true, true)?;
    row["out"] = json!(true);
    app.mirror.live_edit("a", 37, 4, Some(&row))?;
    assert!(r.current(&app, "a", true, true).is_err());
    assert!(r.save_auto(&app, "a", &data, true).is_err());
    r.current(&app, "a", true, false)?;
    row["out"] = json!(false);
    row["topic_id"] = json!(8);
    app.mirror.live_edit("a", 37, 4, Some(&row))?;
    assert!(r.current(&app, "a", false, false).is_err());
    assert!(r.save_auto(&app, "a", &data, false).is_err());
    row["topic_id"] = json!(7);
    row["media"]["source_id"] = json!(99);
    app.mirror.live_edit("a", 37, 4, Some(&row))?;
    assert!(r.current(&app, "a", true, false).is_err());
    assert!(r.save_auto(&app, "a", &data, false).is_err());
    app.mirror.delete("a", 37, &[4])?;
    assert!(r.current(&app, "a", false, false).is_err());
    assert!(r.save_auto(&app, "a", &data, false).is_err());
    assert!(app.mirror.transcript("a", 37, 4, 6)?.is_none());
    Ok(())
}

#[test]
fn telegram_document_identity_and_direction() {
    use tl::types as t;
    let mut msg = crate::record::tests::fixture(t::PeerUser { user_id: 37 }.into(), 4);
    let mut doc = t::MessageMediaDocument {
        nopremium: false,
        spoiler: false,
        video: false,
        round: false,
        voice: true,
        alt_documents: None,
        video_cover: None,
        video_timestamp: None,
        ttl_seconds: None,
        document: Some(
            t::Document {
                id: 6,
                access_hash: 456,
                file_reference: vec![],
                date: 123,
                mime_type: "audio/ogg".into(),
                size: 100,
                thumbs: None,
                video_thumbs: None,
                dc_id: 1,
                attributes: vec![],
            }
            .into(),
        ),
    };
    msg.media = Some(doc.clone().into());
    let row = crate::record::raw(&msg.clone().into());
    let r = Recording::from_row(&row).unwrap();
    assert_eq!(r.note, Some(Note::Voice));
    assert!(r.matches(&row, true));
    msg.out = true;
    let outgoing = crate::record::raw(&msg.clone().into());
    assert!(!r.matches(&outgoing, true));
    assert!(r.matches(&outgoing, false));
    msg.out = false;
    doc.voice = false;
    doc.round = true;
    msg.media = Some(doc.clone().into());
    let round = crate::record::raw(&msg.clone().into());
    assert_eq!(Recording::from_row(&round).unwrap().note, Some(Note::Round));
    assert!(!r.matches(&round, true));
    doc.ttl_seconds = Some(1);
    msg.media = Some(doc.into());
    assert!(Recording::from_row(&crate::record::raw(&msg.into())).is_none());
    assert!(
        Recording::from_row(&json!({"chat_id":37,"msg_id":4,"media_type":"voice","source_id":6}))
            .is_none()
    );
}

#[tokio::test]
async fn voice_hint_and_explicit_cloud_request_share_the_cache() -> Result<()> {
    use axum::{Router, body::Bytes, http::HeaderMap, routing::post};
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let endpoint = format!("http://{}/v1", listener.local_addr()?);
    let count = Arc::new(AtomicUsize::new(0));
    let calls = count.clone();
    let router = Router::new().route(
        "/v1/audio/transcriptions",
        post(move |headers: HeaderMap, body: Bytes| async move {
            assert_eq!(headers["authorization"], "Bearer fixture-only");
            let body = String::from_utf8_lossy(&body);
            for expected in ["whisper-1", "speech.ogg", "audio/ogg", "OggS"] {
                assert!(body.contains(expected));
            }
            let text = if calls.fetch_add(1, Ordering::SeqCst) == 0 {
                "test speech"
            } else {
                ""
            };
            axum::Json(json!({"text":text}))
        }),
    );
    let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    let (_dir, app, account) = offline(&[
        ("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", "fixture-only"),
        ("TELEGRAM_TRANSCRIBE_OPENAI_URL", &endpoint),
        ("TG_TOOL_PREFIX", "test_"),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "37:7"),
    ])
    .await?;
    assert!(!app.config.allow_download);
    let row = json!({"chat_id":37,"id":4,"topic_id":7,"text":"","out":false,"media":{"type":"voice","source_id":6,"duration":78}});
    app.mirror
        .upsert_messages("default", std::slice::from_ref(&row))?;
    let messages = Messages {
        include: Some(vec![Include::TranscriptSource]),
        ..Default::default()
    };
    let mut before = row.clone();
    read_scope(enrich(&app, &account, &mut before, &messages)).await;
    assert_eq!(
        before["transcribe"],
        json!({
            "tool":"test_media","provider":"external","uploads_audio":true,
            "args":{"action":"transcribe","chat":37,"msg_id":4,"account":"default","topic_id":7}
        })
    );
    assert!(before.get("transcript_source").is_none());
    let health = app.call("health", json!({})).await?.data;
    assert_eq!(health["speech"]["provider"], "external");
    assert!(!health.to_string().contains("fixture-only"));
    let tools = app.tools();
    let description = tools
        .iter()
        .find(|t| t.name == "test_media")
        .and_then(|t| t.description.as_deref())
        .unwrap();
    assert!(description.contains("action=transcribe") && description.contains("may upload audio"));
    assert_eq!(count.load(Ordering::SeqCst), 0);

    let args: Media = serde_json::from_value(before["transcribe"]["args"].clone())?;
    let r = Recording::document(37, 4, 6);
    let request = || transcribe(&app, &account, r, b"OggS", "Audio/OGG; codecs=opus", &args);
    let (a, b) = tokio::try_join!(request(), request())?;
    assert_ne!(a["cached"], b["cached"]);
    let mut after = row.clone();
    enrich(&app, &account, &mut after, &messages).await;
    assert_eq!(after["transcript"], "test speech");
    assert_eq!(after["transcript_source"], "external");
    assert!(after.get("transcribe").is_none());
    assert_eq!(count.load(Ordering::SeqCst), 1);

    // Empty provider output must not overwrite a successful transcript or
    // cause a second bill when the same uncached document is requested again.
    let mut force = args.clone();
    force.force = Some(true);
    assert!(
        transcribe(&app, &account, r, b"OggS", "audio/ogg", &force)
            .await
            .is_err()
    );
    assert_eq!(request().await?["transcript"], "test speech");
    let other = Recording::document(37, 5, 7);
    for code in ["EMPTY_TRANSCRIPT", "TRANSCRIBE_RETRY_LATER"] {
        let err = transcribe(&app, &account, other, b"OggS", "audio/ogg", &args)
            .await
            .unwrap_err();
        assert_eq!(crate::failure(&err)["error"]["code"], code);
    }
    assert_eq!(count.load(Ordering::SeqCst), 3);
    let reopened = App::start((*app.config).clone(), true).await?;
    assert!(external::check_retry(&reopened, "default", other).is_err());
    external::check_retry(&reopened, "second", other)?;
    for different in [
        Recording::document(38, 5, 7),
        Recording::document(37, -5, 7),
        Recording::document(37, 5, 8),
    ] {
        external::check_retry(&reopened, "default", different)?;
    }
    server.abort();
    Ok(())
}

#[tokio::test]
async fn local_and_disabled_modes_never_fall_back_to_an_inherited_key() -> Result<()> {
    for provider in ["off", "local"] {
        let profile = offline(&[
            ("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", "fixture-only"),
            ("TELEGRAM_TRANSCRIBE_OPENAI_URL", "http://127.0.0.1:1"),
            ("TELEGRAM_TRANSCRIBE_PROVIDER", provider),
            ("TELEGRAM_TRANSCRIBE_LOCAL_MODEL", "parakeet_v3"),
        ])
        .await;
        if provider == "local" && !cfg!(feature = "local-asr") {
            assert!(
                profile
                    .err()
                    .unwrap()
                    .to_string()
                    .contains("LOCAL_ASR_UNAVAILABLE")
            );
            continue;
        }
        let (_dir, app, account) = profile?;
        let r = Recording::document(37, 4, 6);
        let err = transcribe(
            &app,
            &account,
            r,
            b"invalid",
            "audio/ogg",
            &Media::default(),
        )
        .await
        .unwrap_err();
        let code = crate::failure(&err)["error"]["code"].clone();
        assert!(
            matches!(
                code.as_str(),
                Some("NO_AUDIO" | "FFMPEG_UNAVAILABLE" | "TRANSCRIBE_UNCONFIGURED")
            ),
            "{err}"
        );
        assert!(!app.config.data_dir.join("audit.jsonl").exists());
    }
    Ok(())
}

#[test]
fn background_recognition_requires_a_matching_active_provider() {
    let base = "TELEGRAM_TRANSCRIBE_PROVIDER=local\nTELEGRAM_TRANSCRIBE_LOCAL_MODEL=parakeet_v3\nTELEGRAM_TRANSCRIBE_OPENAI_API_KEY=fixture\nTG_MIRROR_AUTO_STT=default:37\n";
    for (provider, ok) in [
        ("local", true),
        ("telegram", true),
        ("external", false),
        ("off", false),
    ] {
        let profile = format!("{base}TG_MIRROR_AUTO_STT_PROVIDER={provider}");
        let cfg = crate::Config::from_profile_str(&profile, std::path::Path::new("test.env"));
        assert_eq!(cfg.is_ok(), ok);
    }
    assert!(crate::Config::from_profile_str(base, std::path::Path::new("test.env")).is_err());
}
