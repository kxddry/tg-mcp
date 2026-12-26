"""Guided setup for the per-user installation and optional client registration."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import ExitStack, chdir
from pathlib import Path

from rich.console import Console
from rich.highlighter import JSONHighlighter
from rich.text import Text
from telethon import errors

from gramgrep import registration
from gramgrep.cli_wizard import (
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
    "more": "More clients via add-mcp",
    "all": "Print all built-in examples",
}


def _step(console: Console, index: int, title: str) -> None:
    console.print()
    console.print(Text.assemble((f"  {index:02}  ", _ACCENT), (title, "bold")))
    console.print()


def _client_choice(console: Console) -> str:
    clients = (*SUPPORTED_CLIENTS, "more", "all")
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


def _show_clients(console: Console, clients: dict[str, registration.Client]) -> list[registration.Client]:
    ordered = sorted(clients.values(), key=lambda client: (not client.detected, client.title.lower()))
    for i, client in enumerate(ordered, 1):
        console.print(
            Text.assemble(
                (f"      {i:2}  ", _ACCENT),
                client.title,
                (f"   {client.id}", "dim"),
                ("   detected" if client.detected else "", _SUCCESS),
            )
        )
    return ordered


def _register(console: Console, client_id: str, mode: ConfigMode, env_file: Path, *, confirm: bool) -> bool:
    if mode == "http":
        from gramgrep.cli_proxy import proxy_target

        try:
            proxy_target(env_file)
        except ValueError as exc:
            raise registration.RegistrationError(
                "Automatic HTTP setup requires a loopback server and token configured in .env."
            ) from exc
    with ExitStack() as stack:
        spec = registration.server_spec(env_file, mode)
        driver = None
        if client_id == "t3-code":
            from gramgrep.registration_t3 import t3_client

            client = t3_client(spec)
            console.print("      T3 Code will ask for Full access to register the server.")
        else:
            console.print("      Loading add-mcp…", style="dim")
            driver = stack.enter_context(registration.registry())
            clients = driver.clients(spec)
            if client_id == "more" and confirm:
                options = _show_clients(console, clients)
                while True:
                    reply = (
                        console.input(Text("      Client number or id [cancel]  ", style="bold"))
                        .strip()
                        .lower()
                    )
                    if not reply:
                        return False
                    if reply in clients:
                        client_id = reply
                        break
                    if reply.isdecimal() and 1 <= int(reply) <= len(options):
                        client_id = options[int(reply) - 1].id
                        break
            if client_id not in clients:
                raise registration.RegistrationError("Unknown client. Run gramgrep setup --list-clients.")
            client = clients[client_id]
            console.print(f"      {client.path}", soft_wrap=True)
        if confirm:
            answer = console.input(Text(f"      Add telegram to {client.title}? [Y/n]  ", style="bold"))
            if answer.strip().lower() not in ("", "y", "yes"):
                return False
        status = registration.change(env_file, client, mode, remove=False, registry=driver)
        action = "Already configured" if status == "present" else "Added telegram"
        console.print(f"      {action} in {client.title}.", style=_SUCCESS)
        console.print("      Reconnect the client, then ask your agent to check Telegram health.")
        return True


def _checks(console: Console, report: DoctorReport, env_file: Path) -> ConfigMode | None:
    for check in report.checks:
        if check.status == "FAIL" or (check.status == "WARN" and check.name in {"env_file", "sessions"}):
            message = (
                "Could not load the Telegram settings in .env." if check.name == "config" else check.summary
            )
            console.print(f"      {message}", style="red" if check.status == "FAIL" else "yellow")
            if check.status == "FAIL" and check.name == "sessions":
                console.print("      Sign in again with gramgrep auth --account NAME in the config folder.")
    if not report.ok:
        console.print("      Check the files above, then run gramgrep setup again.")
        console.print(
            f"      gramgrep doctor --offline --env-file {_shell_quote(str(env_file))}", soft_wrap=True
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


def _setup(console: Console, client: str | None, env_file: Path, *, connect: bool = False) -> int:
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
        if connect:
            raise registration.RegistrationError("Sign in with gramgrep setup before connecting a client.")
        console.print("      Installed. Finish signing in from a terminal with")
        console.print(f"      gramgrep setup{' --client ' + client if client else ''}", style=_ACCENT)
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
        console.print("      Start one shared server. Automatic connections read the token from .env.")
        console.print(
            f"      gramgrep serve --transport http --env-file {_shell_quote(str(env_file))}", soft_wrap=True
        )
    else:
        console.print("      Use one stdio client at a time. It starts the server for you.")
    console.print()

    if client != "all" and (interactive or connect):
        try:
            if _register(console, client, mode, env_file, confirm=not connect):
                return 0
        except registration.RegistrationError as exc:
            if connect or client == "more":
                raise
            console.print(f"      {exc}", style="yellow")
            console.print("      You can also use the settings below.")
        if client == "more":
            return 0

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
        prog="gramgrep setup",
        description="Sign in once, check ~/.config/gramgrep offline and print the client settings.",
        allow_abbrev=False,
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--client", choices=(*SUPPORTED_CLIENTS, "all"), help="Skip the client picker.")
    action.add_argument("--list-clients", action="store_true", help="List supported client IDs.")
    action.add_argument("--connect", metavar="ID", help="Register one client without the picker.")
    action.add_argument(
        "--disconnect", metavar="ID", help="Remove an owned entry. Use all for every owned entry."
    )
    args = parser.parse_args(argv)
    if args.connect in ("all", "more", ""):
        parser.error("--connect needs a single client ID")
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb"
    console = Console(color_system="auto" if color else None, markup=False, emoji=False, highlight=False)
    env_file = Path.home() / ".config" / "gramgrep" / ".env"
    try:
        if args.list_clients:
            with registration.registry() as driver:
                _show_clients(console, driver.clients(registration.server_spec(env_file, "stdio")))
            console.print("          T3 Code   t3-code   native MCP")
            return 0
        if args.disconnect is not None:
            results = registration.disconnect(env_file, args.disconnect)
            if not results:
                console.print("      No managed connections.")
            for name, result in results:
                console.print(f"      {name}  /  {result}")
            return int(any(status not in {"removed", "absent", "unmanaged"} for _, status in results))
        return _setup(console, args.connect or args.client, env_file, connect=args.connect is not None)
    except registration.RegistrationError as exc:
        console.print(f"      {exc}", style="red")
        return 1
    except (KeyboardInterrupt, EOFError):
        console.print("\n      Setup paused. Run gramgrep setup to continue.")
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
    console.print("      Run gramgrep setup to try again.")
    return 1
