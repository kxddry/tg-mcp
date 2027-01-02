use std::{fs, process::Stdio, time::Duration};

use anyhow::Result;
use rmcp::{
    Peer, RoleClient, ServiceError, ServiceExt,
    model::{
        CallToolRequestParams, ClientConfig, ErrorCode, ReadResourceRequestParams,
        ResourceContents, Tool,
    },
    transport::async_rw::AsyncRwTransport,
};
use serde_json::{Value, json};
use tokio::{process::Command, time::timeout};

type Client = Peer<RoleClient>;

fn write_tool(name: &str) -> bool {
    matches!(
        name,
        "draft" | "send" | "forward" | "message_action" | "triage" | "watch"
    )
}

async fn offline(
    grants: &str,
    allowlist: &str,
    check: impl AsyncFnOnce(&Client) -> Result<()>,
) -> Result<()> {
    let dir = tempfile::tempdir()?;
    let profile = dir.path().join("offline.env");
    let log = dir.path().join("stderr");
    fs::write(
        &profile,
        "TG_TOOL_PREFIX=test_\n\
         TELEGRAM_EXPOSED_TOOLS=all\n\
         TELEGRAM_MCP_HTTP_TOKEN=synthetic-secret\n\
         TELEGRAM_SESSION_NAME=mine\n\
         TELEGRAM_SESSION_NAME_WORK=office\n\
         TG_DATA_DIR=data\n\
         TG_UPDATE_CHECK=off\n",
    )?;
    let mut child = Command::new(env!("CARGO_BIN_EXE_tdotme"))
        .args(["serve", "--offline", "--transport", "stdio", "--env-file"])
        .arg(&profile)
        .env_clear()
        .env("TELEGRAM_EXPOSED_TOOLS", grants)
        .env("TELEGRAM_ALLOWED_CHAT_IDS", allowlist)
        .current_dir(dir.path())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(fs::File::create(&log)?)
        .kill_on_drop(true)
        .spawn()?;
    timeout(Duration::from_secs(20), async {
        let io = AsyncRwTransport::new(child.stdout.take().unwrap(), child.stdin.take().unwrap());
        let client = ClientConfig::default().serve(io).await?;
        check(&client).await?;
        client.cancel().await?;
        let status = child.wait().await?;
        let stderr = fs::read_to_string(log)?;
        assert!(status.success(), "{stderr}");
        assert!(!stderr.contains("synthetic-secret"));
        assert!(dir.path().join("data/mirror.sqlite3").is_file());
        assert!(!dir.path().join("data/audit.jsonl").try_exists()?);
        Ok(())
    })
    .await?
}

fn request(name: &str, args: &Value) -> CallToolRequestParams {
    let request = CallToolRequestParams::new(format!("test_{name}"));
    match args {
        Value::Object(args) => request.with_arguments(args.clone()),
        Value::Null => request,
        _ => panic!("expected arguments object for {name}"),
    }
}

async fn call(client: &Client, name: &str, args: &Value, error: Option<&str>) -> Result<Value> {
    let reply = client.call_tool(request(name, args)).await?;
    assert_eq!(reply.content.len(), 1);
    let text = &reply.content[0].as_text().unwrap().text;
    assert!(!text.contains("synthetic-secret"));
    let mut body: Value = serde_json::from_str(text)?;
    let failed = error.is_some();
    assert_eq!(reply.is_error, Some(failed), "{name} {args}: {body}");
    assert_eq!(body["ok"], !failed, "{name}: {body}");
    assert!(body["meta"].is_object());
    assert_eq!(body.get("error").is_some(), failed);
    let data = body.as_object_mut().unwrap().remove("data");
    assert_eq!(data.is_some(), !failed);
    let code = body["error"]["code"].as_str();
    assert_eq!(code, error, "{name} {args}: {body}");
    assert_eq!(body["error"]["message"].is_string(), failed);
    Ok(data.unwrap_or_default())
}

