use crate::{
    App, Output,
    catalog::{
        ChatInfo, Chats, Draft, DraftAction, History, Messages, People, Person, Request, Scope,
        Search,
    },
    failure,
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashSet, VecDeque},
    sync::Mutex,
    time::{Duration, Instant},
};
use uuid::Uuid;

const PAGE_TTL: Duration = Duration::from_secs(15 * 60);
const MAX_PAGES: usize = 512;
const INVALID_CURSOR: &str =
    "INVALID_CURSOR: expired or mismatched cursor, start over without cursor";

type Positions = BTreeMap<String, Position>;

enum Continuation {
    Accounts {
        scope: Box<Request>,
        positions: Positions,
    },
    Media {
        scope: Value,
        position: Value,
    },
}

struct Page {
    created: Instant,
    token: String,
    continuation: Continuation,
}

#[derive(Default)]
pub(super) struct Pages(Mutex<VecDeque<Page>>);

impl Pages {
    fn load<T>(&self, token: &str, read: impl FnOnce(&Continuation) -> Option<T>) -> Result<T> {
        self.0
            .lock()
            .unwrap()
            .iter()
            .find(|p| p.token == token && p.created.elapsed() < PAGE_TTL)
            .and_then(|p| read(&p.continuation))
            .context(INVALID_CURSOR)
    }

    fn save(&self, continuation: Continuation) -> String {
        let token = Uuid::new_v4().simple().to_string();
        let mut pages = self.0.lock().unwrap();
        while pages.len() >= MAX_PAGES
            || pages
                .front()
                .is_some_and(|p| p.created.elapsed() >= PAGE_TTL)
        {
            pages.pop_front();
        }
        pages.push_back(Page {
            created: Instant::now(),
            token: token.clone(),
            continuation,
        });
        token
    }
}

