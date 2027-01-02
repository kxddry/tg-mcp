# Voice transcription

## OpenAI and Telegram

The standard build includes OpenAI-compatible transcription and Telegram Premium. It has no local inference engine or model downloads. Existing profiles with a speech API key keep using their configured endpoint and model. Telegram Ogg voice notes can go directly to the configured endpoint without FFmpeg, a download directory or Premium.

To set up a new profile, run `tdotme setup` in a private terminal, open **Voice transcription**, choose `external`, verify the service URL and enter the key at the hidden prompt. Choose `telegram` for Premium recognition on read, or `off` to stop new transcription. Enter keeps the current settings. Full inspection and explicit recognition can incur external provider fees.

## Optional local speech

On Linux or macOS choose the separate `tdotme-local-<target>` release with `bash install.sh --local-asr` when available. The installer and self-updater preserve that choice. For a build from source, including Windows, use Git, stable Rust, CMake and a C++ toolchain.

```sh
cargo build --release --locked --features local-asr
target/release/tdotme setup
```

Install FFmpeg on the server. In **Voice transcription**, choose `local`, enter the expected languages, choose a model and confirm its download. The local build keeps using your existing provider until you change it. Skipping the group or declining the download preserves the voice settings. To install a model directly without a terminal or Telegram login, pass the model ID and language codes.

```sh
tdotme setup --env-file "$HOME/.config/tdotme/.env" --local-model parakeet_ultra --languages ru,en
```

This command explicitly installs and selects one model, and turns off Telegram recognition on read. Switching providers clears incompatible background rules. A key left in the profile cannot trigger an upload in local mode. Restart your server when ready. Check for environment overrides, especially `TG_DATA_DIR`. In `health.data.speech`, `local_asr` reports build support and `provider` reports what media requests actually use.

## Local catalog