fn examples() -> Value {
    json!({
        "health": {"check_updates":false},
        "sql": {"sql":"SELECT ? AS answer","params":[42]},
        "chats": {"archived":null,"chat_type":"supergroup","include":["folders","coverage"]},
        "messages": {"chat":-1_001_234_567_890_i64,"kind":"normal","include":["read_by","transcript_source"]},
        "search": {"query":"needle","scope":"public_posts","check_only":true},
        "people": {"action":"aliases","account":"default"},
        "media": {"action":"info","chat":"me","msg_id":7},
        "wait": {"kinds":["new","reaction"],"after_seq":-1,"timeout":0.1},
        "batch": {"steps":[
            {"id":"seed","tool":"test_sql","args":{"sql":"SELECT :n + COUNT(*) FROM messages","params":{"n":42}}},
            {"id":"next","tool":"sql","for_each":"$seed.rows","args":{"sql":"SELECT typeof(?), ? + 1","params":["$item[0]","$item[0]"]}}
        ]},
        "draft": {"action":"save","chat":"me","text":"sample","parse_mode":"html"},
        "send": {"chat":"me","text":"sample","parse_mode":"markdown","silent":true},
        "forward": {"chat":101,"to_chat":"me","msg_ids":[7,8]},
        "message_action": {"action":"vote_poll","chat":101,"msg_id":7,"options":["1"]},
        "triage": {"action":"mark_read","chat":101,"what":["mentions","reactions"]},
        "watch": {"action":"list","include_disabled":true}
    })
}

fn check_schema(tool: &Tool, name: &str, args: &Value) -> &'static [&'static str] {
    let required: &[&str] = match name {
        "sql" => &["sql"],
        "search" => &["query"],
        "batch" => &["steps"],
        "send" => &["chat"],
        "forward" => &["chat", "to_chat"],
        "message_action" => &["action", "chat"],
        "triage" => &["action"],
        _ => &[],
    };
    let read = !write_tool(name) && name != "media";
    let hints = tool.annotations.as_ref().unwrap();
    assert_eq!(hints.read_only_hint, Some(read), "{name}");
    assert_eq!(hints.destructive_hint, Some(!read), "{name}");
    let schema = &tool.input_schema;
    assert_eq!(schema["type"], "object", "{name}");
    assert_eq!(schema["additionalProperties"], false, "{name}");
    let declared = schema
        .get("required")
        .map_or(&[][..], |v| v.as_array().unwrap().as_slice());
    assert_eq!(declared.len(), required.len(), "{name}");
    assert!(
        required.iter().all(|key| declared.iter().any(|v| v == key)),
        "{name}"
    );
    let fields = &schema["properties"];
    for (key, value) in args.as_object().unwrap() {
        assert!(fields.get(key).is_some(), "{name}.{key}");
        let (choices, values) = match key.as_str() {
            "include" | "what" | "kinds" => (
                &fields[key]["items"]["enum"],
                value.as_array().unwrap().as_slice(),
            ),
            "action" | "kind" | "scope" | "parse_mode" | "chat_type" | "story_audience" => {
                (&fields[key]["enum"], std::slice::from_ref(value))
            }
            _ => continue,
        };
        for v in values {
            assert!(choices.as_array().unwrap().contains(v), "{name}.{key}: {v}");
        }
    }
    required
}

#[tokio::test]
async fn multi_account_health_sql_and_wait() -> Result<()> {
    offline("read-only", "", async |client| {
        let health = call(client, "health", &Value::Null, None).await?;
        let accounts = health["accounts"].as_array().unwrap();
        assert_eq!(accounts.len(), 2);
        for name in ["default", "work"] {
            let status = accounts.iter().find(|a| a["label"] == name).unwrap();
            assert_eq!(status["ready"], false);
        }

        let sql = json!({"sql":"SELECT user_id FROM accounts","params":[]});
        let result = call(client, "sql", &sql, None).await?;
        assert_eq!(result["columns"], json!(["user_id"]));
        assert_eq!(result["rows"], json!([]));

        let wait = json!({
            "account":"work","after_seq":-1,"boot_id":null,
            "timeout":1,"settle_sec":0.5,"include_text":false
        });
        let result = call(client, "wait", &wait, None).await?;
        assert_eq!(result["last_seq"], 0);
        assert!(!result["boot_id"].as_str().unwrap().is_empty());
        assert_eq!(result["boot_id"], health["boot_id"]);
        assert_eq!(result["events"], json!([]));
        Ok(())
    })
    .await
}

