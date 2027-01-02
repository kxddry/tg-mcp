use serde_json::Value;

// Called only on the final, unprojected media reply. Keep the original media
// records intact for verification, snapshot writes and references between steps.
pub(crate) fn compact(data: &mut Value) {
    let Some(fields) = data.as_object_mut() else {
        return;
    };
    if let Some(items) = fields.get_mut("items").and_then(Value::as_array_mut) {
        items.iter_mut().for_each(compact);
        fields.remove("count");
        fields.remove("labels");
        if fields.get("rate_limited_remaining").and_then(Value::as_u64) == Some(0) {
            fields.remove("rate_limited_remaining");
        }
        if let Some(grid) = fields.get_mut("grid").and_then(Value::as_object_mut) {
            grid.remove("width");
            grid.remove("height");
        }
        if let Some(errors) = fields.get_mut("errors").and_then(Value::as_array_mut) {
            errors.iter_mut().for_each(compact);
        }
        return;
    }

    if fields.contains_key("path") {
        // A download keeps its target and file information under media.
        if let Some(media) = fields.get_mut("media") {
            compact(media);
            if let Some(media) = media.as_object_mut() {
                media.remove("size");
            }
        }
        return;
    }
    if let Some(media) = fields.remove("media") {
        // Images have preview dimensions at the top level and may also have
        // different source dimensions in the otherwise duplicate record.
        for (key, original) in [("width", "original_width"), ("height", "original_height")] {
            if let Some(value) = media.get(key)
                && fields.get(key) != Some(value)
            {
                fields.insert(original.into(), value.clone());
            }
        }
    }
    for key in ["target", "target_type", "source_id"] {
        fields.remove(key);
    }
    if fields.get("topic_id").is_some_and(Value::is_null) {
        fields.remove("topic_id");
    }
    if let Some(Value::Array(frames)) = fields.remove("frame_manifest") {
        if !fields.contains_key("time_sec") {
            fields.insert(
                "frame_times_sec".into(),
                Value::Array(
                    frames
                        .into_iter()
                        .map(|mut frame| frame["time_sec"].take())
                        .collect(),
                ),
            );
        }
        fields.remove("timecode");
        fields.remove("ffmpeg_available");
    } else if fields.contains_key("transcript") || fields.contains_key("segments_complete") {
        for key in [
            "caption",
            "mime_type",
            "size",
            "width",
            "height",
            "filename",
        ] {
            fields.remove(key);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn image_preview_preserves_source_dimensions_once() {
        let mut data = json!({
            "type":"document", "chat_id":37, "msg_id":4, "target":"message_4",
            "width":1280, "height":640, "caption":"diagram", "topic_id":null,
            "media":{"type":"document","chat_id":37,"msg_id":4,"target":"message_4",
                "width":2560,"height":1280,"caption":"diagram","topic_id":null}
        });
        compact(&mut data);
        assert_eq!(
            data,
            json!({
                "type":"document", "chat_id":37, "msg_id":4, "caption":"diagram",
                "width":1280, "height":640, "original_width":2560, "original_height":1280
            })
        );
    }

    #[test]
    fn grouped_transcripts_keep_scope_failures_and_cache_status() {
        let mut data = json!({
            "action":"transcribe", "count":1, "rate_limited_remaining":2,
            "items":[{"account":"a","index":0,"chat_id":37,"msg_id":4,"topic_id":9,
                "target_type":"message","caption":"caption","source_id":33,"size":150,
                "transcript":"ok","cached":false,"model":"fixture"}],
            "errors":[{"account":"a","index":1,"msg_id":5,
                "error":{"code":"FLOOD_WAIT","retry_after_sec":45}}]
        });
        let error = data["errors"][0].clone();
        compact(&mut data);
        assert_eq!(
            data["items"][0],
            json!({
                "account":"a","index":0,"chat_id":37,"msg_id":4,"topic_id":9,
                "transcript":"ok","cached":false,"model":"fixture"
            })
        );
        assert_eq!(data["errors"][0], error);
        assert_eq!(data["rate_limited_remaining"], 2);
    }

    #[test]
    fn grids_keep_tile_mapping_and_actual_sample_times() {
        let mut sheet = json!({
            "labels":["message_7"], "width":320,"height":320,
            "grid":{"width":320,"height":320,"rows":1,"cols":1},
            "items":[{"tile":1,"target":"message_7","msg_id":7,"caption":"map"}]
        });
        compact(&mut sheet);
        assert_eq!(
            sheet["items"][0],
            json!({"tile":1,"msg_id":7,"caption":"map"})
        );
        assert_eq!(sheet["grid"], json!({"rows":1,"cols":1}));
        assert!(sheet.get("labels").is_none());
        let mut video = json!({
            "frame_manifest":[{"time_sec":0.0,"index":1},{"time_sec":4.3,"index":2}],
            "transcribe_skipped":"visual_only"
        });
        compact(&mut video);
        assert_eq!(
            video,
            json!({"frame_times_sec":[0.0,4.3],"transcribe_skipped":"visual_only"})
        );
    }
}
