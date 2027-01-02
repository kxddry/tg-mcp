use super::*;
use crate::{App, Config};

fn render(tool: &str, mut args: Value, data: Value) -> Result<Output> {
    let options = Options::take(tool, &mut args)?;
    let plan = options.prepare(&mut Request::parse(tool, args)?)?;
    let mut out = Output::new(data).with_meta(json!({"account":"work","truncated":false}));
    plan.apply(tool, &mut out)?;
    Ok(out)
}

#[test]
fn code_offsets_count_sanitized_characters_and_full_keeps_aliases() -> Result<()> {
    let msg = json!({"id":4,"chat_id":37,"date_utc":"2026-01-02T03:04:05Z",
        "date":"2026-01-02T03:04:05Z","text":"😀 в x=1","out":false,"media":null,
        "links":[],"code":[{"text":"x=1","language":"py"}]});
    let data = json!({"chat_id":37,"messages":[msg]});
    assert_eq!(
        render("messages", json!({"chat":37,"format":"full"}), data.clone())?.data,
        data
    );
    let out = render("messages", json!({"chat":37}), data)?;
    let row = &out.data["messages"][0];
    assert_eq!(
        row["code"][0],
        json!({"language":"py","offset":4,"length":3})
    );
    for key in ["chat_id", "date", "media", "links"] {
        assert!(row.get(key).is_none());
    }
    assert_eq!(row["out"], false);
    assert_eq!(row["date_utc"], msg["date"]);
    Ok(())
}

#[test]
fn previews_show_a_literal_hit_and_explicit_truncation() -> Result<()> {
    let text = "далеко от начала и вот 😁 ТеСт.* конец истории";
    let args = json!({"query":"тест.*","view":"brief","preview_chars":13});
    let out = render(
        "search",
        args,
        json!({"results":[{"chat_id":37,"id":2,"text":text,"code":[{"text":"начало"}]}]}),
    )?;
    let row = &out.data["results"][0];
    assert_eq!(row["text_truncated"], true);
    assert!(row["text"].as_str().unwrap().contains("ТеСт.*"));
    assert_eq!(row["text"].as_str().unwrap().chars().count(), 13);
    assert!(row.get("code").is_none());
    let card = json!({"id":1,"type":"user","chat_type":"user","unread_count":0,
        "unread_unverified":true,"coverage":null,"is_forum":false,"last_message":{"text":text,"id":3}});
    let out = render(
        "chats",
        json!({"view":"brief","preview_chars":4}),
        json!({"chats":[card]}),
    )?;
    let chat = &out.data["chats"][0];
    assert_eq!(chat["last_message"]["text"], "дале");
    assert_eq!(chat["last_message"]["text_truncated"], true);
    assert_eq!(chat.get("coverage"), Some(&Value::Null));
    assert_eq!(chat["unread_unverified"], true);
    assert_eq!(chat["unread_count"], 0);
    Ok(())
}

#[test]
fn scoped_projection_keeps_progress_identity_and_media_failures() -> Result<()> {
    let out = render(
        "search",
        json!({"query":"x","select":["id"]}),
        json!({"results":[{"account":"a","chat_id":21,"id":5,"topic_id":3,"text":"x"}]}),
    )?;
    assert_eq!(
        out.data["results"][0],
        json!({"account":"a","chat_id":21,"id":5,"topic_id":3})
    );
    let out = render(
        "media",
        json!({"chat":37,"msg_ids":[41,42],"select":["transcript"]}),
        json!({"items":[{"index":0,"msg_id":41,"chat_id":37,"transcribe_error":{"code":"FAILED"}}],
        "errors":[{"index":1,"msg_id":42,"error":{"code":"STALE_RECORDING"}}]}),
    )?;
    assert_eq!(out.data["items"][0]["msg_id"], 41);
    assert_eq!(out.data["items"][0]["transcribe_error"]["code"], "FAILED");
    assert_eq!(out.data["errors"][0]["msg_id"], 42);
    Ok(())
}

#[test]
fn rows_preserve_changing_identity_and_date_boundaries() -> Result<()> {
    let entries = json!({"accounts":["a","b"],"messages":[
        {"id":5,"chat_id":37,"account":"a","date_utc":"2026-01-02T00:00:00Z","sender":"A","sender_id":1},
        {"id":5,"chat_id":38,"account":"b","date_utc":"2026-01-01T23:59:59Z","sender":"B","sender_id":1}]});
    let out = render(
        "messages",
        json!({"account":"all","chat":"team","format":"rows"}),
        entries,
    )?;
    assert!(out.data.get("day_utc").is_none() && out.data.get("senders").is_none());
    assert_eq!(
        out.data["columns"],
        json!([
            "account",
            "chat_id",
            "id",
            "date_utc",
            "sender_id",
            "sender"
        ])
    );
    assert_eq!(
        out.data["rows"][1],
        json!(["b", 38, 5, "2026-01-01T23:59:59Z", 1, "B"])
    );
    let out = render(
        "messages",
        json!({"chat":37,"format":"rows","select":["id","reply_to","text"]}),
        json!({"chat_id":37,"messages":[{"id":7,"text":"ok"}]}),
    )?;
    assert_eq!(out.data["rows"], json!([[7, null, "ok"]]));
    Ok(())
}

