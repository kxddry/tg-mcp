use std::{collections::BTreeMap, path::Path};

use anyhow::Result;
use proptest::prelude::*;
use serde_json::{Value, json};
use tdotme::{App, Config, failure};

fn profile(dir: &Path, env: &[(&str, &str)]) -> Result<Config> {
    let values = env
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
    Config::from_values(values, &dir.join("test.env"))
}

#[tokio::test]
async fn mirror_batch() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(profile(dir.path(), &[])?, true).await?;
    for (account, answer) in [("default", "Keep files"), ("work", "Remove cache")] {
        app.mirror.upsert_chat(
            account,
            &json!({"id":101,"title":"Project","in_dialogs":true}),
        )?;
        app.mirror.upsert_messages(account,&[
            json!({"chat_id":101,"id":42,"text":"Delete folder?","date_utc":"2026-12-27T18:00:00Z"}),
            json!({"chat_id":101,"id":43,"text":answer,"date_utc":"2026-12-27T18:01:00Z"})
        ])?;
    }
    let out=app.call("batch",json!({"steps":[
        {"id":"hit","tool":"sql","args":{"sql":"SELECT chat_id,msg_id FROM messages m JOIN messages_fts f ON m.rowid=f.rowid WHERE messages_fts MATCH ? AND m.account=? AND NOT is_deleted","params":["folder","default"]}},
        {"id":"reply","tool":"sql","args":{"sql":"SELECT text FROM messages WHERE account='default' AND chat_id=? AND msg_id>? ORDER BY msg_id LIMIT 1","params":["$hit.rows[0][0]","$hit.rows[0][1]"]}}
    ]})).await?;
    println!("{}", out.envelope());
    assert_eq!(
        out.data["results"]["reply"]["rows"],
        json!([["Keep files"]])
    );
    assert_eq!(out.meta["steps_completed"], 2);
    assert!(
        app.resource("telegram://schema")
            .await?
            .contains("messages_fts")
    );
    app.shutdown().await;
    Ok(())
}

#[tokio::test]
async fn sql_preserves_scalar_values_and_prefers_exact_parameter_names() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(profile(dir.path(), &[])?, true).await?;
    let named = app
        .call(
            "sql",
            json!({
                "sql":"SELECT :id, @id, :id, $text",
                "params":{"id":42, "@id":null, "text":"'; SELECT 2"}
            }),
        )
        .await?;
    assert_eq!(named.data["rows"], json!([[42, null, 42, "'; SELECT 2"]]));

    let positional = app
        .call(
            "sql",
            json!({
                "sql":"SELECT ?2, ?1, ?3, ?4 FROM (SELECT 1 UNION ALL SELECT 2)",
                "params":[true, false, i64::MIN, 1.5],
                "max_rows":1
            }),
        )
        .await?;
    assert_eq!(positional.data["rows"], json!([[0, 1, i64::MIN, 1.5]]));
    assert_eq!(positional.meta["returned"], 1);
    assert_eq!(positional.meta["truncated"], true);
    Ok(())
}

#[tokio::test]
async fn sql_rejects_missing_mismatched_and_non_scalar_parameters() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(profile(dir.path(), &[])?, true).await?;
    for (args, code) in [
        (json!({"sql":"SELECT ?"}), "SQL_INVALID"),
        (json!({"sql":"SELECT ?", "params":[1,2]}), "SQL_INVALID"),
        (json!({"sql":"SELECT ?", "params":{"id":1}}), "SQL_INVALID"),
        (
            json!({"sql":"SELECT :id", "params":{"other":1}}),
            "SQL_INVALID",
        ),
        (json!({"sql":"SELECT ?", "params":[[]]}), "INVALID_ARGUMENT"),
        (
            json!({"sql":"SELECT :id", "params":{"id":{}}}),
            "INVALID_ARGUMENT",
        ),
        (
            json!({"sql":"SELECT ?", "params":[u64::MAX]}),
            "INVALID_ARGUMENT",
        ),
    ] {
        let err = app.call("sql", args).await.err().unwrap();
        assert_eq!(failure(&err)["error"]["code"], code, "{err}");
    }
    Ok(())
}

