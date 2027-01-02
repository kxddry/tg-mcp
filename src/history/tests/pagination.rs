use super::*;
use std::{
    collections::VecDeque,
    sync::{Arc, Mutex},
};

mod merged;
mod token_bench;

const CHANNEL: i64 = 81;
const CHAT: i64 = -1_000_000_000_000 - CHANNEL;
const START: i32 = 1_798_588_800; // 2026-12-30 00:00:00 UTC
type Page = e::messages::Messages;

// Keep the real dispatch, scan, mirror and enrichment. Only replace the RPC.
tokio::task_local! {
    pub(in crate::history) static MARKED_UNREAD: (i32, i32);
}

async fn history(
    app: &App,
    args: Value,
    pages: impl Into<VecDeque<(i32, Page)>>,
) -> Result<Output> {
    let mut app = app.clone();
    let pages = Mutex::new(pages.into());
    app.history_page = Some(Arc::new(move |_, _, bound, limit| {
        let (expected, page) = pages.lock().unwrap().pop_front().expect("unexpected page");
        assert_eq!(bound, expected);
        let size = match &page {
            Page::ChannelMessages(p) => p.messages.len(),
            Page::Slice(p) => p.messages.len(),
            _ => panic!("unexpected page type"),
        };
        assert!(size <= limit as usize);
        Ok(page)
    }));
    app.call("messages", args).await
}

async fn forum() -> Result<(tempfile::TempDir, App)> {
    let dir = tempfile::tempdir()?;
    let cfg = Config::from_profile_str(
        "TELEGRAM_SESSION_NAME=home\nTELEGRAM_SESSION_NAME_WORK=work\nTELEGRAM_TRANSCRIBE_OPENAI_API_KEY=fixture",
        &dir.path().join("test.env"),
    )?;
    let app = App::start(cfg, true).await?;
    install(&app, Account::offline("work", 2)).await?;
    Ok((dir, app))
}

async fn install(app: &App, account: Account) -> Result<()> {
    account
        .session
        .cache_peer(PeerInfo::Channel {
            id: CHANNEL,
            auth: Some(PeerAuth::from_hash(123)),
            kind: None,
        })
        .await
        .map_err(anyhow::Error::from_boxed)?;
    app.install_offline(account);
    Ok(())
}

fn page(messages: Vec<e::Message>, count: i32, inexact: bool) -> Page {
    let raw = [
        0u32.to_bytes(),
        0u32.to_bytes(),
        CHANNEL.to_bytes(),
        String::new().to_bytes(),
        e::ChatPhoto::Empty.to_bytes(),
        START.to_bytes(),
    ]
    .concat();
    let mut forum = t::Channel::from_bytes(&raw).unwrap();
    forum.megagroup = true;
    forum.forum = true;
    t::messages::ChannelMessages {
        inexact,
        pts: 1,
        count,
        offset_id_offset: None,
        messages,
        topics: vec![],
        chats: vec![forum.into()],
        users: vec![],
    }
    .into()
}

fn message(id: i32, topic: i32) -> e::Message {
    let mut m = fixture(
        t::PeerChannel {
            channel_id: CHANNEL,
        }
        .into(),
        id,
    );
    m.date = START;
    if topic != 1 {
        let mut h = t::MessageReplyHeader::from_bytes(&0u32.to_bytes()).unwrap();
        h.forum_topic = true;
        h.reply_to_msg_id = Some(topic);
        m.reply_to = Some(h.into());
    }
    m.into()
}

fn note(id: i32, topic: i32, second: i32, round: bool) -> e::Message {
    let e::Message::Message(mut m) = message(id, topic) else {
        unreachable!()
    };
    m.date += second;
    let mut media = t::MessageMediaDocument::from_bytes(&0u32.to_bytes()).unwrap();
    media.round = round;
    media.voice = !round;
    media.document = Some(
        t::Document {
            id: id.into(),
            access_hash: 0,
            file_reference: vec![],
            date: m.date,
            mime_type: if round { "video/mp4" } else { "audio/ogg" }.into(),
            size: 512,
            thumbs: None,
            video_thumbs: None,
            dc_id: 2,
            attributes: vec![],
        }
        .into(),
    );
    m.media = Some(media.into());
    e::Message::Message(m)
}

