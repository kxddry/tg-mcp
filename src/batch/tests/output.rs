use super::*;

#[tokio::test]
async fn invalid_nested_output_options_fail_before_any_step_runs() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    for opts in [
        json!({"view":"ids"}),
        json!({"format":"rows"}),
        json!({"select":["id"]}),
    ] {
        let err = app
            .call(
                "batch",
                json!({"steps":[
                    {"id":"hits","tool":"search","args":{"query":"query"},"emit":false},
                    {"id":"window","tool":"messages","args":opts,"for_each":"$hits.results"}
                ]}),
            )
            .await
            .err()
            .unwrap();
        assert!(err.to_string().contains("select on the batch step"));
        assert_eq!(crate::failure(&err)["error"]["code"], "INVALID_ARGUMENT");
    }
    let err = app
        .call(
            "batch",
            json!({"steps":[
                {"id":"src","tool":"sql","args":{"sql":"SELECT 1"}},
                {"id":"dst","tool":"sql","for_each":"$src.items","args":{"sql":"SELECT 1"}}
            ]}),
        )
        .await
        .err()
        .unwrap();
    assert!(err.to_string().contains("$step.rows"));
    Ok(())
}

#[tokio::test]
async fn hiding_a_step_preserves_references_and_saves_the_response_budget() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    for emit in [false, true] {
        let out = app.call("batch", json!({
            "max_bytes":4096,
            "steps":[
                {"id":"source","tool":"sql","emit":emit,"select":["rows"],"args":{
                    "sql":"SELECT ? AS body,NULL","params":["private".repeat(1000)]
                }},
                {"id":"answer","tool":"sql","for_each":"$source.rows","args":{
                    "sql":"SELECT length(?),?,?","params":["$item[0]","$source.columns[0]","$item[1]"]
                }}
            ]
        })).await?;
        assert_eq!(out.meta["steps_completed"], 2);
        assert_eq!(
            out.data["results"]["answer"][0]["rows"],
            json!([[7000, null, null]])
        );
        assert_eq!(out.meta["truncated"], emit);
        let wire = out.envelope().to_string();
        assert!(wire.len() <= 4096);
        if emit {
            assert_eq!(out.meta["trimmed_steps"], json!(["source"]));
        } else {
            assert_eq!(out.meta["returned"], 1);
            assert!(out.data["results"].get("source").is_none());
            assert!(!wire.contains("private"));
            assert!(out.data.get("progress").is_none());
        }
    }
    Ok(())
}

#[tokio::test]
async fn hidden_errors_keep_their_source_and_iteration() -> Result<()> {
    let (_dir, app) = offline(&[]).await?;
    let out = app.call("batch",json!({"steps":[
        {"id":"keys","tool":"sql","args":{"sql":"SELECT 10 UNION ALL SELECT 11"},"emit":false},
        {"id":"history","tool":"messages","for_each":"$keys.rows","args":{"chats":["$item[0]"]},"emit":false},
        {"id":"broken","tool":"sql","args":{"sql":"bogus"},"continue_on_error":true,"emit":false}
    ]})).await?;
    assert_eq!(out.meta["steps_completed"], 3);
    assert_eq!(out.meta["returned"], 0);
    assert_eq!(out.data["results"], json!({}));
    assert_eq!(out.data["errors"][0]["step_id"], "broken");
    for i in [0, 1] {
        let page = &out.data["progress"][i];
        assert_eq!(page["step_id"], "history");
        assert_eq!(page["index"], i);
        assert_eq!(page["errors"][0]["chat"], 10 + i);
        assert_eq!(page["summary"]["failed"], 1);
    }
    Ok(())
}

#[test]
fn nested_history_select_preserves_context_and_bounds() -> Result<()> {
    let mut out = Output::new(json!({"chats":[
        {"index":0,"account":"a","chat_id":37,"chat_title":"private","topic_id":5,
         "count":1,"truncated":true,"next_after_id":44,
         "messages":[{"id":44,"reply_to":20,"reply_to_peer_id":3,"text":"yes","secret":false}]},
        {"index":1,"account":"a","chat_id":38,"count":0,"truncated":true,"next_after_id":30,
         "messages":[]}
    ],"errors":[{"index":2,"code":"NOT_FOUND"}]}))
        .with_meta(json!({"truncated":true,"retry_after_sec":5,"resume":{"from_index":3,"args":{"query":"private"}}}));
    let fields = ["id".into(), "text".into(), "reply_to".into()];
    Projection::new(&Value::Null, Some(&fields))?.apply(&mut out, false)?;
    assert_eq!(
        out.data["chats"][0],
        json!({
            "index":0,"account":"a","chat_id":37,"topic_id":5,"count":1,"truncated":true,"next_after_id":44,
            "messages":[{"id":44,"text":"yes","reply_to":20,"reply_to_peer_id":3}]
        })
    );
    assert_eq!(out.data["chats"][1]["messages"], json!([]));
    let step = serde_json::from_value(json!({"id":"h","tool":"messages","emit":false}))?;
    let page = progress(&out, &step, 0).unwrap();
    assert_eq!(page["errors"][0]["index"], 2);
    assert_eq!(page["retry_after_sec"], 5);
    assert_eq!(page["chats"][1]["next_after_id"], 30);
    assert_eq!(page["resume"], json!({"from_index":3}));
    assert!(!page.to_string().contains("messages"));
    assert!(!page.to_string().contains("private"));
    Ok(())
}