#[tokio::test]
async fn restricted_discovery_and_dispatch_agree() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = profile(
        dir.path(),
        &[
            ("TELEGRAM_ALLOWED_CHAT_IDS", "-1001234567890:42,123"),
            ("TG_TOOL_PREFIX", "tg_"),
            ("TELEGRAM_EXPOSED_TOOLS", "read-only+draft"),
        ],
    )?;
    assert!(cfg.allows(123, None));
    assert!(cfg.visible(-1001234567890));
    assert!(cfg.allows(-1001234567890, Some(42)));
    assert!(!cfg.allows(-1001234567890, None));
    assert!(!cfg.allows(-1001234567890, Some(1)));
    assert!(!cfg.allows(101, Some(42)));
    let app = App::start(cfg, true).await?;
    let names: Vec<_> = app.tools().into_iter().map(|t| t.name).collect();
    assert!(names.iter().all(|n| n.starts_with("tg_")));
    assert!(!names.iter().any(|n| n == "tg_sql" || n == "tg_send"));
    for uri in [
        "telegram://inbox",
        "telegram://schema",
        "telegram://schema/brief",
    ] {
        assert!(app.resource(uri).await.is_err());
    }
    for (tool, args) in [
        ("sql", json!({"sql":"SELECT 1"})),
        ("send", json!({"chat":123,"text":"x"})),
        (
            "batch",
            json!({"steps":[{"id":"a","tool":"sql","args":{"sql":"SELECT 1"}}]}),
        ),
        (
            "batch",
            json!({"steps":[{"id":"a","tool":"draft","args":{"action":"clear","chat":123}}]}),
        ),
        (
            "batch",
            json!({"steps":[{"id":"a","tool":"batch","args":{"steps":[]}}]}),
        ),
        (
            "batch",
            json!({"steps":[{"id":"a","tool":"media","args":{"action":"download","chat":123,"msg_id":1}}]}),
        ),
    ] {
        assert!(app.call(tool, args).await.is_err());
    }
    assert!(!app.config.data_dir.join("audit.jsonl").exists());
    Ok(())
}

#[tokio::test]
async fn default_grants_add_only_cloud_drafts_to_read_only() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let read = profile(dir.path(), &[("TELEGRAM_EXPOSED_TOOLS", "read-only")])?;
    assert!(!read.tools.contains("draft"));
    let mut expected = read.tools;
    expected.insert("draft".into());
    for cfg in [
        profile(dir.path(), &[])?,
        Config::from_profile_str(
            include_str!("../.env.example"),
            &dir.path().join("test.env"),
        )?,
    ] {
        assert_eq!(cfg.tools, expected);
        assert!(!cfg.allow_download && !cfg.allow_upload);
        let app = App::start(cfg, true).await?;
        let draft = app.tools().into_iter().find(|t| t.name == "draft").unwrap();
        assert_eq!(draft.annotations.unwrap().read_only_hint, Some(false));
        assert!(!app.enabled("send"));
        assert!(!app.enabled("forward"));
        app.shutdown().await;
    }
    Ok(())
}

#[tokio::test]
async fn tool_contracts_are_closed_and_compact() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        profile(dir.path(), &[("TELEGRAM_EXPOSED_TOOLS", "all")])?,
        true,
    )
    .await?;
    let tools = app.tools();
    assert_eq!(tools.len(), 15);
    let bytes = serde_json::to_vec(&tools)?.len();
    println!("full tool catalog {bytes} bytes");
    assert!(bytes <= 18 * 1024, "catalog is {bytes} bytes");
    for tool in tools {
        assert_eq!(tool.input_schema["additionalProperties"], false);
        let err = app
            .call(&tool.name, json!({"unexpected":1}))
            .await
            .err()
            .unwrap();
        assert_eq!(failure(&err)["error"]["code"], "INVALID_ARGUMENT");
    }
    for (name, args) in [
        ("health", json!({"check_updates":"false"})),
        ("sql", json!({"sql":"SELECT ?", "params":42})),
        ("sql", json!({"sql":"SELECT 1", "max_rows":-1})),
        ("send", json!({"chat":"me","silent":1})),
        ("forward", json!({"chat":true,"to_chat":42})),
        ("triage", json!({"action":"other"})),
        ("media", json!({"chat":41,"msg_id":2147483648_i64})),
        ("messages", json!({"include":["unknown"]})),
    ] {
        let error = app.call(name, args).await.err().unwrap();
        assert_eq!(failure(&error)["error"]["code"], "INVALID_ARGUMENT");
    }
    Ok(())
}

