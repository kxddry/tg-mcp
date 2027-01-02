use crate::{Config, Output};
use anyhow::{Context, Result, bail, ensure};
use rusqlite::{
    Connection, OpenFlags, OptionalExtension, params, params_from_iter, types::Value as Sql,
};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque, btree_map::Entry},
    fs,
    path::{Path, PathBuf},
    sync::{Arc, LazyLock, Mutex, MutexGuard},
    time::Instant,
};

mod changes;
pub(crate) use changes::Change;
mod sql;
#[cfg(test)]
mod tests;

#[derive(Clone)]
pub struct Mirror {
    file: PathBuf,
    writer: Arc<Mutex<Connection>>,
    edits: Arc<Mutex<VecDeque<Edit>>>,
}

#[derive(Clone, Copy, Default)]
pub(crate) struct TranscriptScope {
    pub topic_id: Option<i32>,
    pub incoming_only: bool,
}

struct Edit {
    at: Instant,
    account: String,
    change: Change,
}

pub(crate) const RECENT_EDITS: usize = 4096;

// Keep raw recording identifiers out of the retry metadata in sync_state.
pub(crate) fn speech_key(label: &str, chat: i64, id: i32, source: i64) -> String {
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(format!("{label}:{chat}:{id}:{source}"));
    format!("speech:v1:{digest:x}")
}

const SCHEMA: &str = include_str!("mirror/schema.sql");
const COVERAGE: &str = "UPDATE chats AS c SET
 (synced_messages_count,oldest_synced_msg_id,oldest_synced_date_utc)=(
 SELECT count(*),min(msg_id),min(nullif(date_utc,'')) FROM messages m
 WHERE m.account=c.account AND m.chat_id=c.chat_id AND m.is_deleted=0)";
const SEARCH: &str = "text,sender_name,filename,mime_type,reply_quote,poll_json,todo_json,reactions_json,recent_reactions_json,saved_tags_json,action_json,links_json";

pub fn identity(db: &Connection) -> Result<()> {
    let version: i64 = db.pragma_query_value(None, "user_version", |row| row.get(0))?;
    let app_id: i32 = db.pragma_query_value(None, "application_id", |row| row.get(0))?;
    ensure!(
        version == SCHEMA_VERSION && app_id == MIRROR_ID,
        "MIRROR_UNAVAILABLE: incompatible mirror, use a separate data directory"
    );
    let foreign: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table'
         AND name NOT GLOB 'sqlite_*' AND name NOT IN (
          'accounts','chats','topics','messages','contacts','drafts','folders','transcripts','sync_state',
          'messages_fts','messages_fts_data','messages_fts_idx','messages_fts_content','messages_fts_docsize','messages_fts_config',
          'transcripts_fts','transcripts_fts_data','transcripts_fts_idx','transcripts_fts_content','transcripts_fts_docsize','transcripts_fts_config'))",
        [],|r|r.get(0))?;
    ensure!(!foreign, "MIRROR_UNAVAILABLE: incompatible state database");
    Ok(())
}

fn index(db: &Connection, table: &str, fields: &str) -> Result<()> {
    let fts = format!("{table}_fts");
    let qualify = |prefix: &str| {
        fields
            .split(',')
            .map(|s| format!("{prefix}.{s}"))
            .collect::<Vec<_>>()
            .join(",")
    };
    let new = qualify("new");
    let old = qualify("old");
    let insert = format!("INSERT INTO {fts}(rowid,{fields}) VALUES(new.rowid,{new});");
    let delete =
        format!("INSERT INTO {fts}({fts},rowid,{fields}) VALUES('delete',old.rowid,{old});");
    let create = format!(
        r#"CREATE VIRTUAL TABLE {fts} USING fts5({fields},content='{table}',content_rowid='rowid',
          tokenize="unicode61 categories 'L* N* Co So Sk'")"#
    );
    let insert_trigger =
        format!("CREATE TRIGGER {table}_ai AFTER INSERT ON {table} BEGIN {insert} END");
    let delete_trigger =
        format!("CREATE TRIGGER {table}_ad AFTER DELETE ON {table} BEGIN {delete} END");
    let update_trigger = format!(
        "CREATE TRIGGER {table}_au AFTER UPDATE OF {fields} ON {table}
          WHEN ({old}) IS NOT ({new}) BEGIN {delete} {insert} END"
    );
    // Trigger names alone do not prove that the correct fields are indexed.
    // Compare the stored definitions without scanning the message corpus.
    let matched: i64 = db.query_row(
        "SELECT count(*) FROM sqlite_schema WHERE sql IN (?,?,?,?)",
        params![create, insert_trigger, delete_trigger, update_trigger],
        |r| r.get(0),
    )?;
    if matched == 4 {
        return Ok(());
    }
    db.execute_batch(&format!(
        "DROP TRIGGER IF EXISTS {table}_ai;
         DROP TRIGGER IF EXISTS {table}_ad;
         DROP TRIGGER IF EXISTS {table}_au;
         DROP TABLE IF EXISTS {fts};
         {create};
         {insert_trigger};
         {delete_trigger};
         {update_trigger};
         INSERT INTO {fts}({fts}) VALUES('rebuild');"
    ))?;
    Ok(())
}

