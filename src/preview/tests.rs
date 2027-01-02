use super::*;
use crate::catalog::Media;
use std::io::{Cursor, Write};
use zip::{ZipWriter, write::SimpleFileOptions};

fn zip(parts: &[(&str, &str)]) -> Vec<u8> {
    let mut archive = ZipWriter::new(Cursor::new(Vec::new()));
    for &(key, text) in parts {
        archive
            .start_file(
                key,
                SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated),
            )
            .unwrap();
        archive.write_all(text.as_bytes()).unwrap();
    }
    archive.finish().unwrap().into_inner()
}

fn inspect(bytes: &[u8], name: &str) -> Result<Value> {
    document(
        bytes,
        name,
        "application/octet-stream",
        &Selection::default(),
    )
}

fn selected(bytes: &[u8], name: &str, args: Value) -> Result<Value> {
    let args: Media = serde_json::from_value(args)?;
    validate_document(&args)?;
    document(
        bytes,
        name,
        "application/octet-stream",
        &Selection::new(&args)?,
    )
}

#[test]
fn literal_search_uses_sanitized_text_beyond_the_normal_preview() -> Result<()> {
    let input = format!("{}ок 🚀 ВЕРСИЯ[1] да", "э".repeat(TEXT_LIMIT * 2));
    let result = selected(
        input.as_bytes(),
        "a.md",
        json!({"query":"версия[1]","excerpt_chars":13}),
    )?;
    assert_eq!(result["matches"], json!([{"text":"🚀 ВЕРСИЯ[1] д"}]));
    assert_eq!(result["truncated"], false);
    assert!(result.get("text").is_none());
    let text = selected("🚀 ответ".as_bytes(), "a.txt", json!({"excerpt_chars":3}))?;
    assert_eq!(text["text"], "🚀 о");
    assert_eq!(text["truncated"], true);
    let html = br#"<div hidden>needle</div><script>needle</script><div>text</div>"#;
    let hidden = selected(html, "a.html", json!({"query":"needle"}))?;
    assert_eq!(hidden["matches"], json!([]));
    assert_eq!(hidden["truncated"], false);
    let docx = zip(&[(
        "word/document.xml",
        "<p><r><t>before</t></r><r><t>after</t></r></p>",
    )]);
    let result = selected(&docx, "a.docx", json!({"query":"REAF","excerpt_chars":4}))?;
    assert_eq!(result["matches"], json!([{"text":"reaf"}]));
    assert!(selected(b"test", "a.txt", json!({"pages":[1]})).is_err());
    assert!(selected(b"test", "a.zip", json!({"query":"foo"})).is_err());
    assert!(selected(b"test", "a.bin", json!({"excerpt_chars":3})).is_err());
    Ok(())
}

#[test]
fn search_budgets_are_visible_even_when_nothing_matches() -> Result<()> {
    let input = format!("{}needle", "x".repeat(SEARCH_LIMIT));
    let result = selected(input.as_bytes(), "a.txt", json!({"query":"needle"}))?;
    assert_eq!(result["matches"], json!([]));
    assert_eq!(result["truncated"], true);
    let result = selected(
        "🐧".repeat(11).as_bytes(),
        "a.txt",
        json!({"query":"🐧","excerpt_chars":1}),
    )?;
    assert_eq!(result["matches"].as_array().unwrap().len(), 10);
    assert_eq!(result["truncated"], true);
    let large = format!("{}🐧{}", "好".repeat(TEXT_LIMIT), "好".repeat(TEXT_LIMIT));
    let result = selected(
        large.as_bytes(),
        "a.txt",
        json!({"query":"🐧","excerpt_chars":TEXT_LIMIT}),
    )?;
    let rows = result["matches"].as_array().unwrap();
    assert!(
        rows.iter()
            .all(|r| r["text"].as_str().unwrap().contains('🐧'))
    );
    assert!(
        rows.iter()
            .map(|r| r["text"].as_str().unwrap().len())
            .sum::<usize>()
            <= TEXT_LIMIT
    );
    assert_eq!(result["truncated"], true);
    Ok(())
}

