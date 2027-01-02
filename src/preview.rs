//! Local previews of untrusted attachments. The caller owns the decoder permit.

mod archive;
mod grid;
mod motion;
mod selection;
#[cfg(test)]
pub(crate) mod tests;

use anyhow::{Context, Result, ensure};
pub(crate) use motion::{validate_video, video};
use regex::Regex;
use scraper::{ElementRef, Html};
use selection::{Matches, SEARCH_LIMIT};
pub(crate) use selection::{Selection, validate_document};
use serde_json::{Value, json};
use std::sync::LazyLock;

pub(crate) const INPUT_LIMIT: usize = 25 * 1024 * 1024;
const TEXT_LIMIT: usize = 24 * 1024;
const MAX_HTML_TAGS: usize = 32_768;
const MAX_HTML_DEPTH: usize = 128;
const MAX_PDF_PAGES: usize = 512;
const MAX_PDF_STREAMS: usize = 4096;
const INVALID: &str = "INVALID_DOCUMENT: Invalid or unsafe document.";

fn check_size(bytes: &[u8]) -> Result<()> {
    ensure!(
        bytes.len() <= INPUT_LIMIT,
        "MEDIA_TOO_LARGE: Preview input exceeds 25 MiB."
    );
    Ok(())
}

struct Excerpt {
    text: String,
    truncated: bool,
    max_bytes: usize,
}

fn visible(c: char) -> bool {
    matches!(c, '\t' | '\n' | '\r')
        || !(c.is_control()
            || matches!(c, '\u{061c}' | '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}'))
}

impl Excerpt {
    fn new(max_bytes: usize) -> Self {
        Self {
            text: String::new(),
            truncated: false,
            max_bytes,
        }
    }

    fn push(&mut self, s: &str) {
        if self.truncated {
            return;
        }
        for ch in s.chars().filter(|&c| visible(c)) {
            if self.text.len() + ch.len_utf8() > self.max_bytes {
                self.truncated = true;
                break;
            }
            self.text.push(ch);
        }
    }

    fn result(self, kind: &str) -> Value {
        json!({"kind": kind, "text": self.text, "truncated": self.truncated})
    }
}

fn is_text(ext: &str, mime: &str) -> bool {
    mime.starts_with("text/")
        || matches!(
            mime,
            "application/json"
                | "application/xml"
                | "application/javascript"
                | "application/x-yaml"
                | "application/yaml"
                | "application/toml"
                | "application/x-sh"
                | "application/sql"
        )
        || matches!(
            ext,
            "txt"
                | "md"
                | "markdown"
                | "mdx"
                | "rst"
                | "jsonl"
                | "json"
                | "csv"
                | "tsv"
                | "py"
                | "js"
                | "ts"
                | "tsx"
                | "jsx"
                | "yaml"
                | "yml"
                | "toml"
                | "xml"
                | "css"
                | "sql"
                | "sh"
                | "log"
                | "ini"
                | "cfg"
                | "env"
                | "rs"
                | "go"
                | "java"
                | "c"
                | "cpp"
                | "h"
        )
        || (ext.is_empty() && matches!(mime, "" | "application/octet-stream"))
}

