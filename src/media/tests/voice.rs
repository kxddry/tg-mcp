use super::*;
use crate::catalog::Messages;
use axum::{Router, body::Bytes, routing::post};
use std::sync::{Arc, Mutex};
use tokio::{sync::Notify, time::Duration};

const SLOW: i64 = 101;
const EMPTY: i64 = 102;
const UNAVAILABLE: i64 = 104;

#[derive(Default)]
struct Cloud {
    posts: Mutex<Vec<i64>>,
    loads: Mutex<Vec<i64>>,
    received: Notify,
    release: Notify,
}

async fn fixture() -> Result<(tempfile::TempDir, App, Arc<Cloud>)> {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let profile = format!(
        "TELEGRAM_TRANSCRIBE_OPENAI_API_KEY=fixture\nTELEGRAM_TRANSCRIBE_OPENAI_URL=http://{}/v1",
        listener.local_addr()?
    );
    let (dir, app) = offline(&profile).await?;
    let cloud = Arc::new(Cloud::default());
    let server = cloud.clone();
    let router = Router::new().route(
        "/v1/audio/transcriptions",
        post(move |body: Bytes| async move {
            // Derive the answer from the uploaded file, never from request order.
            let body = std::str::from_utf8(&body).unwrap();
            let (_, file) = body.split_once("\r\n\r\nOggS-").unwrap();
            let id: i64 = file.lines().next().unwrap().parse().unwrap();
            let first = {
                let mut posts = server.posts.lock().unwrap();
                let first = !posts.contains(&id);
                posts.push(id);
                first
            };
            if first && id == SLOW {
                server.received.notify_one();
                server.release.notified().await;
            }
            let text = if first && id == EMPTY {
                String::new()
            } else {
                format!("voice {id}")
            };
            let status = if first && id == UNAVAILABLE {
                axum::http::StatusCode::SERVICE_UNAVAILABLE
            } else {
                axum::http::StatusCode::OK
            };
            (status, axum::Json(json!({"text":text})))
        }),
    );
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    Ok((dir, app, cloud))
}

impl Cloud {
    async fn media(&self, app: &App, id: i32, doc: i64, args: &Media) -> Result<Output> {
        let mut media = recording_media(None, false);
        let Some(tl::enums::Document::Document(raw)) = &mut media.document else {
            unreachable!()
        };
        raw.id = doc;
        let info = if id > 0 {
            json!({"msg_id":id})
        } else {
            json!({"story_id":-id})
        };
        let source = Source::new(
            10,
            id,
            Attachment::from_raw(media.into()).unwrap(),
            "",
            info,
        )?;
        let account = Account::offline("default", 77);
        process_with(
            app,
            &account,
            source,
            args,
            validate(args)?,
            async |media, _| {
                let id = document(media).unwrap().id();
                self.loads.lock().unwrap().push(id);
                Ok(format!("OggS-{id}").into_bytes())
            },
        )
        .await
    }

    async fn accepted(&self, request: impl Future<Output = Result<Output>>) -> Result<()> {
        tokio::select! {
            _ = self.received.notified() => Ok(()),
            result = request => { result?; bail!("expected a pending POST") }
            _ = tokio::time::sleep(Duration::from_secs(5)) => bail!("no POST received"),
        }
    }
}

fn transcribe() -> Media {
    Media {
        action: Some(MediaAction::Transcribe),
        ..Default::default()
    }
}

#[tokio::test]
async fn document_controls_reject_audio_and_video_before_any_transfer() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let account = Account::offline("default", 77);
    for controls in [
        json!({"query":"ok"}),
        json!({"pages":[1]}),
        json!({"excerpt_chars":120}),
    ] {
        let mut args: Media = serde_json::from_value(controls)?;
        args.action = Some(MediaAction::Inspect);
        args.msg_id = Some(42);
        let err = cloud.media(&app, 42, 105, &args).await.err().unwrap();
        assert_eq!(crate::failure(&err)["error"]["code"], "INVALID_ARGUMENT");
        let source = recording(None, json!({"msg_id":42}), true)?;
        let err = process(&app, &account, source, &args, validate(&args)?)
            .await
            .err()
            .unwrap();
        assert_eq!(crate::failure(&err)["error"]["code"], "INVALID_ARGUMENT");
    }
    assert!(cloud.loads.lock().unwrap().is_empty());
    assert!(cloud.posts.lock().unwrap().is_empty());
    Ok(())
}

