use super::*;
use proptest::prelude::*;

mod output;

#[test]
fn references() {
    let mut v = json!(["$2.a[-1]", "{$item.id}/${index}", "$100", "$2.missing"]);
    Scope {
        results: &json!({"2":{"a":[true]}}),
        item: Some(&json!({"id":12})),
        index: json!(3),
    }
    .resolve(&mut v, &mut Budget(1024))
    .unwrap();
    assert_eq!(v, json!([true, "12/3", "$100", null]));
}

#[test]
fn projected_fields_remain_addressable_in_later_steps() -> Result<()> {
    let mut out = Output::new(json!({"messages":[{"sender":{"id":42,"name":"private"}}]}));
    Projection::new(&Value::Null, Some(&["sender.id".into()]))?.apply(&mut out, false)?;
    assert_eq!(out.data, json!({"messages":[{"sender.id":42}]}));
    let scope = Scope {
        results: &json!({"p":out.data}),
        item: Some(&out.data["messages"][0]),
        index: json!(0),
    };
    let mut next = json!([
        "$p.messages[-1].sender.id",
        "$item.sender.id",
        "$item.sender.name"
    ]);
    scope.resolve(&mut next, &mut Budget(1024))?;
    assert_eq!(next, json!([42, 42, null]));
    Ok(())
}

#[test]
fn projection() {
    let mut out = Output::new(json!({"rows":[{"n":2},{"n":false}],"errors":[1]}))
        .with_meta(json!({"account_errors":{"a":1}}));
    Projection::new(&json!({"n":{"gte":1}}), Some(&["n".into()]))
        .unwrap()
        .apply(&mut out, false)
        .unwrap();
    assert_eq!(
        out.data,
        json!({"rows":[{"n":2}],"errors":[1],"account_errors":{"a":1}})
    )
}

#[test]
fn story_viewers_keep_partial_when_projected_or_filtered_to_no_rows() -> Result<()> {
    for (kind, expected) in [
        ("view", json!([{"peer_id":21}])),
        ("public_repost", json!([])),
    ] {
        let mut out = Output::new(json!({"owner_id":10,"story_id":31,"viewers":[
            {"kind":"view","peer_id":21,"reaction":"💚"},
            {"kind":"public_forward","peer_id":-42,"message_id":7}
        ]}))
        .with_meta(json!({"partial":true,"next_cursor":"direct calls only"}));
        Projection::new(&json!({"kind":kind}), Some(&["peer_id".into()]))?
            .apply(&mut out, false)?;
        assert_eq!(
            out.data,
            json!({"owner_id":10,"story_id":31,"viewers":expected,"partial":true})
        );
    }
    Ok(())
}

#[test]
fn read_only() {
    for (t, a) in [
        ("draft", "save"),
        ("media", "download"),
        ("send", "list"),
        ("health", "check"),
    ] {
        assert!(guard(t, &json!({"action":a})).is_err())
    }
}

#[test]
fn response_budget() {
    let mut data = json!({"results":{"a":"x".repeat(9000),"b":"x".repeat(8000)},"errors":[]});
    let mut meta = json!({});
    trim(&mut data, &["a", "b"], &mut meta, 4096).unwrap();
    assert!(data.to_string().len() < 4096);
    assert_eq!(meta["trimmed_for_max_bytes"], true);
}

#[tokio::test]
async fn nested_source_summaries_survive_projection_and_keep_errors() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    let out = app
        .call(
            "batch",
            json!({"steps":[
                {"id":"h","tool":"messages","args":{"chats":[11,12]},"select":["chats"]},
                {"id":"m","tool":"media","args":{"chat":11,"msg_ids":[1,2]},"select":["items"]}
            ]}),
        )
        .await?;
    for step in ["h", "m"] {
        let result = &out.data["results"][step];
        assert_eq!(
            result["summary"],
            json!({
                "status":"failed","requested":2,"succeeded":0,"failed":2,"skipped":0
            })
        );
        assert_eq!(result["errors"][1]["index"], 1);
        assert!(result.get("resume").is_none());
    }
    Ok(())
}

#[tokio::test]
async fn pipeline() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let cfg = crate::Config::from_values(Default::default(), &dir.path().join(".env"))?;
    let app = App::start(cfg, true).await?;
    let args = json!({"steps":[
    {"id":"1","tool":"sql","args":{"sql":"select 7 union all select 8"}},
    {"id":"next","tool":"sql","for_each":"$1.rows","args":{"sql":"select ? + ?","params":["$item[0]","$index"]}},
    {"id":"bad","tool":"sql","for_each":"$1.rows","args":{"sql":"$item[0]"}}
    ]});
    let result = app.call("batch", args).await?;
    assert_eq!(result.data["results"]["next"][1]["rows"], json!([[9]]));
    assert_eq!(result.data["errors"][1]["index"], 1);
    assert_eq!(result.meta["steps_completed"], 3);
    Ok(())
}

