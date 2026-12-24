"""Guided setup for the per-user installation. Never edit an MCP client's files."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import chdir
from pathlib import Path

from rich.console import Console
from rich.highlighter import JSONHighlighter
from rich.text import Text
from telethon import errors

from tg_mcp.cli_wizard import (
    SUPPORTED_CLIENTS,
    ConfigMode,
    DoctorReport,
    _shell_quote,
    render_client_config,
    run_doctor,
    run_init,
)

_ACCENT = "bold #ff671c"
_SUCCESS = "bold #36b986"
_CLIENT_NAMES = {
    "claude-code": "Claude Code",
    "claude-desktop": "Claude Desktop",
    "cursor": "Cursor",
    "codex": "Codex",
    "t3-code": "T3 Code",
    "all": "All clients",
}


def _step(console: Console, index: int, title: str) -> None:
    console.print()
    console.print(Text.assemble((f"  {index:02}  ", _ACCENT), (title, "bold")))
    console.print()


def _client_choice(console: Console) -> str:
    clients = (*SUPPORTED_CLIENTS, "all")
    for number, name in enumerate(clients, 1):
        console.print(Text.assemble((f"      {number}   ", _ACCENT), _CLIENT_NAMES[name]))
    console.print()
    while True:
        reply = (
            console.input(Text("      Client number or name [all]  ", style="bold")).strip().lower() or "all"
        )
        for number, name in enumerate(clients, 1):
            if reply in {str(number), name, _CLIENT_NAMES[name].lower()}:
                return name
        console.print(f"      Choose a number from 1 to {len(clients)}.", style="yellow")


def _checks(console: Console, report: DoctorReport, env_file: Path) -> ConfigMode | None:
    for check in report.checks:
        if check.status == "FAIL" or (check.status == "WARN" and check.name in {"env_file", "sessions"}):
            message = (
                "Could not load the Telegram settings in .env." if check.name == "config" else check.summary
            )
            console.print(f"      {message}", style="red" if check.status == "FAIL" else "yellow")
            if check.status == "FAIL" and check.name == "sessions":
                console.print("      Sign in again with tg-mcp auth --account NAME in the config folder.")
    if not report.ok:
        console.print("      Check the files above, then run tg-mcp setup again.")
        console.print(
            f"      tg-mcp doctor --offline --env-file {_shell_quote(str(env_file))}", soft_wrap=True
        )
        return None

    details = next(check.details for check in report.checks if check.name == "config")
    count = len(details["accounts"])
    console.print(
        Text.assemble(
            ("      OK  ", _SUCCESS),
            f"{count} account{'s' if count != 1 else ''}  /  sessions and storage checked offline",
        )
    )
    if any(c.status == "WARN" and c.name in {"ffmpeg", "ffprobe"} for c in report.checks):
        console.print("      Install FFmpeg with ffprobe for video frames (optional).", style="dim")
    if not details["allowed_chat_rules_count"]:
        console.print("      Your client can read all cloud chats.")
        console.print("      Limit access with TELEGRAM_ALLOWED_CHAT_IDS in .env.", style="dim")
    return "http" if details["transport"] == "http" and details["http_token_configured"] else "stdio"


def _setup(console: Console, client: str | None, env_file: Path) -> int:
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    directory = env_file.parent
    _step(console, 1, "Telegram")
    if any(p.is_symlink() or p.is_junction() for p in (directory, env_file)):
        console.print(f"      Check the linked configuration at {env_file}.", style="red")
        return 1
    if env_file.exists() and not env_file.is_file():
        console.print(f"      Expected a regular file at {env_file}.", style="red")
        return 1
    if env_file.is_file():
        console.print(f"      Using {env_file}", soft_wrap=True)
    elif not interactive:
        console.print("      Installed. Finish signing in from a terminal with")
        console.print(f"      tg-mcp setup{' --client ' + client if client else ''}", style=_ACCENT)
        return 0
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (directory / "personal.session").is_symlink():
            console.print("      Check the linked personal.session file before signing in.", style="red")
            return 1
        console.print(f"      Private files go in {directory}", soft_wrap=True)
        console.print()

        def message(value: str) -> None:
            if "\n" in value:
                # Segno uses the foreground for the light squares, even on a light terminal.
                console.print(value, style="white on black", soft_wrap=True)
            else:
                console.print(f"      {value}")

        def prompt(value: str, *, hidden: bool = False) -> str:
            return console.input(Text(f"      {value}", style="bold"), password=hidden)

        result = asyncio.run(
            run_init(
                env_file=env_file,
                account="personal",
                guided=True,
                input_fn=prompt,
                secret_fn=lambda value: prompt(value, hidden=True),
                print_fn=message,
            )
        )
        console.print(f"      Signed in as {result.account}.", style=_SUCCESS)

    _step(console, 2, "Local checks")
    # Relative paths in older .env files were resolved from the installer's working directory.
    with chdir(directory):
        report = asyncio.run(run_doctor(env_file=env_file, offline=True))
    mode = _checks(console, report, env_file)
    if not mode:
        return 1

    _step(console, 3, "Connect your client")
    if not client:
        client = _client_choice(console) if interactive else "all"
    if mode == "http":
        console.print("      Start one shared server. Use the private token from your .env in the client.")
        console.print(
            f"      tg-mcp serve --transport http --env-file {_shell_quote(str(env_file))}", soft_wrap=True
        )
    else:
        console.print("      Use one stdio client at a time. It starts the server for you.")
    console.print()

    # Soft wrapping leaves long commands and JSON values intact when copied.
    snippet = render_client_config(client, mode=mode, env_file=env_file)
    highlight = JSONHighlighter()
    for line in snippet.splitlines():
        if line.startswith("## "):
            console.print(line, style=_ACCENT, soft_wrap=True)
        else:
            console.print(highlight(line) if line.startswith((" ", "{", "}")) else line, soft_wrap=True)
    console.print()
    console.print("      After connecting, ask your agent to check Telegram health.", style="bold")
    return 0


def run_setup_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="tg-mcp setup",
        description="Sign in once, check ~/.config/tg-mcp offline and print the client settings.",
        allow_abbrev=False,
    )
    parser.add_argument("--client", choices=(*SUPPORTED_CLIENTS, "all"), help="Skip the client picker.")
    args = parser.parse_args(argv)
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb"
    console = Console(color_system="auto" if color else None, markup=False, emoji=False, highlight=False)
    env_file = Path.home() / ".config" / "tg-mcp" / ".env"
    try:
        return _setup(console, args.client, env_file)
    except (KeyboardInterrupt, EOFError):
        console.print("\n      Setup paused. Run tg-mcp setup to continue.")
        return 130
    except errors.ApiIdInvalidError:
        message = "Check your API ID and hash at https://my.telegram.org/apps."
    except (errors.PhoneCodeInvalidError, errors.PhoneCodeExpiredError):
        message = "Telegram rejected the login code. Use the latest code on your next attempt."
    except errors.PasswordHashInvalidError:
        message = "Telegram rejected the two-step verification password."
    except errors.FloodWaitError as exc:
        message = f"Telegram asked you to wait {exc.seconds} seconds before retrying."
    except PermissionError:
        message = f"Check your permissions for {env_file.parent}."
    except FileExistsError:
        message = "Another process created the configuration during login. Your files were preserved."
    except Exception as exc:
        # Login exceptions can contain credentials or server responses.
        message = f"Setup stopped ({type(exc).__name__}). Check your connection and {env_file}."
    console.print(f"      {message}", style="red")
    console.print("      Run tg-mcp setup to try again.")
    return 1
