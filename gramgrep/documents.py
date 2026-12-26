"""Bounded text previews. Archive members are never extracted to the filesystem."""

from __future__ import annotations

import codecs
import json
import re
import stat
import struct
import zipfile
import zlib
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse

from gramgrep.models import GramgrepError
from gramgrep.security import sanitize_name, sanitize_text

TEXT_LIMIT = 24 * 1024
_MAX_ENTRIES = 4096
_MAX_DIRECTORY = 1024 * 1024
_MAX_XML = 8 * 1024 * 1024
_MAX_TOTAL_XML = 16 * 1024 * 1024
_ZIP_MIMES = {"application/zip", "application/x-zip-compressed"}
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_BINARY = re.compile(r"[\x00-\x08\x0e-\x1f]")
_DATA_URL = re.compile(
    r"data:image(?:/[^\s,;<>]{1,128})?(?:;[^\s,;<>]{1,128}){0,3};base64,"
    r"[A-Za-z0-9+/]+(?:\r?\n[A-Za-z0-9+/]+)*={0,2}",
    re.I,
)


def document_kind(ext: str, mime: str) -> str | None:
    if ext == ".docx" or mime == _DOCX:
        return "docx"
    if ext == ".xlsx" or mime == _XLSX:
        return "xlsx"
    if ext == ".zip" or mime in _ZIP_MIMES:
        return "zip"
    if ext in {".htm", ".html", ".xhtml"} or mime in {"text/html", "application/xhtml+xml"}:
        return "html"
    return None


class _Excerpt:
    def __init__(self) -> None:
        self.data = bytearray()
        self.truncated = False

    def append(self, text: str) -> None:
        remaining = TEXT_LIMIT - len(self.data)
        if not remaining:
            self.truncated = True
            return
        addition = sanitize_text(text).encode()
        self.data.extend(addition[:remaining])
        self.truncated |= len(addition) > remaining

    def text(self) -> str:
        return self.data.decode(errors="ignore").strip()


class _VisibleHTML(HTMLParser):
    _hidden = {"head", "style", "script", "template", "noscript", "svg", "canvas"}
    _blocks = {
        "p",
        "div",
        "section",
        "blockquote",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "pre",
        "hr",
    }

    def __init__(self, out: _Excerpt):
        super().__init__(convert_charrefs=True)
        self.out = out
        self.skip: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.skip == "head" and tag == "body":
            self.skip = None
        if self.skip:
            return
        if tag in self._hidden:
            self.skip = tag
        elif tag in self._blocks:
            self.out.append("\n")
        elif tag in {"td", "th"}:
            self.out.append("\t")
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.handle_data(alt)

    def handle_endtag(self, tag: str) -> None:
        if self.skip == tag:
            self.skip = None
        elif not self.skip and tag in self._blocks:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.out.append(_DATA_URL.sub("", data))