#[derive(Clone, Copy)]
enum Query<'a> {
    Chats(&'a Chats),
    Search(&'a Search),
    Messages(&'a Messages),
    Aliases(&'a People),
    Drafts(&'a Draft),
}

impl<'a> Query<'a> {
    fn new(request: &'a Request) -> Result<Self> {
        Ok(match request {
            Request::Chats(a) if a.chat.is_none() => Self::Chats(a),
            Request::Search(a) if matches!(a.scope, None | Some(Scope::MyChats)) => Self::Search(a),
            Request::Messages(a) if a.mergeable() => Self::Messages(a),
            Request::People(a) if a.action == Some(Person::Aliases) => {
                ensure!(
                    a.cursor.is_none(),
                    "INVALID_CURSOR: this operation does not accept a cursor"
                );
                Self::Aliases(a)
            }
            Request::Draft(a) if matches!(a.action, None | Some(DraftAction::List)) => {
                Self::Drafts(a)
            }
            _ => bail!("INVALID_ARGUMENT: choose a single account for this operation"),
        })
    }

    fn list(self) -> (&'static str, usize) {
        match self {
            Self::Chats(a) => ("chats", a.limit()),
            Self::Search(a) => ("results", a.limit()),
            Self::Messages(a) => ("messages", a.limit()),
            Self::Aliases(a) => ("aliases", a.limit()),
            Self::Drafts(_) => ("drafts", usize::MAX),
        }
    }

    fn replay(self) -> bool {
        matches!(self, Self::Chats(_) | Self::Search(_))
    }

    fn history_scan(self) -> bool {
        matches!(self, Self::Messages(a) if a.merged_scan())
    }

    fn for_account(self, label: &str, cursor: Option<String>) -> Request {
        let account = Some(label.to_owned());
        match self {
            Self::Chats(a) => Request::Chats(Chats {
                account,
                cursor,
                ..a.clone()
            }),
            Self::Search(a) => Request::Search(Search {
                account,
                cursor,
                ..a.clone()
            }),
            Self::Messages(a) => Request::Messages(Messages {
                account,
                cursor: None,
                // The merged continuation describes the read, not its presentation.
                skip_transcripts: label != "all" && a.skip_transcripts,
                // Even if unread state has no read marker, fetch the same end
                // of every account's history before applying the merged limit.
                reverse: if a.unread_only == Some(true) {
                    Some(a.merged_ascending())
                } else {
                    a.reverse
                },
                ..a.clone()
            }),
            Self::Aliases(a) => Request::People(People {
                account,
                ..a.clone()
            }),
            Self::Drafts(a) => Request::Draft(Draft {
                account,
                ..a.clone()
            }),
        }
    }
}

impl Messages {
    fn mergeable(&self) -> bool {
        matches!(self.kind, None | Some(History::Normal))
            && self.chat.is_some()
            && self.chats.is_none()
            && self.after_map.is_none()
            && self.comments_of.is_none()
            && self.saved_peer.is_none()
            && self.saved_tag.is_none()
    }

    pub(super) fn merged_scan(&self) -> bool {
        self.mergeable()
            && self.ids.is_none()
            && self.around_id.is_none()
            && self.unread_only != Some(true)
    }

    fn merged_ascending(&self) -> bool {
        self.around_id.is_some()
            || self.ascending(
                self.after_id
                    .or((self.unread_only == Some(true)).then_some(0)),
            )
    }
}

impl App {
    pub(crate) fn load_media_position(&self, scope: &Value, token: &str) -> Result<Value> {
        self.pages.load(token, |entry| match entry {
            Continuation::Media {
                scope: saved,
                position,
            } if saved == scope => Some(position.clone()),
            _ => None,
        })
    }

    pub(crate) fn save_media_position(&self, scope: Value, position: Value) -> String {
        self.pages.save(Continuation::Media { scope, position })
    }

    pub(super) async fn all(&self, request: &Request) -> Result<Output> {
        let query = Query::new(request)?;
        let token = match query {
            Query::Chats(a) => a.cursor.as_deref(),
            Query::Search(a) => a.cursor.as_deref(),
            Query::Messages(a) => a.cursor.as_deref(),
            _ => None,
        };
        let mut positions = if let Some(token) = token {
            let expected = query.for_account("all", None);
            self.pages.load(token, |entry| match entry {
                Continuation::Accounts { scope, positions } if **scope == expected => {
                    Some(positions.clone())
                }
                _ => None,
            })?
        } else {
            self.config
                .labels
                .iter()
                .cloned()
                .map(|label| (label, Position::default()))
                .collect()
        };
        let started = Instant::now();
        let responses =
            futures::future::join_all(positions.iter_mut().map(|(label, start)| async move {
                if let Query::Messages(args) = query
                    && args.merged_scan()
                {
                    // Keep the original account handle until the merge has
                    // selected the rows to cache and enrich. Never cache it.
                    let account = self.account(label)?;
                    let out = crate::history::run(self, &account, args, &mut start.history)
                        .await
                        .inspect_err(|e| self.rpc_error(&account, e))?;
                    return Ok((out, Some(account)));
                }
                let request = query.for_account(label, start.cursor.clone());
                self.one(&request, label, start.replayed())
                    .await
                    .map(|out| (out, None))
            }))
            .await;
        let mut merged = Merge::default();
        let mut sources = BTreeMap::new();
        for ((label, start), response) in positions.into_iter().zip(responses) {
            match response {
                Ok((out, source)) => {
                    merged.add(query, &label, start, out)?;
                    if let Some(account) = source {
                        sources.insert(label, account);
                    }
                }
                Err(error)
                    if query.history_scan()
                        && failure(&error)["error"]["code"] == "INVALID_CURSOR" =>
                {
                    return Err(error);
                }
                Err(error) => merged.failed(label, start, error),
            }
        }
        let (mut output, next) = merged.finish(query)?;
        if let Query::Messages(args) = query
            && args.merged_scan()
        {
            crate::history::finish_merged(self, args, &sources, started, &mut output).await?;
        }
        if (query.replay() || query.history_scan()) && !next.is_empty() {
            let token = self.pages.save(Continuation::Accounts {
                scope: Box::new(query.for_account("all", None)),
                positions: next,
            });
            output.meta["next_cursor"] = json!(token);
        }
        Ok(output)
    }
}

// Refill every source before merging, within the handler's native scan budget.
// The replay count comes only from the server's scoped continuation.
pub(crate) fn page_size(limit: usize, replayed: usize) -> usize {
    limit + replayed
}

type Hit = (Option<i64>, i64);

fn identity(row: &Value) -> Result<Hit> {
    Ok((
        row["chat_id"].as_i64(),
        row["id"]
            .as_i64()
            .context("INVALID_RESPONSE: missing result ID")?,
    ))
}

#[derive(Clone, Default)]
struct Position {
    history: crate::history::Offset,
    cursor: Option<String>,
    // A pin can be older than every regular dialog. Keep at most one page of
    // pending IDs plus a digest verifying the whole replayed prefix.
    pending: HashSet<Hit>,
    prefix: Option<(usize, [u8; 32])>,
    checkpoint: Option<(usize, String)>,
}

impl Position {
    fn replayed(&self) -> usize {
        self.prefix.map_or(0, |(len, _)| len - self.pending.len())
    }

    fn digest(ids: &[Hit]) -> Result<[u8; 32]> {
        Ok(Sha256::digest(serde_json::to_vec(ids)?).into())
    }

    fn validate(&self, ids: &[Hit]) -> Result<()> {
        const CHANGED: &str = "INVALID_CURSOR: account page changed, restart without cursor";
        if let Some((len, digest)) = self.prefix {
            ensure!(
                Self::digest(ids.get(..len).context(CHANGED)?)? == digest,
                CHANGED
            );
        }
        ensure!(
            ids.iter().collect::<HashSet<_>>().len() == ids.len(),
            CHANGED
        );
        Ok(())
    }

    fn advance(&mut self, mut ids: &[Hit], next: Option<String>) -> Result<()> {
        // Once the first source page has been emitted, resume from its native
        // cursor even if part of the refill still awaits the next merge.
        if let Some((len, cursor)) = &self.checkpoint
            && ids[..*len].iter().all(|id| !self.pending.contains(id))
        {
            self.cursor = Some(cursor.clone());
            ids = &ids[*len..];
            self.checkpoint = None;
        }
        if ids.len() == self.pending.len() {
            self.pending.clear();
            self.prefix = None;
        } else {
            self.prefix = Some((ids.len(), Self::digest(ids)?));
            if self.checkpoint.is_none() {
                self.checkpoint = next.map(|cursor| (ids.len(), cursor));
            }
        }
        Ok(())
    }
}

struct HistoryPage {
    start: Position,
    remaining: usize,
    next: Option<i32>,
}

// A single exclusive ID can only represent a prefix of one ordered source.
// Sorting a reordered page before cutting it could silently skip a higher ID.
fn check_history_order(start: &Position, items: &[Value], ascending: bool) -> Result<()> {
    let mut prior = start
        .history
        .last_date
        .as_deref()
        .zip(start.history.bound.map(i64::from));
    for row in items {
        let (date, id) = order(row);
        if let Some((prev_date, prev_id)) = prior {
            ensure!(
                if ascending {
                    date >= prev_date && id > prev_id
                } else {
                    date <= prev_date && id < prev_id
                },
                "INVALID_RESPONSE: history order changed, read each account separately"
            );
        }
        prior = Some((date, id));
    }
    Ok(())
}

#[derive(Default)]
struct Merge {
    rows: Vec<Value>,
    labels: Vec<String>,
    folders: Vec<Value>,
    unverified: Vec<Value>,
    errors: BTreeMap<String, Value>,
    retries: BTreeMap<String, u64>,
    first_error: Option<anyhow::Error>,
    scanned: u64,
    truncated: bool,
    next: Positions,
    replay: BTreeMap<String, (Position, Vec<Hit>)>,
    history: BTreeMap<String, HistoryPage>,
}

fn order(row: &Value) -> (&str, i64) {
    (
        row["date_utc"]
            .as_str()
            .or_else(|| row["last_msg_at"].as_str())
            .unwrap_or_default(),
        row["last_msg_id"]
            .as_i64()
            .or_else(|| row["id"].as_i64())
            .unwrap_or_default(),
    )
}

impl Merge {
    fn add(
        &mut self,
        query: Query<'_>,
        label: &str,
        mut start: Position,
        mut out: Output,
    ) -> Result<()> {
        let items = out.data[query.list().0]
            .as_array_mut()
            .context("INVALID_RESPONSE: missing account results")?;
        let count = items.len();
        if let Query::Messages(a) = query
            && a.merged_scan()
        {
            check_history_order(&start, items, a.merged_ascending())?;
        }
        self.scanned += out.meta["scanned"].as_u64().unwrap_or(count as u64);
        self.truncated |= out.meta["truncated"] == true;
        let mut ids = Vec::new();
        let replay_len = start.prefix.map_or(0, |(len, _)| len);
        for mut row in items.drain(..) {
            if query.replay() {
                let id = identity(&row)?;
                ids.push(id);
                if ids.len() > replay_len {
                    start.pending.insert(id);
                } else if !start.pending.contains(&id) {
                    continue;
                }
            }
            row["account"] = json!(label);
            self.rows.push(row);
        }
        if query.replay() {
            start.validate(&ids)?;
            if let Some(cursor) = out.meta["next_cursor"].as_str() {
                self.next.insert(
                    label.to_owned(),
                    Position {
                        cursor: Some(cursor.to_owned()),
                        ..Position::default()
                    },
                );
            }
            self.replay.insert(label.to_owned(), (start, ids));
        } else if query.history_scan() {
            let next = out.meta["next_after_id"]
                .as_i64()
                .or_else(|| out.meta["next_before_id"].as_i64())
                .map(i32::try_from)
                .transpose()?;
            self.history.insert(
                label.to_owned(),
                HistoryPage {
                    start,
                    remaining: count,
                    next,
                },
            );
        }
        if let Some(folders) = out.data["folders"].as_array_mut() {
            for mut folder in folders.drain(..) {
                folder["account"] = json!(label);
                self.folders.push(folder);
            }
        }
        if let Some(unverified) = out.meta["unverified_forums"].as_array() {
            self.unverified.extend(
                unverified
                    .iter()
                    .map(|row| json!({"account":label,"forum":row})),
            );
        }
        self.labels.push(label.to_owned());
        Ok(())
    }

    fn failed(&mut self, label: String, start: Position, error: anyhow::Error) {
        let detail = failure(&error)["error"].take();
        let retry = detail["retry_after_sec"].as_u64();
        if let Some(delay) = retry {
            self.retries.insert(label.clone(), delay);
        }
        let retry_local = !error.is::<grammers_client::InvocationError>()
            && matches!(
                detail["code"].as_str(),
                Some("ACCOUNT_OFFLINE" | "TIMEOUT" | "DIALOG_STATE_UNAVAILABLE" | "STALE_SNAPSHOT")
            );
        if retry.is_some() || retry_local || crate::runtime::transient(&error) {
            self.next.insert(label.clone(), start);
        }
        self.errors.insert(label, detail);
        // All sources failed: the client sees just one error and retries the
        // whole request, so report the longest required wait in that error.
        if self.first_error.as_ref().is_none_or(|e| {
            let previous = failure(e);
            previous["error"]["code"] == "ACCOUNT_OFFLINE"
                || retry > previous["error"]["retry_after_sec"].as_u64()
        }) {
            self.first_error = Some(error);
        }
        self.truncated = true;
    }

    fn advance_history(&mut self, limit: usize) -> Result<()> {
        // An unfinished source may have an earlier hit than any other tail.
        // Stop as soon as its last known row is emitted, even on a short page.
        let mut returned = 0;
        if !self
            .history
            .values()
            .any(|p| p.remaining == 0 && p.next.is_some())
        {
            for row in self.rows.iter().take(limit) {
                let page = row["account"]
                    .as_str()
                    .and_then(|label| self.history.get_mut(label))
                    .context("INVALID_RESPONSE: missing history source")?;
                page.start.history.bound = Some(identity(row)?.1.try_into()?);
                page.start.history.last_date = Some(order(row).0.to_owned());
                page.remaining -= 1;
                returned += 1;
                if page.remaining == 0 && page.next.is_some() {
                    break;
                }
            }
        }
        self.rows.truncate(returned);
        for (label, mut page) in std::mem::take(&mut self.history) {
            if page.remaining == 0 {
                let Some(next) = page.next else { continue };
                // Includes empty scans that exhausted the local filter budget.
                page.start.history.bound = Some(next);
            }
            self.next.insert(label, page.start);
        }
        Ok(())
    }

    fn finish(mut self, query: Query<'_>) -> Result<(Output, Positions)> {
        if self.labels.is_empty() {
            return Err(self
                .first_error
                .context("ACCOUNT_UNAVAILABLE: no accounts configured")?);
        }
        let (key, limit) = query.list();
        let mut meta = json!({"account":"all","scanned":self.scanned});
        let ascending = match query {
            Query::Messages(a) => {
                let ascending = a.merged_ascending();
                meta["order"] = json!(if ascending { "asc" } else { "desc" });
                Some(ascending)
            }
            Query::Chats(_) | Query::Search(_) => Some(false),
            Query::Aliases(_) | Query::Drafts(_) => None,
        };
        if let Some(ascending) = ascending {
            // Stable ties retain the ascending account labels from Positions.
            self.rows.sort_by(|a, b| {
                if ascending {
                    order(a).cmp(&order(b))
                } else {
                    order(b).cmp(&order(a))
                }
            });
        }
        if query.history_scan() {
            self.advance_history(limit)?;
        } else if self.rows.len() > limit {
            self.truncated = true;
            self.rows.truncate(limit);
            for row in &self.rows {
                if let Some((start, _)) = row["account"]
                    .as_str()
                    .and_then(|label| self.replay.get_mut(label))
                {
                    start.pending.remove(&identity(row)?);
                }
            }
            for (label, (mut start, ids)) in self.replay {
                if !start.pending.is_empty() {
                    let end = self.next.remove(&label).and_then(|p| p.cursor);
                    start.advance(&ids, end)?;
                    self.next.insert(label, start);
                }
            }
        }
        meta["returned"] = json!(self.rows.len());
        meta["truncated"] = json!(self.truncated || !self.next.is_empty());
        if !self.errors.is_empty() {
            meta["account_errors"] = json!(self.errors);
        }
        if !self.retries.is_empty() {
            meta["retry_after_sec"] = json!(self.retries.values().max());
            meta["account_retry_after_sec"] = json!(self.retries);
        }
        if !self.unverified.is_empty() {
            meta["unverified_forums"] = Value::Array(self.unverified);
        }
        let mut data = json!({"accounts":self.labels});
        if matches!(query, Query::Search(_)) {
            data["scope"] = json!("my_chats");
        }
        if let Query::Chats(a) = query
            && a.includes(ChatInfo::Folders)
        {
            data["folders"] = Value::Array(self.folders);
        }
        data[key] = Value::Array(self.rows);
        Ok((Output::new(data).with_meta(meta), self.next))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Config, catalog::Peer};

    fn page(key: &str, ids: &[i64]) -> Output {
        let rows: Vec<_> = ids
            .iter()
            .map(|id| json!({"id":id,"chat_id":101,"date_utc":"2026-01-01T10:00:00Z"}))
            .collect();
        Output::new(json!({(key):rows}))
    }

    fn search(limit: u32) -> Search {
        Search {
            account: Some("all".into()),
            query: "needle".into(),
            limit: Some(limit),
            ..Search::default()
        }
    }

    // Model a native cursor as an offset into one account's stable source.
    fn walk(sources: [&[i64]; 2], limit: u32) -> Result<Vec<i64>> {
        let search = search(limit);
        let query = Query::Search(&search);
        let limit = search.limit();
        let mut positions = Positions::from([
            ("a".into(), Position::default()),
            ("b".into(), Position::default()),
        ]);
        let total = sources.iter().map(|s| s.len()).sum::<usize>();
        let ordered = sources.iter().all(|s| s.is_sorted_by(|a, b| a >= b));
        let mut received = Vec::new();
        while !positions.is_empty() {
            let mut merged = Merge::default();
            for (label, start) in positions {
                let source = if label == "a" { sources[0] } else { sources[1] };
                let offset = start.cursor.as_deref().unwrap_or("0").parse::<usize>()?;
                let count = page_size(limit, start.replayed());
                assert!(start.pending.len() <= limit);
                if ordered {
                    assert!(count <= 2 * limit);
                }
                let end = (offset + count).min(source.len());
                let mut out = page("results", &source[offset..end]);
                if end < source.len() {
                    out.meta["next_cursor"] = json!(end.to_string());
                }
                merged.add(query, &label, start, out)?;
            }
            let (out, next) = merged.finish(query)?;
            let rows = out.data["results"].as_array().unwrap();
            assert_eq!(rows.len(), limit.min(total - received.len()));
            assert!(!rows.is_empty() || next.is_empty());
            received.extend(rows.iter().map(|row| row["id"].as_i64().unwrap()));
            positions = next;
        }
        Ok(received)
    }

    #[test]
    fn replay_refills_before_merging_across_accounts() -> Result<()> {
        assert_eq!(walk([&[10, 9, 8], &[11, 2]], 2)?, [11, 10, 9, 8, 2]);
        Ok(())
    }

    #[test]
    fn interleaved_pages_advance_both_cursors_without_growing_replay() -> Result<()> {
        let expected = (1..=1000).rev().collect::<Vec<i64>>();
        for stride in [2, 5, 37] {
            let (a, b): (Vec<_>, Vec<_>) =
                expected.iter().copied().partition(|id| id % stride == 0);
            for limit in [1, 2, 5, 7, 100] {
                assert_eq!(
                    walk([&a, &b], limit)?,
                    expected,
                    "stride={stride} limit={limit}"
                );
            }
        }
        Ok(())
    }

    #[test]
    fn older_pins_cannot_be_skipped_by_a_newer_refill() -> Result<()> {
        // The first item in a source need not win the first merge.
        let ids = walk([&[1, 10, 8, 6, 4], &[9, 7, 5, 3, 2]], 2)?;
        assert_eq!(ids, (1..=10).rev().collect::<Vec<_>>());
        Ok(())
    }

    #[test]
    fn merged_history_preserves_the_requested_order_before_truncation() -> Result<()> {
        for (args, ascending) in [
            (json!({"after_id":10}), true),
            (json!({"after_id":0,"before_id":0}), true),
            (json!({"after_id":10,"before_id":15}), false),
            (json!({"unread_only":true}), true),
            (json!({"unread_only":true,"reverse":false}), false),
            (json!({"unread_only":true,"before_id":15}), false),
            (json!({"around_id":12}), true),
            (json!({"after_id":10,"reverse":false}), false),
            (json!({"before_id":15}), false),
        ] {
            let request = Request::Messages(Messages {
                chat: Some(Peer::Id(101)),
                limit: Some(2),
                account: Some("all".into()),
                ..serde_json::from_value(args)?
            });
            let query = Query::new(&request)?;
            let Request::Messages(single) = query.for_account("a", None) else {
                unreachable!()
            };
            assert_eq!(single.account.as_deref(), Some("a"));
            if single.unread_only == Some(true) {
                assert_eq!(single.reverse, Some(ascending));
            }
            let mut merged = Merge::default();
            let (a, b) = if ascending {
                ([12, 14], [11, 13])
            } else {
                ([14, 12], [13, 11])
            };
            merged.add(query, "a", Position::default(), page("messages", &a))?;
            merged.add(query, "b", Position::default(), page("messages", &b))?;
            let (out, next) = merged.finish(query)?;
            let ids: Vec<_> = out.data["messages"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| r["id"].as_i64().unwrap())
                .collect();
            assert_eq!(ids, if ascending { [11, 12] } else { [14, 13] });
            assert_eq!(out.meta["order"], if ascending { "asc" } else { "desc" });
            assert_eq!(out.meta["truncated"], true);
            assert_eq!(next.is_empty(), !query.history_scan());
        }
        Ok(())
    }

    #[test]
    fn replay_does_not_skip_hits_or_advance_an_unread_account() -> Result<()> {
        let search = search(2);
        let query = Query::Search(&search);
        let mut first = Merge::default();
        first.add(query, "a", Position::default(), page("results", &[9, 6]))?;
        first.add(query, "b", Position::default(), page("results", &[10, 7]))?;
        first.failed(
            "c".into(),
            Position::default(),
            anyhow::anyhow!("ACCOUNT_OFFLINE: disconnected"),
        );
        let (out, mut next) = first.finish(query)?;
        assert_eq!(out.data["results"][0]["id"], 10);
        assert_eq!(out.meta["account_errors"]["c"]["code"], "ACCOUNT_OFFLINE");
        assert!(next["c"].cursor.is_none() && next["c"].pending.is_empty());
        let mut second = Merge::default();
        second.add(
            query,
            "a",
            next.remove("a").unwrap(),
            page("results", &[9, 6]),
        )?;
        second.add(
            query,
            "b",
            next.remove("b").unwrap(),
            page("results", &[10, 7]),
        )?;
        let (out, last) = second.finish(query)?;
        assert_eq!(out.data["results"][0]["id"], 7);
        assert_eq!(out.data["results"][1]["id"], 6);
        assert!(last.is_empty());
        Ok(())
    }

    #[test]
    fn revoked_anchor_invalidates_an_opaque_continuation() {
        let search = search(2);
        let mut merged = Merge::default();
        let mut start = Position {
            pending: HashSet::from([(Some(101), 8)]),
            ..Position::default()
        };
        start
            .advance(&[(Some(101), 9), (Some(101), 8)], None)
            .unwrap();
        let result = merged.add(
            Query::Search(&search),
            "a",
            start,
            page("results", &[10, 8]),
        );
        assert!(
            result
                .unwrap_err()
                .to_string()
                .starts_with("INVALID_CURSOR")
        );
    }

    #[test]
    fn only_recoverable_rpc_errors_hold_an_account_open() -> Result<()> {
        let search = search(2);
        let query = Query::Search(&search);
        let mut merge = Merge::default();
        merge.add(query, "a", Position::default(), page("results", &[1]))?;
        for (label, code, name) in [
            ("bad", 400, "PEER_ID_INVALID"),
            ("permanent", 400, "TIMEOUT"),
            ("busy", 500, "INTERNAL"),
            ("blocked", 420, "FLOOD_WAIT"),
        ] {
            let rpc = grammers_client::sender::RpcError {
                code,
                name: name.into(),
                value: None,
                caused_by: None,
            };
            merge.failed(
                label.into(),
                Position::default(),
                grammers_client::InvocationError::Rpc(rpc).into(),
            );
        }
        let (out, next) = merge.finish(query)?;
        assert_eq!(
            next.keys().map(String::as_str).collect::<Vec<_>>(),
            ["blocked", "busy"]
        );
        assert_eq!(out.meta["retry_after_sec"], 60);
        assert_eq!(out.meta["account_retry_after_sec"], json!({"blocked":60}));
        assert_eq!(out.meta["account_errors"]["bad"]["code"], "PEER_ID_INVALID");
        Ok(())
    }

    #[tokio::test]
    async fn continuations_are_scoped_by_operation_and_original_arguments() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let cfg = Config::from_values(Default::default(), &dir.path().join("test.env"))?;
        let app = App::start(cfg, true).await?;
        let token = app.pages.save(Continuation::Accounts {
            scope: Box::new(Request::Search(search(2))),
            positions: Positions::from([("default".into(), Position::default())]),
        });
        assert!(app.load_media_position(&json!({}), &token).is_err());
        for (tool, args, expected) in [
            (
                "search",
                json!({"account":"all","cursor":token,"query":"needle","limit":2}),
                "ACCOUNT_OFFLINE",
            ),
            (
                "search",
                json!({"account":"all","cursor":token,"query":"needle","limit":3}),
                "INVALID_CURSOR",
            ),
            (
                "search",
                json!({"account":"all","cursor":token,"query":"other","limit":2}),
                "INVALID_CURSOR",
            ),
            (
                "chats",
                json!({"account":"all","cursor":token,"limit":2}),
                "INVALID_CURSOR",
            ),
        ] {
            let error = app.call(tool, args).await.err().unwrap();
            assert_eq!(failure(&error)["error"]["code"], expected);
        }
        let token = app.pages.save(Continuation::Accounts {
            scope: Box::new(Request::parse("chats", json!({"account":"all"}))?),
            positions: Positions::from([("default".into(), Position::default())]),
        });
        let changed = app
            .call(
                "chats",
                json!({"account":"all","cursor":token,"archived":null}),
            )
            .await
            .err()
            .unwrap();
        assert_eq!(failure(&changed)["error"]["code"], "INVALID_CURSOR");
        Ok(())
    }

    #[test]
    fn shared_cursor_cache_expires_and_evicts_oldest_first() {
        let pages = Pages::default();
        let save = || {
            pages.save(Continuation::Media {
                scope: json!(["media:feed", "default", 101]),
                position: json!(["state", 1]),
            })
        };
        let oldest = save();
        let second = save();
        for _ in 2..=MAX_PAGES {
            save();
        }
        assert!(pages.load(&oldest, |_| Some(())).is_err());
        assert!(pages.load(&second, |_| Some(())).is_ok());
        pages.0.lock().unwrap().front_mut().unwrap().created -= PAGE_TTL;
        assert!(pages.load(&second, |_| Some(())).is_err());
    }
}