#[tokio::test]
async fn queue_and_story_operations_are_discoverable_and_never_batch_writes() -> Result<()> {
    offline("all", "", async |client| {
        let tools = client.list_all_tools().await?;
        for (name, args) in [
            (
                "message_action",
                json!({"action":"send_scheduled_now","account":"work","chat":42,"scheduled_id":8}),
            ),
            (
                "message_action",
                json!({"action":"cancel_scheduled","account":"work","chat":42,"scheduled_id":8}),
            ),
            (
                "send",
                json!({"account":"work","chat":42,"reply_story_id":8,"text":"hello"}),
            ),
            ("send", json!({"account":"work","chat":42,"reply_story_id":8,"reaction":"🔥"})),
            ("send", json!({"account":"work","chat":42,"reply_story_id":8,"remove_reaction":true})),
            ("send", json!({"account":"work","chat":42,"reply_story_id":8,"file_path":"reply.jpg"})),
            ("send", json!({"account":"work","chat":42,"reply_story_id":8,"file_path":"voice.ogg","voice_note":true})),
            ("send", json!({"account":"work","chat":"me","file_path":"portrait.jpg","story_audience":"close_friends"})),
        ] {
            let tool = tools
                .iter()
                .find(|t| t.name == format!("test_{name}"))
                .unwrap();
            check_schema(tool, name, &args);
            call(client, name, &args, Some("ACCOUNT_OFFLINE")).await?;
            let steps = json!({"steps":[{"id":"try_write","tool":name,"args":args}]});
            call(client, "batch", &steps, Some("BATCH_TOOL_FORBIDDEN")).await?;
        }
        Ok(())
    })
    .await
}

#[tokio::test]
async fn story_viewers_use_an_explicit_account_and_own_story_id() -> Result<()> {
    offline("read-only", "", async |client| {
        let tools = client.list_all_tools().await?;
        let people = tools.iter().find(|t| t.name == "test_people").unwrap();
        let mut args = json!({"action":"story_viewers","account":"work","story_id":9});
        check_schema(people, "people", &args);
        call(client, "people", &args, Some("ACCOUNT_OFFLINE")).await?;
        for (field, invalid) in [
            ("account", json!("all")),
            ("account", Value::Null),
            ("story_id", json!(0)),
            ("query", json!("@someone")),
            ("action", json!("aliases")),
        ] {
            let mut bad = args.clone();
            bad[field] = invalid;
            call(client, "people", &bad, Some("INVALID_ARGUMENT")).await?;
        }
        args["query"] = json!("me");
        call(client, "people", &args, Some("ACCOUNT_OFFLINE")).await?;
        Ok(())
    })
    .await
}

#[tokio::test]
async fn publication_has_no_implicit_audience_or_saved_message_fallback() -> Result<()> {
    offline("all", "", async |client| {
        let tools = client.list_all_tools().await?;
        let send = tools.iter().find(|t| t.name == "test_send").unwrap();
        let plain = json!({"chat":"me","account":"work","file_path":"photo.jpg"});
        call(client, "send", &plain, Some("ACCOUNT_OFFLINE")).await?;
        for audience in ["contacts", "close_friends", "everyone"] {
            let mut args = plain.clone();
            args["story_audience"] = json!(audience);
            check_schema(send, "send", &args);
        }
        for bad in [Value::Null, json!(""), json!("public"), json!(1)] {
            let mut args = plain.clone();
            args["story_audience"] = bad;
            call(client, "send", &args, Some("INVALID_ARGUMENT")).await?;
        }
        Ok(())
    })
    .await
}

#[tokio::test]
async fn all_schemas_agree_with_dispatch() -> Result<()> {
    offline("all", "", async |client| {
        let tools = client.list_all_tools().await?;
        let examples = examples();
        assert_eq!(tools.len(), examples.as_object().unwrap().len());
        for (name, args) in examples.as_object().unwrap() {
            let prefixed = format!("test_{name}");
            let tool = tools.iter().find(|t| t.name == prefixed).unwrap();
            let required = check_schema(tool, name, args);
            let error = match name.as_str() {
                "health" | "sql" | "people" | "wait" | "batch" | "watch" => None,
                _ => Some("ACCOUNT_OFFLINE"),
            };
            let data = call(client, name, args, error).await?;
            match name.as_str() {
                "health" => assert_eq!(data["accounts"][0]["ready"], false),
                "sql" => assert_eq!(data["rows"], json!([[42]])),
                "people" => assert_eq!(data["aliases"], json!([])),
                "wait" => assert_eq!(data["events"], json!([])),
                "batch" => assert_eq!(data["results"]["next"][0]["rows"], json!([["integer", 43]])),
                "watch" => assert_eq!(data["watches"], json!([])),
                _ => (),
            }
            if !matches!(name.as_str(), "health" | "sql" | "batch") {
                let mut unknown = args.clone();
                unknown["account"] = json!("missing");
                call(client, name, &unknown, Some("UNKNOWN_ACCOUNT")).await?;
            }
            for &key in required {
                let mut missing = args.clone();
                missing.as_object_mut().unwrap().remove(key);
                call(client, name, &missing, Some("INVALID_ARGUMENT")).await?;
            }
            let mut extra = args.clone();
            extra["unexpected"] = json!(true);
            call(client, name, &extra, Some("INVALID_ARGUMENT")).await?;
        }
        Ok(())
    })
    .await
}