const SCHEMA_VERSION: i64 = 1;
const MIRROR_ID: i32 = i32::from_be_bytes(*b"TGM1");

fn initialize(db: &mut Connection) -> Result<()> {
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let version: i64 = tx.pragma_query_value(None, "user_version", |row| row.get(0))?;
    let app_id: i32 = tx.pragma_query_value(None, "application_id", |row| row.get(0))?;
    if version == 0 && app_id == 0 {
        let empty: bool =
            tx.query_row("SELECT NOT EXISTS(SELECT 1 FROM sqlite_schema)", [], |r| {
                r.get(0)
            })?;
        ensure!(
            empty,
            "MIRROR_UNAVAILABLE: use an empty data directory for a new profile"
        );
        tx.execute_batch(SCHEMA)?;
        tx.pragma_update(None, "application_id", MIRROR_ID)?;
        tx.pragma_update(None, "user_version", SCHEMA_VERSION)?;
    } else {
        identity(&tx)?;
    }
    // Account-wide deletion updates do not carry the peer for ordinary dialogs.
    tx.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_id ON messages(account,msg_id,chat_id)",
        [],
    )?;
    tx.execute(
        "CREATE INDEX IF NOT EXISTS idx_transcripts_id ON transcripts(account,msg_id,chat_id)",
        [],
    )?;
    index(&tx, "messages", SEARCH)?;
    index(&tx, "transcripts", "text")?;
    tx.commit()?;
    Ok(())
}

fn is_channel(id: i64) -> bool {
    use grammers_client::session::types::{PeerId, PeerKind};
    PeerId::from_bot_api_dialog_id(id).is_some_and(|p| p.kind() == PeerKind::Channel)
}

fn clean(s: &str) -> String {
    s.chars().filter(|c|(!c.is_control()||matches!(c,'\n'|'\t'))&&!matches!(c,'\u{061c}'|'\u{200e}'..='\u{200f}'|'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}')).collect()
}

fn scalar(v: &Value) -> Result<Sql> {
    Ok(match v {
        Value::Null => Sql::Null,
        Value::Bool(b) => Sql::Integer(i64::from(*b)),
        Value::Number(n) if n.is_f64() => Sql::Real(n.as_f64().unwrap()),
        Value::Number(n) => Sql::Integer(
            n.as_i64()
                .context("INVALID_ARGUMENT: integer out of range")?,
        ),
        Value::String(s) => Sql::Text(s.clone()),
        _ => bail!("INVALID_ARGUMENT: expected scalar"),
    })
}

// Ask SQLite to parse the compiled schema once. Neither data keys nor
// identifiers from an existing file can introduce SQL into the upsert.
static COLUMNS: LazyLock<Result<BTreeMap<String, Vec<String>>>> = LazyLock::new(|| {
    let db = Connection::open_in_memory()?;
    db.execute_batch(SCHEMA)?;
    let mut stmt = db.prepare(
        "SELECT s.name, c.name FROM sqlite_schema s JOIN pragma_table_info(s.name) c
         WHERE s.type='table' ORDER BY s.name,c.cid",
    )?;
    let mut columns = BTreeMap::<String, Vec<String>>::new();
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        columns.entry(row.get(0)?).or_default().push(row.get(1)?);
    }
    Ok(columns)
});

pub(crate) fn upsert(
    db: &Connection,
    table: &str,
    keys: &[(&str, Sql)],
    data: &Value,
) -> Result<()> {
    let mut names = keys.iter().map(|(k, _)| *k).collect::<Vec<_>>();
    let mut values = keys.iter().map(|(_, v)| v.clone()).collect::<Vec<_>>();
    let mut updates = vec![];
    let columns = COLUMNS
        .as_ref()
        .map_err(|e| anyhow::anyhow!("MIRROR_ERROR: invalid schema: {e}"))?
        .get(table)
        .context("MIRROR_ERROR: unknown table")?;
    ensure!(
        names
            .iter()
            .all(|key| columns.iter().any(|name| name == key)),
        "MIRROR_ERROR: unknown key"
    );
    for name in columns.iter().map(String::as_str) {
        if names.contains(&name) {
            continue;
        }
        let value = if name == "updated_at" {
            Sql::Text(chrono::Utc::now().to_rfc3339())
        } else if let Some(raw) = name.strip_suffix("_json") {
            if let Some(v) = data.get(raw).filter(|v| !v.is_null()) {
                Sql::Text(v.to_string())
            } else if let Some(v) = data.get(name).and_then(Value::as_str) {
                serde_json::from_str::<Value>(v)?;
                Sql::Text(v.into())
            } else if data.get(raw).is_some() || data.get(name).is_some() {
                Sql::Null
            } else {
                continue;
            }
        } else {
            let Some(v) = data.get(name) else { continue };
            match v {
                Value::String(s) if name == "sender_name" && s.is_empty() => continue,
                Value::Null if name == "sender_username" => continue,
                Value::String(s) => Sql::Text(clean(s)),
                Value::Null
                    if table == "chats"
                        || matches!(
                            name,
                            "out" | "is_deleted" | "is_pinned" | "mentioned" | "media_unread"
                        ) =>
                {
                    continue;
                }
                _ => scalar(v)?,
            }
        };
        names.push(name);
        values.push(value);
        updates.push(if name == "is_deleted" {
            "is_deleted=max(messages.is_deleted,excluded.is_deleted)".to_owned()
        } else {
            format!("{name}=excluded.{name}")
        });
    }
    let action = if updates.is_empty() {
        "NOTHING".into()
    } else {
        format!("UPDATE SET {}", updates.join(","))
    };
    let sql = format!(
        "INSERT INTO {table}({}) VALUES({}) ON CONFLICT DO {action}",
        names.join(","),
        vec!["?"; names.len()].join(",")
    );
    db.prepare_cached(&sql)?.execute(params_from_iter(values))?;
    Ok(())
}