fn ids(data: &Value) -> Vec<i64> {
    data["messages"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["id"].as_i64().unwrap())
        .collect()
}

#[tokio::test]
async fn marked_unread_does_not_restart_a_partial_scan_from_the_newest_end() -> Result<()> {
    let (_dir, app) = forum().await?;
    let user_id = 55;
    app.account("work")?
        .session
        .cache_peer(PeerInfo::User {
            id: user_id,
            auth: Some(PeerAuth::from_hash(111)),
            bot: Some(false),
            is_self: Some(false),
        })
        .await
        .map_err(anyhow::Error::from_boxed)?;
    let read = 10;
    let incoming = PAGE as i32;
    let boundary = read + incoming;
    let newest = boundary + 2;
    // Telegram does not filter a DM by sender. The first page is all incoming.
    let dm = |start: i32, end: i32| -> Page {
        let messages = (start..=end)
            .rev()
            .map(|id| {
                let mut m = fixture(t::PeerUser { user_id }.into(), id);
                m.date = START;
                m.out = id > boundary;
                m.into()
            })
            .collect();
        t::messages::MessagesSlice {
            inexact: false,
            count: newest,
            next_rate: None,
            offset_id_offset: None,
            search_flood: None,
            messages,
            topics: vec![],
            chats: vec![],
            users: vec![],
        }
        .into()
    };
    let mut args = json!({"chat":user_id,"account":"work","unread_only":true,
        "from_user":"me","from_date":"2026-12-30","limit":1});
    let first = MARKED_UNREAD
        .scope(
            (read, incoming),
            history(
                &app,
                args.clone(),
                [
                    (read, dm(read + 1, boundary)),
                    (0, dm(newest - incoming + 1, newest)),
                ],
            ),
        )
        .await?;
    assert_eq!(ids(&first.data), Vec::<i64>::new());
    assert_eq!(first.meta["order"], "asc");
    assert_eq!(first.meta["next_after_id"], boundary);
    assert!(first.meta.get("next_before_id").is_none());
    assert!(first.meta.get("unread_mark_fallback").is_none());
    args["after_id"] = first.meta["next_after_id"].clone();
    let next = MARKED_UNREAD
        .scope(
            (read, incoming),
            history(&app, args, [(boundary, dm(boundary + 1, newest))]),
        )
        .await?;
    assert_eq!(ids(&next.data), [i64::from(boundary + 1)]);
    assert_eq!(next.meta["next_after_id"], boundary + 1);
    Ok(())
}

#[tokio::test]
async fn scoped_chat_id_wins_over_the_plain_alias_offset() -> Result<()> {
    let (_dir, app) = forum().await?;
    app.mirror.set_alias("work", CHAT, Some("team"))?;
    for (offsets, expected) in [
        (json!({"team":44, (format!("work:{CHAT}")):40}), 40),
        (json!({"team":44, "work:@team":41}), 44),
        (
            json!({"work:team":44,"work:@team":400,(format!("work:{CHAT}")):40}),
            40,
        ),
        (json!({"team":42}), 42),
    ] {
        let args = json!({
            "after_id":50, "after_map":offsets,
            "chats":[{"account":"work","chat":"team","topic_id":7,"after_id":null}]
        });
        let next = expected + 1;
        let out = history(
            &app,
            args,
            [(expected, page(vec![message(next, 7)], 1, false))],
        )
        .await?;
        assert_eq!(ids(&out.data["chats"][0]), [i64::from(next)]);
    }
    Ok(())
}

#[tokio::test]
async fn inexact_count_does_not_end_a_topic_scan() -> Result<()> {
    let (_dir, app) = forum().await?;
    let out = history(
        &app,
        json!({"chat":CHAT,"account":"work","topic_id":7,"from_date":"2026-12-30"}),
        [
            (0, page(vec![message(42, 7), message(41, 7)], 2, true)),
            (41, page(vec![message(40, 7)], 3, false)),
        ],
    )
    .await?;
    assert_eq!(ids(&out.data), [42, 41, 40]);
    assert_eq!(out.meta["truncated"], false);
    Ok(())
}