async fn offline(settings: &[(&str, &str)]) -> Result<(tempfile::TempDir, App)> {
    let dir = tempfile::tempdir()?;
    let values = settings
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
    let config = crate::Config::from_values(values, &dir.path().join(".env"))?;
    Ok((dir, App::start(config, true).await?))
}

async fn assert_failure(app: &App, steps: Value, code: &str) {
    let error = app
        .call("batch", json!({"steps": steps}))
        .await
        .err()
        .expect("expected failed batch");
    assert_eq!(crate::failure(&error)["error"]["code"], code, "{error}");
}

#[tokio::test]
async fn preflight_checks_every_step_before_dispatch() -> Result<()> {
    let (_dir, app) = offline(&[
        ("TG_TOOL_PREFIX", "local_"),
        ("TELEGRAM_EXPOSED_TOOLS", "all"),
    ])
    .await?;
    // The first step would always fail if dispatch preceded preflight.
    let first = json!({"id":"first","tool":"sql","args":{"sql":"$unknown"}});
    for tool in [
        "wait",
        "send",
        "forward",
        "message_action",
        "triage",
        "watch",
        "local_batch",
    ] {
        assert_failure(
            &app,
            json!([first,{"id":"last","tool":tool,"continue_on_error":true}]),
            "BATCH_TOOL_FORBIDDEN",
        )
        .await;
    }
    for last in [
        json!({"id":"first","tool":"health"}),
        json!({"id":"index","tool":"health"}),
        json!({"id":"item","tool":"health"}),
        json!({"id":"a","tool":"local_health","args":{"check_updates":false}}),
        json!({"id":"a","tool":"draft","args":{"text":null}}),
        json!({"id":"a","tool":"media","args":{"force":"$first"}}),
        json!({"id":"a","tool":"sql","args":[]}),
        json!({"id":"a","tool":"people","where":{"f":{"exists":"false"}}}),
        json!({"id":"a","tool":"people","select":[" "]}),
        json!({"id":"a","tool":"people","for_each":"prefix {$first}"}),
        json!({"id":"a","tool":"people","for_each":"$first.rows","dedup":true}),
        json!({"id":"a","tool":"messages","args":{"chat":101,"around_id":1},"dedup":true}),
        json!({"id":"a","tool":"messages","for_each":"$first.rows","args":{"chat":101},"dedup":true}),
        json!({"id":"a","tool":"people","extra":true}),
    ] {
        assert_failure(&app, json!([first, last]), "INVALID_ARGUMENT").await;
    }
    assert_failure(&app, json!([]), "INVALID_ARGUMENT").await;
    assert_failure(&app, json!(vec![first; MAX_STEPS + 1]), "INVALID_ARGUMENT").await;
    Ok(())
}

#[tokio::test]
async fn dynamic_action_cannot_turn_a_read_into_a_write() -> Result<()> {
    let (_dir, app) = offline(&[
        ("TG_TOOL_PREFIX", "local_"),
        ("TELEGRAM_EXPOSED_TOOLS", "all"),
    ])
    .await?;
    for (tool, action) in [
        ("media", "$item[0]"),
        ("local_media", "${item[1]}load"),
        ("draft", "{$item[2]}"),
        ("local_draft", "$item[3]"),
        ("media", "$item[4]"),
        ("media", "$item[5]"),
        ("draft", "$item[6]"),
    ] {
        assert_failure(&app, json!([
            {"id":"p","tool":"local_sql","args":{"sql":"SELECT 'download', 'down', 'save', ' CLEAR ', 'inspect', 7, NULL"}},
            {"id":"q","tool":tool,"for_each":"$p.rows","args":{"action":action},"continue_on_error":true}
        ]), "BATCH_TOOL_FORBIDDEN").await;
    }
    for (tool, action) in [
        ("draft", "list"),
        ("media", "info"),
        ("media", "sheet"),
        ("media", "transcribe"),
    ] {
        assert_eq!(
            read_action(tool, &json!(format!(" {} ", action.to_uppercase())))?,
            action
        );
    }
    assert!(!app.config.data_dir.join("audit.jsonl").exists());
    Ok(())
}