/// Returns preview fields, including `truncated` for the caller's response metadata.
pub(crate) fn document(
    bytes: &[u8],
    name: &str,
    mime: &str,
    selection: &Selection,
) -> Result<Value> {
    check_size(bytes)?;
    let ext = name
        .rsplit_once('.')
        .map_or("", |(_, e)| e)
        .to_ascii_lowercase();
    let mime = mime
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if ext == "pdf" || mime == "application/pdf" {
        return std::panic::catch_unwind(|| pdf_with_limit(bytes, INPUT_LIMIT, selection))
            .unwrap_or_else(|_| Err(anyhow::anyhow!(INVALID)));
    }
    ensure!(
        selection.pages.is_empty(),
        "INVALID_ARGUMENT: pages requires a PDF"
    );
    let kind = match (ext.as_str(), mime.as_str()) {
        ("docx", _)
        | (_, "application/vnd.openxmlformats-officedocument.wordprocessingml.document") => "docx",
        ("xlsx", _) | (_, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet") => {
            "xlsx"
        }
        ("zip", _) | (_, "application/zip" | "application/x-zip-compressed") => "zip",
        ("html" | "htm" | "xhtml", _) | (_, "text/html" | "application/xhtml+xml") => "html",
        (ext, mime) if is_text(ext, mime) => "text",
        _ => "binary",
    };
    if matches!(kind, "binary" | "zip") {
        ensure!(
            selection.query.is_none() && selection.chars.is_none(),
            "INVALID_ARGUMENT: no searchable text preview for this file type"
        );
        if kind == "binary" {
            return Ok(json!({"kind": "binary"}));
        }
    }
    if matches!(kind, "docx" | "xlsx" | "zip") {
        let result = archive::inspect(bytes, kind, selection.scan_limit())?;
        return Ok(selection.finish(result));
    }
    let limit = if kind == "html" || selection.query.is_some() {
        SEARCH_LIMIT
    } else {
        64 * 1024
    };
    let raw = &bytes[..bytes.len().min(limit)];
    let text = if raw.starts_with(b"\xff\xfe") || raw.starts_with(b"\xfe\xff") {
        let read = if raw[0] == 0xff {
            u16::from_le_bytes
        } else {
            u16::from_be_bytes
        };
        let units = raw[2..].as_chunks::<2>().0.iter().copied().map(read);
        char::decode_utf16(units)
            .map(|c| c.unwrap_or(char::REPLACEMENT_CHARACTER))
            .collect()
    } else {
        String::from_utf8_lossy(raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(raw)).into_owned()
    };
    let invalid = text
        .chars()
        .filter(|c| matches!(c, '\0'..='\x08' | '\x0e'..='\x1f' | '\u{fffd}'))
        .count();
    ensure!(
        !text.contains('\0') && invalid <= 2.max(text.chars().count() / 100),
        "NOT_TEXT: Binary content or unsupported text encoding."
    );
    let mut out = Excerpt::new(selection.scan_limit());
    if kind == "html" {
        // Bound tree construction as well as the size of the source string.
        let cut = text.match_indices('<').nth(MAX_HTML_TAGS).map(|(i, _)| i);
        let doc = Html::parse_document(&text[..cut.unwrap_or(text.len())]);
        html(doc.root_element(), 0, &mut out)?;
        out.truncated |= cut.is_some();
        out.text = out
            .text
            .lines()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("\n");
    } else {
        out.push(&text);
    }
    out.truncated |= raw.len() < bytes.len();
    Ok(selection.finish(out.result(kind)))
}

static DATA_IMAGE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)data:image(?:/[^\s,;<>]+)?(?:;[^\s,;<>]+)*;base64,[a-z0-9+/]+(?:\r?\n[a-z0-9+/]+)*={0,2}").unwrap()
});

fn html(element: ElementRef<'_>, depth: usize, out: &mut Excerpt) -> Result<()> {
    ensure!(depth <= MAX_HTML_DEPTH, INVALID);
    let tag = element.value().name();
    if matches!(
        tag,
        "head"
            | "style"
            | "script"
            | "template"
            | "noscript"
            | "svg"
            | "canvas"
            | "iframe"
            | "object"
    ) || element.attr("hidden").is_some()
        || element
            .attr("aria-hidden")
            .is_some_and(|s| s.eq_ignore_ascii_case("true"))
        || element.attr("style").is_some_and(|s| {
            let style = s
                .split_whitespace()
                .collect::<String>()
                .to_ascii_lowercase();
            style.contains("display:none") || style.contains("visibility:hidden")
        })
    {
        return Ok(());
    }
    let block = matches!(
        tag,
        "p" | "div"
            | "article"
            | "section"
            | "blockquote"
            | "br"
            | "li"
            | "tr"
            | "h1"
            | "h2"
            | "h3"
            | "h4"
            | "h5"
            | "h6"
            | "pre"
            | "hr"
    );
    if block {
        out.push("\n");
    } else if matches!(tag, "td" | "th") {
        out.push("\t");
    } else if tag == "img"
        && let Some(alt) = element.attr("alt")
    {
        out.push(&DATA_IMAGE.replace_all(alt, ""));
    }
    for child in element.children() {
        if out.truncated {
            break;
        }
        if let Some(text) = child.value().as_text() {
            out.push(&DATA_IMAGE.replace_all(text, ""));
        } else if let Some(el) = ElementRef::wrap(child) {
            html(el, depth + 1, out)?;
        }
    }
    if block {
        out.push("\n");
    }
    Ok(())
}