#[test]
fn continuations_survive_projection_and_never_advance_past_trimmed_rows() -> Result<()> {
    let step: Step =
        serde_json::from_value(json!({"id":"s","tool":"search","for_each":"$input.rows"}))?;
    let mut out = Output::new(json!({"results":[{"id":1,"text":"x".repeat(8000)},{"id":2}]}))
        .with_meta(json!({"truncated":true,"next_cursor":"opaque"}));
    Projection::new(&Value::Null, Some(&["text".into()]))?.apply(&mut out, true)?;
    let page = progress(&out, &step, 3).unwrap();
    assert_eq!(
        page,
        json!({"step_id":"s","index":3,"next_cursor":"opaque"})
    );
    let mut env = json!({"s":[out.data],"end":{"messages":[{"id":5}]}});
    let mut pages = vec![
        page,
        json!({"step_id":"end","next_after_id":5}),
        json!({"step_id":"hidden","next_cursor":"intact"}),
    ];
    attach_pages(&mut env, &mut pages);
    let mut data = json!({"results":env,"errors":[],"progress":pages});
    let mut meta = json!({});
    trim(&mut data, &["s", "end"], &mut meta, 4096)?;
    assert_eq!(meta["trimmed_steps"], json!(["s"]));
    assert!(data["progress"][0].get("next_cursor").is_none());
    assert_eq!(data["progress"][0]["trimmed"], true);
    assert_eq!(data["progress"][1]["next_cursor"], "intact");
    assert_eq!(data["results"]["end"]["next_after_id"], 5);
    assert_eq!(data["results"]["end"]["messages"], json!([{"id":5}]));
    Ok(())
}

#[test]
fn windows_join_only_identical_projected_messages_in_the_same_scope() -> Result<()> {
    let mut results = vec![];
    let mut hits = vec![];
    let fields = ["text".into()];
    let filter = json!({"visible":true});
    let projection = Projection::new(&filter, Some(&fields))?;
    for (index, account, chat, topic, center, body) in [
        (0, "a", 11, 1, 7, "old"),
        (2, "a", 11, 1, 6, "old"),
        (3, "a", 11, 1, 7, "edited"),
        (4, "b", 11, 1, 7, "old"),
        (5, "a", 12, 1, 7, "old"),
        (6, "a", 11, 2, 7, "old"),
    ] {
        let request = Request::parse(
            "messages",
            json!({"account":account,"chat":chat,"around_id":center}),
        )?;
        let rows: Vec<_> = (center - 1..=center + 1)
            .map(|id| json!({"id":id,"text":body,"topic_id":topic,"visible":id!=8}))
            .collect();
        let mut out = Output::new(json!({"chat_id":chat,"messages":rows}))
            .with_meta(json!({"account":account}));
        hits.push(windows::Target::resolve(&request, index)?.capture(&out, &projection)?);
        projection.apply(&mut out, true)?;
        assert_eq!(out.data["messages"][0], json!({"text":body}));
        results.push(out.data);
    }
    let mut results = Value::Array(results);
    windows::merge(&mut results, hits)?;
    assert_eq!(results.as_array().unwrap().len(), 5);
    assert_eq!(
        results[0]["hits"],
        json!([
            {"index":0,"around_id":7,"ids":[6,7]},
            {"index":2,"around_id":6,"ids":[5,6,7]}
        ])
    );
    assert_eq!(
        results[0]["messages"],
        json!([
            {"id":5,"text":"old"},{"id":6,"text":"old"},{"id":7,"text":"old"}
        ])
    );
    assert_eq!(results[1]["messages"][0]["text"], "edited");
    assert_eq!(results[2]["account"], "b");
    assert_eq!(results[3]["chat_id"], 12);
    assert_eq!(results[4]["topic_id"], 2);
    Ok(())
}

#[test]
fn trimming_a_joined_window_keeps_only_references_to_visible_messages() -> Result<()> {
    let messages: Vec<_> = (1..=40)
        .map(|id| json!({"id":id,"text":"a".repeat(300)}))
        .collect();
    let mut data = json!({"results":{"context":[{"chat_id":9,"account":"a","messages":messages,
        "hits":[{"index":0,"around_id":30,"ids":(15..=40).collect::<Vec<_>>()},
                {"index":2,"around_id":15,"ids":(1..=30).collect::<Vec<_>>()}]
    }]},"errors":[]});
    let mut meta = json!({});
    trim(&mut data, &["context"], &mut meta, 4096)?;
    let group = &data["results"]["context"][0];
    let ids: Vec<_> = group["messages"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| &m["id"])
        .collect();
    assert!(ids.iter().any(|id| **id == 30));
    for hit in group["hits"].as_array().unwrap() {
        assert_eq!(hit["truncated"], true);
        assert!(
            hit["ids"]
                .as_array()
                .unwrap()
                .iter()
                .all(|id| ids.contains(&id))
        );
    }
    Ok(())
}

#[test]
fn trimming_text_removes_invalid_entity_offsets() -> Result<()> {
    let mut data = json!({"results":{"h":{"messages":[{"id":13,"text":"Ж".repeat(6000),
        "code":[{"offset":1000,"length":3000}],"custom_emojis":[{"alt":"emoji"}]}]}},"errors":[]});
    let mut meta = json!({});
    trim(&mut data, &["h"], &mut meta, 4096)?;
    let row = &data["results"]["h"]["messages"][0];
    assert!(row.get("code").is_none() && row.get("custom_emojis").is_none());
    assert_eq!(row["text_truncated"], true);
    Ok(())
}