#[tokio::test]
async fn repeated_ids_do_not_consume_a_result_or_exhaust_the_count() -> Result<()> {
    let (_dir, app) = forum().await?;
    let args = json!({"chat":CHAT,"account":"work","topic_id":7,"after_id":40,"limit":4});
    let out = history(
        &app,
        args,
        [
            (
                40,
                page(
                    vec![message(42, 7), message(41, 7), message(41, 7)],
                    4,
                    false,
                ),
            ),
            (42, page(vec![message(43, 7), message(42, 7)], 4, false)),
            (43, page(vec![message(44, 7)], 4, false)),
        ],
    )
    .await?;
    assert_eq!(ids(&out.data), [41, 42, 43, 44]);
    assert_eq!(out.meta["returned"], 4);
    assert_eq!(out.meta["scanned"], 6);
    assert_eq!(out.meta["truncated"], false);
    Ok(())
}

// General is filtered locally across the whole forum. Two pages from another
// topic fill a small request's scan budget before the first matching message.
fn other_topic(low: i32) -> Page {
    let rows = (low..low + PAGE as i32)
        .rev()
        .map(|id| message(id, 7))
        .collect();
    page(rows, (2 * PAGE + 1) as i32, false)
}

#[tokio::test]
async fn empty_general_page_can_resume_backwards() -> Result<()> {
    let (_dir, app) = forum().await?;
    let mut args =
        json!({"chat":CHAT,"topic_id":1,"account":"work","limit":2,"from_date":"2026-12-30"});
    let first = history(
        &app,
        args.clone(),
        [(0, other_topic(112)), (112, other_topic(12))],
    )
    .await?;
    assert_eq!(first.data["messages"], json!([]));
    assert_eq!(first.meta["truncated"], true);
    assert_eq!(first.meta["next_before_id"], 12);
    args["before_id"] = first.meta["next_before_id"].clone();
    let last = history(&app, args, [(12, page(vec![message(11, 1)], 1, false))]).await?;
    assert_eq!(ids(&last.data), [11]);
    assert_eq!(last.meta["truncated"], false);
    Ok(())
}

fn flood_wait(seconds: u32) -> Result<Page> {
    Err(grammers_client::InvocationError::Rpc(
        t::RpcError {
            error_code: 420,
            error_message: format!("FLOOD_WAIT_{seconds}"),
        }
        .into(),
    )
    .into())
}

#[tokio::test]
async fn queue_check_resumes_after_two_chat_caps_and_a_rate_limit() -> Result<()> {
    let (_dir, mut app) = forum().await?;
    let calls = Mutex::new(0);
    app.history_page = Some(Arc::new(move |_, _, _, _| {
        let mut count = calls.lock().unwrap();
        *count += 1;
        if *count == 46 {
            return flood_wait(16);
        }
        Ok(page(vec![], 0, false))
    }));
    let chats: Vec<_> = (-53..0).collect();
    let mut args = json!({"account":"work","chats":chats,"kind":"scheduled"});
    let mut verified = vec![];
    for (checked, skipped) in [(20, 33), (20, 13), (5, 8), (8, 0)] {
        let out = app.call("messages", args).await?;
        assert_eq!(out.meta["summary"]["succeeded"], checked);
        assert_eq!(out.meta["summary"]["skipped"], skipped);
        verified.extend(
            out.data["chats"]
                .as_array()
                .unwrap()
                .iter()
                .map(|row| row["chat_id"].as_i64().unwrap()),
        );
        if skipped == 8 {
            assert_eq!(verified.len(), 45);
            assert_eq!(out.meta["retry_after_sec"], 16);
        }
        args = out.meta["resume"]["args"].clone();
    }
    assert!(args.is_null());
    assert_eq!(verified, chats);
    Ok(())
}