#[test]
fn rejects_ambiguous_permissions_and_session_paths() {
    for values in [
        vec![("TELEGRAM_EXPOSED_TOOLS", "read-only+typo")],
        vec![("TELEGRAM_ALLOWED_CHAT_IDS", "123:0")],
        vec![("TELEGRAM_SESSION_NAME", "../secret")],
        vec![
            ("TELEGRAM_SESSION_NAME_WORK", "x"),
            ("TELEGRAM_SESSION_NAME", "X"),
        ],
        vec![
            ("TG_MIRROR_AUTO_STT", "default:*"),
            ("TELEGRAM_TRANSCRIBE_OPENAI_API_KEY", "fake"),
        ],
    ] {
        assert!(profile(Path::new("."), &values).is_err());
    }
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(12))]
    #[test]
    fn deleted_rows_stay_deleted_after_stale_backfill(
        ops in prop::collection::vec((1..6i32, any::<bool>()), 1..32)
    ) {
        let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let cfg = profile(dir.path(), &[]).unwrap();
        let app = runtime.block_on(App::start(cfg, true)).unwrap();
        let mut state = BTreeMap::new();
        for (id, delete) in ops {
            if delete {
                app.mirror.delete("a", 101, &[id]).unwrap();
                state.insert(id, true);
            } else {
                app.mirror.upsert_messages("a", &[json!({
                    "chat_id":101, "id":id, "text":"needle", "date_utc":"2026-01-01T00:00:00Z"
                })]).unwrap();
                state.entry(id).or_insert(false);
            }
        }
        let expected = state.into_iter().filter(|(_, dead)| !*dead).map(|(id, _)| json!([id])).collect();
        let out = runtime.block_on(app.call("sql", json!({
            "sql":"SELECT msg_id FROM messages m JOIN messages_fts f ON m.rowid=f.rowid
                   WHERE messages_fts MATCH 'needle' AND NOT is_deleted ORDER BY msg_id"
        }))).unwrap();
        prop_assert_eq!(&out.data["rows"], &Value::Array(expected));
    }
}

#[test]
fn speech_credentials_only_travel_over_tls_or_loopback() {
    for url in [
        "https://speech.example/v1",
        "http://127.0.0.1:8080/v1",
        "http://[::1]:8080/v1",
    ] {
        assert!(profile(Path::new("."), &[("TELEGRAM_TRANSCRIBE_OPENAI_URL", url)]).is_ok());
    }
    for url in [
        "http://speech.example",
        "http://localhost.example",
        "https://user:pass@bad.example",
        "https://example.com?token=secret",
    ] {
        assert!(profile(Path::new("."), &[("TELEGRAM_TRANSCRIBE_OPENAI_URL", url)]).is_err());
    }
}

#[tokio::test]
async fn short_deadline_allows_fast_steps() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        profile(dir.path(), &[("TELEGRAM_TOOL_TIMEOUT_SECONDS", "2")])?,
        true,
    )
    .await?;
    let result = app
        .call(
            "batch",
            json!({"steps":[{"id":"s","tool":"sql","args":{"sql":"select 1"}}]}),
        )
        .await?;
    assert_eq!(result.data["results"]["s"]["rows"], json!([[1]]));
    assert_eq!(result.meta["steps_completed"], 1);
    Ok(())
}