#[tokio::test]
async fn partial_batch_keeps_audio_and_indices_across_reopen() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let account = Account::offline("default", 77);
    let docs = [SLOW, EMPTY, 103];
    let mut rows = Vec::new();
    let mut history = json!({"messages":[]});
    for (id, doc) in [42, 43, 44].into_iter().zip(docs) {
        let row = json!({"chat_id":10,"id":id,"media":{"kind":"voice","source_id":doc}});
        app.mirror
            .upsert_messages(&account.label, std::slice::from_ref(&row))?;
        let mut before = row.clone();
        speech::enrich(&app, &account, &mut before, &Messages::default()).await;
        assert_eq!(before["transcribe"]["args"]["msg_id"], id);
        assert_eq!(before["transcribe"]["uploads_audio"], true);
        history["messages"].as_array_mut().unwrap().push(before);
        let info = cloud.media(&app, id, doc, &Media::default()).await?;
        assert_eq!(info.data["source_id"], doc);
        rows.push(row);
    }
    assert!(cloud.loads.lock().unwrap().is_empty());
    assert!(cloud.posts.lock().unwrap().is_empty());

    speech::suggest_batches(&mut history);
    assert_eq!(history["batch_transcribe"].as_array().unwrap().len(), 1);
    let call = &history["batch_transcribe"][0];
    assert_eq!(call["tool"], "media");
    assert_eq!(call["uploads_audio"], true);
    let args: Media = serde_json::from_value(call["args"].clone())?;
    let act = validate(&args)?;
    assert_eq!(act, MediaAction::Transcribe);
    assert_eq!(args.msg_ids, Some(vec![42, 43, 44]));
    let (items, _) = targets(&args, act)?;
    let mut batch = Batch::default();
    let mut first = Box::pin(cloud.media(&app, 42, SLOW, &args));
    cloud.accepted(first.as_mut()).await?;
    // A competing request for the last item finishes before the first one.
    assert_eq!(
        cloud.media(&app, 44, 103, &transcribe()).await?.data["transcript"],
        "voice 103"
    );
    cloud.release.notify_one();
    assert!(batch.push("default", first.await, || json!(items[0])));
    for (target, doc) in items.iter().zip(docs).skip(1) {
        let out = cloud.media(&app, target.msg_id.unwrap(), doc, &args).await;
        assert!(batch.push("default", out, || json!(target)));
    }
    let out = batch
        .finish(&app, "default", act, items.len(), None)
        .await?;
    assert_eq!(out.data["count"], 2);
    assert_eq!(out.meta["scanned"], 3);
    for (item, index, id, text) in [(0, 0, 42, "voice 101"), (1, 2, 44, "voice 103")] {
        let hit = &out.data["items"][item];
        assert_eq!(hit["account"], "default");
        assert_eq!(hit["index"], index);
        assert_eq!(hit["msg_id"], id);
        assert_eq!(hit["transcript"], text);
    }
    let err = &out.data["errors"][0];
    assert_eq!(err["index"], 1);
    assert_eq!(err["account"], "default");
    assert_eq!(err["msg_id"], 43);
    assert_eq!(err["error"]["code"], "EMPTY_TRANSCRIPT");
    assert!(app.mirror.transcript("default", 10, 43, EMPTY)?.is_none());

    let cfg = (*app.config).clone();
    drop(app);
    let app = App::start(cfg, true).await?;
    let mut refreshed = Vec::new();
    for (mut row, doc) in rows.into_iter().zip(docs).rev() {
        speech::enrich(&app, &account, &mut row, &Messages::default()).await;
        if doc == EMPTY {
            assert!(row.get("transcript").is_none());
            assert!(row.get("transcribe").is_none());
            assert_eq!(row["transcript_skipped"], "retry_later");
            assert!((1..=120).contains(&row["retry_in_sec"].as_u64().unwrap()));
        } else {
            assert_eq!(row["transcript"], format!("voice {doc}"));
            let hit = cloud
                .media(&app, row["id"].as_i64().unwrap() as i32, doc, &args)
                .await?;
            assert_eq!(hit.data["cached"], true);
            assert_eq!(hit.data["transcript"], row["transcript"]);
        }
        refreshed.push(row);
    }
    let mut history = json!({"messages":refreshed});
    speech::suggest_batches(&mut history);
    assert!(history.get("batch_transcribe").is_none());
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW, 103, EMPTY]);
    assert_eq!(*cloud.loads.lock().unwrap(), [SLOW, 103, EMPTY]);
    Ok(())
}