#[test]
fn text_encodings_controls_and_utf8_limit() -> Result<()> {
    let text = "# Привет\n\nstatus\n";
    for filename in ["README", "article.MD", "a.rs"] {
        let utf8 = format!("\u{feff}{text}\u{202e}");
        let mut utf16 = vec![0xff, 0xfe];
        utf16.extend(text.encode_utf16().flat_map(u16::to_le_bytes));
        assert_eq!(inspect(utf8.as_bytes(), filename)?["text"], text);
        assert_eq!(inspect(&utf16, filename)?["text"], text);
    }
    let long = inspect(format!("x{}", "好".repeat(TEXT_LIMIT)).as_bytes(), "a.md")?;
    assert_eq!(long["truncated"], true);
    assert_eq!(long["text"].as_str().unwrap().len(), TEXT_LIMIT - 2);
    assert!(
        inspect(b"bad\0\xff", "bad.txt")
            .unwrap_err()
            .to_string()
            .starts_with("NOT_TEXT")
    );
    Ok(())
}

#[test]
fn html_filters_hidden_active_and_inline_images() -> Result<()> {
    let body = format!(
        r#"<head><title>hidden</title></head><body><script>leak()</script><p>A &amp; B</p><img alt="Logo" src="data:image/jpeg;base64,{}"><noscript>hidden</noscript><div hidden>secret</div><div style="display: none">secret</div><div>data:image/png;base64,QQ==</div><b>End</b><p>data:image;base64,QQ==</p><img alt="DATA:IMAGE/png;CHARSET=utf-8;base64,QUJD
RDE="><p>data:image/svg+xml;base64,YWJj
ZGVmZA==
Conclusion</p></body>"#,
        "A".repeat(120_000)
    );
    let out = document(
        body.as_bytes(),
        "web",
        "Text/HTML; charset=utf-8",
        &Selection::default(),
    )?;
    assert_eq!(out["text"], "A & B\nLogo\nEnd\nConclusion");
    assert_eq!(out["truncated"], false);
    Ok(())
}

#[test]
fn archive_lists_only_and_checks_directory_first() -> Result<()> {
    let keys: Vec<_> = (0..160).map(|i| format!("../x{i}")).collect();
    let mut data = zip(&keys
        .iter()
        .map(|k| (k.as_str(), "secret"))
        .collect::<Vec<_>>());
    let out = inspect(&data, "a.zip")?;
    assert_eq!(out["entries"][0]["unsafe_name"], true);
    assert_eq!(out["entry_count"], 160);
    assert_eq!(out["entries"].as_array().unwrap().len(), 128);
    assert_eq!(out["truncated"], true);
    assert!(!out.to_string().contains("secret"));
    let end = data.len() - 22;
    data[end + 8..end + 12].copy_from_slice(&[1, 16, 1, 16]);
    assert!(
        inspect(&data, "a.zip")
            .unwrap_err()
            .to_string()
            .starts_with("ARCHIVE_LIMIT")
    );
    assert!(inspect(b"bad", "a.zip").is_err());
    Ok(())
}

#[test]
fn word_handles_runs_tables_and_rejects_bad_parts() -> Result<()> {
    let word = |xml: &str| inspect(&zip(&[("word/document.xml", xml)]), "a.docx");
    let good = word(
        r#"<w:document xmlns:w="urn:word"><w:p><w:r><w:t>Добрый </w:t></w:r><w:r><w:t>день &amp; &#65;</w:t></w:r></w:p><w:tr><w:tc><w:p><w:t>A</w:t></w:p></w:tc><w:tc><w:t>B</w:t></w:tc></w:tr></w:document>"#,
    )?;
    assert_eq!(good["text"], "Добрый день & A\nA\tB");
    let private = word(
        r#"<p><r><rPr><vanish/></rPr><t>hidden</t></r><moveFrom><r><t>moved</t></r></moveFrom><r><rPr><vanish val="false"/></rPr><t>visible</t></r></p>"#,
    )?;
    assert_eq!(private["text"], "visible");
    for bad in [
        "<!DOCTYPE p [<!ENTITY x SYSTEM 'file:///nonexistent'>]><p><t>&x;</t></p>",
        "<p><t>&unknown;</t></p>",
        "<p><t>unfinished",
        "<p></r>",
        "<p/><p/>",
    ] {
        assert!(
            word(bad)
                .unwrap_err()
                .to_string()
                .starts_with("INVALID_DOCUMENT")
        );
    }
    assert!(
        word(&format!("<t>{}</t>", "0".repeat(250_000)))
            .unwrap_err()
            .to_string()
            .starts_with("ARCHIVE_LIMIT")
    );
    let long = word(&format!(
        "<p>{}</p>",
        (0..3000)
            .map(|i| format!("<t>бюджет {i}</t>"))
            .collect::<String>()
    ))?;
    assert_eq!(long["truncated"], true);
    assert!(long["text"].as_str().unwrap().len() <= TEXT_LIMIT);
    Ok(())
}