#[tokio::test]
async fn scheduled_queue_check_distinguishes_eight_skips_from_eight_empty_chats() -> Result<()> {
    let (_dir, mut app) = forum().await?;
    let args = json!({"account":"work","chats":[-11,-12,-13,-14,-15,-16,-17,-18],
        "kind":"scheduled","sync_to_db":false});
    app.history_page = Some(Arc::new(|_, _, _, _| flood_wait(16)));
    let first = app.call("messages", args.clone()).await?;
    assert_eq!(first.envelope()["ok"], true);
    assert_eq!(first.data["chats"], json!([]));
    assert_eq!(first.data["errors"], json!([]));
    assert_eq!(
        first.meta["summary"],
        json!({
            "requested":8,"succeeded":0,"failed":0,"skipped":8,"status":"skipped"
        })
    );
    assert_eq!(first.meta["retry_after_sec"], 16);
    assert_eq!(first.meta["stopped_reason"], "rate_limited");
    let next = &first.meta["resume"];
    assert_eq!(next["from_index"], 0);
    assert_eq!(next["args"], args);

    let pages = (0..8)
        .map(|_| (0, page(vec![], 0, false)))
        .collect::<Vec<_>>();
    let last = history(&app, next["args"].clone(), pages).await?;
    assert_eq!(last.meta["returned"], 0);
    assert_eq!(
        last.meta["summary"],
        json!({
            "requested":8,"succeeded":8,"failed":0,"skipped":0,"status":"complete"
        })
    );
    assert!(last.meta.get("resume").is_none());
    Ok(())
}

#[tokio::test]
async fn partial_history_resumes_only_skipped_targets_with_original_bounds() -> Result<()> {
    let (_dir, mut app) = forum().await?;
    let args = json!({
        "topic_id":7,"after_id":5,"before_id":45,"reverse":true,"limit":2,"view":"ids",
        "sync_to_db":false,"from_date":"2026-12-30","after_map":{(format!("work:{CHAT}")):40},
        "chats":[
            {"account":"default","chat":CHAT},
            {"account":"work","chat":CHAT},
            {"account":"work","chat":CHAT,"topic_id":null,"after_id":null},
            {"account":"work","chat":CHAT,"topic_id":8,"after_id":42}
        ]
    });
    app.history_page = Some(Arc::new(|label, asc, bound, _| {
        assert_eq!(label, "work");
        assert!(asc);
        match bound {
            5 => Ok(page(vec![], 0, false)),
            40 => flood_wait(2),
            _ => panic!("unexpected bound {bound}"),
        }
    }));
    let out = app.call("messages", args.clone()).await?;
    assert_eq!(
        out.meta["summary"],
        json!({
            "requested":4,"succeeded":1,"failed":1,"skipped":2,"status":"partial"
        })
    );
    assert_eq!(out.data["errors"][0]["index"], 0);
    assert_eq!(out.data["chats"][0]["index"], 1);
    assert_eq!(out.meta["resume"]["from_index"], 2);
    let next = &out.meta["resume"]["args"];
    assert_eq!(next["account"], "default");
    assert_eq!(next["view"], "ids");
    assert_eq!(next["chats"], json!([args["chats"][2], args["chats"][3]]));
    assert_eq!(next["after_map"], args["after_map"]);
    let last = history(
        &app,
        next.clone(),
        [
            (40, page(vec![message(41, 7)], 1, false)),
            (42, page(vec![message(44, 8), message(43, 7)], 2, false)),
        ],
    )
    .await?;
    assert_eq!(ids(&last.data["chats"][0]), [41]);
    assert_eq!(ids(&last.data["chats"][1]), [44]);
    assert_eq!(last.meta["summary"]["status"], "complete");
    Ok(())
}