#[tokio::test]
async fn wait_and_alias_queries_work_through_dispatch() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        Config::from_profile_str("", &dir.path().join("test.env"))?,
        true,
    )
    .await?;
    app.mirror.set_alias("default", 11, Some("demo"))?;
    let out = app
        .call(
            "people",
            json!({"action":"aliases","format":"rows","select":["user_id","alias"]}),
        )
        .await?;
    assert_eq!(out.data["rows"][0][0], 11);
    assert_eq!(out.data["rows"][0][1], "demo");
    for id in 1..=2 {
        app.events.publish(json!({"account":"default","kind":"new","chat_id":37,"msg_id":id,"text":"hello","out":false}));
    }
    let out = app
        .call(
            "wait",
            json!({"after_seq":0,"format":"rows","include_text":false}),
        )
        .await?;
    assert_eq!(out.data["last_seq"], 2);
    assert_eq!(out.data["common"]["out"], false);
    assert_eq!(out.data["common"]["chat_id"], 37);
    assert_eq!(out.data["rows"], json!([[1, 1], [2, 2]]));
    assert_eq!(out.data["columns"], json!(["seq", "msg_id"]));
    assert!(!out.data.to_string().contains("hello"));
    Ok(())
}

#[tokio::test]
async fn invalid_options_fail_before_dispatch() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        Config::from_profile_str("", &dir.path().join("test.env"))?,
        true,
    )
    .await?;
    for (name, args) in [
        ("messages", json!({"chat":1,"select":[]})),
        ("messages", json!({"chat":1,"select":["id"],"view":"brief"})),
        (
            "messages",
            json!({"chat":1,"checkpoint":true,"kind":"scheduled"}),
        ),
        ("messages", json!({"chat":1,"skip_transcripts":true})),
        (
            "media",
            json!({"action":"download","chat":1,"msg_id":2,"select":["text"]}),
        ),
        ("search", json!({"query":"x","format":"brief"})),
        ("search", json!({"query":"x","preview_chars":0})),
        ("chats", json!({"view":"files"})),
        ("wait", json!({"checkpoint":true})),
        ("draft", json!({"format":"compact"})),
        ("sql", json!({"sql":"SELECT 1","select":["text"]})),
    ] {
        let error = app.call(name, args).await.err().unwrap();
        assert_eq!(
            crate::failure(&error)["error"]["code"],
            "INVALID_ARGUMENT",
            "{name}: {error}"
        );
    }
    Ok(())
}

#[test]
fn ambiguous_code_and_nested_preview_signals_survive_projection() -> Result<()> {
    let code = json!({"text":"aa","inline":true});
    let out = render(
        "messages",
        json!({"chat":1}),
        json!({"chat_id":1,"messages":[{"id":2,"text":"aaa","code":[code]}]}),
    )?;
    assert_eq!(out.data["messages"][0]["code"][0], code);
    let out = render(
        "chats",
        json!({"preview_chars":4,"select":["id","last_message.text"]}),
        json!({"chats":[{"id":5,"last_message":{"text":"абвгдеёж"}}]}),
    )?;
    assert_eq!(
        out.data["chats"][0],
        json!({"id":5,"last_message.text":"абвг","last_message.text_truncated":true})
    );
    Ok(())
}

#[tokio::test]
async fn discovery_matches_selection_rules() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        Config::from_profile_str("TELEGRAM_EXPOSED_TOOLS=all", &dir.path().join("test.env"))?,
        true,
    )
    .await?;
    for tool in app.tools() {
        let name = tool.name.as_ref();
        let fields = &tool.input_schema["properties"];
        assert_eq!(fields.get("select").is_some(), supports(name));
        if supports(name) {
            assert_eq!(fields["format"]["enum"], json!(["compact", "rows", "full"]));
        }
        if name == "chats" {
            assert_eq!(fields["view"]["enum"], json!(["ids", "brief"]));
            assert_eq!(fields["archived"]["type"], json!(["boolean", "null"]));
        }
        if name == "media" {
            assert_eq!(fields["pages"]["items"]["minimum"], 1);
        }
        if name == "messages" {
            assert_eq!(fields["preview_chars"]["minimum"], 1);
            assert_eq!(fields["preview_chars"]["maximum"], MAX_PREVIEW);
            assert!(fields.get("skip_transcripts").is_none());
        }
    }
    Ok(())
}