#[tokio::test]
async fn media_discovery_and_invalid_export_point_to_batch_transcription() -> Result<()> {
    offline("all", "", async |client| {
        let tools = client.list_all_tools().await?;
        for name in ["test_messages", "test_media"] {
            let tool = tools.iter().find(|t| t.name == name).unwrap();
            assert!(tool.description.as_deref().unwrap().contains("msg_ids"));
        }
        let mut args = json!({"action":"download","chat":10,"msg_ids":[17,16,14]});
        let reply = client.call_tool(request("media", &args)).await?;
        let body: Value = serde_json::from_str(&reply.content[0].as_text().unwrap().text)?;
        assert_eq!(body["error"]["code"], "INVALID_ARGUMENT");
        assert!(
            body["error"]["message"]
                .as_str()
                .unwrap()
                .contains("action=transcribe")
        );
        args["action"] = json!("transcribe");
        let data = call(client, "media", &args, None).await?;
        assert_eq!(data["action"], "transcribe");
        assert_eq!(data["errors"].as_array().unwrap().len(), 3);
        assert_eq!(data["errors"][0]["error"]["code"], "ACCOUNT_OFFLINE");
        Ok(())
    })
    .await
}

#[tokio::test]
async fn voice_errors_keep_target_identity_through_batch_projection() -> Result<()> {
    offline("read-only", "", async |client| {
        let args = json!({"chat":10,"action":"transcribe","targets":[
            {"msg_id":42},{"msg_id":42,"account":"work"},{"msg_id":43}
        ]});
        let direct = call(client, "media", &args, None).await?;
        let batch =
            json!({"steps":[{"id":"voice","tool":"test_media","args":args,"select":["items"]}]});
        let projected = call(client, "batch", &batch, None).await?;
        assert_eq!(direct["items"], json!([]));
        assert_eq!(direct["errors"], projected["results"]["voice"]["errors"]);
        assert_eq!(direct["errors"].as_array().unwrap().len(), 3);
        for (i, label, id) in [(0, "default", 42), (1, "work", 42), (2, "default", 43)] {
            let err = &direct["errors"][i];
            assert_eq!(err["index"], i);
            assert_eq!(err["account"], label);
            assert_eq!(err["msg_id"], id);
            assert_eq!(err["error"]["code"], "ACCOUNT_OFFLINE");
        }
        Ok(())
    })
    .await
}

