use super::{Excerpt, INVALID, TEXT_LIMIT, visible};
use anyhow::{Context, Result, bail, ensure};
use quick_xml::{
    Reader,
    events::{BytesStart, Event},
};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::io::{Cursor, Read};
use zip::{CompressionMethod, ZipArchive};

const LIMIT: &str = "ARCHIVE_LIMIT: ZIP or Office document exceeds the preview limits.";
const MAX_DIRECTORY: usize = 1024 * 1024;
const MAX_ENTRIES: usize = 4096;
const MAX_LISTED: usize = 128;
const MAX_PART: u64 = 8 * 1024 * 1024;
const TOTAL_XML: u64 = 16 * 1024 * 1024;
const MAX_SHEETS: usize = 12;
const MAX_COLUMNS: usize = 16_384;
const MAX_STRINGS: usize = 50_000;
const MAX_EXPANSION: u64 = 200;
const MAX_EVENTS: usize = 300_000;
const MAX_DEPTH: usize = 96;
const MAX_ATTRIBUTES: usize = 128;
type Archive<'a> = ZipArchive<Cursor<&'a [u8]>>;

fn name(s: &str) -> String {
    let clean: String = s
        .chars()
        .filter(|&c| visible(c))
        .map(|c| match c {
            '\r' | '\n' => ' ',
            _ => c,
        })
        .collect();
    clean.trim().chars().take(200).collect()
}

// Bound the directory *before* zip builds its index. Multi-disk and ZIP64 are
// unnecessary for a preview. The standard footer has a 16-bit comment length.
fn open(bytes: &[u8]) -> Result<Archive<'_>> {
    const FOOTER: usize = 22;
    let start = bytes.len().saturating_sub(FOOTER + u16::MAX as usize);
    let pos = start
        + bytes[start..]
            .windows(4)
            .rposition(|b| b == b"PK\x05\x06")
            .context(INVALID)?;
    let end = bytes.get(pos..pos + FOOTER).context(INVALID)?;
    let word = |n: usize| u16::from_le_bytes([end[n], end[n + 1]]) as usize;
    let dword = |n: usize| u32::from_le_bytes(end[n..n + 4].try_into().unwrap()) as usize;
    let (entries, size, offset) = (word(10), dword(12), dword(16));
    ensure!(
        word(4) == 0
            && word(6) == 0
            && word(8) == entries
            && entries <= MAX_ENTRIES
            && size <= MAX_DIRECTORY
            && offset.checked_add(size) == Some(pos)
            && pos + FOOTER + word(20) == bytes.len()
            && !(pos >= 20 && &bytes[pos - 20..pos - 16] == b"PK\x06\x07"),
        LIMIT
    );
    let archive = ZipArchive::new(Cursor::new(bytes)).context(INVALID)?;
    // zip indexes by name. A smaller index indicates ambiguous duplicate parts.
    ensure!(
        archive.len() == entries && archive.central_directory_start() == offset as u64,
        INVALID
    );
    Ok(archive)
}

fn listing(mut archive: Archive<'_>) -> Result<Value> {
    let mut entries = vec![];
    let mut total = 0u64;
    let mut remaining = TEXT_LIMIT;
    for index in 0..archive.len() {
        let part = archive.by_index_raw(index).context(INVALID)?;
        total = total.checked_add(part.size()).context(LIMIT)?;
        if index >= MAX_LISTED || remaining == 0 {
            continue;
        }
        let path = part.name().replace('\\', "/");
        let mut item = json!({
            "path":name(&path), "bytes":part.size(), "compressed_bytes":part.compressed_size(),
            "directory":part.is_dir(), "encrypted":part.encrypted()
        });
        if path.starts_with('/')
            || path.contains(':')
            || path.split('/').any(|s| s == "..")
            || part.is_symlink()
            || path.chars().any(|c| !visible(c))
        {
            item["unsafe_name"] = true.into();
        }
        if let Some(left) = remaining.checked_sub(item.to_string().len() + 2) {
            remaining = left;
            entries.push(item);
        } else {
            remaining = 0;
        }
    }
    Ok(
        json!({"kind":"zip","entry_count":archive.len(), "uncompressed_bytes":total,
        "truncated":entries.len() < archive.len(), "entries":entries}),
    )
}