#[tokio::test]
async fn enum_parameters_only_accept_strings() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        profile(dir.path(), &[("TELEGRAM_EXPOSED_TOOLS", "all")])?,
        true,
    )
    .await?;
    for (tool, invalid) in [
        ("people", json!({"action":{"profile":null}})),
        ("triage", json!({"action":{"block":null}})),
        ("send", json!({"chat":123,"file_mode":{"document":null}})),
        ("messages", json!({"chat":123,"include":[{"read_by":null}]})),
    ] {
        let error = app.call(tool, invalid).await.err().unwrap();
        assert_eq!(
            failure(&error)["error"]["code"],
            "INVALID_ARGUMENT",
            "{tool}"
        );
    }
    let valid = app
        .call("people", json!({"action":"profile"}))
        .await
        .err()
        .unwrap();
    assert_eq!(failure(&valid)["error"]["code"], "ACCOUNT_OFFLINE");
    let tool = app
        .tools()
        .into_iter()
        .find(|t| t.name == "triage")
        .unwrap();
    let action = &tool.input_schema["properties"]["action"];
    assert_eq!(action["type"], "string");
    assert!(action["enum"].as_array().unwrap().contains(&json!("block")));
    Ok(())
}

#[tokio::test]
async fn workers_dont_keep_the_server_alive() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(
        profile(dir.path(), &[("TELEGRAM_EXPOSED_TOOLS", "watch")])?,
        false,
    )
    .await?;
    let config = std::sync::Arc::downgrade(&app.config);
    drop(app);
    tokio::time::timeout(std::time::Duration::from_secs(2), async {
        while config.upgrade().is_some() {
            tokio::task::yield_now().await;
        }
    })
    .await?;
    Ok(())
}

#[tokio::test]
async fn aliases_use_only_local_and_authorized_rows() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = profile(
        dir.path(),
        &[
            ("TELEGRAM_SESSION_NAME", "local"),
            ("TELEGRAM_SESSION_NAME_Z", "work"),
            ("TELEGRAM_ALLOWED_CHAT_IDS", "10,12"),
        ],
    )?;
    let app = App::start(cfg, true).await?;
    app.mirror.set_alias("default", 10, Some("Friend"))?;
    app.mirror.set_alias("z", 11, Some("Excluded"))?;
    app.mirror.set_alias("z", 12, Some("Work"))?;
    let visible = app
        .call("people", json!({"action":"aliases","account":"all"}))
        .await?;
    assert_eq!(visible.meta["returned"], 2);
    assert!(!visible.envelope().to_string().contains("Excluded"));
    let limited = app
        .call(
            "people",
            json!({"action":"aliases","account":"all","limit":1}),
        )
        .await?;
    assert_eq!(limited.meta["returned"], 1);
    assert_eq!(limited.meta["truncated"], true);
    let status = app.call("health", json!({})).await?;
    assert_eq!(status.data["rate_limits"], json!({}));
    Ok(())
}

#[tokio::test]
async fn history_errors_distinguish_topics_of_the_same_chat() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = profile(
        dir.path(),
        &[
            ("TELEGRAM_SESSION_NAME", "local"),
            ("TELEGRAM_SESSION_NAME_WORK", "work"),
        ],
    )?;
    let app = App::start(cfg, true).await?;
    let out = app
        .call(
            "messages",
            json!({
                "topic_id":7,
                "chats":[
                    {"account":"work","chat":-55},
                    {"account":"work","chat":-55,"topic_id":8},
                    {"chat":-55,"topic_id":null}
                ]
            }),
        )
        .await?;
    let errors = out.data["errors"].as_array().unwrap();
    assert_eq!(errors.len(), 3);
    for (error, (account, topic)) in
        errors
            .iter()
            .zip([("work", Some(7)), ("work", Some(8)), ("default", None)])
    {
        assert_eq!(error["code"], "ACCOUNT_OFFLINE");
        assert_eq!(error["account"], account);
        assert_eq!(error["chat"], -55);
        assert_eq!(error["topic_id"], json!(topic));
    }
    Ok(())
}

#[tokio::test]
async fn invalid_all_account_modes_fail_before_access() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = App::start(profile(dir.path(), &[])?, true).await?;
    for args in [
        json!({"after_map":{"101":1}}),
        json!({"chats":[101]}),
        json!({"chat":101,"comments_of":1}),
        json!({"chat":"me","saved_peer":101}),
    ] {
        let mut query = args;
        query["account"] = json!("all");
        let err = app.call("messages", query).await.err().unwrap();
        assert_eq!(failure(&err)["error"]["code"], "INVALID_ARGUMENT");
    }
    Ok(())
}