#[tokio::test]
async fn nested_inputs_are_strict_before_account_access() -> Result<()> {
    offline("all", "", async |client| {
        for tool in client.list_all_tools().await? {
            let fields = &tool.input_schema["properties"];
            let nested = match tool.name.as_ref() {
                "test_batch" => &fields["steps"]["items"],
                "test_media" => &fields["targets"]["items"],
                "test_messages" => fields["chats"]["items"]["anyOf"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|s| s["type"] == "object")
                    .unwrap(),
                _ => continue,
            };
            assert_eq!(nested["additionalProperties"], false, "{}", tool.name);
        }
        let chats = json!({"chats":[101,{"chat_id":"me","topic_id":1},{"id":102,"after_id":7}]});
        let data = call(client, "messages", &chats, None).await?;
        let errors = data["errors"].as_array().unwrap();
        assert_eq!(errors.len(), 3);
        for (error, chat) in errors.iter().zip([json!(101), json!("me"), json!(102)]) {
            assert_eq!(error["code"], "ACCOUNT_OFFLINE");
            assert_eq!(error["chat"], chat);
        }
        let media = json!({"chat":"me","targets":[{"msg_id":7},{"account":"missing","msg_id":8}]});
        let data = call(client, "media", &media, None).await?;
        assert_eq!(data["errors"][0]["error"]["code"], "ACCOUNT_OFFLINE");
        assert_eq!(data["errors"][1]["error"]["code"], "UNKNOWN_ACCOUNT");
        for (name, args) in [
            ("messages", json!({"chats":[{"chat":101,"extra":1}]})),
            ("messages", json!({"chats":[{"chat":101,"after_id":"7"}]})),
            ("messages", json!({"chats":[{"account":"default"}]})),
            ("messages", json!({"chats":[{"chat":101,"id":102}]})),
            ("messages", json!({"include":[{"read_by":null}]})),
            ("media", json!({"targets":[{"chat":1,"msg_id":7,"x":1}]})),
            ("media", json!({"targets":[{"chat":1,"msg_id":i64::MAX}]})),
            ("batch", json!({"steps":[{"id":"s","tool":"health","x":1}]})),
            (
                "batch",
                json!({"steps":[{"id":"s","tool":"health","limit":false}]}),
            ),
            ("search", json!({"query":"x","scope":"unknown"})),
            ("watch", json!({"secret":{"key":"synthetic-secret"}})),
            ("send", json!({"chat":"me","reaction":["sample",false]})),
            ("triage", json!({"action":{"mark_read":null},"chat":101})),
        ] {
            call(client, name, &args, Some("INVALID_ARGUMENT")).await?;
        }
        Ok(())
    })
    .await
}

#[tokio::test]
async fn batch_checks_resolved_arguments_even_with_write_grants() -> Result<()> {
    offline("all", "", async |client| {
        let examples = examples();
        for name in [
            "send",
            "forward",
            "message_action",
            "triage",
            "watch",
            "wait",
            "batch",
        ] {
            let args = json!({"steps":[{"id":"x","tool":name,"args":examples[name]}]});
            call(client, "batch", &args, Some("BATCH_TOOL_FORBIDDEN")).await?;
        }
        for (tool, action, code) in [
            ("draft", "list", "ACCOUNT_OFFLINE"),
            ("draft", "clear", "BATCH_TOOL_FORBIDDEN"),
            ("draft", "save", "BATCH_TOOL_FORBIDDEN"),
            ("test_media", "info", "ACCOUNT_OFFLINE"),
            ("test_media", "download", "BATCH_TOOL_FORBIDDEN"),
        ] {
            let mut input = json!({"chat":101,"action":"$item[0]"});
            if tool == "test_media" {
                input["msg_id"] = json!(7);
            }
            let args = json!({"steps":[
                {"id":"source","tool":"sql","args":{"sql":"SELECT ?","params":[action]}},
                {"id":"use","tool":tool,"for_each":"$source.rows","args":input,
                 "continue_on_error":code=="BATCH_TOOL_FORBIDDEN"}
            ]});
            call(client, "batch", &args, Some(code)).await?;
        }
        for (value, code) in [
            (json!(7), "INVALID_ARGUMENT"),
            (json!("DELETE FROM messages"), "SQL_FORBIDDEN"),
        ] {
            let args = json!({"steps":[
                {"id":"source","tool":"sql","args":{"sql":"SELECT ?","params":[value]}},
                {"id":"use","tool":"sql","args":{"sql":"$source.rows[0][0]"}}
            ]});
            call(client, "batch", &args, Some(code)).await?;
        }
        Ok(())
    })
    .await
}