struct Office<'a> {
    archive: Archive<'a>,
    remaining: u64,
}

enum Xml<'a> {
    Start(&'a BytesStart<'a>),
    Text(&'a str),
    End,
}

fn attr(element: &BytesStart<'_>, key: &[u8]) -> Result<Option<String>> {
    for pair in element.attributes() {
        let pair = pair.context(INVALID)?;
        if pair.key.local_name().as_ref() == key {
            return Ok(Some(pair.unescape_value().context(INVALID)?.into_owned()));
        }
    }
    Ok(None)
}

fn hidden(el: &BytesStart<'_>) -> Result<bool> {
    Ok(matches!(
        attr(el, b"hidden")?.as_deref(),
        Some("true" | "1")
    ))
}

fn column(reference: &str, previous: usize) -> Result<usize> {
    let mut index = 0;
    for ch in reference.bytes().take_while(u8::is_ascii_alphabetic) {
        index = index * 26 + usize::from(ch.to_ascii_uppercase() - b'A' + 1);
        ensure!(index <= MAX_COLUMNS, INVALID);
    }
    if reference.is_empty() {
        index = previous + 1;
    }
    ensure!((1..=MAX_COLUMNS).contains(&index), INVALID);
    Ok(index)
}

impl Office<'_> {
    fn part(
        &mut self,
        path: &str,
        mut emit: impl FnMut(&[u8], Xml<'_>) -> Result<()>,
    ) -> Result<()> {
        let index = self.archive.index_for_name(path).context(INVALID)?;
        let raw = self.archive.by_index_raw(index).context(INVALID)?;
        let size = raw.size();
        ensure!(
            !raw.encrypted()
                && !raw.is_symlink()
                && matches!(
                    raw.compression(),
                    CompressionMethod::Stored | CompressionMethod::Deflated
                )
                && size <= self.remaining.min(MAX_PART)
                && raw.compressed_size() <= super::INPUT_LIMIT as u64
                && size <= raw.compressed_size().saturating_mul(MAX_EXPANSION),
            LIMIT
        );
        drop(raw);
        self.remaining -= size;
        // Never trust the claimed size, even for an otherwise valid directory.
        let mut bytes = Vec::new();
        self.archive
            .by_index(index)
            .context(INVALID)?
            .take(size + 1)
            .read_to_end(&mut bytes)
            .context(INVALID)?;
        ensure!(bytes.len() as u64 == size, INVALID);
        let mut reader = Reader::from_reader(bytes.as_slice());
        reader.config_mut().expand_empty_elements = true;
        let mut stack: Vec<Vec<u8>> = Vec::new();
        let mut seen_root = false;
        for _ in 0..MAX_EVENTS {
            let tag = stack.last().map(Vec::as_slice).unwrap_or_default();
            match reader.read_event().context(INVALID)? {
                Event::Start(ref el) => {
                    ensure!(stack.len() < MAX_DEPTH, LIMIT);
                    for (i, attr) in el.attributes().enumerate() {
                        ensure!(i < MAX_ATTRIBUTES, LIMIT);
                        attr.context(INVALID)?.unescape_value().context(INVALID)?;
                    }
                    ensure!(!seen_root || !stack.is_empty(), INVALID);
                    seen_root = true;
                    emit(el.local_name().as_ref(), Xml::Start(el))?;
                    stack.push(el.local_name().as_ref().to_vec());
                }
                Event::Text(text) => {
                    let s = text.xml10_content().context(INVALID)?;
                    ensure!(!stack.is_empty() || s.trim().is_empty(), INVALID);
                    emit(tag, Xml::Text(&s))?;
                }
                Event::CData(text) => {
                    ensure!(!stack.is_empty(), INVALID);
                    emit(tag, Xml::Text(&text.decode().context(INVALID)?))?;
                }
                Event::GeneralRef(entity) => {
                    ensure!(!stack.is_empty(), INVALID);
                    if let Some(c) = entity.resolve_char_ref().context(INVALID)? {
                        emit(tag, Xml::Text(c.encode_utf8(&mut [0; 4])))?;
                    } else {
                        let entity = entity.decode().context(INVALID)?;
                        let text = quick_xml::escape::resolve_predefined_entity(&entity)
                            .context(INVALID)?;
                        emit(tag, Xml::Text(text))?;
                    }
                }
                Event::End(_) => {
                    emit(tag, Xml::End)?;
                    stack.pop().context(INVALID)?;
                }
                Event::DocType(_) => bail!(INVALID),
                Event::Eof => {
                    ensure!(stack.is_empty() && seen_root, INVALID);
                    return Ok(());
                }
                _ => {}
            }
        }
        bail!(LIMIT)
    }

    fn word(&mut self, max_bytes: usize) -> Result<Value> {
        let mut out = Excerpt::new(max_bytes);
        let mut hidden_run = false;
        let mut removed = 0;
        self.part("word/document.xml", |tag, event| {
            match (tag, event) {
                (b"del" | b"moveFrom", Xml::Start(_)) => removed += 1,
                (b"del" | b"moveFrom", Xml::End) => removed -= 1,
                (b"r", Xml::Start(_) | Xml::End) => hidden_run = false,
                (b"vanish", Xml::Start(el)) => {
                    hidden_run =
                        !matches!(attr(el, b"val")?.as_deref(), Some("0" | "false" | "off"));
                }
                _ if hidden_run || removed > 0 => (),
                (b"t", Xml::Text(text)) => out.push(text),
                (b"tab" | b"tc", Xml::End) => out.push("\t"),
                (b"p" | b"br" | b"cr" | b"tr", Xml::End) => out.push("\n"),
                _ => {}
            }
            Ok(())
        })?;
        out.text = out.text.trim().replace("\n\t", "\t");
        Ok(out.result("docx"))
    }

    fn shared_strings(&mut self) -> Result<Vec<String>> {
        let mut strings = vec![];
        let part = "xl/sharedStrings.xml";
        if self.archive.index_for_name(part).is_some() {
            let mut value = String::new();
            self.part(part, |tag, event| {
                match (tag, event) {
                    (b"t", Xml::Text(text)) => value.push_str(text),
                    (b"si", Xml::End) => {
                        ensure!(strings.len() < MAX_STRINGS, LIMIT);
                        strings.push(std::mem::take(&mut value));
                    }
                    _ => {}
                }
                Ok(())
            })?;
        }
        Ok(strings)
    }

    fn spreadsheet(&mut self, max_bytes: usize) -> Result<Value> {
        let mut targets = HashMap::new();
        self.part("xl/_rels/workbook.xml.rels", |tag, event| {
            if let (b"Relationship", Xml::Start(el)) = (tag, event)
                && attr(el, b"TargetMode")?
                    .as_deref()
                    .is_none_or(|m| m == "Internal")
                && let (Some(id), Some(target)) = (attr(el, b"Id")?, attr(el, b"Target")?)
                && let Some(file) = target
                    .strip_prefix("/xl/worksheets/")
                    .or_else(|| target.strip_prefix("worksheets/"))
                && file.ends_with(".xml")
                && !file.contains(['/', '\\', ':', '\0'])
            {
                ensure!(targets.len() < MAX_ENTRIES, LIMIT);
                ensure!(
                    targets
                        .insert(id, format!("xl/worksheets/{file}"))
                        .is_none(),
                    INVALID
                );
            }
            Ok(())
        })?;
        let mut count = 0;
        let mut sheets = vec![];
        self.part("xl/workbook.xml", |tag, event| {
            if let (b"sheet", Xml::Start(el)) = (tag, event)
                && attr(el, b"state")?
                    .as_deref()
                    .is_none_or(|s| s == "visible")
                && let Some(id) = attr(el, b"id")?
                && let Some(path) = targets.get(&id)
            {
                count += 1;
                if count <= MAX_SHEETS {
                    sheets.push((name(&attr(el, b"name")?.unwrap_or_default()), path));
                }
            }
            Ok(())
        })?;
        let strings = self.shared_strings()?;
        let mut out = Excerpt::new(max_bytes);
        let mut shown = vec![];
        for (title, path) in sheets {
            out.push(&format!("\n[{title}]\n"));
            shown.push(title);
            let mut cell = None;
            let mut value = String::new();
            let mut hidden_columns = vec![false; MAX_COLUMNS];
            let mut hidden_row = false;
            let mut col = 0;
            self.part(path, |tag, event| {
                match (tag, event) {
                    (b"col", Xml::Start(el)) if hidden(el)? => {
                        let min = attr(el, b"min")?
                            .context(INVALID)?
                            .parse::<usize>()
                            .context(INVALID)?;
                        let max = attr(el, b"max")?
                            .context(INVALID)?
                            .parse::<usize>()
                            .context(INVALID)?;
                        ensure!(min > 0 && min <= max && max <= MAX_COLUMNS, INVALID);
                        hidden_columns[min - 1..max].fill(true);
                    }
                    (b"row", Xml::Start(el)) => {
                        ensure!(cell.is_none(), INVALID);
                        hidden_row = hidden(el)?;
                        col = 0;
                    }
                    (b"c", Xml::Start(el)) => {
                        ensure!(cell.is_none(), INVALID);
                        let reference = attr(el, b"r")?.unwrap_or_default();
                        col = column(&reference, col)?;
                        cell = Some((reference, attr(el, b"t")?.unwrap_or_default()));
                        value.clear();
                    }
                    (b"v" | b"t", Xml::Text(text)) if cell.is_some() => value.push_str(text),
                    (b"c", Xml::End) => {
                        let (reference, kind) = cell.take().context(INVALID)?;
                        if hidden_row || hidden_columns[col - 1] {
                            return Ok(());
                        }
                        let stored = match (kind.as_str(), value.as_str()) {
                            ("s", index) if !index.is_empty() => {
                                ensure!(
                                    index.len() <= 8 && index.bytes().all(|c| c.is_ascii_digit()),
                                    INVALID
                                );
                                strings
                                    .get(index.parse::<usize>().context(INVALID)?)
                                    .context(INVALID)?
                                    .as_str()
                            }
                            ("b", "0") => "FALSE",
                            ("b", "1") => "TRUE",
                            (_, text) => text,
                        };
                        if !stored.is_empty() {
                            out.push(&reference);
                            out.push("=");
                            out.push(stored);
                            out.push("\t");
                        }
                    }
                    (b"row", Xml::End) => {
                        if !hidden_row {
                            out.push("\n");
                        }
                        hidden_row = false;
                    }
                    _ => {}
                }
                Ok(())
            })?;
            if out.truncated {
                break;
            }
        }
        Ok(
            json!({"kind":"xlsx", "sheet_count":count, "sheets":shown, "text":out.text.trim().replace("\t\n", "\n"),
            "truncated":out.truncated || shown.len() < count}),
        )
    }
}

pub(super) fn inspect(bytes: &[u8], kind: &str, max_bytes: usize) -> Result<Value> {
    let archive = open(bytes)?;
    if kind == "zip" {
        return listing(archive);
    }
    let mut office = Office {
        archive,
        remaining: TOTAL_XML,
    };
    if kind == "docx" {
        office.word(max_bytes)
    } else {
        office.spreadsheet(max_bytes)
    }
}
