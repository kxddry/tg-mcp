use super::*;

mod voice;

async fn offline(settings: &str) -> Result<(tempfile::TempDir, App)> {
    let dir = tempfile::tempdir()?;
    let cfg = crate::Config::from_profile_str(settings, &dir.path().join("test.env"))?;
    Ok((dir, App::start(cfg, true).await?))
}

#[tokio::test]
async fn transcription_summary_distinguishes_all_failed_and_mixed_without_resubmission()
-> Result<()> {
    let (_dir, app) = offline("").await?;
    for successes in [0, 7] {
        let mut batch = Batch::default();
        for id in 1..=TRANSCRIBE_LIMIT {
            let result = if id <= successes {
                Ok(Output::new(json!({"msg_id":id,"transcript":"cached"})))
            } else {
                Err(anyhow::anyhow!("STALE_RECORDING: recording changed"))
            };
            assert!(batch.push("work", result, || json!({"msg_id":id})));
        }
        let out = batch
            .finish(
                &app,
                "work",
                MediaAction::Transcribe,
                TRANSCRIBE_LIMIT,
                None,
            )
            .await?;
        let status = if successes == 0 { "failed" } else { "partial" };
        assert_eq!(out.envelope()["ok"], true);
        assert_eq!(out.meta["truncated"], false);
        assert_eq!(
            out.meta["summary"],
            json!({
                "status":status,"requested":TRANSCRIBE_LIMIT,"succeeded":successes,
                "failed":TRANSCRIBE_LIMIT-successes,"skipped":0
            })
        );
        assert_eq!(out.data["errors"][0]["index"], successes);
        assert!(out.meta.get("resume").is_none());
    }
    Ok(())
}

#[tokio::test]
async fn interrupted_sheets_retry_the_original_page_even_on_the_last_tile() -> Result<()> {
    let (_dir, app) = offline("").await?;
    let scope = json!(["media:photos", "default", 77, -55, 13, 0, 5000]);
    let current = app.save_media_position(scope.clone(), json!(900));
    for (token, total) in [
        (None, SHEET_LIMIT),
        (Some(current.as_str()), SHEET_LIMIT),
        (None, 2),
    ] {
        let mut batch = Batch::default();
        assert!(batch.push(
            "default",
            Ok(Output::new(json!({"msg_id":899}))),
            || unreachable!()
        ));
        let rpc = tl::types::RpcError {
            error_code: 420,
            error_message: "FLOOD_WAIT_31".into(),
        };
        let failure = Err(grammers_client::InvocationError::Rpc(rpc.into()).into());
        assert!(!batch.push("default", failure, || json!({"msg_id":898})));
        let page = sources::Page {
            name: "chat_photos",
            current: token,
            next: Some(sources::Position {
                scope: scope.clone(),
                offset: json!(840),
            }),
        };
        let out = batch
            .finish(&app, "default", MediaAction::Sheet, total, Some(page))
            .await?;
        assert_eq!(out.meta["retry_page"], true);
        assert_eq!(out.meta["truncated"], true);
        assert_eq!(out.meta["scanned"], 2);
        assert_eq!(out.meta["summary"]["skipped"], total - 2);
        assert_eq!(out.meta["summary"]["status"], "partial");
        assert_eq!(out.meta["retry_after_sec"], 31);
        assert_eq!(out.meta.get("next_cursor").and_then(Value::as_str), token);
        assert_eq!(out.data["rate_limited_remaining"], total - 2);
        assert_eq!(out.data["errors"][0]["error"]["retry_after_sec"], 31);
        assert_eq!(app.load_media_position(&scope, &current)?, json!(900));
    }

    // An ordinary page advances, including pages that scanned only hidden items.
    let page = sources::Page {
        name: "chat_photos",
        current: Some(&current),
        next: Some(sources::Position {
            scope: scope.clone(),
            offset: json!(840),
        }),
    };
    let out = Batch::default()
        .finish(&app, "default", MediaAction::Sheet, 0, Some(page))
        .await?;
    let next = out.meta["next_cursor"].as_str().unwrap();
    assert_ne!(next, current);
    assert_ne!(next, "840");
    assert_eq!(out.meta["summary"]["status"], "truncated");
    assert_eq!(app.load_media_position(&scope, next)?, json!(840));
    assert!(out.meta.get("retry_page").is_none());
    Ok(())
}