fn pdf_with_limit(bytes: &[u8], mut remaining: usize, selection: &Selection) -> Result<Value> {
    // Object and cross-reference streams are inflated during loading.
    let options = lopdf::LoadOptions::with_max_decompressed_size(remaining);
    let mut doc = lopdf::Document::load_mem_with_options(bytes, options).context(INVALID)?;
    ensure!(!doc.is_encrypted(), INVALID);
    // Walk the actual leaves without reserving from untrusted /Count hints.
    // lopdf rebuilds its page index on each extraction. Keep that index
    // bounded while retaining the original Parent links for inherited fonts.
    let mut pages = Vec::new();
    let mut total = 0u32;
    for page in doc.page_iter() {
        total += 1;
        if pages.len() < MAX_PDF_PAGES
            && (selection.pages.is_empty() || selection.pages.contains(&total))
        {
            pages.push((total, page));
        }
    }
    ensure!(
        selection.pages.last().is_none_or(|&n| n <= total),
        "INVALID_ARGUMENT: PDF contains {total} pages"
    );
    ensure!(!pages.is_empty(), INVALID);
    let tree = doc
        .catalog()
        .and_then(|c| c.get(b"Pages"))
        .and_then(lopdf::Object::as_reference)
        .context(INVALID)?;
    let page_tree = doc.get_dictionary_mut(tree).context(INVALID)?;
    page_tree.set(
        "Kids",
        pages
            .iter()
            .map(|&(_, id)| lopdf::Object::Reference(id))
            .collect::<Vec<_>>(),
    );
    page_tree.set("Count", pages.len() as i64);
    let mut out = Excerpt::new(TEXT_LIMIT);
    let mut found = Matches::default();
    let mut scanned = 0;
    for (position, (number, id)) in (1u32..).zip(pages) {
        if out.truncated || found.truncated {
            break;
        }
        let page_limit = remaining;
        let mut streams = doc.get_page_contents(id);
        // lopdf adds one newline per content stream when joining a page.
        remaining = remaining.checked_sub(streams.len()).context(INVALID)?;
        for font in doc.get_page_fonts(id).context(INVALID)?.values() {
            if let Ok(map) = font.get(b"ToUnicode").and_then(lopdf::Object::as_reference) {
                streams.push(map);
            }
        }
        ensure!(streams.len() <= MAX_PDF_STREAMS, INVALID);
        // Decode once, charge every use, including repeated references on
        // subsequent pages. The remaining document budget also bounds inflation.
        for stream in streams {
            let stream = doc
                .get_object_mut(stream)
                .and_then(|o| o.as_stream_mut())
                .context(INVALID)?;
            if stream.is_compressed() {
                let plain = stream
                    .get_plain_content_with_limit(remaining)
                    .context(INVALID)?;
                stream.set_plain_content(plain);
            }
            remaining = remaining
                .checked_sub(stream.content.len())
                .context(INVALID)?;
        }
        let text = doc
            .extract_text_with_limit(&[position], page_limit)
            .context(INVALID)?;
        let text = text.trim();
        if let Some(query) = &selection.query {
            let mut page = Excerpt::new(SEARCH_LIMIT - scanned);
            page.push(text);
            scanned += page.text.len();
            found.push(&page.text, Some(number), query, selection.chars);
            found.truncated |= page.truncated;
        } else if !text.is_empty() {
            out.push(&format!("--- Page {number} ---\n"));
            out.push(text);
            out.push("\n");
        }
    }
    let truncated = out.truncated || (selection.pages.is_empty() && total as usize > MAX_PDF_PAGES);
    let mut result = json!({"kind":"pdf", "pages":total, "truncated":truncated});
    if selection.query.is_some() {
        found.apply(&mut result);
        Ok(result)
    } else {
        result["text"] = json!(out.text.trim());
        Ok(selection.finish(result))
    }
}