#[test]
fn spreadsheet_reads_visible_local_cells_without_evaluating_formulas() -> Result<()> {
    let data = zip(&[
        (
            "xl/workbook.xml",
            r#"<wb xmlns:r="urn:rels"><sheet name="Q2" r:id="r1"/><sheet name="Hidden" state="hidden" r:id="r2"/><sheet name="External" r:id="r3"/></wb>"#,
        ),
        (
            "xl/_rels/workbook.xml.rels",
            r#"<rels><Relationship Id="r1" Target="/xl/worksheets/report.xml"/><Relationship Id="r2" Target="worksheets/other.xml"/><Relationship Id="r3" TargetMode="External" Target="worksheets/other.xml"/></rels>"#,
        ),
        (
            "xl/sharedStrings.xml",
            "<sst><si><r><t>Про</t></r><r><t>ект</t></r></si></sst>",
        ),
        (
            "xl/worksheets/report.xml",
            r#"<sheet><cols><col min="2" max="2" hidden="1"/></cols>
            <row><c r="A1" t="s"><v>0</v></c><c r="B1"><v>private</v></c><c r="C1" t="inlineStr"><is><t>Label</t></is></c></row>
            <row><c r="A2"><f>WEB()</f><v>42</v></c><c><v>hidden</v></c><c r="C2" t="b"><v>1</v></c></row>
            <row hidden="true"><c r="A3"><v>secret</v></c></row></sheet>"#,
        ),
        ("xl/worksheets/other.xml", "invalid part must not be read"),
    ]);
    let out = inspect(&data, "a.xlsx")?;
    assert_eq!(out["sheets"], json!(["Q2"]));
    assert_eq!(out["text"], "[Q2]\nA1=Проект\tC1=Label\nA2=42\tC2=TRUE");
    Ok(())
}

#[test]
fn extracts_pdf_pages() -> Result<()> {
    use lopdf::{Document, Stream, dictionary};
    let mut doc = Document::with_version("1.5");
    let pages = doc.new_object_id();
    let font =
        doc.add_object(dictionary! {"Type"=>"Font","Subtype"=>"Type1","BaseFont"=>"Courier"});
    let content = doc.add_object(Stream::new(
        dictionary! {},
        b"BT /F1 14 Tf 50 450 Td (Preview) Tj ET".to_vec(),
    ));
    let branch = doc.new_object_id();
    let page = doc.add_object(dictionary! {"Type"=>"Page","Parent"=>branch,"Contents"=>content});
    doc.objects.insert(
        branch,
        dictionary! {"Type"=>"Pages","Parent"=>pages,"Kids"=>vec![page.into()],"Count"=>1,
        "Resources"=>dictionary!{"Font"=>dictionary!{"F1"=>font}}}
        .into(),
    );
    doc.objects.insert(
        pages,
        dictionary! {"Type"=>"Pages","Kids"=>vec![branch.into()],"Count"=>1,
        "MediaBox"=>vec![0.into(),0.into(),600.into(),800.into()]}
        .into(),
    );
    let root = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>pages});
    doc.trailer.set("Root", root);
    let mut bytes = vec![];
    doc.save_to(&mut bytes)?;
    let preview = inspect(&bytes, "a.pdf")?;
    assert_eq!(preview["pages"], 1);
    assert_eq!(preview["text"], "--- Page 1 ---\nPreview");
    assert!(inspect(b"broken", "a.pdf").is_err());
    let content = doc.add_object(Stream::new(
        dictionary! {},
        b"BT /F1 14 Tf 50 450 Td (Second page) Tj ET".to_vec(),
    ));
    let second = doc.add_object(dictionary! {"Type"=>"Page","Parent"=>branch,"Contents"=>content});
    doc.get_dictionary_mut(branch)?
        .set("Kids", vec![page.into(), second.into()]);
    doc.get_dictionary_mut(branch)?.set("Count", 2);
    doc.get_dictionary_mut(pages)?.set("Count", 2);
    bytes.clear();
    doc.save_to(&mut bytes)?;
    let selected_page = selected(&bytes, "a.pdf", json!({"pages":[2,2]}))?;
    assert_eq!(selected_page["text"], "--- Page 2 ---\nSecond page");
    assert_eq!(selected_page["pages"], 2);
    assert_eq!(selected_page["truncated"], false);
    let result = selected(&bytes, "a.pdf", json!({"query":"second","pages":[2]}))?;
    assert_eq!(result["matches"], json!([{"page":2,"text":"Second page"}]));
    assert_eq!(result["truncated"], false);
    let miss = selected(&bytes, "a.pdf", json!({"query":"second","pages":[1]}))?;
    assert_eq!(miss["matches"], json!([]));
    assert!(selected(&bytes, "a.pdf", json!({"pages":[1,3]})).is_err());
    Ok(())
}