#[tokio::test]
async fn named_targets_charge_only_their_resolved_account_and_peer() -> Result<()> {
    let (_dir, app) = offline(
        "TELEGRAM_SESSION_NAME=personal\nTELEGRAM_SESSION_NAME_WORK=work\nTELEGRAM_ALLOWED_CHAT_IDS=-55:7,-56:7",
    ).await?;
    assert!(app.account("default").is_err());
    app.install_offline(Account::offline("work", 77));
    app.mirror.set_alias("work", -55, Some("team"))?;

    // Both stories resolve to a single whole-chat read. A topic-only grant
    // denies it before Telegram is consulted.
    let args = json!({"chat":"team","targets":[
        {"account":"work","story_id":1},
        {"account":"work","story_id":2},
        {"account":"work","chat":-56,"profile_photo_index":0}
    ]});
    let out = app.call("media", args.clone()).await?;
    assert_eq!(out.meta["account"], "work");
    assert_eq!(out.meta["scanned"], 3);
    assert_eq!(out.data["action"], "info");
    assert_eq!(out.data["errors"][0]["chat"], "team");
    assert!(out.data["errors"][0].get("msg_id").is_none());
    for (index, error) in out.data["errors"].as_array().unwrap().iter().enumerate() {
        assert_eq!(error["index"], index);
        assert_eq!(error["account"], "work");
        assert_eq!(error["error"]["code"], "ACCESS_DENIED");
    }
    let limits = app.limits.snapshot();
    assert!(limits.get("default").is_none());
    let budget = &limits["work"]["media"];
    let max = budget["max_calls"].as_u64().unwrap();
    assert_eq!(budget["remaining"], max - 2);
    // A numeric request and a local alias must share the same peer burst.
    for _ in 0..max {
        if app.charge("work", "media", Some(-55)).is_err() {
            break;
        }
    }
    let out = app.call("media", args).await?;
    assert_eq!(out.data["errors"][0]["error"]["code"], "RATE_LIMITED");
    assert!(out.data["errors"][0]["error"]["retry_after_sec"].is_number());
    assert_eq!(out.data["rate_limited_remaining"], 2);
    assert_eq!(out.meta["scanned"], 1);
    assert_eq!(out.meta["truncated"], true);
    app.charge("work", "media", Some(-56))?;
    Ok(())
}

#[tokio::test]
async fn denied_topics_stop_before_single_or_group_history_access() -> Result<()> {
    let (_dir, app) = offline("TELEGRAM_ALLOWED_CHAT_IDS=-55:7").await?;
    app.install_offline(Account::offline("default", 77));
    let err = app
        .call("media", json!({"chat":-55,"topic_id":8,"msg_id":1}))
        .await
        .err()
        .unwrap();
    assert_eq!(crate::failure(&err)["error"]["code"], "ACCESS_DENIED");
    let out = app
        .call("media", json!({"chat":-55,"topic_id":8,"msg_ids":[1,2]}))
        .await?;
    assert_eq!(out.data["errors"][0]["error"]["code"], "ACCESS_DENIED");
    assert_eq!(out.data["errors"][1]["error"]["code"], "ACCESS_DENIED");
    assert!(app.limits.snapshot()["default"].get("history").is_none());
    Ok(())
}

#[tokio::test]
async fn mixed_targets_preserve_error_order_and_inherit_the_outer_account() -> Result<()> {
    let (_dir, app) =
        offline("TELEGRAM_SESSION_NAME=home\nTELEGRAM_SESSION_NAME_WORK=work").await?;
    let out = app
        .call(
            "media",
            json!({
                "account":"work", "chat":-20,"topic_id":3,
                "targets":[{"msg_id":4},{"chat":"me","msg_id":5,"account":"default"},{"msg_id":6}]
            }),
        )
        .await?;
    assert_eq!(out.meta["account"], "multi");
    let errors = out.data["errors"].as_array().unwrap();
    assert_eq!(errors.len(), 3);
    for (i, label) in ["work", "default", "work"].into_iter().enumerate() {
        assert_eq!(errors[i]["account"], label);
        assert_eq!(errors[i]["index"], i);
        assert_eq!(errors[i]["msg_id"], i + 4);
        assert_eq!(errors[i]["topic_id"], 3);
        assert_eq!(errors[i]["error"]["code"], "ACCOUNT_OFFLINE");
    }
    assert_eq!(errors[1]["chat"], "me");
    assert_eq!(errors[2]["chat"], -20);
    assert_eq!(app.limits.snapshot(), json!({}));
    Ok(())
}