#[tokio::test]
async fn resolved_arguments_are_checked_once_as_data() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    let source =
        json!({"id":"p","tool":"sql","args":{"sql":"SELECT 'false', '$unknown', 2147483648"}});
    let out = app.call("batch",json!({"steps":[
        source,
        {"id":"a","tool":"messages","for_each":"$p.rows","args":{"chat":101,"sync_to_db":"$item[0]"}},
        {"id":"b","tool":"media","continue_on_error":true,"args":{"targets":[{"chat":101,"msg_id":"$p.rows[0][2]"}]}},
        {"id":"c","tool":"sql","args":{"sql":"SELECT ?","params":["$p.rows[0][1]"]}}
    ]})).await?;
    assert_eq!(out.data["errors"][0]["code"], "INVALID_ARGUMENT");
    assert_eq!(out.data["errors"][0]["index"], 0);
    assert_eq!(out.data["errors"][1]["code"], "INVALID_ARGUMENT");
    assert_eq!(out.data["results"]["c"]["rows"], json!([["$unknown"]]));
    assert_failure(&app, json!([
        source,
        {"id":"a","tool":"sql","for_each":"$p.rows","args":{"sql":"$item[2]"},"continue_on_error":false}
    ]), "INVALID_ARGUMENT").await;
    Ok(())
}

#[tokio::test]
async fn prefix_does_not_restore_revoked_grants() -> Result<()> {
    let (_dir, app) = offline(&[
        ("TELEGRAM_EXPOSED_TOOLS", "read-only"),
        ("TG_TOOL_PREFIX", "local_"),
        ("TELEGRAM_ALLOWED_CHAT_IDS", "10"),
    ])
    .await?;
    for tool in ["draft", "local_draft", "sql", "local_sql"] {
        assert_failure(
            &app,
            json!([{"id":"x","tool":tool,"continue_on_error":true}]),
            "BATCH_TOOL_FORBIDDEN",
        )
        .await;
    }
    Ok(())
}

#[tokio::test]
async fn projections_cannot_return_unfiltered_rows() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    let sql = json!({"sql":"SELECT 'private-value' AS data"});
    for step in [
        json!({"id":"x","tool":"sql","args":sql,"where":{"data":"public"}}),
        json!({"id":"x","tool":"sql","args":sql,"select":["data"]}),
        json!({"id":"x","tool":"sql","args":{"sql":"SELECT 'private-value' WHERE 0"},"select":["data"]}),
        json!({"id":"x","tool":"health","where":{"name":"other"}}),
    ] {
        assert_failure(&app, json!([step]), "INVALID_ARGUMENT").await;
    }
    let out = app
        .call(
            "batch",
            json!({"steps":[
                {"id":"a","tool":"sql","args":sql,"select":["columns"]},
                {"id":"b","tool":"sql","args":sql,"select":["data"],"continue_on_error":true}
            ]}),
        )
        .await?;
    assert_eq!(
        out.data["results"],
        json!({"a":{"columns":["data"]},"b":null})
    );
    assert_eq!(out.data["errors"][0]["code"], "INVALID_ARGUMENT");
    assert!(!out.envelope().to_string().contains("private-value"));
    Ok(())
}

#[tokio::test]
async fn source_predicates_precede_fanout_and_result_predicates_follow_it() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    for n in 1..=20 {
        app.mirror
            .set_alias("default", n, Some(&format!("item{n:02}")))?;
    }
    let out = app.call("batch",json!({"steps":[
        {"id":"a","tool":"people","args":{"action":"aliases"},"select":["user_id"]},
        {"id":"b","tool":"sql","for_each":"$a.aliases","limit":1,"where":{"user_id":{"gt":17}},
            "args":{"sql":"SELECT ?,?","params":["$item.user_id","$index"]}},
        {"id":"c","tool":"people","for_each":"$b[0].rows","where":{"alias":{"contains":"ITEM18"}},
            "args":{"action":"aliases"},"select":["user_id"]},
        {"id":"d","tool":"sql","for_each":"$a.aliases","limit":999,"args":{"sql":"SELECT ?","params":["$index"]}}
    ]})).await?;
    let results = &out.data["results"];
    assert_eq!(results["b"][0]["rows"], json!([[18, 0]]));
    assert_eq!(results["b"].as_array().unwrap().len(), 1);
    assert_eq!(results["c"][0]["aliases"], json!([{"user_id":18}]));
    assert_eq!(results["d"].as_array().unwrap().len(), MAX_ITEMS);
    assert_eq!(out.meta["truncated"], true);
    Ok(())
}