impl Mirror {
    pub(crate) fn bind(
        &self,
        label: &str,
        id: i64,
        username: Option<&str>,
        name: &str,
        premium: bool,
    ) -> Result<()> {
        let changed = self.lock()?.execute(
            "INSERT INTO accounts(account,user_id,username,name,is_premium,updated_at)
             VALUES(?,?,?,?,?,datetime('now'))
             ON CONFLICT(account) DO UPDATE SET username=excluded.username,name=excluded.name,
               is_premium=excluded.is_premium,updated_at=excluded.updated_at
             WHERE accounts.user_id=excluded.user_id",
            params![label, id, username, name, premium],
        )?;
        ensure!(
            changed == 1,
            "IDENTITY_MISMATCH: account label belongs to another Telegram user. Choose a new profile."
        );
        Ok(())
    }

    pub fn open(dir: &Path) -> Result<Self> {
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(dir)?;
        let dir = dir.canonicalize()?;
        let file = dir.join("mirror.sqlite3");
        for suffix in ["", "-wal", "-shm", "-journal"] {
            let item = dir.join(format!("mirror.sqlite3{suffix}"));
            if item.try_exists()? || item.is_symlink() {
                let meta = item.symlink_metadata()?;
                ensure!(
                    meta.is_file(),
                    "MIRROR_UNAVAILABLE: expected private regular file"
                );
                #[cfg(unix)]
                {
                    use std::os::unix::fs::MetadataExt;
                    ensure!(meta.nlink() == 1, "MIRROR_UNAVAILABLE: shared inode");
                }
            }
        }
        let mut options = fs::OpenOptions::new();
        options.create(true).write(true).truncate(false);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let handle = options.open(&file)?;
        let mut db = Connection::open_with_flags(
            &file,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
        )?;
        // Check the application marker before changing permissions or journal mode.
        if handle.metadata()?.len() != 0 {
            identity(&db)?;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            handle.set_permissions(fs::Permissions::from_mode(0o600))?;
            for suffix in ["-wal", "-shm", "-journal"] {
                let sidecar = dir.join(format!("mirror.sqlite3{suffix}"));
                if sidecar.try_exists()? {
                    fs::set_permissions(sidecar, fs::Permissions::from_mode(0o600))?;
                }
            }
        }
        drop(handle);
        db.busy_timeout(std::time::Duration::from_secs(5))?;
        db.query_row("PRAGMA journal_mode=WAL", [], |_| Ok(()))?;
        db.execute_batch("PRAGMA synchronous=NORMAL; PRAGMA trusted_schema=OFF")?;
        initialize(&mut db)?;
        Ok(Self {
            file,
            writer: Arc::new(Mutex::new(db)),
            edits: Default::default(),
        })
    }
    pub(crate) fn lock(&self) -> Result<MutexGuard<'_, Connection>> {
        self.writer
            .lock()
            .map_err(|_| anyhow::anyhow!("MIRROR_UNAVAILABLE: writer failed"))
    }
    pub fn upsert_chat(&self, label: &str, chat: &Value) -> Result<()> {
        self.update(label, |tx, changes| {
            Self::put_chat(tx, label, chat)?;
            if chat.get("in_dialogs").is_some()
                || chat.get("last_msg_id").is_some()
                || chat.get("unread_count").is_some()
            {
                let id = chat["chat_id"]
                    .as_i64()
                    .or(chat["id"].as_i64())
                    .context("INVALID_ARGUMENT: missing chat id")?;
                changes.push(Change::Chat(id));
            }
            Ok(())
        })
    }

    pub(crate) fn put_chat(tx: &Connection, label: &str, chat: &Value) -> Result<()> {
        let id = chat["chat_id"]
            .as_i64()
            .or(chat["id"].as_i64())
            .context("INVALID_ARGUMENT: missing chat id")?;
        let forum = chat["is_forum"].as_bool();
        let forum_changed = if let Some(forum) = forum {
            tx.prepare_cached("SELECT is_forum IS NOT ? FROM chats WHERE account=? AND chat_id=?")?
                .query_row(params![forum, label, id], |r| r.get::<_, bool>(0))
                .optional()?
                .unwrap_or(false)
        } else {
            false
        };
        let mut chat = chat.clone();
        if chat["left"] == true || chat["deactivated"] == true || chat["migrated_to"].is_i64() {
            chat["in_dialogs"] = json!(false);
        }
        if chat["chat_type"] == "bot" {
            chat["is_bot"] = json!(true);
        }
        upsert(
            tx,
            "chats",
            &[("account", Sql::Text(label.into())), ("chat_id", id.into())],
            &chat,
        )?;
        if forum_changed {
            tx.execute("UPDATE messages SET topic_id=CASE WHEN ?3 THEN 1 END WHERE account=?1 AND chat_id=?2 AND (topic_id IS NULL)=?3",params![label,id,forum])?;
            tx.execute(
                "DELETE FROM sync_state WHERE key=?",
                [format!("topics:{label}:{id}")],
            )?;
        }
        if let Some(last) = chat["last_msg_id"].as_i64() {
            tx.execute(
                "UPDATE chats SET history_complete=0 WHERE account=? AND chat_id=?
                        AND coalesce(backfill_msg_id,0)<?",
                params![label, id, last],
            )?;
        }
        Ok(())
    }

    pub fn upsert_messages(&self, label: &str, rows: &[Value]) -> Result<()> {
        let mut db = self.lock()?;
        let tx = db.transaction()?;
        Self::put_messages(&tx, label, rows, &BTreeSet::new(), false)?;
        tx.commit()?;
        Ok(())
    }

    pub fn live_edit(&self, label: &str, chat: i64, id: i32, row: Option<&Value>) -> Result<()> {
        self.update(label, |tx, changes| {
            changes.push(Change::Message(chat, id));
            if let Some(row) = row {
                ensure!(
                    row["chat_id"] == chat && row.get("msg_id").unwrap_or(&row["id"]) == id,
                    "MIRROR_ERROR: edit identity mismatch"
                );
                Self::put_messages(tx, label, std::slice::from_ref(row), &BTreeSet::new(), true)?;
            } else {
                // Invalidate recognition in flight after a move outside allowed topics.
                tx.execute(
                    "UPDATE messages SET topic_id=NULL,media_json=NULL,media_type=NULL WHERE account=? AND chat_id=? AND msg_id=?",
                    params![label,chat,id],
                )?;
                tx.execute(
                    "DELETE FROM transcripts WHERE account=? AND chat_id=? AND msg_id=?",
                    params![label, chat, id],
                )?;
            }
            Ok(())
        })
    }

    pub fn upsert_snapshot(&self, label: &str, rows: &[Value], started: Instant) -> Result<()> {
        self.snapshot_rows(label, rows, started)
    }

    pub(crate) fn snapshot_rows<'a>(
        &self,
        label: &str,
        rows: impl IntoIterator<Item = &'a Value>,
        started: Instant,
    ) -> Result<()> {
        self.snapshot(label, started, |tx, changes| {
            Self::put_messages(tx, label, rows, changes, false)?;
            Ok(())
        })
    }

    // Return false when a page cannot attest to every requested message.
    pub(crate) fn put_messages<'a>(
        tx: &Connection,
        label: &str,
        rows: impl IntoIterator<Item = &'a Value>,
        changed: &BTreeSet<Change>,
        live_edit: bool,
    ) -> Result<bool> {
        let mut accepted = true;
        let mut chats = BTreeMap::new();
        let mut recount = BTreeSet::new();
        for row in rows {
            let id = row["chat_id"]
                .as_i64()
                .context("INVALID_ARGUMENT: missing chat id")?;
            let mid = row["msg_id"]
                .as_i64()
                .or(row["id"].as_i64())
                .context("INVALID_ARGUMENT: missing message id")?;
            let mid = i32::try_from(mid).context("INVALID_ARGUMENT: message id out of range")?;
            if changed.contains(&Change::Message(id, mid))
                || (changed.contains(&Change::UnscopedDelete(mid)) && !is_channel(id))
            {
                accepted = false;
                continue;
            }
            let mut data = row.clone();
            let snapshot = row.get("media").is_some()
                && row.get("date_utc").is_some()
                && row.get("text").is_some();
            if snapshot {
                for key in [
                    "reply_quote",
                    "edit_date_utc",
                    "comments_count",
                    "discussion_chat_id",
                    "saved_peer_id",
                    "anchors",
                    "code",
                    "saved_tags",
                    "recent_reactions",
                ] {
                    if row.get(key).is_none() && row.get(format!("{key}_json")).is_none() {
                        data[key] = Value::Null;
                    }
                }
                for key in ["mentioned", "media_unread"] {
                    if row.get(key).is_none() {
                        data[key] = json!(false);
                    }
                }
            }
            for (field, key) in [
                ("sender_name", "sender"),
                ("is_pinned", "pinned"),
                ("edit_date_utc", "edit_date"),
                ("reply_to_id", "reply_to"),
            ] {
                if row.get(field).is_none() && row.get(key).is_some() {
                    data[field] = row[key].clone();
                }
            }
            // SQL comparisons with NULL are unknown. A snapshot with no visible
            // edit date must not replace a committed, visibly edited message.
            let previous = tx
                .prepare_cached(
                    "SELECT is_deleted OR (julianday(edit_date_utc) IS NOT NULL AND
                   (julianday(edit_date_utc)>julianday(?4) OR (?5 AND julianday(?4) IS NULL))),
                   date_utc FROM messages WHERE account=?1 AND chat_id=?2 AND msg_id=?3",
                )?
                .query_row(
                    params![
                        label,
                        id,
                        mid,
                        data["edit_date_utc"].as_str(),
                        snapshot && !live_edit
                    ],
                    |r| {
                        Ok((
                            r.get::<_, Option<bool>>(0)?.unwrap_or(false),
                            r.get::<_, Option<String>>(1)?,
                        ))
                    },
                )
                .optional()?;
            if previous.as_ref().is_some_and(|(stale, _)| *stale) {
                accepted = false;
                continue;
            }
            let forum = match chats.entry(id) {
                Entry::Occupied(e) => *e.get(),
                Entry::Vacant(e) => {
                    tx.prepare_cached(
                        "INSERT OR IGNORE INTO chats(account,chat_id,is_forum) VALUES(?,?,NULL)",
                    )?
                    .execute(params![label, id])?;
                    *e.insert(
                        tx.prepare_cached(
                            "SELECT is_forum FROM chats WHERE account=? AND chat_id=?",
                        )?
                        .query_row(params![label, id], |r| r.get::<_, Option<bool>>(0))?,
                    )
                }
            };
            if forum == Some(false) {
                data["topic_id"] = Value::Null;
            } else if forum == Some(true) && data["topic_id"].is_null() {
                let old = if snapshot {
                    None
                } else {
                    tx.query_row(
                        "SELECT topic_id FROM messages WHERE account=? AND chat_id=? AND msg_id=?",
                        params![label, id, mid],
                        |r| r.get::<_, Option<i64>>(0),
                    )
                    .optional()?
                    .flatten()
                };
                data["topic_id"] = json!(old.unwrap_or(1));
            }
            let deleted = row["is_deleted"] == true || row["is_deleted"] == 1;
            if deleted {
                tx.execute(
                    "DELETE FROM transcripts WHERE account=? AND chat_id=? AND msg_id=?",
                    params![label, id, mid],
                )?;
            }
            if let Some(media) = row.get("media") {
                for key in ["poll", "todo"] {
                    if row.get(key).is_none() && row.get(format!("{key}_json")).is_none() {
                        data[key] = if media["kind"] == key || media["type"] == key {
                            media.clone()
                        } else {
                            Value::Null
                        };
                    }
                }
                for (field, key) in [
                    ("media_type", "kind"),
                    ("filename", "filename"),
                    ("mime_type", "mime_type"),
                    ("file_size", "file_size"),
                    ("duration", "duration"),
                ] {
                    if row.get(field).is_none() {
                        data[field] = media[key].clone();
                    }
                }
                let source = media["source_id"]
                    .as_i64()
                    .map(|x| x.to_string())
                    .or_else(|| media["source_id"].as_str().map(String::from));
                tx.execute("DELETE FROM transcripts WHERE account=? AND chat_id=? AND msg_id=? AND (source_id IS NOT ? OR source_id IS NULL)",params![label,id,mid,source])?;
            }
            upsert(
                tx,
                "messages",
                &[
                    ("account", Sql::Text(label.into())),
                    ("chat_id", id.into()),
                    ("msg_id", mid.into()),
                ],
                &data,
            )?;
            let date = row["date_utc"].as_str();
            if deleted
                || previous
                    .as_ref()
                    .is_some_and(|(_, old)| row.get("date_utc").is_some() && old.as_deref() != date)
            {
                recount.insert(id);
            } else if previous.is_none() {
                // Avoid a scan of the entire dialog on each incoming message.
                tx.prepare_cached(
                    "UPDATE chats SET synced_messages_count=coalesce(synced_messages_count,0)+1,
                      oldest_synced_msg_id=min(coalesce(oldest_synced_msg_id,?3),?3),
                      oldest_synced_date_utc=CASE WHEN nullif(?4,'') IS NOT NULL AND
                       (oldest_synced_date_utc IS NULL OR oldest_synced_date_utc>?4) THEN ?4 ELSE oldest_synced_date_utc END,
                      history_complete=history_complete AND ?3<=coalesce(backfill_msg_id,0)
                      WHERE account=?1 AND chat_id=?2"
                )?.execute(params![label,id,mid,date])?;
            }
        }
        for id in recount {
            tx.execute(
                &format!("{COVERAGE} WHERE account=? AND chat_id=?"),
                params![label, id],
            )?;
        }
        Ok(accepted)
    }
    pub fn delete(&self, label: &str, chat_id: i64, ids: &[i32]) -> Result<()> {
        self.update(label, |tx, changes| {
            Self::mark_deleted(tx, changes, label, chat_id, ids)
        })
    }

    pub(crate) fn mark_deleted(
        tx: &Connection,
        changes: &mut Vec<Change>,
        label: &str,
        chat_id: i64,
        ids: &[i32],
    ) -> Result<()> {
        if ids.is_empty() {
            return Ok(());
        }
        changes.push(Change::Chat(chat_id));
        tx.execute(
            "DELETE FROM sync_state WHERE key=?",
            [format!("topics:{label}:{chat_id}")],
        )?;
        for id in ids {
            changes.push(Change::Message(chat_id, *id));
            tx.prepare_cached("INSERT INTO messages(account,chat_id,msg_id,is_deleted,date_utc) VALUES(?,?,?,1,strftime('%Y-%m-%dT%H:%M:%SZ','now')) ON CONFLICT DO UPDATE SET is_deleted=1,date_utc=coalesce(nullif(date_utc,''),excluded.date_utc)")?
                .execute(params![label,chat_id,id])?;
            tx.prepare_cached(
                "DELETE FROM transcripts WHERE account=? AND chat_id=? AND msg_id=?",
            )?
            .execute(params![label, chat_id, id])?;
        }
        tx.execute(
            &format!("{COVERAGE} WHERE account=? AND chat_id=?"),
            params![label, chat_id],
        )?;
        tx.execute("UPDATE chats SET history_complete=0 WHERE account=? AND chat_id=? AND synced_messages_count=0",
            params![label,chat_id])?;
        Ok(())
    }
    pub(crate) fn prune(&self, label: &str, days: usize) -> Result<()> {
        let mut db = self.lock()?;
        let tx = db.transaction()?;
        let cutoff = chrono::Utc::now()
            .checked_sub_days(chrono::Days::new(days.max(1) as u64))
            .context("INVALID_ARGUMENT: retention")?
            .format("%Y-%m-%dT%H:%M:%SZ")
            .to_string();
        let affected = tx.prepare("UPDATE chats SET history_complete=0
            WHERE account=?1 AND chat_id IN (SELECT chat_id FROM messages WHERE account=?1 AND date_utc!='' AND date_utc<?2)
            RETURNING chat_id")?
            .query_map(params![label,cutoff], |r|r.get::<_,i64>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        tx.execute("DELETE FROM transcripts WHERE account=?1 AND (
            (chat_id,msg_id) IN (SELECT chat_id,msg_id FROM messages WHERE account=?1 AND date_utc!='' AND date_utc<?2)
            OR (created_at<?2 AND NOT EXISTS(SELECT 1 FROM messages m WHERE m.account=?1
                AND m.chat_id=transcripts.chat_id AND m.msg_id=transcripts.msg_id)))",params![label,cutoff])?;
        tx.execute(
            "DELETE FROM messages WHERE account=? AND date_utc!='' AND date_utc<?",
            params![label, cutoff],
        )?;
        for chat in affected {
            tx.prepare_cached(&format!("{COVERAGE} WHERE account=? AND chat_id=?"))?
                .execute(params![label, chat])?;
        }
        tx.commit()?;
        Ok(())
    }
    pub fn alias(&self, label: &str, name: &str) -> Result<Option<i64>> {
        let db = self.lock()?;
        lookup(&db, label, name)
    }
    pub fn set_alias(&self, label: &str, chat_id: i64, name: Option<&str>) -> Result<()> {
        let mut db = self.lock()?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        if let Some(name) = name {
            let name = clean(name);
            let name = name.trim();
            ensure!(!name.is_empty(), "INVALID_ARGUMENT: empty alias");
            ensure!(
                lookup(&tx, label, name)?.is_none_or(|id| id == chat_id),
                "ALIAS_CONFLICT: alias already assigned"
            );
            tx.execute("INSERT INTO contacts(account,user_id,alias,updated_at) VALUES(?,?,?,?) ON CONFLICT(account,user_id) DO UPDATE SET alias=excluded.alias,updated_at=excluded.updated_at",params![label,chat_id,name,chrono::Utc::now().to_rfc3339()])?;
        } else {
            tx.execute(
                "UPDATE contacts SET alias=NULL,updated_at=? WHERE account=? AND user_id=?",
                params![chrono::Utc::now().to_rfc3339(), label, chat_id],
            )?;
        }
        tx.commit()?;
        Ok(())
    }
    pub fn aliases(&self, label: &str) -> Result<Value> {
        let db = self.lock()?;
        let mut stmt=db.prepare("SELECT account,user_id,alias,username,first_name,last_name,phone,is_bot,last_interaction_at,updated_at FROM contacts WHERE account=? AND alias!='' ORDER BY lower(alias),user_id")?;
        let rows = stmt
            .query_map([label], sql::object)?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(Value::Array(rows))
    }
    pub fn transcript(
        &self,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
    ) -> Result<Option<Value>> {
        Self::read_transcript(&*self.lock()?, label, chat_id, msg_id, source_id)
    }

    pub(crate) fn read_transcript(
        db: &Connection,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
    ) -> Result<Option<Value>> {
        let mut entry=db.query_row(
            "SELECT text,model,origin,telegram_text,segments_json,created_at,source_id
             FROM transcripts WHERE account=? AND chat_id=? AND msg_id=? AND source_id=? AND trim(text)!=''",
            params![label,chat_id,msg_id,source_id.to_string()],sql::object
        ).optional()?;
        if let Some(v) = entry.as_mut() {
            if let Some(s) = v
                .as_object_mut()
                .unwrap()
                .remove("segments_json")
                .and_then(|s| serde_json::from_str::<Value>(s.as_str()?).ok())
                .filter(|s| s.is_array())
            {
                v["segments"] = s;
            }
            v["source_id"] = json!(source_id);
        }
        Ok(entry)
    }
    pub fn save_transcript(
        &self,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
        v: &Value,
    ) -> Result<()> {
        self.save_recording(label, chat_id, msg_id, source_id, Instant::now(), v)
    }

    pub(crate) fn save_recording(
        &self,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
        observed: Instant,
        v: &Value,
    ) -> Result<()> {
        self.update(label, |tx, changes| {
            self.check_recording(tx, label, chat_id, msg_id, source_id, observed)?;
            changes.push(Change::Transcript(chat_id, msg_id, source_id, observed));
            Self::store_transcript(tx, label, chat_id, msg_id, source_id, v)
        })
    }

    pub(crate) fn save_auto_transcript(
        &self,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
        scope: TranscriptScope,
        v: &Value,
    ) -> Result<()> {
        self.update(label, |tx, _| {
            Self::current_source(tx, label, chat_id, msg_id, source_id, Some(scope))?;
            Self::store_transcript(tx, label, chat_id, msg_id, source_id, v)
        })
    }

    pub(crate) fn check_recording(
        &self,
        db: &Connection,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
        observed: Instant,
    ) -> Result<()> {
        if Self::current_source(db, label, chat_id, msg_id, source_id, None)? {
            return Ok(());
        }
        // Stories and first reads can lack a message row. A newer document
        // shares this SQLite slot, even though its upload runs independently.
        let stale = self
            .changes_since(label, observed)?
            .into_iter()
            .any(|change| match change {
                Change::Message(chat, id) => chat == chat_id && id == msg_id,
                Change::UnscopedDelete(id) => id == msg_id && !is_channel(chat_id),
                Change::Transcript(chat, id, source, at) => {
                    chat == chat_id && id == msg_id && source != source_id && at >= observed
                }
                _ => false,
            });
        ensure!(!stale, "STALE_RECORDING: recording changed");
        Ok(())
    }

    fn current_source(
        db: &Connection,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
        automatic: Option<TranscriptScope>,
    ) -> Result<bool> {
        let scope = automatic.unwrap_or_default();
        let current = db.query_row(
            "SELECT is_deleted=0 AND CAST(json_extract(media_json,'$.source_id') AS TEXT) IS ?4
             AND (NOT ?5 OR (topic_id IS ?6 AND (NOT ?7 OR out=0)
                  AND coalesce(json_extract(media_json,'$.kind'),json_extract(media_json,'$.type'),'') IN ('voice','video_note')
                  AND coalesce(json_extract(media_json,'$.ttl_seconds'),0)=0
                  AND coalesce(json_extract(media_json,'$.ttl_period'),0)=0))
             FROM messages WHERE account=?1 AND chat_id=?2 AND msg_id=?3",
            params![label, chat_id, msg_id, source_id.to_string(), automatic.is_some(), scope.topic_id, scope.incoming_only],
            |r| r.get::<_, bool>(0),
        ).optional()?;
        ensure!(
            current.unwrap_or(automatic.is_none()),
            "STALE_RECORDING: recording changed"
        );
        Ok(current.is_some())
    }

    fn store_transcript(
        tx: &Connection,
        label: &str,
        chat_id: i64,
        msg_id: i32,
        source_id: i64,
        v: &Value,
    ) -> Result<()> {
        let text = clean(v["text"].as_str().unwrap_or_default());
        let text = text.trim();
        ensure!(source_id != 0, "INVALID_MEDIA: missing document identity");
        ensure!(!text.is_empty(), "EMPTY_TRANSCRIPT: empty speech");
        let origin = v["origin"].as_str().unwrap_or("external");
        // A delayed response must not release a newer attempt. Roll this
        // deletion back with the transcript if any later write fails.
        if origin == "external"
            && let Some(attempt) = v["upload_attempt"].as_str()
        {
            tx.execute(
                "DELETE FROM sync_state WHERE key=? AND value=?",
                params![speech_key(label, chat_id, msg_id, source_id), attempt],
            )?;
        }
        ensure!(
            matches!(origin, "external" | "local" | "telegram"),
            "INVALID_ARGUMENT: unknown transcript origin"
        );
        let segments = v["segments"]
            .as_array()
            .filter(|s| !s.is_empty())
            .map(serde_json::to_string)
            .transpose()?;
        ensure!(
            segments.as_ref().is_none_or(|s| s.len() <= 256 * 1024)
                && v["segments"].as_array().is_none_or(|s| s.len() <= 2000),
            "INVALID_ARGUMENT: oversized transcript segments"
        );
        let source = source_id.to_string();
        if origin == "telegram"
            && tx.execute(
                "UPDATE transcripts SET telegram_text=? WHERE account=? AND chat_id=? AND msg_id=?
             AND source_id=? AND origin IN ('external','local')",
                params![text, label, chat_id, msg_id, source],
            )? > 0
        {
            return Ok(());
        }
        tx.execute("INSERT INTO transcripts(account,chat_id,msg_id,source_id,model,origin,text,segments_json,created_at,telegram_text)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account,chat_id,msg_id) DO UPDATE SET
        telegram_text=coalesce(excluded.telegram_text,
            CASE WHEN excluded.origin IN ('external','local') AND excluded.source_id=transcripts.source_id
            THEN CASE WHEN transcripts.origin='telegram' THEN transcripts.text ELSE transcripts.telegram_text END END),
        source_id=excluded.source_id,model=excluded.model,origin=excluded.origin,text=excluded.text,segments_json=excluded.segments_json,created_at=excluded.created_at",
        params![label,chat_id,msg_id,source,v["model"].as_str(),origin,text,segments,chrono::Utc::now().to_rfc3339(),v["telegram_text"].as_str().map(clean)])?;
        Ok(())
    }
    pub(crate) fn brief_schema(&self) -> Result<Value> {
        let mut info = self.schema()?;
        let db = self.lock()?;
        let mut stmt = db.prepare("SELECT name FROM pragma_table_info(?) ORDER BY cid")?;
        let mut columns = json!({});
        for table in info["tables"].as_array().unwrap() {
            let name = table["name"].as_str().context("missing table name")?;
            let names = stmt
                .query_map([name], |r| r.get::<_, String>(0))?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            columns[name] = json!(names);
        }
        info["tables"] = columns;
        Ok(info)
    }

    pub fn schema(&self) -> Result<Value> {
        let db = self.lock()?;
        let mut stmt=db.prepare("SELECT name,sql FROM sqlite_schema WHERE type='table' AND name NOT GLOB '*_fts_*' AND name NOT GLOB 'sqlite_*' ORDER BY name")?;
        let tables = stmt
            .query_map([], sql::object)?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(json!({"tables":tables,
            "identity":{
                "chats":["account","chat_id"],"messages":["account","chat_id","msg_id"],"topics":["account","chat_id","topic_id"],
                "saved":"is_saved_messages identifies self. saved_peer_id and saved_tags_json describe subdialogs and tags.",
                "forums":"topic_id is NULL outside forums. General is 1. drafts.topic_id=0 is unscoped."
            },
            "coverage":{
                "in_dialogs":"Current membership in the main or archived dialog list.",
                "synced_messages_count":"Retained nondeleted rows, including service messages.",
                "history_complete":"1 requires verified history without gaps or retention loss. Check oldest_synced_date_utc.",
                "forum_counters":"Check sync_state for topics:<account>:<chat_id> with value 1 within the past ten minutes.",
                "backfill":"backfill_msg_id tracks the newest verified history position. backfill_before_id marks pending older work."
            },
            "metadata":{
                "files":["filename","mime_type","file_size","duration","media_json"],
                "messages":["action_json","poll_json","todo_json","reply_quote","anchors_json","code_json","links_json"],
                "feedback":["reactions_json","recent_reactions_json","comments_count","discussion_chat_id"],
                "transcripts":"Join by account, chat_id and msg_id. Story IDs are negative. source_id identifies the document. origin identifies the indexed text. telegram_text stores an alternate. segments_json stores provider timings."
            },
            "fts_columns":SEARCH.split(',').collect::<Vec<_>>(),
            "fts_join":"Join messages_fts.rowid=messages.rowid or transcripts_fts.rowid=transcripts.rowid. Filter messages.is_deleted=0.",
            "fts_hint":"Double-quote terms containing -, @, :, / or + in FTS5 MATCH."}))
    }
    pub fn inbox(&self) -> Result<Value> {
        let db = self.lock()?;
        let mut stmt=db.prepare("SELECT account,chat_id,chat_type AS type,title,username,is_muted,is_pinned,unread_count,unread_mark,unread_mentions_count,last_msg_id,last_msg_at FROM chats
        WHERE in_dialogs=1 AND coalesce(is_archived,0)=0 AND (unread_mark=1 OR (unread_count>0 AND (is_forum=0 OR EXISTS(
        SELECT 1 FROM sync_state WHERE key='topics:'||chats.account||':'||chats.chat_id AND datetime(updated_at)>=datetime('now','-10 minutes') AND value='1'))))
        ORDER BY last_msg_at DESC,chat_id LIMIT 101")?;
        let mut chats = Vec::new();
        let mut bytes = 64;
        let mut truncated = false;
        for row in stmt.query_map([], sql::object)? {
            let mut item = row?;
            for key in ["is_muted", "is_pinned", "unread_mark"] {
                item[key] = json!(item[key] == 1);
            }
            bytes += serde_json::to_vec(&item)?.len() + 1;
            if chats.len() == 100 || bytes > 65536 {
                truncated = true;
                break;
            }
            chats.push(item);
        }
        Ok(json!({"chats":chats,"count":chats.len(),"truncated":truncated}))
    }
}

fn lookup(db: &Connection, label: &str, name: &str) -> Result<Option<i64>> {
    let fold = |s: &str| clean(s).trim().to_uppercase().to_lowercase();
    let key = fold(name);
    let mut stmt =
        db.prepare("SELECT user_id,alias FROM contacts WHERE account=? AND alias!=''")?;
    let mut rows = stmt.query([label])?;
    while let Some(row) = rows.next()? {
        if fold(&row.get::<_, String>(1)?) == key {
            return Ok(Some(row.get(0)?));
        }
    }
    Ok(None)
}