#[tokio::test]
async fn waiter_does_not_resubmit_a_deleted_recording() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let mut first = Box::pin(cloud.media(&app, 42, SLOW, &args));
    cloud.accepted(first.as_mut()).await?;
    let mut second = Box::pin(cloud.media(&app, 42, SLOW, &args));
    assert!(futures::poll!(&mut second).is_pending());
    cloud.release.notify_one();
    assert_eq!(first.await?.data["transcript"], "voice 101");
    app.mirror.delete("default", 10, &[42])?;
    let err = second.await.err().unwrap();
    assert_eq!(crate::failure(&err)["error"]["code"], "STALE_RECORDING");
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW]);
    assert_eq!(*cloud.loads.lock().unwrap(), [SLOW]);
    assert!(app.mirror.transcript("default", 10, 42, SLOW)?.is_none());
    Ok(())
}

#[tokio::test]
async fn edit_during_download_blocks_the_old_file_before_dispatch() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let account = Account::offline("default", 77);
    let old = recording(None, json!({"msg_id":42}), false)?;
    let updated = json!({"chat_id":10,"id":42,"media":{"kind":"voice","source_id":103}});
    let args = transcribe();
    let result = process_with(
        &app,
        &account,
        old,
        &args,
        validate(&args)?,
        async |_, _| {
            app.mirror.live_edit("default", 10, 42, Some(&updated))?;
            Ok(b"OggS-55".to_vec())
        },
    )
    .await;
    assert_eq!(
        crate::failure(&result.err().unwrap())["error"]["code"],
        "STALE_RECORDING"
    );
    assert!(cloud.posts.lock().unwrap().is_empty());
    let new = cloud.media(&app, 42, 103, &args).await?;
    assert_eq!(new.data["transcript"], "voice 103");
    assert_eq!(*cloud.posts.lock().unwrap(), [103]);
    Ok(())
}

#[tokio::test]
async fn old_story_response_cannot_evict_new_audio() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let mut old = Box::pin(cloud.media(&app, -42, SLOW, &args));
    cloud.accepted(old.as_mut()).await?;
    let new = cloud.media(&app, -42, 103, &args).await?;
    assert_eq!(new.data["transcript"], "voice 103");
    cloud.release.notify_one();
    let late = old.await;
    let hit = cloud.media(&app, -42, 103, &args).await?;
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW, 103]);
    assert_eq!(hit.data["transcript"], "voice 103");
    assert_eq!(hit.data["cached"], true);
    assert_eq!(
        crate::failure(&late.err().unwrap())["error"]["code"],
        "STALE_RECORDING"
    );
    Ok(())
}

#[tokio::test]
async fn timeout_preserves_success_and_excludes_the_inflight_item_from_the_tail() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let mut batch = Batch::default();
    let first = cloud.media(&app, 41, 103, &args).await;
    assert!(batch.push("default", first, || json!({"msg_id":41})));
    let mut pending = Box::pin(cloud.media(&app, 42, SLOW, &args));
    cloud.accepted(pending.as_mut()).await?;
    let result = attempt(Some(Instant::now()), pending).await;
    assert!(!batch.push("default", result, || json!({"msg_id":42})));
    let out = batch
        .finish(&app, "default", MediaAction::Transcribe, 3, None)
        .await?;
    assert_eq!(out.data["items"][0]["transcript"], "voice 103");
    assert_eq!(out.data["errors"][0]["index"], 1);
    assert_eq!(
        out.data["errors"][0]["error"]["code"],
        "TRANSCRIBE_UNCONFIRMED"
    );
    assert_eq!(out.data["rate_limited_remaining"], 0);
    assert_eq!(out.meta["stopped_reason"], "timeout_budget");
    assert_eq!(out.meta["next_index"], 2);
    assert_eq!(
        out.meta["summary"],
        json!({
            "status":"partial","requested":3,"succeeded":1,"failed":1,"skipped":1
        })
    );
    let err = cloud.media(&app, 42, SLOW, &args).await.err().unwrap();
    assert_eq!(
        crate::failure(&err)["error"]["code"],
        "TRANSCRIBE_RETRY_LATER"
    );
    assert_eq!(*cloud.posts.lock().unwrap(), [103, SLOW]);
    cloud.release.notify_one();
    Ok(())
}