#[test]
fn filters_fail_closed_on_mixed_rows_and_partial_sheets() -> Result<()> {
    let cond = json!({"id":1});
    let filter = Projection::new(&cond, None)?;
    let fields = ["id".to_string()];
    let select = Projection::new(&Value::Null, Some(&fields))?;
    for data in [
        json!({"items":[{"id":1},"hidden"]}),
        json!([false,{"id":1}]),
        json!("hidden"),
    ] {
        assert!(filter.apply(&mut Output::new(data.clone()), false).is_err());
        assert!(select.apply(&mut Output::new(data), false).is_err());
    }
    let mut sheet = Output::new(json!({"items":[{"id":1},{"id":2}]}));
    sheet.images.push(vec![1, 2]);
    assert!(filter.apply(&mut sheet, false).is_err());
    Ok(())
}

#[test]
fn wrapper_projection_preserves_read_failures_and_retry_info() -> Result<()> {
    let mut out = Output::new(json!({"chats":[{"id":2},{"id":3}],"errors":[{"chat":4}],"secret":true}))
        .with_meta(json!({"account_errors":{"work":"FLOOD_WAIT"},"account_retry_after_sec":{"work":5},"skipped_accounts":["b"],"retry_after_sec":5}));
    Projection::new(&json!({"id":2}), Some(&["chats".into()]))?.apply(&mut out, false)?;
    assert_eq!(
        out.data,
        json!({"chats":[{"id":2}],"errors":[{"chat":4}],
        "account_errors":{"work":"FLOOD_WAIT"},"account_retry_after_sec":{"work":5},
        "skipped_accounts":["b"],"retry_after_sec":5})
    );
    Ok(())
}

#[test]
fn partial_reads_stop_after_a_rate_limit_and_cap_images_across_steps() {
    let mut meta = json!({});
    let mut images = vec![];
    let mut first = Output::new(json!({"items":[{"ok":1}]}));
    first.images.push(vec![1]);
    collect(first, &mut meta, &mut images);
    assert!(meta["stopped_reason"].is_null());
    let mut media = Output::new(
        json!({"items":[{"ok":2}],"errors":[{"error":{"code":"FLOOD_WAIT","retry_after_sec":17}}]}),
    );
    media.images = vec![vec![2], vec![3]];
    let data = collect(media, &mut meta, &mut images);
    assert_eq!(images, vec![vec![1u8], vec![2]]);
    assert_eq!(meta["images_truncated"], true);
    assert_eq!(meta["stopped_reason"], "rate_limited");
    assert_eq!(meta["retry_after_sec"], 17);
    assert_eq!(data["items"][0]["ok"], 2);
    let mut meta = json!({});
    let history = Output::new(json!({"chats":[]}))
        .with_meta(json!({"skipped_rate_limited":[12],"retry_after_sec":5}));
    collect(history, &mut meta, &mut images);
    assert_eq!(meta["stopped_reason"], "rate_limited");
    assert_eq!(meta["retry_after_sec"], 5);
}

#[test]
fn huge_references_are_bounded_before_copying() -> Result<()> {
    let item = json!({"large":"x".repeat(MAX_EXPANSION + 1),"small":7});
    let scope = Scope {
        results: &Value::Null,
        item: Some(&item),
        index: json!(0),
    };
    for text in [
        "$item",
        "$item.large",
        "prefix-{$item.large}",
        "${item.large}-suffix",
    ] {
        let mut v = json!(text);
        assert!(scope.resolve(&mut v, &mut Budget(MAX_EXPANSION)).is_err());
        assert_eq!(v, text);
    }
    let mut v = json!(["$item.small", "{$index}"]);
    scope.resolve(&mut v, &mut Budget(2))?;
    assert_eq!(v, json!([7, "0"]));
    Ok(())
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(48))]
    #[test]
    fn exact_references_share_the_compact_json_budget(s in ".{0,180}", n in 1usize..6) {
        let results = json!({"r":[s, null, {"ok":true}]});
        let required = serde_json::to_vec(&results["r"]).unwrap().len() * n;
        let scope = Scope {results: &results, item: None, index: Value::Null};
        let mut v = json!(vec!["$r"; n]);
        prop_assert!(scope.resolve(&mut v.clone(), &mut Budget(required - 1)).is_err());
        scope.resolve(&mut v, &mut Budget(required)).unwrap();
        prop_assert_eq!(v, Value::Array(vec![results["r"].clone(); n]));
    }

    #[test]
    fn compact_envelope_fits_for_unicode_and_control_characters(
        s in ".{1,72}", n in 1usize..48, cap in 4096usize..12000
    ) {
        let row = json!({"text":format!("{s}\n\t\u{0}\"").repeat(8)});
        let mut out = Output::new(json!({"results":{"a":[{"messages":vec![row;n]}]},"errors":[]}));
        trim(&mut out.data, &["a"], &mut out.meta, cap).unwrap();
        out.meta["elapsed_ms"] = json!(u64::MAX);
        prop_assert!(serde_json::to_vec(&out.envelope()).unwrap().len() <= cap);
    }
}
