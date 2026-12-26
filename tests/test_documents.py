import io
import zipfile

import pytest
from telethon.tl import types as t

from gramgrep.documents import TEXT_LIMIT, inspect_archive
from gramgrep.models import GramgrepError
from tests.test_audit_fixes_media_write import _make_doc_msg
from tests.test_tools import call_json, make_env


def archive(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, content in parts.items():
            z.writestr(name, content)
    return out.getvalue()


@pytest.fixture
def inspect_file(tmp_path):
    srv, ctx, client = make_env(tmp_path)
    client.entities[101] = t.User(101)

    async def inspect(name, data, mime="application/octet-stream"):
        client.messages_by_chat[101] = [_make_doc_msg(10, 101, filename=name, mime_type=mime, size=len(data))]
        client.media_bytes[10] = data
        return await call_json(srv, "media", {"chat": 101, "msg_id": 10, "action": "inspect"})

    yield inspect
    ctx.mirror.close()


@pytest.mark.parametrize(
    "filename,encoding",
    [("review.MD", "utf-8-sig"), ("readme", "utf-8"), ("notes.txt", "utf-16"), ("sub.md", "utf-8")],
)
async def test_mislabeled_plain_text(inspect_file, filename, encoding):
    text = "# Привет\n\n`status`\n"
    r = await inspect_file(filename, text.encode(encoding))
    assert r["data"]["text"] == text and r["data"]["kind"] == "text"


async def test_binary_and_html(inspect_file):
    r = await inspect_file("fake.md", b"\x00\xff\x00\x01")
    assert r["error"]["code"] == "NOT_TEXT"
    html = (
        "<html><head><style>.secret{background:red}</style></head>"
        '<body><script>leak()</script><p>A &amp; B</p><img alt="Logo" src="data:image/jpeg;base64,'
        + "A" * 120000
        + '"><noscript>hidden</noscript><div>data:image/png;base64,QQ==</div><b>End</b></body></html>'
    )
    for filename, mime in [("page.html", "application/octet-stream"), ("web", "text/html; charset=UTF-8")]:
        r = await inspect_file(filename, html.encode(), mime)
        assert r["data"]["kind"] == "html"
        assert r["data"]["text"] == "A & B\nLogo\nEnd"
        assert not r["meta"]["truncated"]


async def test_image_data_in_visible_html_text_and_alt(inspect_file):
    html = (
        "<p>Intro</p><p>data:image;base64,QQ==</p>"
        '<img alt="DATA:IMAGE/png;CHARSET=utf-8;base64,QUJD\nRDE=">'
        "<p>data:image/svg+xml;base64,YWJj\r\nZGVmZA==\nConclusion</p>"
    )
    result = await inspect_file("article.html", html.encode())
    assert result["data"]["text"] == "Intro\nConclusion"


async def test_docx_paragraphs_and_no_external_entities(inspect_file):
    doc = archive(
        {
            "word/document.xml": '<w:document xmlns:w="urn:word"><w:body>'
            "<w:p><w:r><w:t>Добрый </w:t></w:r><w:r><w:t>день</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>New paragraph</w:t></w:r></w:p></w:body></w:document>",
            "word/embeddings/untrusted.bin": "never read",
        }
    )
    r = await inspect_file("doc.docx", doc)
    assert r["data"]["text"] == "Добрый день\nNew paragraph"
    for payload in [
        '<!DOCTYPE p [<!ENTITY x SYSTEM "file:///nonexistent">]><p><t>&x;</t></p>',
        '<!DOCTYPE p [<!ENTITY x "x">]><p><t>&x;</t></p>',
        "<p><t>unfinished",
    ]:
        r = await inspect_file("bad.docx", archive({"word/document.xml": payload}))
        assert r["error"]["code"] == "INVALID_DOCUMENT"


async def test_spreadsheet_resolves_shared_rich_inline_and_cached_values(inspect_file):
    doc = archive(
        {
            "xl/workbook.xml": '<wb xmlns:r="urn:rels"><sheet name="Q2" r:id="r1"/><sheet name="Hidden" state="hidden" r:id="r2"/><sheet name="External" r:id="r3"/></wb>',
            "xl/_rels/workbook.xml.rels": '<rels><Relationship Id="r1" Target="/xl/worksheets/report.xml"/><Relationship Id="r2" Target="worksheets/other.xml"/><Relationship Id="r3" TargetMode="External" Target="https://invalid.invalid/"/></rels>',
            "xl/sharedStrings.xml": "<sst><si><r><t>Про</t></r><r><t>ект</t></r></si></sst>",
            "xl/worksheets/report.xml": '<sheet><row><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>Label</t></is></c></row>'
            '<row><c r="A2"><f>WEB()</f><v>42</v></c><c r="C2" t="b"><v>1</v></c></row></sheet>',
            "xl/worksheets/other.xml": '<sheet><row><c r="A1"><v>HIDDEN</v></c></row></sheet>',
        }
    )
    r = await inspect_file("sheet.xlsx", doc)
    assert r["data"]["sheets"] == ["Q2"]
    assert r["data"]["text"] == "[Q2]\nA1=Проект\tC1=Label\nA2=42\tC2=TRUE"


async def test_zip_lists_only_and_enforces_member_output_cap(inspect_file, tmp_path):
    doc = archive(
        {"../outside": "do not extract", "readme.txt": "private", **{f"x{i}.txt": "ok" for i in range(160)}}
    )
    r = await inspect_file("files.zip", doc)
    assert r["data"]["entry_count"] == 162 and len(r["data"]["entries"]) <= 128
    assert r["data"]["entries"][0]["unsafe_name"] and r["meta"]["truncated"]
    assert not (tmp_path / "outside").exists()
    assert "private" not in str(r["data"])
    r = await inspect_file("bad.zip", b"hello")
    assert r["error"]["code"] == "INVALID_DOCUMENT"


def test_reject_expansion_and_bound_decoded_text(tmp_path):
    path = tmp_path / "sample.docx"
    path.write_bytes(archive({"word/document.xml": "<t>" + "0" * 250000 + "</t>"}))
    with pytest.raises(GramgrepError) as e:
        inspect_archive(path, "docx")
    assert e.value.code == "ARCHIVE_LIMIT"
    path.write_bytes(
        archive({"word/document.xml": "<p>" + "".join(f"<t>бюджет {i}</t>" for i in range(3000)) + "</p>"})
    )
    result, truncated = inspect_archive(path, "docx")
    assert truncated and len(result["text"].encode()) <= TEXT_LIMIT
    path.write_bytes(archive({str(i): "" for i in range(4097)}))
    with pytest.raises(GramgrepError) as e:
        inspect_archive(path, "zip")
    assert e.value.code == "ARCHIVE_LIMIT"