#[tokio::test]
async fn empty_general_page_in_a_batch_can_resume_forwards() -> Result<()> {
    let (_dir, app) = forum().await?;
    let mut args =
        json!({"chats":[{"account":"work","chat":CHAT,"after_id":10}],"topic_id":1,"limit":2});
    let first = history(
        &app,
        args.clone(),
        [(10, other_topic(11)), (110, other_topic(111))],
    )
    .await?;
    let chat = &first.data["chats"][0];
    assert_eq!(chat["messages"], json!([]));
    assert_eq!(chat["account"], "work");
    assert_eq!(chat["topic_id"], 1);
    assert_eq!(chat["truncated"], true);
    assert_eq!(first.meta["summary"]["status"], "truncated");
    assert!(first.meta.get("resume").is_none());
    assert_eq!(chat["next_after_id"], 210);
    args["chats"][0]["after_id"] = chat["next_after_id"].clone();
    let last = history(&app, args, [(210, page(vec![message(211, 1)], 1, false))]).await?;
    assert_eq!(ids(&last.data["chats"][0]), [211]);
    assert_eq!(last.meta["truncated"], false);
    Ok(())
}

#[tokio::test]
async fn no_continuation_past_the_exclusive_id_boundary() -> Result<()> {
    let (_dir, app) = forum().await?;
    for (after, before) in [(0, 1), (12, 13), (13, 12), (i32::MAX, 0)] {
        let args = json!({"chat":CHAT,"topic_id":7,"account":"work",
            "after_id":after,"before_id":before});
        let out = history(&app, args, []).await?;
        assert_eq!(out.data["messages"], json!([]));
        assert_eq!(out.meta["truncated"], false);
    }
    for (reverse, bound) in [(false, 13), (true, 10)] {
        let args = json!({"chat":CHAT,"topic_id":7,"account":"work","limit":2,
            "after_id":10,"before_id":13,"reverse":reverse});
        let out = history(
            &app,
            args,
            [(
                bound,
                page(vec![message(12, 7), message(11, 7)], 100, false),
            )],
        )
        .await?;
        assert_eq!(out.meta["returned"], 2);
        assert_eq!(out.meta["truncated"], false);
        assert!(out.meta.get("next_before_id").is_none());
        assert!(out.meta.get("next_after_id").is_none());
    }
    Ok(())
}

#[tokio::test]
async fn both_orders_cover_every_id_across_telegram_and_tool_limits() -> Result<()> {
    let (_dir, app) = forum().await?;
    // Gaps in IDs and identical dates force continuation by ID alone.
    let first = 10;
    let last = first + 2 * MAX_LIMIT as i32;
    for ascending in [false, true] {
        let mut expected = (first..=last).step_by(2).collect::<Vec<_>>();
        let (key, cursor) = if ascending {
            ("after_id", "next_after_id")
        } else {
            expected.reverse();
            ("before_id", "next_before_id")
        };
        for limit in [1, DEFAULT_LIMIT, PAGE - 1, PAGE, PAGE + 1, MAX_LIMIT] {
            let mut args = json!({"chat":CHAT, "account":"work", "topic_id":7,
                "after_id":first-1, "before_id":last+1, "reverse":ascending,
                "from_date":"2026-12-30","to_date":"2026-12-30","limit":limit,"sync_to_db":false});
            let mut actual = Vec::new();
            for start in (0..expected.len()).step_by(limit) {
                let end = (start + limit + 1).min(expected.len());
                let mut bound = args[key].as_i64().unwrap() as i32;
                let mut pages = VecDeque::new();
                for chunk in expected[start..end].chunks(PAGE) {
                    let mut rows: Vec<_> = chunk.iter().map(|&id| message(id, 7)).collect();
                    if ascending {
                        rows.reverse();
                    }
                    pages.push_back((bound, page(rows, expected.len() as i32, false)));
                    bound = *chunk.last().unwrap();
                }
                let out = history(&app, args.clone(), pages).await?;
                actual.extend(ids(&out.data));
                let more = start + limit < expected.len();
                assert_eq!(out.meta["truncated"], more);
                if more {
                    assert_eq!(out.meta[cursor], expected[start + limit - 1]);
                    args[key] = out.meta[cursor].clone();
                }
            }
            assert_eq!(
                actual,
                expected.iter().copied().map(i64::from).collect::<Vec<_>>()
            );
        }
    }
    Ok(())
}