#[test]
fn pdf_budget_includes_repeated_contents_pages_and_font_maps() -> Result<()> {
    use lopdf::{Document, Stream, dictionary};
    let pdf_with_limit =
        |data: &[u8], limit| super::pdf_with_limit(data, limit, &Selection::default());
    let mut doc = Document::with_version("1.5");
    let pages = doc.new_object_id();
    let font =
        doc.add_object(dictionary! {"Type"=>"Font","Subtype"=>"Type1","BaseFont"=>"Courier"});
    const SIZE: usize = 64 * 1024;
    let mut repeated = Stream::new(dictionary! {}, vec![b' '; SIZE]);
    repeated.compress()?;
    assert!(repeated.is_compressed());
    let repeated = doc.add_object(repeated);
    let page = doc.add_object(
        dictionary! {"Type"=>"Page","Parent"=>pages,"Contents"=>repeated,
        "Resources"=>dictionary!{"Font"=>dictionary!{"F1"=>font}}},
    );
    doc.objects.insert(
        pages,
        dictionary! {"Type"=>"Pages","Kids"=>vec![page.into()],"Count"=>1}.into(),
    );
    let root = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>pages});
    doc.trailer.set("Root", root);
    let mut bytes = vec![];
    doc.save_to(&mut bytes)?;
    assert!(pdf_with_limit(&bytes, SIZE / 2).is_err());
    assert!(pdf_with_limit(&bytes, SIZE + 1).is_ok());

    doc.get_dictionary_mut(page)?
        .set("Contents", vec![repeated.into(); 2]);
    bytes.clear();
    doc.save_to(&mut bytes)?;
    assert!(pdf_with_limit(&bytes, SIZE + 1).is_err());

    doc.get_dictionary_mut(page)?.set("Contents", repeated);
    let second = doc.add_object(dictionary! {"Type"=>"Page","Parent"=>pages,"Contents"=>repeated});
    doc.get_dictionary_mut(pages)?
        .set("Kids", vec![page.into(), second.into()]);
    doc.get_dictionary_mut(pages)?.set("Count", 2);
    bytes.clear();
    doc.save_to(&mut bytes)?;
    assert!(pdf_with_limit(&bytes, SIZE + 1).is_err());
    assert!(pdf_with_limit(&bytes, 2 * (SIZE + 1)).is_ok());

    doc.get_dictionary_mut(font)?.set("ToUnicode", repeated);
    bytes.clear();
    doc.save_to(&mut bytes)?;
    assert!(pdf_with_limit(&bytes, 2 * (SIZE + 1)).is_err());
    Ok(())
}

pub(crate) fn installed() -> bool {
    ["ffmpeg", "ffprobe"]
        .iter()
        .all(|bin| crate::decoder::command(bin).is_ok())
}

pub(crate) async fn generate(name: &str, args: &[&str]) -> Result<Vec<u8>> {
    let dir = tempfile::tempdir()?;
    let file = dir.path().join(name);
    let mut cmd = crate::decoder::command("ffmpeg")?;
    cmd.args(["-v", "error", "-nostdin", "-filter_threads", "1"])
        .args(args)
        .args(["-threads", "1"]);
    let status =
        tokio::time::timeout(std::time::Duration::from_secs(15), cmd.arg(&file).status()).await??;
    ensure!(status.success(), "Could not generate test media.");
    Ok(std::fs::read(file)?)
}