#[tokio::test]
async fn deadline_guards_the_same_recording_across_restart() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let mut first = Box::pin(cloud.media(&app, 42, SLOW, &args));
    cloud.accepted(first.as_mut()).await?;
    let err = crate::audit::with_deadline(Duration::ZERO, first)
        .await
        .err()
        .unwrap();
    assert_eq!(crate::failure(&err)["error"]["code"], "TIMEOUT");
    let retry = cloud.media(&app, 42, SLOW, &args).await.err().unwrap();
    assert_eq!(
        crate::failure(&retry)["error"]["code"],
        "TRANSCRIBE_RETRY_LATER"
    );
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW]);
    assert!(app.mirror.transcript("default", 10, 42, SLOW)?.is_none());
    cloud.release.notify_one();
    let cfg = (*app.config).clone();
    drop(app);
    let reopened = App::start(cfg, true).await?;
    let retry = cloud.media(&reopened, 42, SLOW, &args).await.err().unwrap();
    assert_eq!(
        crate::failure(&retry)["error"]["code"],
        "TRANSCRIBE_RETRY_LATER"
    );
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW]);
    assert_eq!(*cloud.loads.lock().unwrap(), [SLOW]);
    // Neither a different message nor a replacement document inherits the hold.
    cloud.media(&reopened, 43, SLOW, &args).await?;
    cloud.media(&reopened, 42, 105, &args).await?;
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW, SLOW, 105]);
    Ok(())
}

#[tokio::test]
async fn http_error_expires_once_and_success_clears_the_guard() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let err = cloud
        .media(&app, 42, UNAVAILABLE, &args)
        .await
        .err()
        .unwrap();
    assert_eq!(
        crate::failure(&err)["error"]["code"],
        "TRANSCRIBE_HTTP_ERROR"
    );
    let cfg = (*app.config).clone();
    drop(app);
    let app = App::start(cfg.clone(), true).await?;
    let key = crate::mirror::speech_key("default", 10, 42, UNAVAILABLE);
    let stamp = |seconds: i64| -> Result<()> {
        assert_eq!(
            app.mirror.lock()?.execute(
                "UPDATE sync_state SET updated_at=datetime('now',? || ' seconds') WHERE key=?",
                rusqlite::params![-seconds, key],
            )?,
            1
        );
        Ok(())
    };
    stamp(110)?;
    let account = Account::offline("default", 77);
    let note = json!({"chat_id":10,"id":42,"media":{"type":"voice","source_id":UNAVAILABLE}});
    let args_read = Messages {
        sync_to_db: Some(false),
        ..Default::default()
    };
    let mut before = note.clone();
    speech::enrich(&app, &account, &mut before, &args_read).await;
    assert!((1..=10).contains(&before["retry_in_sec"].as_u64().unwrap()));
    assert!(before.get("transcribe").is_none());
    let err = cloud
        .media(&app, 42, UNAVAILABLE, &args)
        .await
        .err()
        .unwrap();
    assert_eq!(
        crate::failure(&err)["error"]["code"],
        "TRANSCRIBE_RETRY_LATER"
    );
    assert_eq!(*cloud.loads.lock().unwrap(), [UNAVAILABLE]);
    stamp(121)?;
    let mut after = note;
    speech::enrich(&app, &account, &mut after, &args_read).await;
    assert_eq!(after["transcribe"]["args"]["msg_id"], 42);
    assert!(after.get("retry_in_sec").is_none());
    let ok = cloud.media(&app, 42, UNAVAILABLE, &args).await?;
    assert_eq!(ok.data["cached"], false);
    assert!(ok.data.get("upload_attempt").is_none());
    assert_eq!(
        app.mirror.lock()?.query_row(
            "SELECT count(*) FROM sync_state WHERE key=?",
            [&key],
            |r| r.get::<_, i64>(0),
        )?,
        0
    );
    drop(app);
    let app = App::start(cfg, true).await?;
    assert_eq!(
        cloud.media(&app, 42, UNAVAILABLE, &args).await?.data["cached"],
        true
    );
    assert_eq!(*cloud.posts.lock().unwrap(), [UNAVAILABLE; 2]);
    Ok(())
}

#[tokio::test]
async fn overlapping_mirrors_recheck_the_guard_and_cache_after_download() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let second = App::start((*app.config).clone(), true).await?;
    let account = Account::offline("default", 77);
    let args = transcribe();
    for (id, doc) in [(42, SLOW), (43, 105)] {
        let recording = speech::Recording::document(10, id, doc);
        let download = async {
            let request = cloud.media(&app, id, doc, &args);
            if doc == SLOW {
                cloud.accepted(request).await?;
            } else {
                request.await?;
            }
            Ok(format!("OggS-{doc}").into_bytes())
        };
        let result = speech::transcribe(
            &second,
            &account,
            recording,
            std::time::Instant::now(),
            download,
            "audio/ogg",
            &args,
        )
        .await;
        if doc == SLOW {
            cloud.release.notify_one();
            assert_eq!(
                crate::failure(&result.unwrap_err())["error"]["code"],
                "TRANSCRIBE_RETRY_LATER"
            );
        } else {
            assert_eq!(result?["cached"], true);
        }
    }
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW, 105]);
    Ok(())
}

