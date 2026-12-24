# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = ["tiktoken==0.14.0"]
# ///
"""Run with uv run benchmarks/run.py. Upstreams use separate, locked environments."""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import tiktoken

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "benchmarks"
UPSTREAMS = {
    "chigwell": ("chigwell/telegram-mcp", "97be3583c30b20e7f26e49803a1f6b71b5c4af13"),
    "dryeab": ("dryeab/mcp-telegram", "653a1ed43c4927b28b4060e6759d3c4009d5ea00"),
    "fast": ("leshchenko1979/fast-mcp-telegram", "bf055a618f6e8fc2cb8740fb4cb137916d49a906"),
}
CASES = [(1, 1), (1, 10), (8, 1), (8, 10)]


def checkout(adapter, repo, sha):
    source = BUILD / adapter
    if not (source / ".git").exists():
        subprocess.run(["git", "init", "-q", source], check=True)
        subprocess.run(
            ["git", "fetch", "-q", "--depth=1", f"https://github.com/{repo}.git", sha], cwd=source, check=True
        )
        subprocess.run(["git", "checkout", "-q", "--detach", sha], cwd=source, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    if head != sha or subprocess.check_output(["git", "status", "--porcelain"], cwd=source):
        raise RuntimeError(f"Expected clean {repo} at {sha}. Move {source} aside and rerun.")
    return source


def prepare(adapter):
    source = checkout(adapter, *UPSTREAMS[adapter]) if adapter in UPSTREAMS else ROOT
    env_dir = (BUILD if source == ROOT else source) / ".venv"
    options = ["--locked"] if source == ROOT else ["--frozen", "--no-dev", "--no-install-project"]
    subprocess.run(
        ["uv", "sync", "--quiet", "--python", "3.13", *options],
        cwd=source,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(env_dir)},
        check=True,
    )
    return source, env_dir / "bin/python"


def capture(source, python, adapter, chats, limit):
    # No inherited Telegram configuration, real session directory or server process.
    with TemporaryDirectory(dir=BUILD) as home:
        subprocess.run(
            [
                python,
                ROOT / "benchmarks/worker.py",
                adapter,
                str(chats),
                str(limit),
            ],
            cwd=home,
            env={
                "HOME": home,
                "XDG_STATE_HOME": home,
                "TZ": "UTC",
                "PATH": os.environ["PATH"],
                "PYTHONPATH": os.pathsep.join(map(str, (source, source / "src"))),
            },
            check=True,
        )
        trace = Path(home) / "trace.json"
        trace = trace.replace(BUILD / f"{adapter}-{chats}x{limit}.json")
        return json.loads(trace.read_text())


def score(trace, encoding):
    def json_tokens(value):
        return len(encoding.encode_ordinary(json.dumps(value, ensure_ascii=False, separators=(",", ":"))))

    tools, calls = trace["tools"], trace["calls"]
    request = sum(json_tokens({"name": name, "arguments": args}) for name, args, _ in calls)
    response = sum(len(encoding.encode_ordinary(text)) for _, _, blocks in calls for text in blocks)
    return {
        "tools": len(tools),
        "catalog": json_tokens(tools),
        "calls": len(calls),
        "requests": request,
        "responses": response,
        "total": request + response,
    }


def main():
    BUILD.mkdir(parents=True, exist_ok=True)
    encoding = tiktoken.get_encoding("o200k_base")
    results = {}
    for adapter in ("local", *UPSTREAMS, "full"):
        source, python = prepare(adapter)
        results[adapter] = {}
        for chats, limit in CASES:
            case = f"{chats}x{limit}"
            stats = score(capture(source, python, adapter, chats, limit), encoding)
            results[adapter][case] = stats
            print(f"{adapter:10} {case:5} {stats}", flush=True)

    (BUILD / "results.json").write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    main()