#[tokio::test]
async fn same_second_notes_resume_before_the_lookahead_and_preserve_scope() -> Result<()> {
    let (_dir, app) = forum().await?;
    let mut args = json!({"chat":CHAT,"topic_id":7,"account":"work","limit":3,"kind":"voice",
        "from_date":"2026-12-30T03:00:00.001+03:00","to_date":"2026-12-30T00:00:01.999Z"});
    app.mirror
        .save_transcript("work", CHAT, 42, 42, &json!({"text":"cached"}))?;
    app.mirror
        .save_transcript("default", CHAT, 41, 41, &json!({"text":"other account"}))?;
    let first = history(
        &app,
        args.clone(),
        [
            (
                0,
                page(
                    vec![
                        note(46, 7, 2, false),
                        note(45, 8, 1, true),
                        note(44, 7, 1, false),
                        note(43, 7, 1, true),
                    ],
                    7,
                    false,
                ),
            ),
            (
                43,
                page(vec![note(42, 7, 1, false), note(41, 7, 1, true)], 7, false),
            ),
        ],
    )
    .await?;
    assert_eq!(ids(&first.data), [44, 43, 42]);
    assert_eq!(first.data["messages"][2]["transcript"], "cached");
    assert_eq!(
        first.data["batch_transcribe"][0]["args"],
        json!({
            "action":"transcribe","chat":CHAT,"topic_id":7,"account":"work","msg_ids":[44,43]
        })
    );
    assert_eq!(first.meta["next_before_id"], 42);
    args["before_id"] = first.meta["next_before_id"].clone();
    let last = history(
        &app,
        args,
        [(
            42,
            page(vec![note(41, 7, 1, true), note(40, 7, 0, false)], 7, false),
        )],
    )
    .await?;
    assert_eq!(ids(&last.data), [41]);
    assert_eq!(last.meta["truncated"], false);
    assert_eq!(
        last.data["batch_transcribe"][0]["args"]["msg_ids"],
        json!([41])
    );
    Ok(())
}

#[tokio::test]
async fn direct_read_projects_after_snapshot_and_checkpoints_each_topic() -> Result<()> {
    let (_dir, app) = forum().await?;
    let out = history(
        &app,
        json!({"account":"work","chats":[{"chat":CHAT,"topic_id":7},{"chat":CHAT,"topic_id":8}],
        "checkpoint":true,"select":["id","text"],"format":"rows"}),
        [
            (0, page(vec![note(90, 7, 0, false)], 1, false)),
            (0, page(vec![message(91, 8)], 1, false)),
        ],
    )
    .await?;
    assert_eq!(
        out.data["chats"][0]["columns"],
        json!(["id", "text", "topic_id"])
    );
    assert_eq!(out.data["chats"][0]["rows"], json!([[90, "", 7]]));
    assert!(out.data.get("batch_transcribe").is_none());
    let mut next = out.meta["checkpoint"].clone();
    assert_eq!(
        next,
        json!({"chats":[{"account":"work","chat":CHAT,"topic_id":7,"after_id":90},
        {"account":"work","chat":CHAT,"topic_id":8,"after_id":91}]})
    );
    next["checkpoint"] = json!(true);
    let page2 = history(
        &app,
        next,
        [
            (90, page(vec![message(92, 7)], 1, false)),
            (91, page(vec![], 0, false)),
        ],
    )
    .await?;
    assert_eq!(page2.data["chats"][0]["messages"][0]["id"], 92);
    assert_eq!(page2.meta["checkpoint"]["chats"][0]["after_id"], 92);
    assert_eq!(page2.meta["checkpoint"]["chats"][1]["after_id"], 91);
    let db = app
        .call(
            "sql",
            json!({"sql":"SELECT media_type FROM messages WHERE msg_id=90"}),
        )
        .await?;
    assert_eq!(db.data["rows"], json!([["voice"]]));
    let single = history(
        &app,
        json!({"account":"work","chat":CHAT,"topic_id":7,"checkpoint":true,"view":"ids"}),
        [(0, page(vec![message(93, 7)], 1, false))],
    )
    .await?;
    assert_eq!(
        single.meta["checkpoint"],
        json!({"chat":CHAT,"account":"work","topic_id":7,"after_id":93})
    );
    assert_eq!(single.data["messages"], json!([{"id":93,"topic_id":7}]));
    Ok(())
}