async fn clip(input: &str, filter: &str, offset: bool, gif: bool) -> Result<Vec<u8>> {
    let mut args = Vec::new();
    if offset {
        args.extend(["-itsoffset", "0.5"]);
    }
    args.extend(["-f", "lavfi", "-i", input]);
    if offset {
        args.extend([
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=8000:cl=mono:d=2",
            "-c:a",
            "aac",
        ]);
    }
    args.extend(["-vf", filter, "-fps_mode", "vfr"]);
    if !gif {
        args.extend(["-c:v", "mpeg4", "-g", "8"]);
    }
    generate(if gif { "sample.gif" } else { "sample.mp4" }, &args).await
}

#[tokio::test]
async fn vfr_held_frame_and_manifest_round_trip() -> Result<()> {
    if !installed() {
        return Ok(());
    }
    let bytes = clip(
        "color=c=gray:s=320x180:r=60:d=8",
        "select='gte(t,7)+lt(t,7)*not(mod(n,12))'",
        false,
        false,
    )
    .await?;
    let overview = video(&bytes, &Media::default()).await?;
    assert_eq!(overview.data["selection"], "adaptive");
    assert_eq!(overview.data["frames"], 2);
    assert_eq!(overview.data["frame_manifest"][1]["time_sec"], 7.983333);
    for (at, expected) in [
        (0.0, 0.0),
        (2.09, 2.0),
        (7.997, 7.983333),
        (7.983333, 7.983333),
    ] {
        let frame = video(
            &bytes,
            &Media {
                at_sec: Some(at),
                ..Default::default()
            },
        )
        .await?;
        assert_eq!(frame.data["selection"], "frame");
        assert_eq!(frame.data["time_sec"], expected);
        assert_eq!(
            frame.data["frame_manifest"][0]["bbox"],
            json!([0, 0, 320, 180])
        );
    }
    Ok(())
}

