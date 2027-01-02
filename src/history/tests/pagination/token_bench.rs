//! Shared by this checkout and the 0.4.0 baseline. See benchmarks/tokens.py.
use super::*;

const ACCOUNT: &str = "personal";
const ME: i64 = 745123456;
const FIRST: i64 = 810000001;
const FIRST_MESSAGE: i32 = 610001;
const START_DM: i32 = 1_780_300_800; // 2026-06-01 08:00:00 UTC
const TOPIC: i32 = 731;
const INBOX: &str = include_str!("../../../../benchmarks/inbox.txt");
const DIALOG: &str = include_str!("../../../../benchmarks/conversation.tsv");

fn user(id: i64, name: &str, username: &str) -> e::User {
    let mut u =
        t::User::from_bytes(&[0u32.to_bytes(), 0u32.to_bytes(), id.to_bytes()].concat()).unwrap();
    u.first_name = Some(name.into());
    u.username = Some(username.into());
    u.is_self = id == ME;
    u.into()
}

fn dm(chat: i64, offset: i32, text: &str, out: bool) -> t::Message {
    let mut m = fixture(t::PeerUser { user_id: chat }.into(), FIRST_MESSAGE + offset);
    m.date = START_DM + offset * 60;
    m.from_id = Some(
        t::PeerUser {
            user_id: if out { ME } else { chat },
        }
        .into(),
    );
    m.out = out;
    m.message = text.into();
    m
}

fn private_page(users: Vec<e::User>, messages: Vec<e::Message>) -> Page {
    t::messages::MessagesSlice {
        inexact: false,
        count: messages.len() as i32,
        next_rate: None,
        offset_id_offset: None,
        search_flood: None,
        messages,
        topics: vec![],
        chats: vec![],
        users,
    }
    .into()
}

fn inbox() -> Vec<Page> {
    let input = INBOX.replace("\r\n", "\n");
    let blocks: Vec<_> = input.trim().split("\n\n").collect();
    blocks
        .iter()
        .enumerate()
        .map(|(i, block)| {
            let chat = FIRST + i as i64;
            let mut lines = block.lines();
            let name = lines.next().unwrap();
            let users = vec![user(chat, name, &format!("{}_demo", name.to_lowercase()))];
            let mut messages: Vec<_> = lines
                .enumerate()
                .map(|(j, line)| dm(chat, (j * blocks.len() + i) as i32, line, false).into())
                .collect();
            messages.reverse();
            private_page(users, messages)
        })
        .collect()
}

fn dialog(long: bool) -> Page {
    let users = vec![
        user(FIRST, "Аня", "anya_demo"),
        user(ME, "Дима", "dima_demo"),
    ];
    let entries: Vec<_> = DIALOG
        .lines()
        .map(|row| {
            let [sender, parent, text] = row.split('\t').collect::<Vec<_>>().try_into().unwrap();
            (sender, parent.parse::<i32>().unwrap(), text)
        })
        .collect();
    let extra = entries.iter().map(|e| e.2).collect::<Vec<_>>().join(" ");
    let messages = entries
        .iter()
        .enumerate()
        .rev()
        .map(|(i, &(sender, parent, text))| {
            let mut m = dm(FIRST, i as i32, text, sender == "Дима");
            if long {
                m.message.push('\n');
                m.message.push_str(&extra);
            }
            if parent > 0 {
                let mut r = t::MessageReplyHeader::from_bytes(&0u32.to_bytes()).unwrap();
                r.reply_to_msg_id = Some(FIRST_MESSAGE + parent - 1);
                m.reply_to = Some(r.into());
            }
            m.into()
        })
        .collect();
    private_page(users, messages)
}

fn code() -> Page {
    let text: String = (0..30)
        .map(|i| {
            format!(
                "SELECT text FROM messages WHERE chat_id={FIRST} AND msg_id={};\n",
                FIRST_MESSAGE + i
            )
        })
        .collect();
    let mut m = dm(FIRST, 0, &text, false);
    m.entities = Some(vec![
        t::MessageEntityPre {
            offset: 0,
            length: text.encode_utf16().count() as i32,
            language: "sql".into(),
        }
        .into(),
    ]);
    private_page(vec![user(FIRST, "Аня", "anya_demo")], vec![m.into()])
}

fn notes() -> Page {
    let messages = (0..10)
        .rev()
        .map(|j| {
            let e::Message::Message(mut m) = note(FIRST_MESSAGE + j, TOPIC, j * 30, j % 4 == 0)
            else {
                unreachable!()
            };
            m.from_id = Some(t::PeerUser { user_id: FIRST }.into());
            e::Message::Message(m)
        })
        .collect();
    let mut result = page(messages, 10, false);
    if let Page::ChannelMessages(p) = &mut result {
        p.users.push(user(FIRST, "Аня", "anya_demo"));
    }
    result
}