def read_text(path: Path, *, html: bool = False) -> tuple[str, bool]:
    cap = 2 * 1024 * 1024 if html else 64 * 1024
    with path.open("rb") as fp:
        raw = fp.read(cap)
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    text = raw.decode(encoding, errors="replace")
    if "\x00" in text or len(_BINARY.findall(text)) + text.count("\ufffd") > max(2, len(text) // 100):
        raise GramgrepError("NOT_TEXT", "The file is binary or uses an unsupported text encoding.")
    out = _Excerpt()
    if html:
        parser = _VisibleHTML(out)
        parser.feed(text)
        parser.close()
        result = "\n".join(line.strip() for line in out.text().splitlines() if line.strip())
    else:
        out.append(text)
        result = out.data.decode(errors="ignore")
    return result, out.truncated or len(raw) < path.stat().st_size


def _check_directory(path: Path) -> None:
    # Bound central directory allocation BEFORE ZipFile opens the archive. Reject
    # multi-disk and ZIP64 archives, which aren't needed for these small previews.
    size = path.stat().st_size
    with path.open("rb") as fp:
        fp.seek(max(0, size - 65557))
        tail = fp.read()
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or end + 22 > len(tail):
        raise zipfile.BadZipFile
    disk, start, here, entries, length, offset, comment = struct.unpack_from("<4H2IH", tail, end + 4)
    if (
        disk
        or start
        or here != entries
        or entries > _MAX_ENTRIES
        or length > _MAX_DIRECTORY
        or offset + length + comment + 22 != size
    ):
        raise GramgrepError("ARCHIVE_LIMIT", "Unsupported or oversized ZIP directory.")
    if end >= 20 and tail[end - 20 : end - 16] == b"PK\x06\x07":
        raise GramgrepError("ARCHIVE_LIMIT", "ZIP64 preview is disabled.")


def _members(archive: zipfile.ZipFile) -> tuple[dict[str, Any], bool]:
    entries = []
    remaining = TEXT_LIMIT
    for part in archive.infolist()[:128]:
        name = part.filename.replace("\\", "/")
        item = {
            "path": sanitize_name(name),
            "bytes": part.file_size,
            "compressed_bytes": part.compress_size,
            "directory": part.is_dir(),
            "encrypted": bool(part.flag_bits & 1),
        }
        if (
            name.startswith("/")
            or ".." in PurePosixPath(name).parts
            or ":" in name
            or stat.S_ISLNK(part.external_attr >> 16)
        ):
            item["unsafe_name"] = True
        remaining -= len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if remaining < 0:
            break
        entries.append(item)
    return {
        "entry_count": len(archive.infolist()),
        "entries": entries,
        "uncompressed_bytes": sum(i.file_size for i in archive.infolist()),
    }, len(entries) < len(archive.infolist())


class _Office:
    """Read selected OOXML parts with a shared budget and no external relationships."""

    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.remaining = _MAX_TOTAL_XML
        self.out = _Excerpt()
        self.names = set(archive.namelist())
        if len(self.names) != len(archive.infolist()):
            raise zipfile.BadZipFile

    def events(self, part: str) -> Iterator[tuple[str, str, dict[str, str], str]]:
        info = self.archive.getinfo(part)
        if (
            info.flag_bits & 1
            or info.compress_type not in {zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED}
            or info.file_size > min(_MAX_XML, self.remaining)
            or info.file_size > max(1, info.compress_size) * 200
        ):
            raise GramgrepError("ARCHIVE_LIMIT", "Office XML expansion exceeds the preview limit.")
        self.remaining -= info.file_size
        with self.archive.open(info) as source:
            stack = []
            for n, (event, node) in enumerate(
                iterparse(
                    source,
                    events=("start", "end"),
                    forbid_dtd=True,
                    forbid_entities=True,
                    forbid_external=True,
                )
            ):
                if len(stack) > 96 or n > 300_000:
                    raise GramgrepError("ARCHIVE_LIMIT", "Office XML is too complex to preview.")
                tag = node.tag.rsplit("}", 1)[-1]
                if event == "start":
                    stack.append(node)
                yield event, tag, node.attrib, node.text or ""
                if event == "end":
                    stack.pop()
                    if stack:
                        stack[-1].remove(node)
                    node.clear()
                if self.out.truncated:
                    break

    def word(self) -> dict[str, Any]:
        for event, tag, _, text in self.events("word/document.xml"):
            if event != "end":
                continue
            if tag == "t":
                self.out.append(text)
            elif tag in {"tab", "tc"}:
                self.out.append("\t")
            elif tag in {"p", "br", "cr", "tr"}:
                self.out.append("\n")
        return {"text": re.sub(r"\n\t", "\t", self.out.text())}

    def _strings(self) -> list[str]:
        values: list[str] = []
        if "xl/sharedStrings.xml" in self.names:
            parts: list[str] = []
            for event, tag, _, text in self.events("xl/sharedStrings.xml"):
                if event == "end":
                    if tag == "t":
                        parts.append(text)
                    if tag == "si":
                        values.append("".join(parts))
                        parts.clear()
                        if len(values) > 50_000:
                            raise GramgrepError("ARCHIVE_LIMIT", "Too many shared strings.")
        return values

    def spreadsheet(self) -> dict[str, Any]:
        targets: dict[str, str] = {}
        for event, tag, attrs, _ in self.events("xl/_rels/workbook.xml.rels"):
            if event == "end" and tag == "Relationship" and attrs.get("TargetMode") != "External":
                path = attrs.get("Target", "")
                path = path[1:] if path.startswith("/") else "xl/" + path
                if re.fullmatch(r"xl/worksheets/[^/\\:]+\.xml", path):
                    targets[attrs["Id"]] = path
        sheets = []
        for event, tag, attrs, _ in self.events("xl/workbook.xml"):
            if event == "end" and tag == "sheet" and attrs.get("state", "visible") == "visible":
                rel_id = next((v for k, v in attrs.items() if k.endswith("}id")), None)
                if rel_id in targets:
                    sheets.append((sanitize_name(attrs.get("name")), targets[rel_id]))
        strings = self._strings()
        shown = []
        for title, part in sheets[:12]:
            shown.append(title)
            self.out.append(f"\n[{title}]\n")
            ref = kind = ""
            values: list[str] = []
            for event, tag, attrs, text in self.events(part):
                if event == "start" and tag == "c":
                    kind, ref = attrs.get("t", ""), attrs.get("r", "")
                    values.clear()
                elif event == "end" and tag in {"v", "t"}:
                    values.append(text)
                elif event == "end" and tag == "c":
                    val = "".join(values)
                    if kind == "s" and val:
                        if not val.isdecimal() or len(val) > 8 or int(val) >= len(strings):
                            raise zipfile.BadZipFile
                        val = strings[int(val)]
                    elif kind == "b":
                        val = {"0": "FALSE", "1": "TRUE"}.get(val, val)
                    if val:
                        self.out.append(f"{ref}={val}\t")
                elif event == "end" and tag == "row":
                    self.out.append("\n")
            if self.out.truncated:
                break
        self.out.truncated |= len(shown) < len(sheets)
        return {"sheet_count": len(sheets), "sheets": shown, "text": self.out.text().replace("\t\n", "\n")}


def inspect_archive(path: Path, kind: str) -> tuple[dict[str, Any], bool]:
    try:
        _check_directory(path)
        with zipfile.ZipFile(path) as archive:
            if len(archive.infolist()) > _MAX_ENTRIES:
                raise GramgrepError("ARCHIVE_LIMIT", "Too many ZIP members.")
            if kind == "zip":
                return _members(archive)
            office = _Office(archive)
            result = office.word() if kind == "docx" else office.spreadsheet()
            return result, office.out.truncated
    except (
        zipfile.BadZipFile,
        zlib.error,
        DefusedXmlException,
        ParseError,
        ValueError,
        KeyError,
        LookupError,
        EOFError,
        RuntimeError,
    ) as exc:
        raise GramgrepError("INVALID_DOCUMENT", "Invalid or unsafe Office/ZIP document.") from exc