#[tokio::test]
async fn invalid_selectors_fail_before_account_lookup() -> Result<()> {
    let (_dir, app) = offline("").await?;
    for args in [
        json!({"chat":"feed","msg_id":1}),
        json!({"chat":"stories_feed","topic_id":7}),
        json!({"chat":"feed","limit":51}),
        json!({"chat":"feed","action":"sheet","limit":17}),
        json!({"chat":42,"action":"sheet","profile_photo_index":-1}),
        json!({"chat":42,"action":"sheet","profile_photo_index":0,"limit":0}),
        json!({"chat":42,"action":"sheet","profile_photo_index":0,"cursor":"x"}),
        json!({"chat":42,"action":"sheet","profile_photo_index":0,"from_date":"2025-01-01"}),
        json!({"chat":42,"action":"sheet","from_date":" "}),
        json!({"chat":42,"action":"sheet","from_date":"2025-01-01T00:00:00.1Z","to_date":"2025-01-01T00:00:00.9Z"}),
        json!({"chat":42,"msg_id":1,"story_ids":[2]}),
        json!({"chat":42,"msg_ids":[]}),
        json!({"chat":42,"msg_ids":[1],"action":"inspect"}),
        json!({"chat":42,"msg_ids":[1],"timestamps":true,"action":"transcribe"}),
        json!({"chat":42,"msg_ids":[1],"segments_only":true,"action":"transcribe"}),
        json!({"chat":42,"msg_id":1,"segments_only":true,"timestamps":false,"action":"transcribe"}),
        json!({"chat":42,"msg_id":1,"include_segments":false,"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"at_sec":0,"segments_only":true,"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"query":"term","action":"info"}),
        json!({"chat":42,"msg_id":1,"query":"term","action":"transcribe"}),
        json!({"chat":42,"msg_id":1,"pages":[],"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"pages":[0],"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"query":" ","action":"inspect"}),
        json!({"chat":42,"msg_id":1,"query":"term","frames":2,"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"query":"term","excerpt_chars":1,"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"excerpt_chars":0,"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"excerpt_chars":24577,"action":"inspect"}),
        json!({"chat":42,"msg_id":1,"query":"term","timestamps":true,"action":"inspect"}),
        json!({"chat":42,"story_id":1,"topic_id":1}),
        json!({"chat":42,"msg_id":1,"topic_id":0}),
        json!({"chat":42,"msg_id":1,"force":true}),
        json!({"chat":42,"msg_id":1,"cursor":"unused"}),
        json!({"chat":42,"msg_id":1,"limit":1}),
        json!({"chat":42,"msg_id":1,"action":"inspect","at_sec":1,"frames":3}),
        json!({"targets":[{"chat":"me","story_id":1},{"chat":"me","profile_photo_index":-1}]}),
    ] {
        let err = app.call("media", args.clone()).await.err().unwrap();
        assert_eq!(
            crate::failure(&err)["error"]["code"],
            "INVALID_ARGUMENT",
            "{args}"
        );
    }
    let err = app
        .call("media", json!({"chat":42,"msg_id":1,"action":"download"}))
        .await
        .err()
        .unwrap();
    assert_eq!(crate::failure(&err)["error"]["code"], "DOWNLOAD_DISABLED");
    assert_eq!(app.limits.snapshot(), json!({}));
    Ok(())
}

#[tokio::test]
async fn inline_bytes_respect_declared_size_and_preview_cap() -> Result<()> {
    struct Inline(Option<usize>);
    impl Downloadable for Inline {
        fn to_data(&self) -> Option<Vec<u8>> {
            Some(vec![1, 2, 3])
        }
        fn size(&self) -> Option<usize> {
            self.0
        }
        fn to_raw_input_location(&self) -> Option<tl::enums::InputFileLocation> {
            panic!("inline media must not request a download")
        }
    }
    let account = Account::offline("default", 77);
    for expected in [Some(3), None] {
        assert_eq!(bytes(&account, &Inline(expected), 3).await?, [1, 2, 3]);
        assert_eq!(
            bytes(&account, &Inline(expected), 2)
                .await
                .unwrap_err()
                .to_string(),
            TOO_BIG
        );
    }
    for expected in [2, 4] {
        let err = bytes(&account, &Inline(Some(expected)), 4)
            .await
            .unwrap_err();
        assert!(err.to_string().starts_with("DOWNLOAD_FAILED:"));
    }
    Ok(())
}

fn recording_media(ttl_seconds: Option<i32>, video: bool) -> tl::types::MessageMediaDocument {
    use tl::types as t;
    let doc = t::Document {
        id: 55,
        access_hash: 9,
        file_reference: vec![],
        date: 0,
        mime_type: if video {
            "video/mp4"
        } else {
            "Audio/OGG; codecs=opus"
        }
        .into(),
        // A video cache miss must stop before any attempt to access Telegram.
        size: if video { INPUT_LIMIT as i64 + 1 } else { 512 },
        thumbs: None,
        video_thumbs: None,
        dc_id: 2,
        attributes: vec![],
    };
    t::MessageMediaDocument {
        nopremium: false,
        spoiler: false,
        video,
        round: false,
        voice: !video,
        document: Some(doc.into()),
        alt_documents: None,
        video_cover: None,
        video_timestamp: None,
        ttl_seconds,
    }
}

pub(super) fn recording(ttl_seconds: Option<i32>, info: Value, video: bool) -> Result<Source> {
    let media = recording_media(ttl_seconds, video);
    Source::new(
        10,
        42,
        Attachment::Document(Document::from_raw_media(media)),
        "",
        info,
    )
}

#[test]
fn video_metadata_agrees_with_history_in_both_attribute_orders() -> Result<()> {
    use tl::types as t;
    for (round_message, kind) in [(true, "video_note"), (false, "video")] {
        let video = t::DocumentAttributeVideo {
            round_message,
            nosound: false,
            supports_streaming: true,
            duration: 7.123456,
            w: 384,
            h: 384,
            preload_prefix_size: None,
            video_start_ts: None,
            video_codec: None,
        };
        let audio = t::DocumentAttributeAudio {
            voice: false,
            duration: 7,
            title: None,
            performer: None,
            waveform: None,
        };
        for attrs in [
            vec![video.clone().into(), audio.clone().into()],
            vec![audio.into(), video.into()],
        ] {
            for (seconds, period) in [(None, None), (Some(15), None), (None, Some(60))] {
                let mut media = recording_media(seconds, true);
                media.video = false;
                let Some(tl::enums::Document::Document(doc)) = &mut media.document else {
                    unreachable!()
                };
                doc.mime_type = " Video/MP4; codecs=avc1 ".into();
                doc.attributes = attrs.clone();
                doc.attributes.push(
                    t::DocumentAttributeFilename {
                        file_name: " clip\u{202e}\n1.mp4 ".into(),
                    }
                    .into(),
                );
                let mut msg = crate::record::tests::fixture(t::PeerUser { user_id: 10 }.into(), 42);
                msg.ttl_period = period;
                msg.media = Some(media.clone().into());
                let history = &crate::record::raw(&msg.into())["media"];
                let mut info = json!({});
                if let Some(ttl) = period {
                    info["ttl_period"] = json!(ttl);
                }
                let source = Source::new(
                    10,
                    42,
                    Attachment::from_raw(media.into()).unwrap(),
                    "",
                    info,
                )?;
                let temporary = seconds.is_some() || period.is_some();
                assert_eq!(source.temporary(), temporary);
                for row in [&source.info, history] {
                    assert_eq!(row["type"], kind);
                    assert_eq!(row["duration"], 7.123456);
                    assert_eq!(row["width"], 384);
                    assert_eq!(row["height"], 384);
                    assert_eq!(row["filename"], "clip 1.mp4");
                    assert_eq!(row["ttl_seconds"], json!(seconds));
                    assert_eq!(row.get("source_id"), (!temporary).then_some(&json!(55)));
                }
                assert_eq!(source.info["mime_type"], "video/mp4");
                assert_eq!(history["kind"], kind);
                assert_eq!(history["mime"], "Video/MP4; codecs=avc1");
                assert_eq!(history["mime_type"], history["mime"]);
                assert_eq!(history["file_size"], source.info["size"]);
                assert_eq!(history["size"], source.info["size"]);
                for key in ["kind", "mime", "file_size"] {
                    assert!(source.info.get(key).is_none());
                }
            }
        }
    }
    Ok(())
}

#[tokio::test]
async fn disappearing_media_stays_out_of_transfers_and_transcripts() -> Result<()> {
    let (_dir, app) = offline("TELEGRAM_EXPOSED_TOOLS=all").await?;
    let account = Account::offline("default", 77);
    let regular = recording(None, json!({}), false)?;
    assert_eq!(regular.info["source_id"], 55);
    assert_eq!(regular.info["type"], "voice");
    assert_eq!(regular.info["mime_type"], "audio/ogg");
    for action in [
        MediaAction::Download,
        MediaAction::Transcribe,
        MediaAction::Inspect,
    ] {
        for source in [
            recording(Some(15), json!({}), false)?,
            recording(None, json!({"ttl_period":60}), false)?,
        ] {
            assert!(source.info.get("source_id").is_none());
            let err = process(&app, &account, source, &Media::default(), action)
                .await
                .err()
                .unwrap();
            assert_eq!(err.to_string(), TEMPORARY);
        }
    }
    Ok(())
}

#[test]
fn scoped_targets() -> Result<()> {
    let a = serde_json::from_value(json!({"topic_id":5,"chat":-7,"msg_ids":[1,2]}))?;
    let (items, batch) = targets(&a, MediaAction::Info)?;
    assert!(batch);
    assert_eq!(
        items[1],
        MediaTarget {
            chat: Some(Peer::Id(-7)),
            msg_id: Some(2),
            topic_id: Some(5),
            ..Default::default()
        }
    );
    for invalid in [
        json!({"msg_id":2147483648i64}),
        json!({"msg_id":1,"force":true}),
    ] {
        assert!(
            serde_json::from_value::<Media>(json!({"topic_id":5,"chat":-7,"targets":[invalid]}))
                .is_err()
        );
    }
    for invalid in [
        json!({"story_id":1}),
        json!({"msg_id":1,"topic_id":6}),
        json!({"msg_id":0}),
        json!({"msg_id":1,"story_id":2}),
        json!({"profile_photo_index":0}),
        json!({"msg_id":1,"account":"all"}),
        json!({"msg_id":1,"account":"*"}),
        json!({"msg_id":1,"account":""}),
    ] {
        let args = serde_json::from_value(json!({"topic_id":5,"chat":-7,"targets":[invalid]}))?;
        assert!(targets(&args, MediaAction::Sheet).is_err());
    }
    Ok(())
}
#[test]
fn batch_limits_and_focus() -> Result<()> {
    for (act, max) in [
        (MediaAction::Info, 30),
        (MediaAction::Sheet, 16),
        (MediaAction::Transcribe, 10),
    ] {
        let mut args = Media {
            chat: Some(Peer::Id(42)),
            story_ids: Some(vec![1; max]),
            ..Default::default()
        };
        assert!(targets(&args, act).is_ok());
        args.story_ids = Some(vec![1; max + 1]);
        assert!(targets(&args, act).is_err());
    }
    for k in ["at_sec", "start_sec", "end_sec", "frames"] {
        let mut a: Media =
            serde_json::from_value(json!({"action":"inspect","msg_id":1,(k):2,"force":true}))?;
        assert!(a.focused());
        assert!(validate(&a).is_ok());
        a.timestamps = Some(true);
        assert!(validate(&a).is_err());
        a.timestamps = None;
        a.action = Some(MediaAction::Transcribe);
        assert!(validate(&a).is_err());
    }
    for args in [
        json!({"msg_id":1,"at_sec":-1}),
        json!({"msg_id":1,"frames":0}),
        json!({"msg_id":1,"end_sec":0}),
        json!({"msg_id":1,"start_sec":2,"at_sec":3}),
        json!({"msg_id":1,"subdir":"ignored"}),
    ] {
        let mut a: Media = serde_json::from_value(args)?;
        a.action = Some(MediaAction::Inspect);
        assert!(validate(&a).is_err());
    }
    Ok(())
}

#[test]
fn incomplete_downloads_are_not_previewed() {
    assert!(complete(0, None).is_err());
    assert!(complete(7, Some(8)).is_err());
    assert!(complete(9, Some(8)).is_err());
    assert!(complete(8, Some(8)).is_ok());
    assert!(complete(8, None).is_ok());
}

#[test]
fn group_rpc_errors_keep_the_flood_wait() {
    let rpc = tl::types::RpcError {
        error_code: 420,
        error_message: "FLOOD_WAIT_31".into(),
    };
    let errors = group_failure(grammers_client::InvocationError::Rpc(rpc.into()).into(), 2);
    assert_eq!(errors.len(), 2);
    let error = errors[0].as_ref().err().unwrap();
    let limits = crate::rate::Limits::default();
    limits.observe("a", error);
    assert!(limits.charge("a", "media", None).is_err());
    assert_eq!(crate::failure(error)["error"]["retry_after_sec"], 31);
}

#[cfg(feature = "local-asr")]
// Opt-in acceptance check for a disposable setup profile and a generated
// Ogg/Opus fixture. No Telegram account, transfer root or cloud key is used.
#[tokio::test]
#[ignore = "requires TDOTME_TEST_PROFILE from setup --local-model and TDOTME_TEST_OGG"]
async fn local_voice_roundtrip() -> Result<()> {
    use crate::catalog::{Include, Messages};
    let file = std::path::PathBuf::from(std::env::var_os("TDOTME_TEST_PROFILE").unwrap());
    let mut cfg = crate::Config::profile(&file)?;
    assert_eq!(cfg.speech_provider(), "local");
    assert!(!cfg.allow_download);
    let voice = std::fs::read(std::env::var_os("TDOTME_TEST_OGG").unwrap())?;
    assert!(voice.starts_with(b"OggS"));
    // Isolate the writable mirror even across repeated test runs.
    let dir = tempfile::tempdir()?;
    let models = dir.path().join("models");
    std::fs::create_dir(&models)?;
    for model in crate::models::selected(&cfg)?.load(&cfg)? {
        std::fs::copy(&model, models.join(model.file_name().unwrap()))?;
    }
    cfg.data_dir = dir.path().to_owned();
    let app = App::start(cfg, true).await?;
    let account = Account::offline("default", 77);
    let mut msg = crate::record::tests::fixture(tl::types::PeerUser { user_id: 10 }.into(), 42);
    let mut media = recording_media(None, false);
    let Some(tl::enums::Document::Document(doc)) = &mut media.document else {
        unreachable!()
    };
    doc.size = voice.len() as i64;
    doc.attributes.push(
        tl::types::DocumentAttributeAudio {
            voice: true,
            duration: 78,
            title: None,
            performer: None,
            waveform: None,
        }
        .into(),
    );
    msg.message.clear();
    msg.media = Some(media.clone().into());
    let row = crate::record::raw(&msg.into());
    app.mirror
        .upsert_messages(&account.label, std::slice::from_ref(&row))?;
    let read = Messages {
        include: Some(vec![Include::TranscriptSource]),
        ..Default::default()
    };
    let mut first = row.clone();
    speech::enrich(&app, &account, &mut first, &read).await;
    assert_eq!(first["transcribe"]["provider"], "local");
    assert_eq!(first["transcribe"]["uploads_audio"], false);
    let args: Media = serde_json::from_value(first["transcribe"]["args"].clone())?;
    let act = validate(&args)?;
    assert_eq!(act, MediaAction::Transcribe);
    let source = || {
        Source::new(
            10,
            42,
            Attachment::from_raw(media.clone().into()).unwrap(),
            "",
            json!({}),
        )
    };
    let result = process_with(&app, &account, source()?, &args, act, async |media, cap| {
        assert_eq!(media.size(), Some(voice.len()));
        assert!(voice.len() <= cap);
        Ok(voice)
    })
    .await?
    .data;
    let text = result["transcript"].as_str().unwrap();
    assert!(!text.trim().is_empty());
    assert_eq!(
        result["model"],
        app.config.get("TELEGRAM_TRANSCRIBE_LOCAL_MODEL").unwrap()
    );
    assert_eq!(result["cached"], false);
    let mut again = row;
    speech::enrich(&app, &account, &mut again, &read).await;
    assert_eq!(again["transcript_source"], "local");
    assert_eq!(again["transcript"], text);
    assert!(again.get("transcribe").is_none());
    let timed = result["model"] != "qwen3_asr_06_b";
    let hit = process(
        &app,
        &account,
        source()?,
        &Media {
            timestamps: Some(timed),
            ..args
        },
        act,
    )
    .await?;
    assert_eq!(hit.data["cached"], true);
    assert_eq!(hit.data["transcript"], text);
    if timed {
        assert!(!hit.data["segments"].as_array().unwrap().is_empty());
    }
    assert!(!dir.path().join("audit.jsonl").exists());
    Ok(())
}