#[tokio::test]
async fn failed_audit_does_not_reserve_or_send() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let audit = app.config.data_dir.join("audit.jsonl");
    std::fs::create_dir(&audit)?;
    let err = cloud
        .media(&app, 42, 105, &transcribe())
        .await
        .err()
        .unwrap();
    assert_eq!(crate::failure(&err)["error"]["code"], "AUDIT_FAILED");
    assert!(cloud.posts.lock().unwrap().is_empty());
    std::fs::remove_dir(audit)?;
    cloud.media(&app, 42, 105, &transcribe()).await?;
    assert_eq!(*cloud.posts.lock().unwrap(), [105]);
    Ok(())
}

#[tokio::test]
async fn failed_cache_commit_preserves_the_guard() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    app.mirror.lock()?.execute_batch(
        "CREATE TEMP TRIGGER fail_save BEFORE INSERT ON transcripts
         BEGIN SELECT raise(ABORT,'test write error'); END;",
    )?;
    assert!(cloud.media(&app, 42, 105, &transcribe()).await.is_err());
    let cfg = (*app.config).clone();
    drop(app);
    let app = App::start(cfg, true).await?;
    let err = cloud
        .media(&app, 42, 105, &transcribe())
        .await
        .err()
        .unwrap();
    assert_eq!(
        crate::failure(&err)["error"]["code"],
        "TRANSCRIBE_RETRY_LATER"
    );
    assert_eq!(*cloud.posts.lock().unwrap(), [105]);
    assert_eq!(*cloud.loads.lock().unwrap(), [105]);
    Ok(())
}

#[tokio::test]
async fn unscoped_delete_during_first_upload_prevents_an_orphan() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let mut first = Box::pin(cloud.media(&app, 42, SLOW, &args));
    cloud.accepted(first.as_mut()).await?;
    // No history or transcript yet. The live update has a message ID but no chat.
    app.mirror.update("default", |_, changes| {
        changes.push(crate::mirror::Change::UnscopedDelete(42));
        Ok(())
    })?;
    cloud.release.notify_one();
    let result = first.await;
    assert!(app.mirror.transcript("default", 10, 42, SLOW)?.is_none());
    assert_eq!(
        crate::failure(&result.err().unwrap())["error"]["code"],
        "STALE_RECORDING"
    );
    Ok(())
}

#[tokio::test]
async fn overlapping_requests_share_the_download_and_the_post() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let args = transcribe();
    let mut first = Box::pin(cloud.media(&app, 42, SLOW, &args));
    cloud.accepted(first.as_mut()).await?;
    let mut second = Box::pin(cloud.media(&app, 42, SLOW, &args));
    assert!(futures::poll!(&mut second).is_pending());
    cloud.release.notify_one();
    let (a, b) = tokio::try_join!(first, second)?;
    assert_eq!(a.data["transcript"], b.data["transcript"]);
    assert_eq!(a.data["cached"], false);
    assert_eq!(b.data["cached"], true);
    assert_eq!(*cloud.posts.lock().unwrap(), [SLOW]);
    assert_eq!(*cloud.loads.lock().unwrap(), [SLOW]);
    Ok(())
}

#[tokio::test]
async fn forced_recovery_and_failed_timing_preserve_ordinary_text() -> Result<()> {
    let (_dir, app, cloud) = fixture().await?;
    let mut args = Media {
        msg_id: Some(42),
        ..transcribe()
    };
    for code in ["EMPTY_TRANSCRIPT", "TRANSCRIBE_RETRY_LATER"] {
        let err = cloud.media(&app, 42, EMPTY, &args).await.err().unwrap();
        assert_eq!(crate::failure(&err)["error"]["code"], code);
    }
    args.force = Some(true);
    let good = cloud.media(&app, 42, EMPTY, &args).await?;
    assert_eq!(good.data["cached"], false);
    assert_eq!(good.data["transcript"], "voice 102");

    // A successful write cleared the guard. Timings can cost a new request.
    args.force = None;
    args.timestamps = Some(true);
    let err = cloud.media(&app, 42, EMPTY, &args).await.err().unwrap();
    assert_eq!(
        crate::failure(&err)["error"]["code"],
        "TIMESTAMPS_UNAVAILABLE"
    );
    args.timestamps = None;
    let hit = cloud.media(&app, 42, EMPTY, &args).await?;
    assert_eq!(hit.data["cached"], true);
    assert_eq!(hit.data["transcript"], good.data["transcript"]);
    assert_eq!(*cloud.posts.lock().unwrap(), [EMPTY; 3]);
    assert_eq!(*cloud.loads.lock().unwrap(), [EMPTY; 3]);
    Ok(())
}
