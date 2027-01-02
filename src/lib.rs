#![forbid(unsafe_code)]
#![recursion_limit = "512"]

mod accounts;
mod actions;
mod audit;
mod batch;
mod catalog;
mod compose;
mod config;
mod decoder;
mod dialogs;
pub mod events;
mod history;
mod media;
pub mod mirror;
#[cfg(feature = "local-asr")]
pub mod models;
mod presentation;
mod preview;
mod rate;
mod record;
mod runtime;
pub mod session;
mod speech;
mod sync;
mod transfer;
pub mod transport;
pub mod updates;
mod watch;

use anyhow::{Result, bail, ensure};
use catalog::{Person, Request, Scope};
pub use config::Config;
#[cfg(not(feature = "local-asr"))]
pub const LOCAL_ASR_UNAVAILABLE: &str = "LOCAL_ASR_UNAVAILABLE: install the local speech build (--features local-asr) or choose another provider in 'tdotme setup'";
use grammers_client::{Client, InvocationError};
use serde_json::{Value, json};
use std::{
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use tokio::{sync::Semaphore, task::JoinSet};

#[derive(Clone)]
pub struct Account {
    pub label: String,
    pub client: Client,
    pub user_id: i64,
    pub(crate) session: Arc<grammers_session::storages::ErasedSession>,
}

#[cfg(test)]
impl Account {
    fn offline(label: &str, user_id: i64) -> Self {
        // Drop the pool runner so tests cannot initiate network requests.
        let pool = grammers_client::SenderPool::new(
            Arc::new(grammers_session::storages::MemorySession::default()),
            1,
        );
        Self {
            label: label.to_owned(),
            user_id,
            session: pool.handle.session.clone(),
            client: Client::new(pool.handle),
        }
    }
}
pub struct Output {
    pub data: Value,
    pub meta: Value,
    pub images: Vec<Vec<u8>>,
}

impl Output {
    pub fn new(data: Value) -> Self {
        Self {
            data,
            meta: json!({}),
            images: Vec::new(),
        }
    }
    pub fn with_meta(mut self, meta: Value) -> Self {
        self.meta = meta;
        self
    }
    pub fn envelope(&self) -> Value {
        json!({"ok":true,"data":self.data,"meta":self.meta})
    }
}

pub fn failure(err: &anyhow::Error) -> Value {
    let msg = err.to_string();
    let (code, message) = msg
        .split_once(':')
        .filter(|(k, _)| {
            !k.is_empty()
                && k.bytes()
                    .all(|c| c == b'_' || c.is_ascii_uppercase() || c.is_ascii_digit())
        })
        .unwrap_or(("REQUEST_FAILED", &msg));
    let mut detail = json!({"code":code,"message":message.trim()});
    if let Some(InvocationError::Rpc(rpc)) = err.downcast_ref::<InvocationError>() {
        detail = json!({"code":rpc.name,"message":format!("Telegram RPC {}",rpc.code)});
        if let Some(seconds) = rate::flood_seconds(err) {
            detail["retry_after_sec"] = json!(seconds);
        }
    } else if let Some(wait) = err.downcast_ref::<rate::Limited>() {
        detail["retry_after_sec"] = json!(wait.seconds);
    }
    if let Some(extra) = err.downcast_ref::<actions::Detail>() {
        detail["detail"] = extra.0.clone();
    }
    json!({"ok":false,"error":detail,"meta":{}})
}

#[derive(Clone)]
pub struct App {
    pub config: Arc<Config>,
    pub mirror: mirror::Mirror,
    pub events: events::Events,
    accounts: Arc<runtime::Pool>,
    pub http: reqwest::Client,
    pub decoder: Arc<Semaphore>,
    video: Arc<media::VideoCache>,
    uploads: Arc<compose::Uploads>,
    dialog_cursors: Arc<dialogs::Cursors>,
    pub(crate) stop: tokio_util::sync::CancellationToken,
    inbox: Arc<tokio::sync::watch::Sender<u64>>,
    limits: Arc<rate::Limits>,
    tasks: Option<Arc<Mutex<JoinSet<()>>>>,
    versions: Arc<updates::Versions>,
    pages: Arc<accounts::Pages>,
    #[cfg(test)]
    history_page: Option<history::PageSource>,
}

impl App {
    pub fn enabled(&self, name: &str) -> bool {
        self.config.tools.contains(name)
    }

    pub fn charge(&self, label: &str, category: &str, peer: Option<i64>) -> Result<()> {
        self.limits.charge(label, category, peer)
    }

    async fn health(&self, check: bool) -> Output {
        let cfg = &self.config;
        let accounts = self.accounts.status(&cfg.labels);
        let connected = accounts.iter().any(|a| a["ready"] == true);
        Output::new(json!({
            "name":"tdotme","version":env!("CARGO_PKG_VERSION"),"accounts":accounts,
            "default_account":cfg.default_account,"tools":cfg.tools,"prefix":cfg.prefix,
            "restricted":cfg.restricted(),"allow_download":cfg.allow_download,"allow_upload":cfg.allow_upload,
            "speech":{
                "local_asr":cfg!(feature="local-asr"),
                "provider":if self.enabled("media") {cfg.speech_provider()} else {"off"},
                "local_model":if cfg.speech_provider()=="local" {cfg.get("TELEGRAM_TRANSCRIBE_LOCAL_MODEL")} else {None},
                "include_transcripts":cfg.flag("TELEGRAM_INCLUDE_TRANSCRIPTS",true),
                "telegram_on_read":self.enabled("messages") && self.enabled("media") && cfg.flag("TELEGRAM_INCLUDE_TRANSCRIPTS",true) && cfg.flag("TELEGRAM_TRANSCRIBE_ON_READ",false),
                "background":cfg.get("TG_MIRROR_AUTO_STT").map(|_|cfg.get("TG_MIRROR_AUTO_STT_PROVIDER").unwrap_or("external"))
            },
            "boot_id":self.events.boot_id(),"last_seq":self.events.last_seq(),
            "syncer":{"auto_stt":speech::health(&self.events)},
            "video_cache":self.video.stats(),
            "rate_limits":self.limits.snapshot(),"updates":self.versions.status(self,check).await,
            "sync_enabled":cfg.flag("TG_MIRROR_SYNC_ENABLED",true) && connected,
            "retention_days":cfg.number("TG_MIRROR_RETENTION_DAYS",90)
        }))
    }

    pub async fn resource(&self, uri: &str) -> Result<String> {
        let value = match uri {
            "telegram://health" => self.health(false).await.data,
            "telegram://changelog" => return Ok(updates::CHANGELOG.to_owned()),
            "telegram://schema" if self.enabled("sql") => self.mirror.schema()?,
            "telegram://schema/brief" if self.enabled("sql") => self.mirror.brief_schema()?,
            "telegram://inbox" if self.enabled("sql") => self.mirror.inbox()?,
            _ => bail!("RESOURCE_NOT_FOUND: unavailable resource"),
        };
        Ok(value.to_string())
    }

    pub async fn call(&self, tool: &str, mut args: Value) -> Result<Output> {
        ensure!(self.enabled(tool), "TOOL_DISABLED: tool is not exposed");
        let options = presentation::Options::take(tool, &mut args)?;
        let mut request = Request::parse(tool, args)?;
        let plan = options.prepare(&mut request)?;
        let mut out = self.execute(request).await?;
        if tool == "messages" {
            speech::suggest_batches(&mut out.data);
        }
        plan.apply(tool, &mut out)?;
        Ok(out)
    }

    async fn execute(&self, request: Request) -> Result<Output> {
        // Resolved batch steps enter here without passing through call.
        ensure!(
            self.enabled(request.name()),
            "TOOL_DISABLED: tool is not exposed"
        );
        let timer = Instant::now();
        let seconds = self.config.number("TELEGRAM_TOOL_TIMEOUT_SECONDS", 55) as u64;
        // Batch steps re-enter this boundary. Box the dispatcher before
        // wrapping it so the largest handler doesn't grow every stack frame.
        let request = Box::pin(self.dispatch(request));
        let mut result =
            audit::with_deadline(Duration::from_secs(seconds), self.audited(request)).await?;
        result.meta["elapsed_ms"] = json!(timer.elapsed().as_millis());
        Ok(result)
    }

    async fn dispatch(&self, request: Request) -> Result<Output> {
        match request {
            Request::Health(args) => Ok(self.health(args.check_updates.unwrap_or(false)).await),
            Request::Sql(args) => {
                let db = self.mirror.clone();
                let cfg = self.config.clone();
                tokio::task::spawn_blocking(move || db.query(&args, &cfg)).await?
            }
            Request::Batch(args) => batch::run(self, &args).await,
            Request::Wait(args) => events::wait(self, &args).await,
            Request::Watch(args) => watch::run(self, &args).await,
            Request::Messages(_) => speech::read_scope(self.for_account(&request)).await,
            _ => self.for_account(&request).await,
        }
    }

    async fn for_account(&self, request: &Request) -> Result<Output> {
        let label = request.account().unwrap_or(&self.config.default_account);
        if let Request::People(args) = request {
            args.validate_story()?;
        }
        if let Request::Messages(args) = request
            && args.cursor.is_some()
        {
            ensure!(
                label == "all" && args.merged_scan(),
                "INVALID_CURSOR: cursor requires an account=all normal chat scan"
            );
        }
        if label == "all" {
            self.all(request).await
        } else if let Request::Messages(args) = request
            && (args.chats.is_some() || args.after_map.is_some())
        {
            history::multi(self, label, args).await
        } else {
            self.one(request, label, 0).await
        }
    }

    async fn one(&self, request: &Request, label: &str, replayed: usize) -> Result<Output> {
        if let Request::Media(args) = request {
            // Media targets select and report their own accounts.
            return media::run(self, label, args).await;
        }
        let mut output = if let Request::People(args) = request
            && args.action == Some(Person::Aliases)
        {
            ensure!(
                self.config.labels.iter().any(|l| l == label),
                "UNKNOWN_ACCOUNT: use a label from health"
            );
            dialogs::aliases(self, label, args)?
        } else {
            let ac = &self.account(label)?;
            match request {
                Request::Chats(args) => {
                    if args.chat.is_none() {
                        self.charge(label, "dialogs", None)?;
                    }
                    dialogs::chats(self, ac, args, replayed).await
                }
                Request::People(args) => {
                    self.charge(label, "default", None)?;
                    dialogs::people(self, ac, args).await
                }
                Request::Search(args) => {
                    let category = match args.scope {
                        Some(Scope::PublicPosts | Scope::PublicChats) => "public_search",
                        _ => "search",
                    };
                    self.charge(label, category, None)?;
                    dialogs::search(self, ac, args, replayed).await
                }
                Request::Messages(args) => {
                    history::run(self, ac, args, &mut history::Offset::default()).await
                }
                Request::Draft(args) => compose::draft(self, ac, args).await,
                Request::Send(args) => compose::send(self, ac, args).await,
                Request::Forward(args) => actions::forward(self, ac, args).await,
                Request::MessageAction(args) => actions::message_action(self, ac, args).await,
                Request::Triage(args) => actions::triage(self, ac, args).await,
                _ => unreachable!("handled before account selection"),
            }
            .inspect_err(|error| self.rpc_error(ac, error))?
        };
        output.meta["account"] = json!(label);
        Ok(output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn batch_can_merge_local_aliases_without_a_session() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let config = Config::from_profile_str(
            "TELEGRAM_SESSION_NAME_A=first\nTELEGRAM_SESSION_NAME_B=second",
            &dir.path().join("test.env"),
        )?;
        let app = App::start(config, true).await?;
        app.mirror.set_alias("a", 123, Some("One"))?;
        app.mirror.set_alias("b", 123, Some("Two"))?;
        let steps = json!([
            {"id":"source","tool":"sql","args":{"sql":"select 'all'"}},
            {"id":"names","tool":"people","args":{"action":"aliases","account":"$source.rows[0][0]"}}
        ]);
        let out = app.call("batch", json!({"steps":steps})).await?;
        let aliases = &out.data["results"]["names"]["aliases"];
        assert_eq!(aliases[0]["account"], "a");
        assert_eq!(aliases[1]["account"], "b");
        assert_eq!(out.meta["steps_completed"], 2);
        assert!(out.meta["elapsed_ms"].is_number());
        assert_eq!(app.limits.snapshot(), json!({}));
        Ok(())
    }

    #[tokio::test]
    async fn exposure_and_strict_arguments_precede_account_access() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let cfg = Config::from_values(Default::default(), &dir.path().join("test.env"))?;
        let app = App::start(cfg, true).await?;
        let disabled = Request::parse("send", json!({"chat":123,"text":"test"}))?;
        let err = app.execute(disabled).await.err().unwrap();
        assert_eq!(failure(&err)["error"]["code"], "TOOL_DISABLED");
        for (tool, args, code) in [
            ("send", json!({"bogus":"invalid"}), "TOOL_DISABLED"),
            (
                "messages",
                json!({"chats":[{"chat":123, "id":123}]}),
                "INVALID_ARGUMENT",
            ),
            (
                "messages",
                json!({"chats":[{"chat":123, "extra":true}]}),
                "INVALID_ARGUMENT",
            ),
            (
                "messages",
                json!({"chat":123, "reverse":1}),
                "INVALID_ARGUMENT",
            ),
            (
                "search",
                json!({"query":"x", "scope":{"my_chats":null}}),
                "INVALID_ARGUMENT",
            ),
            (
                "search",
                json!({"query":"x", "scope":"public_chats", "account":"all"}),
                "INVALID_ARGUMENT",
            ),
            (
                "chats",
                json!({"chat":123, "account":"all"}),
                "INVALID_ARGUMENT",
            ),
            (
                "people",
                json!({"action":"aliases", "account":"unknown"}),
                "UNKNOWN_ACCOUNT",
            ),
        ] {
            let error = app.call(tool, args).await.err().unwrap();
            assert_eq!(failure(&error)["error"]["code"], code, "{tool}");
        }
        assert_eq!(app.limits.snapshot(), json!({}));
        Ok(())
    }
}