async fn offline() -> Result<(tempfile::TempDir, App)> {
    let dir = tempfile::tempdir()?;
    let profile = "TELEGRAM_SESSION_NAME_PERSONAL=personal\nTELEGRAM_SESSION_NAME_AGENCY=agency\n\
                   TELEGRAM_SESSION_NAME_WORK=work\nTELEGRAM_EXPOSED_TOOLS=all\n\
                   TELEGRAM_TRANSCRIBE_OPENAI_API_KEY=fixture\nTG_UPDATE_CHECK=off";
    let config = Config::from_profile_str(profile, &dir.path().join("fixture.env"))?;
    let app = App::start(config, true).await?;
    Ok((dir, app))
}

async fn call(case: &str, tool: &str, args: Value, pages: &[Page]) -> Result<()> {
    let (_dir, mut app) = offline().await?;
    let account = Account::offline(ACCOUNT, ME);
    for id in FIRST..FIRST + pages.len() as i64 {
        account
            .session
            .cache_peer(PeerInfo::User {
                id,
                auth: Some(PeerAuth::from_hash(111)),
                bot: Some(false),
                is_self: Some(false),
            })
            .await
            .map_err(anyhow::Error::from_boxed)?;
    }
    install(&app, account).await?;
    if tool == "health" {
        app.install_offline(Account::offline("work", 2));
        app.install_offline(Account::offline("agency", 3));
    }
    let queue = Mutex::new(VecDeque::from(pages.to_vec()));
    let after = args["after_id"].as_i64().map(|n| n as i32);
    app.history_page = Some(Arc::new(move |label, ascending, bound, limit| {
        assert_eq!(
            (label, ascending, bound),
            (ACCOUNT, after.is_some(), after.unwrap_or_default())
        );
        let mut page = queue.lock().unwrap().pop_front().expect("unexpected page");
        if let Page::Slice(p) = &mut page {
            p.messages.truncate(limit as usize);
        }
        Ok(page)
    }));
    let request = json!({"name":tool, "arguments":args});
    let mut output = app.call(tool, args).await?;
    if let Some(ms) = output.meta.get_mut("elapsed_ms") {
        *ms = json!(0);
    }
    if let Some(boot) = output.data.get_mut("boot_id") {
        *boot = json!("1234abcdef56");
    }
    println!("tokens\t{case}\t{request}\t{}", output.envelope());
    Ok(())
}

#[tokio::test]
#[ignore = "run with uv run benchmarks/tokens.py"]
async fn capture() -> Result<()> {
    let (_dir, app) = offline().await?;
    let current = std::env::var_os("TDOTME_BENCH_BASELINE").is_none();
    println!(
        "tokens\tcatalog\t\t{}",
        serde_json::to_string(&app.tools())?
    );
    println!("tokens\tinstructions\t\t{}", json!(app.instructions()));
    call("health", "health", json!({}), &[]).await?;
    let schema = if current {
        "telegram://schema/brief"
    } else {
        "telegram://schema"
    };
    println!("tokens\tschema\t\t{}", app.resource(schema).await?);

    let pages = inbox();
    let chats: Vec<_> = (FIRST..FIRST + pages.len() as i64).collect();
    let many = json!({"chats":chats,"limit":10});
    let single = json!({"chat":FIRST});
    let poll = json!({"chat":FIRST,"after_id":FIRST_MESSAGE});
    let users = vec![user(FIRST, "Аня", "anya_demo")];
    let incoming = dm(FIRST, 1, "Уже можно проверять на стенде.", false).into();
    for (case, args, data) in [
        (
            "empty",
            poll.clone(),
            vec![private_page(users.clone(), vec![])],
        ),
        ("one", poll, vec![private_page(users, vec![incoming])]),
        ("short", single.clone(), vec![dialog(false)]),
        ("long", single, vec![dialog(true)]),
        ("code", json!({"chat":FIRST,"limit":1}), vec![code()]),
        ("inbox", many.clone(), pages.clone()),
        (
            "notes",
            json!({"chat":CHAT,"topic_id":TOPIC}),
            vec![notes()],
        ),
    ] {
        call(case, "messages", args.clone(), &data).await?;
        if current {
            for format in ["rows", "full"] {
                let mut args = args.clone();
                args["format"] = json!(format);
                call(&format!("{case}.{format}"), "messages", args, &data).await?;
            }
        }
    }

    let fields = json!(["id", "text"]);
    let steps: Vec<_> = chats
        .iter()
        .map(|id| {
            json!({
                "id":id.to_string(),"tool":"messages","args":{"chat":id,"limit":10},"select":fields
            })
        })
        .collect();
    call("batch.select", "batch", json!({"steps":steps}), &pages).await?;
    if current {
        let mut args = many;
        args["select"] = fields;
        call("select", "messages", args.clone(), &pages).await?;
        args["format"] = json!("rows");
        call("select.rows", "messages", args, &pages).await?;
    }

    let mut count = json!({"steps":[
        {"id":"h","tool":"messages","args":{"chat":FIRST}},
        {"id":"answer","tool":"sql","args":{"sql":"SELECT COUNT(*) AS n FROM messages WHERE account=? AND chat_id=? AND is_deleted=0","params":[ACCOUNT,"$h.chat_id"]}}
    ]});
    if current {
        count["steps"][0]["emit"] = json!(false);
    }
    call("count", "batch", count, &[dialog(false)]).await
}