The [catalog](../src/models/catalog.rs) uses [Hex 3.9.1's pinned files](https://github.com/anomalyco/hex/blob/v3.9.1/src/transcription/artifacts.rs), [language hints](https://github.com/anomalyco/hex/blob/v3.9.1/src/transcription/definitions.rs) and [language-specific choices](https://github.com/anomalyco/hex/blob/v3.9.1/src/transcription/models.rs#L239-L322). For Auto and mixed European speech, tdotme offers [VoiceInk's Parakeet Ultra pick](https://tryvoiceink.com/docs/recommended-models) first. Hex lists Ultra under Labs. See the [Hex license](../src/models/HEX-LICENSE).

| ID | Download | Language selection and weights |
| --- | ---: | --- |
| `parakeet_ultra` | 706.1 MiB | Auto or a mix such as `ru,en`. [Moondream's Parakeet Ultra](https://huggingface.co/handy-computer/parakeet-ultra-gguf) covers 25 European languages. CC BY 4.0. |
| `parakeet_v3` | 705.3 MiB | [NVIDIA Parakeet TDT v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3), the same 25 languages. CC BY 4.0. |
| `parakeet_unified_en` | 697.5 MiB | English only (`en`). [NVIDIA Open Model License](https://huggingface.co/handy-computer/parakeet-unified-en-0.6b-gguf). |
| `gigaam_v3` | 261.0 MiB | Russian only (`ru`). [GigaAM v3 E2E](https://huggingface.co/handy-computer/gigaam-v3-e2e-rnnt-gguf), MIT. |
| `cohere_transcribe_2_nano` | 503.3 MiB | [Cohere Transcribe 2 Nano](https://huggingface.co/handy-computer/cohere-transcribe-2.0-nano-gguf), 14 languages including Arabic, Japanese and Chinese. Apache 2.0. |
| `cohere_transcribe_2` | 2243.4 MiB | [Cohere Transcribe 2](https://huggingface.co/handy-computer/cohere-transcribe-2.0-gguf), the larger model for the same 14 languages. Apache 2.0. |
| `qwen3_asr_06_b` | 811.0 MiB | [Qwen3-ASR 0.6B](https://huggingface.co/Qwen/Qwen3-ASR-0.6B), 30 languages. Text only in this runtime. Apache 2.0. |
| `tinyasr` | 33.7 MiB | Separate source feature. English, Russian and Ukrainian with Silero VAD. GPL-3.0-or-later. |

The wizard lists models that cover every selected language. Parakeet v3 and Ultra infer speech from the recording. A list such as `ru,en` filters the menu and leaves automatic recognition enabled. A single language supplies a hint to models that accept one. If a previous local model is unavailable, choose a new one in setup. Existing `gigaam-v4` profiles can still run with their installed weights. A missing model never causes a silent switch to another provider.

The local build uses [transcribe.cpp](https://docs.rs/transcribe-cpp/0.6.0/transcribe_cpp/) with Q8_0 GGUF files on CPU or Metal on macOS. It reuses Hex's [timed transcription approach](https://github.com/anomalyco/hex/blob/v3.9.1/src/transcription/local_transcriber.rs#L956-L1011), including cuts near pauses and timestamps relative to the original clip. The model loads on first use. A server serializes local jobs. Allow RAM for the model, decoder and up to an hour of 16 kHz audio, about 220 MiB of float samples at the limit. The input limit is 25 MiB. For longer jobs tune `TELEGRAM_TOOL_TIMEOUT_SECONDS` (default 55) and the MCP client's timeout. Video extraction also needs `ffprobe`.

### Telegram and TinyASR

[Telegram's Android client](https://github.com/DrKLO/Telegram/blob/master/TMessagesProj/src/main/java/org/telegram/ui/Dictation/DictationAsr.java) and [Desktop client](https://github.com/telegramdesktop/tdesktop/blob/dev/Telegram/SourceFiles/speech/speech_transcriber.cpp) use TinyASR for on-device speech. [Telegram's model card](https://huggingface.co/TelegramMessenger/TinyASR) describes 38 INT4 language packs covering 75 languages and script variants. This build offers the `en-ru-uk.tzf.gz` pack and `silero_vad.onnx.gz`. The Rust loader handles both. TinyLID and paragraph formatting are optional upstream components and are omitted here.

[TinyASR code and models](https://github.com/dkaraush/tinyasr#license) are GPL-3.0-or-later. They are opt-in for source builds. Review the license before distributing a combined binary. The pinned [0.1.0 file API](https://docs.rs/crate/tinyasr/0.1.0/source/src/file.rs) supports per-fragment language selection. The [newer upstream API](https://github.com/dkaraush/tinyasr/blob/39021c5372df3d311c9968583c60331e03ab097b/src/file.rs) uses a single primary language. The bundled catalog pins weights compatible with the crate.

```sh
cargo build --release --locked --features tinyasr
target/release/tdotme setup --local-model tinyasr --languages ru,en
```

Use the same feature-enabled executable to serve that profile. Before returning to the standard binary, select `external`, `telegram` or `off` in setup. TinyASR builds update from source. [Telegram's cloud API](https://core.telegram.org/api/transcribe) has separate eligibility and quota rules. tdotme keeps its Premium check and leaves free Telegram trial quotas untouched.

## Installation and recovery

Setup shows download sizes, asks for confirmation interactively, and verifies the exact length and SHA-256 from the [pinned catalog](../src/models.rs). It stages each file beside its destination under `TG_DATA_DIR/models` before an atomic rename. Allow enough space for a replacement alongside any damaged file. Repeat setup after an interruption. Valid files are reused, damaged files are fetched again and incomplete data never becomes the selected model. A failed installation leaves the previous voice settings in place. Use `tdotme doctor --offline` to check the local model and FFmpeg path without connecting to Telegram. Before login, the session check will still fail. The server verifies the files again when loading the model. Inference never downloads models or switches to a cloud endpoint after an error.

## Cloud, history and automation

- **Cloud.** Choose `external`, verify the service URL and enter the key at the hidden prompt. The default endpoint is OpenAI's `/v1/audio/transcriptions` with `whisper-1`. Existing profiles with a key and no provider setting keep this behavior. An explicit `media` transcription or full inspection can upload audio and incur fees. A new endpoint needs a new key. Check any inherited environment credentials.
- **History.** `messages` returns cached text by default. For missing voice and round video notes, use the authorized [batch calls](agents.md#pick-the-shortest-route) in `data.batch_transcribe` with up to 10 `msg_ids` each. Passing `transcript_source` in `include` just labels a result. `TELEGRAM_TRANSCRIBE_ON_READ=true` only invokes Telegram Premium, with a five-request, five-second budget per read. It never uploads audio to the external provider.
- **Background.** Opt in separately for incoming voice and round video notes. Set `TG_MIRROR_AUTO_STT=default:123` and `TG_MIRROR_AUTO_STT_PROVIDER=local` for one chat, or use `default:123:7` for a topic. For cloud processing, use `external` for both media and background. Background jobs require sync, `media` and chat access. Only the Telegram provider supports account-wide selectors in a hand-written profile.
- **Cache.** Reuse the text across calls. A timed request may need another cloud call if the cache lacks segments. After an uncertain upload, wait for the retry guard and check the cache. Use `force` only for an intentional replacement. See the [tool contract](../SPEC.md#inspection-and-speech) and [network policy](../SECURITY.md#telegram-and-speech-providers).

### Read only the speech you need

Direct `messages` and `media` calls use compact replies by default. History groups missing notes in `data.batch_transcribe` once per account, chat and topic, in chunks of up to ten. Transcription results keep the text, source coordinates, model and cache status. Use `format="full"` for individual history hints or the original attachment metadata.

For a single message or story, `segments_only=true` on `transcribe` or full `inspect` requests timings and omits the duplicate transcript. Check `segments_complete`. It is true when the segment text reproduces the stored transcript after whitespace normalization. If false, read the cached transcript without timing options for the full wording. A request for missing timings can upload audio again. Use `timestamps=true` alone to receive both forms.

Video inspection with `at_sec`, `start_sec`, `end_sec` or `frames` skips audio uploads. Compact replies omit speech by default. Add `include_segments=true` to return available cached segments overlapping the selected time range. With only `frames`, this can include the whole recording. Full replies include cached segments by default.

### Recover a partial transcription

On a direct group call to an external provider, `meta.stopped_reason="timeout_budget"` means the server stopped early to return completed items. Match `data.items` and `data.errors` to the original inputs by zero-based `index`. If present, `meta.next_index` starts the unprocessed tail. Submit only that tail. An item marked `TRANSCRIBE_UNCONFIRMED` may already have incurred a charge. Check its cache separately.

The server guards each external upload for two minutes. While a recording is on hold, history shows `transcript_skipped="retry_later"` and the remaining `retry_in_sec` in place of a new transcription hint. Other recordings remain eligible. Wait for the hold to expire and check for cached text before considering a retry. The hold survives a restart with the same mirror.

## Test a build

The normal test suite requires no weights. For an optional integration test, use a disposable profile with the default tools and a synthetic Ogg/Opus clip. The test supplies bytes at the Telegram transport boundary and exercises transcription and cached reads with a disconnected account.

```sh
target/release/tdotme setup --env-file ./fixture/.env --local-model parakeet_ultra --languages ru,en
TDOTME_TEST_PROFILE=./fixture/.env TDOTME_TEST_OGG=./fixture/voice.ogg \
  cargo test --release --locked --features local-asr --lib local_voice_roundtrip -- --ignored
```
