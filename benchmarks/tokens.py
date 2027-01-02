# /// script
# requires-python = ">=3.12"
# dependencies = ["tiktoken==0.14.0"]
# ///
"""Measure the same synthetic tool calls in 0.4.0 and the working tree."""

import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import tiktoken

ROOT = Path(__file__).resolve().parents[1]
BASE = "fda9f04b50bea26a8332dc6ab579482b9486dcac"
TEST = Path("src/history/tests/pagination/token_bench.rs")


def baseline(directory):
    archive = subprocess.check_output(
        ["git", "archive", BASE, "src", "Cargo.toml", "Cargo.lock", "CHANGELOG.md"], cwd=ROOT
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(directory, filter="data")
    (directory / "benchmarks").mkdir()
    for name in [TEST, "benchmarks/inbox.txt", "benchmarks/conversation.tsv"]:
        shutil.copyfile(ROOT / name, directory / name)
    with (directory / TEST.parent.with_suffix(".rs")).open("a") as source:
        source.write("\nmod token_bench;\n")


def capture(directory, encoding):
    env = os.environ.copy()
    if directory == ROOT:
        env.pop("TDOTME_BENCH_BASELINE", None)
    else:
        env["TDOTME_BENCH_BASELINE"] = "1"
        env["CARGO_TARGET_DIR"] = str(directory / "target")
    run = subprocess.check_output(
        [
            "cargo",
            "test",
            "--quiet",
            "--locked",
            "--lib",
            "--",
            "--exact",
            "history::tests::pagination::token_bench::capture",
            "--ignored",
            "--nocapture",
        ],
        cwd=directory,
        env=env,
        encoding="utf-8",
    )
    data, sizes = {}, {}
    for line in run.splitlines():
        if line.startswith("tokens\t"):
            _, name, request, response = line.split("\t")
            body = json.loads(response)
            if name == "instructions":
                response = body
            if request:
                assert body["ok"] and not body["data"].get("errors"), name
                assert not body["meta"].get("trimmed_for_max_bytes"), name
            data[name] = body
            sizes[name] = [len(encoding.encode_ordinary(s)) for s in (request, response)]
    return data, sizes


def messages(group):
    if "messages" in group:
        yield from group["messages"]
        return
    for values in group["rows"]:
        row = dict(zip(group["columns"], values, strict=True))
        if "day_utc" in group:
            row["date_utc"] = f"{group['day_utc']}T{row.pop('time')}Z"
        if "senders" in group:
            row.update(group["senders"][str(row["sender_id"])])
        yield row


def code_blocks(message):
    for block in message.get("code", []):
        if "text" in block:
            text = block["text"]
        else:
            start = block["offset"]
            end = start + block["length"]
            assert 0 <= start < end <= len(message["text"])
            text = message["text"][start:end]
        yield block["language"], block.get("inline", False), text


def evidence(result, selected=False):
    data = result["data"]
    if "results" in data:
        groups = data["results"].values()
    else:
        groups = data.get("chats", [data])
    for group in groups:
        for msg in messages(group):
            key = group["chat_id"], msg["id"], msg["text"]
            if selected:
                yield key
                continue
            media = msg.get("media") or {}
            yield (
                *key,
                group.get("account", result["meta"].get("account")),
                msg["date_utc"],
                msg["sender_id"],
                msg["sender"],
                msg["sender_username"],
                msg["out"],
                msg.get("reply_to"),
                msg.get("topic_id"),
                msg.get("link"),
                tuple(code_blocks(msg)),
                media.get("type"),
                media.get("source_id"),
                media.get("mime_type"),
                media.get("file_size"),
            )


def verify(before, after):
    assert {t["name"] for t in before["schema"]["tables"]} == set(after["schema"]["tables"])
    for key in ["identity", "coverage", "fts_join", "fts_hint"]:
        assert before["schema"][key] == after["schema"][key], key
    for key, result in after.items():
        if key.endswith(".rows"):
            data = result["data"]
            for group in data.get("chats", [data]):
                assert "messages" not in group and "columns" in group and "rows" in group, key
                if key == "select.rows":
                    assert group["columns"] == ["id", "text"]
    workloads = {"empty": 0, "one": 1, "short": 30, "long": 30, "inbox": 80, "notes": 10, "code": 1}
    for name, count in workloads.items():
        expected = list(evidence(before[name]))
        assert len(expected) == count
        assert before[name] == after[f"{name}.full"], name
        for key in [name, f"{name}.rows"]:
            assert list(evidence(after[key])) == expected, key
            assert after[key]["meta"]["truncated"] == before[name]["meta"]["truncated"], key
            assert after[key]["data"].get("batch_transcribe") == before[name]["data"].get("batch_transcribe")
    selected = list(evidence(before["inbox"], selected=True))
    for response in [before["batch.select"], after["batch.select"], after["select"], after["select.rows"]]:
        assert list(evidence(response, selected=True)) == selected
    cursors = [c["next_before_id"] for c in before["inbox"]["data"]["chats"]]
    for key in ["inbox", "inbox.rows", "select", "select.rows"]:
        assert [c["next_before_id"] for c in after[key]["data"]["chats"]] == cursors, key
    steps = after["batch.select"]["data"]["results"].values()
    assert [step["next_before_id"] for step in steps] == cursors
    for trace in [before, after]:
        assert trace["count"]["data"]["results"]["answer"]["rows"] == [[30]]
        assert len(trace["catalog"]) == 15
        assert {a["label"] for a in trace["health"]["data"]["accounts"] if a["ready"]} == {
            "agency",
            "personal",
            "work",
        }
    assert "h" not in after["count"]["data"]["results"]


def main():
    encoding = tiktoken.get_encoding("o200k_base")
    with tempfile.TemporaryDirectory(prefix="tdotme-baseline-") as temp:
        baseline(Path(temp))
        old, base = capture(Path(temp), encoding)
    new, current = capture(ROOT, encoding)
    verify(old, new)
    print("case              0.4.0   request   response   total   savings")
    for case, (sent, received) in current.items():
        key = (
            "batch.select" if case.startswith("select") else case.removesuffix(".full").removesuffix(".rows")
        )
        previous = sum(base[key])
        total = sent + received
        print(f"{case:16} {previous:6} {sent:9} {received:10} {total:7} {1 - total / previous:9.2%}")


if __name__ == "__main__":
    main()
