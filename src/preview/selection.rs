use super::{MAX_PDF_PAGES, TEXT_LIMIT};
use crate::catalog::Media;
use anyhow::{Context, Result, ensure};
use regex::{Regex, RegexBuilder};
use serde_json::{Value, json};
use std::collections::BTreeSet;

const DEFAULT_EXCERPT: usize = 320;
const MAX_MATCHES: usize = 10;
const MAX_QUERY_CHARS: usize = 256;
pub(super) const SEARCH_LIMIT: usize = 2 * 1024 * 1024;

pub(crate) fn validate_document(a: &Media) -> Result<()> {
    if let Some(size) = a.excerpt_chars {
        ensure!(
            (1..=TEXT_LIMIT).contains(&(size as usize)),
            "INVALID_ARGUMENT: excerpt_chars must be between 1 and {TEXT_LIMIT}"
        );
    }
    if let Some(query) = &a.query {
        let chars = query.chars().count();
        ensure!(
            !query.trim().is_empty()
                && chars <= MAX_QUERY_CHARS
                && a.excerpt_chars.is_none_or(|n| chars <= n as usize),
            "INVALID_ARGUMENT: query must be nonempty and fit both {MAX_QUERY_CHARS} characters and excerpt_chars"
        );
    }
    if let Some(pages) = &a.pages {
        ensure!(
            (1..=MAX_PDF_PAGES).contains(&pages.len()) && !pages.contains(&0),
            "INVALID_ARGUMENT: pages requires 1 to {MAX_PDF_PAGES} positive PDF page numbers"
        );
    }
    Ok(())
}

#[derive(Default)]
pub(crate) struct Selection {
    pub(super) pages: BTreeSet<u32>,
    pub(super) query: Option<Regex>,
    pub(super) chars: Option<usize>,
}

impl Selection {
    pub(crate) fn new(args: &Media) -> Result<Self> {
        let query = args
            .query
            .as_ref()
            .map(|q| {
                RegexBuilder::new(&regex::escape(q))
                    .case_insensitive(true)
                    .build()
                    .context("INVALID_ARGUMENT: invalid document query")
            })
            .transpose()?;
        Ok(Self {
            pages: args.pages.iter().flatten().copied().collect(),
            query,
            chars: args.excerpt_chars.map(|n| n as usize),
        })
    }

    pub(super) fn scan_limit(&self) -> usize {
        if self.query.is_some() {
            SEARCH_LIMIT
        } else {
            TEXT_LIMIT
        }
    }

    pub(super) fn finish(&self, mut result: Value) -> Value {
        if let Some(query) = &self.query {
            let mut found = Matches::default();
            found.push(
                result["text"].as_str().unwrap_or_default(),
                None,
                query,
                self.chars,
            );
            result.as_object_mut().unwrap().remove("text");
            found.apply(&mut result);
        } else if let Some(limit) = self.chars
            && let Value::String(s) = &mut result["text"]
            && let Some((end, _)) = s.char_indices().nth(limit)
        {
            s.truncate(end);
            result["truncated"] = true.into();
        }
        result
    }
}

#[derive(Default)]
pub(super) struct Matches {
    rows: Vec<Value>,
    bytes: usize,
    pub(super) truncated: bool,
}

impl Matches {
    // Work on sanitized text only. Adjacent hits already visible in a snippet
    // cost no additional rows. Both character and byte bounds include the hit.
    pub(super) fn push(
        &mut self,
        text: &str,
        page: Option<u32>,
        query: &Regex,
        chars: Option<usize>,
    ) {
        let mut covered = 0;
        for hit in query.find_iter(text) {
            if hit.end() <= covered {
                continue;
            }
            let remaining = TEXT_LIMIT - self.bytes;
            if self.rows.len() == MAX_MATCHES || hit.len() > remaining {
                self.truncated = true;
                break;
            }
            let context = chars
                .unwrap_or(DEFAULT_EXCERPT)
                .saturating_sub(hit.as_str().chars().count());
            let requested_left = text[..hit.start()]
                .char_indices()
                .rev()
                .nth(context / 2)
                .map_or(0, |(i, c)| i + c.len_utf8());
            let left = requested_left.max(
                text.ceil_char_boundary(hit.start().saturating_sub((remaining - hit.len()) / 2)),
            );
            let right_chars = context - text[left..hit.start()].chars().count();
            let right = text[hit.end()..]
                .char_indices()
                .nth(right_chars)
                .map_or(text.len(), |(i, _)| hit.end() + i);
            covered = right.min(text.floor_char_boundary(left + remaining));
            self.truncated |= left > requested_left || covered < right;
            let excerpt = &text[left..covered];
            self.bytes += excerpt.len();
            let mut row = json!({"text":excerpt});
            if let Some(n) = page {
                row["page"] = n.into();
            }
            self.rows.push(row);
        }
    }

    pub(super) fn apply(self, result: &mut Value) {
        result["matches"] = Value::Array(self.rows);
        if self.truncated {
            result["truncated"] = true.into();
        }
    }
}