#[tokio::test]
async fn interval_and_short_overlay_have_real_pts_and_bboxes() -> Result<()> {
    if !installed() {
        return Ok(());
    }
    let bytes = clip(
        "color=c=gray:s=320x180:r=30:d=8",
        "drawbox=x=80:y=50:w=120:h=50:c=red:t=fill:enable='between(t,2.733,2.79)'",
        false,
        false,
    )
    .await?;
    let adaptive = video(&bytes, &Media::default()).await?;
    assert_eq!(adaptive.data["frames"], 3);
    let flash = &adaptive.data["frame_manifest"][1];
    assert!((2.733..2.79).contains(&flash["time_sec"].as_f64().unwrap()));
    let sheet = image::load_from_memory(&adaptive.images[0])?.into_rgb8();
    let bbox = flash["bbox"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_u64().unwrap() as u32)
        .collect::<Vec<_>>();
    let pixel = sheet.get_pixel((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2);
    assert!(pixel[0] > pixel[2].saturating_add(100));
    assert!(
        (bbox[3]..bbox[3] + 30)
            .any(|y| (bbox[2] - 102..bbox[2]).any(|x| sheet.get_pixel(x, y)[0] > 190))
    );
    let out = video(
        &bytes,
        &Media {
            start_sec: Some(2.1),
            end_sec: Some(7.1),
            frames: Some(16),
            ..Default::default()
        },
    )
    .await?;
    assert_eq!(out.data["selection"], "uniform");
    assert_eq!(out.data["frames"], 16);
    assert_eq!(out.data["frame_manifest"][0]["time_sec"], 2.1);
    assert_eq!(out.data["frame_manifest"][15]["time_sec"], 7.066667);
    let jpeg = image::load_from_memory(&out.images[0])?;
    assert!(jpeg.width().max(jpeg.height()) <= 1664);
    assert_eq!(out.data["width"], jpeg.width());
    assert_eq!(out.data["height"], jpeg.height());
    Ok(())
}

#[tokio::test]
async fn display_aspect_and_submillisecond_round_trip() -> Result<()> {
    if !installed() {
        return Ok(());
    }
    let bytes = clip("testsrc2=s=160x90:r=30:d=1", "setsar=2/1", false, false).await?;
    let out = video(
        &bytes,
        &Media {
            frames: Some(3),
            start_sec: Some(0.03),
            end_sec: Some(0.12),
            ..Default::default()
        },
    )
    .await?;
    for (i, t) in [0.033333, 0.066667, 0.1].into_iter().enumerate() {
        let tile = &out.data["frame_manifest"][i];
        assert_eq!(tile["time_sec"], t);
        let shot = video(
            &bytes,
            &Media {
                at_sec: Some(t),
                ..Default::default()
            },
        )
        .await?;
        assert_eq!(shot.data["time_sec"], t);
        assert_eq!(shot.data["timecode"], tile["timecode"]);
        assert_eq!(
            shot.data["frame_manifest"][0]["bbox"],
            json!([0, 0, 320, 90])
        );
    }
    Ok(())
}

#[tokio::test]
async fn offsets_sparse_seeks_still_size_and_animation() -> Result<()> {
    if !installed() {
        return Ok(());
    }
    let shifted = clip("testsrc2=s=240x136:r=8:d=1", "null", true, false).await?;
    let out = video(
        &shifted,
        &Media {
            frames: Some(3),
            ..Default::default()
        },
    )
    .await?;
    assert_eq!(out.data["has_audio"], true);
    assert_eq!(out.data["frame_manifest"][0]["time_sec"], 0.5);
    assert_eq!(out.data["frame_manifest"][2]["time_sec"], 1.375);
    assert!(
        video(
            &shifted,
            &Media {
                at_sec: Some(0.1),
                ..Default::default()
            }
        )
        .await
        .is_err()
    );
    let long = clip("color=c=gray:s=96x160:r=2:d=61", "null", false, false).await?;
    let sparse = video(&long, &Media::default()).await?;
    assert_eq!(sparse.data["selection"], "sparse");
    assert_eq!(sparse.data["frames"], 2);
    assert_eq!(sparse.data["frame_manifest"][1]["time_sec"], 60.5);
    let big = clip("color=c=gray:s=3200x1800:r=2:d=1", "null", false, false).await?;
    let still = video(
        &big,
        &Media {
            at_sec: Some(0.62),
            ..Default::default()
        },
    )
    .await?;
    assert_eq!(still.data["time_sec"], 0.5);
    assert_eq!(
        still.data["frame_manifest"][0]["bbox"],
        json!([0, 0, 2560, 1440])
    );
    let gif = clip("testsrc2=s=160x96:r=8:d=2", "null", false, true).await?;
    let animation = video(&gif, &Media::default()).await?;
    assert_eq!(animation.data["selection"], "adaptive");
    assert!(animation.data["frames"].as_u64().unwrap() >= 4);
    Ok(())
}

#[tokio::test]
async fn unindexed_transport_windows_and_audio_cover_art() -> Result<()> {
    if !installed() {
        return Ok(());
    }
    let transport = generate(
        "sample.ts",
        &[
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x90:r=30:d=4",
            "-c:v",
            "mpeg2video",
            "-g",
            "15",
        ],
    )
    .await?;
    let window = video(
        &transport,
        &Media {
            frames: Some(2),
            start_sec: Some(2.8),
            end_sec: Some(2.95),
            ..Default::default()
        },
    )
    .await?;
    assert_eq!(window.data["frame_manifest"][0]["time_sec"], 2.8);
    assert_eq!(window.data["frame_manifest"][1]["time_sec"], 2.933333);
    let album = generate(
        "album.mp4",
        &[
            "-f",
            "lavfi",
            "-i",
            "color=c=gray:s=64x64:r=1:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=8000:cl=mono:d=1",
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-c:v",
            "mjpeg",
            "-frames:v",
            "1",
            "-disposition:v:0",
            "attached_pic",
            "-c:a",
            "aac",
        ],
    )
    .await?;
    let err = video(&album, &Media::default()).await.err().unwrap();
    assert!(err.to_string().starts_with("VIDEO_UNSUPPORTED"));
    Ok(())
}

#[tokio::test]
async fn rejects_playlists_corrupt_streams_and_excess_input() {
    if !installed() {
        return;
    }
    for payload in [
        "ffconcat version 1.0\nfile 'file:///nonexistent'\n",
        "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttps://invalid.invalid/seg.ts\n",
        "random",
    ] {
        let err = video(payload.as_bytes(), &Media::default())
            .await
            .err()
            .unwrap();
        assert!(err.to_string().starts_with("VIDEO_DECODE_FAILED"));
    }
    assert!(
        video(&vec![0; INPUT_LIMIT + 1], &Media::default())
            .await
            .is_err()
    );
}