async fn check_resources(client: &Client, health: &Value, sql: bool) -> Result<()> {
    let resources = client.list_all_resources().await?;
    assert_eq!(resources.len(), if sql { 5 } else { 2 });
    for key in ["health", "changelog", "inbox", "schema", "schema/brief"] {
        let uri = format!("telegram://{key}");
        let exposed = sql || matches!(key, "health" | "changelog");
        assert_eq!(resources.iter().any(|r| r.uri == uri), exposed, "{uri}");
        let read = client
            .read_resource(ReadResourceRequestParams::new(&uri))
            .await;
        if !exposed {
            assert!(
                matches!(read, Err(ServiceError::McpError(e)) if e.code == ErrorCode::RESOURCE_NOT_FOUND)
            );
            continue;
        }
        let [ResourceContents::TextResourceContents { text, .. }] = &read?.contents[..] else {
            panic!("expected one text block for {uri}")
        };
        assert!(!text.contains("synthetic-secret"));
        if key == "changelog" {
            assert!(!text.is_empty());
            continue;
        }
        let resource: Value = serde_json::from_str(text)?;
        match key {
            "health" => assert_eq!(resource["tools"], health["tools"]),
            "schema/brief" => {
                assert!(
                    resource["tables"]["messages"]
                        .as_array()
                        .unwrap()
                        .contains(&json!("reply_to_id"))
                );
                assert!(
                    resource["fts_join"]
                        .as_str()
                        .unwrap()
                        .contains("is_deleted")
                );
            }
            "schema" => assert_eq!(
                resource["identity"]["messages"],
                json!(["account", "chat_id", "msg_id"])
            ),
            "inbox" => assert_eq!(resource["chats"], json!([])),
            _ => unreachable!(),
        }
    }
    Ok(())
}

#[tokio::test]
async fn stdio_from_native_executable() -> Result<()> {
    for (grants, allowlist, count) in [
        ("read-only", "", 9),
        ("read-only", "101", 8),
        ("batch", "", 2),
    ] {
        let restricted = !allowlist.is_empty();
        let sql = !restricted && grants == "read-only";
        offline(grants, allowlist, async |client| {
            let tools = client.list_all_tools().await?;
            assert_eq!(tools.len(), count);
            let mut names = Vec::new();
            for tool in &tools {
                names.push(tool.name.strip_prefix("test_").unwrap());
                let hints = tool.annotations.as_ref().unwrap();
                assert_eq!(hints.read_only_hint, Some(true));
            }
            names.sort_unstable();
            let data = call(client, "health", &Value::Null, None).await?;
            assert_eq!(data["tools"], json!(names));
            assert_eq!(data["restricted"], restricted);
            assert_eq!(data["allow_download"], false);
            assert_eq!(data["allow_upload"], false);
            assert_eq!(data["accounts"][0]["ready"], false);
            assert_eq!(data["updates"]["status"], "disabled");
            check_resources(client, &data, sql).await?;
            let examples = examples();
            for (name, args) in examples.as_object().unwrap() {
                let enabled = match name.as_str() {
                    "health" | "batch" => true,
                    "sql" => sql,
                    _ => grants == "read-only" && !write_tool(name),
                };
                assert_eq!(names.contains(&name.as_str()), enabled, "{name}");
                if enabled {
                    continue;
                }
                let err = client.call_tool(request(name, args)).await.unwrap_err();
                assert!(
                    matches!(err, ServiceError::McpError(e) if e.code == ErrorCode::INVALID_PARAMS),
                    "{name}"
                );
                let batch = json!({"steps":[{"id":"x","tool":format!("test_{name}"),"args":args}]});
                call(client, "batch", &batch, Some("BATCH_TOOL_FORBIDDEN")).await?;
            }
            if sql {
                let result = call(client, "sql", &examples["sql"], None).await?;
                assert_eq!(result["rows"], json!([[42]]));
            }
            if grants == "read-only" {
                let download = json!({"action":"download","chat":101,"msg_id":7});
                call(client, "media", &download, Some("DOWNLOAD_DISABLED")).await?;
            }
            Ok(())
        })
        .await?;
    }
    Ok(())
}

#[tokio::test]
async fn history_cursor_is_scoped_before_access() -> Result<()> {
    offline("read-only", "", async |client| {
        for args in [
            json!({"chat":10,"cursor":"unknown"}),
            json!({"chat":10,"account":"all","cursor":"unknown"}),
            json!({"chats":[10],"cursor":"unknown"}),
            json!({"after_map":{"10":1},"cursor":"unknown"}),
            json!({"chat":10,"account":"all","ids":[1],"cursor":"unknown"}),
            json!({"chat":10,"account":"all","around_id":1,"cursor":"unknown"}),
            json!({"chat":10,"account":"all","unread_only":true,"cursor":"unknown"}),
        ] {
            call(client, "messages", &args, Some("INVALID_CURSOR")).await?;
        }
        let invalid = json!({"chat":10,"account":"all","cursor":12});
        call(client, "messages", &invalid, Some("INVALID_ARGUMENT")).await?;
        Ok(())
    })
    .await
}
