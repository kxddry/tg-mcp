#!/usr/bin/env bash
# Standalone for curl | bash, including macOS Bash 3.2.
set -euo pipefail

repo=https://github.com/kxddry/gramgrep
config="${HOME:?Set HOME to your home directory.}/.config/gramgrep"
dry_run=false
uninstall=false
setup=true
client=''
accent='' bold='' reset='' green=''

banner() {
    local action=Install
    if "$uninstall"; then action=Uninstall; fi
    if "$dry_run"; then action="$action preview"; fi
    if [[ -t 1 && -z "${NO_COLOR+x}" && "${TERM:-dumb}" != dumb ]]; then
        accent=$'\033[1;38;5;202m'
        green=$'\033[1;32m'
        bold=$'\033[1m'
        reset=$'\033[0m'
    fi
    if [[ -t 1 && "${COLUMNS:-80}" -ge 44 && "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" == *UTF-8* ]]; then
        printf '\n  %s        ▂▄▆█%s\n' "$accent" "$reset"
        printf '  %s   ▂▄▆██▀▄█▌    /// %s%sgramgrep%s\n' "$accent" "$reset" "$bold" "$reset"
        printf '  %s▀████▀ ▄███%s     Telegram for agents.\n' "$accent" "$reset"
        printf '  %s    ▄█████▌%s\n' "$accent" "$reset"
        printf '  %s    ▛  ▀▜█      %s%s\n\n' "$accent" "$action" "$reset"
    else
        printf '%s///%s %sgramgrep%s  /  %s\n\n' "$accent" "$reset" "$bold" "$reset" "$action"
    fi
}

note() { printf '  %s>%s   %s\n' "$accent" "$reset" "$*"; }
success() { printf '  %sOK%s  %s\n' "$green" "$reset" "$*"; }

usage() {
    cat <<'HELP'
Run from any folder to install. Run the same command again to set up or uninstall.
  curl -fsSL https://raw.githubusercontent.com/kxddry/gramgrep/main/install.sh | bash

Usage: bash install.sh [--dry-run] [--client NAME | --no-setup]
       bash install.sh --uninstall [--dry-run]

  --client NAME  Show just one client (codex, t3-code, cursor, claude-code,
                 claude-desktop) or all.
  --no-setup     Verify the tool and skip Telegram setup.
  --uninstall    Remove the verified uv tool. Keep your configuration,
                 sessions, local data, uv and Python.
  --dry-run      Preview the steps without downloads, login or changes.
  -h, --help     Show this help.
HELP
}

fail() {
    printf 'gramgrep: %s\n' "$*" >&2
    exit 1
}

get_uv() {
    if command -v uv >/dev/null; then return; fi
    local dir="$HOME/.local/bin" installer
    if [[ ! -x "$dir/uv" ]]; then
        if "$uninstall"; then
            fail "Cannot locate uv. Use the same user and uv installation that installed gramgrep."
        fi
        if "$dry_run"; then
            note "Would install uv in $dir, then the latest stable gramgrep with Python 3.13."
            return
        fi
        command -v curl >/dev/null || fail "Install curl or uv and run the installer again."
        note "Installing uv in $dir (shell profiles stay unchanged)"
        # Finish the download before running any of it. Keep the outer script off stdin.
        installer="$(curl -fsSL --retry 2 --connect-timeout 15 --proto '=https' --proto-redir '=https' \
            https://astral.sh/uv/install.sh)" || fail "Could not download uv. Check the connection and retry."
        UV_INSTALL_DIR="$dir" UV_NO_MODIFY_PATH=1 sh <<< "$installer"
        [[ -x "$dir/uv" ]] || fail "Expected uv in $dir. Install uv and retry."
    fi
    export PATH="$dir:$PATH"
}

verify_tool() {
    # Never follow a foreign environment or start a mismatched executable, even for --version.
    [[ ! -L "$prefix" && ! -L "$prefix/bin" && -x "$prefix/bin/python" &&
       -L "$exe" && -x "$exe" && "$exe" -ef "$prefix/bin/gramgrep" ]] ||
        fail "Cannot verify $exe against $prefix. Check 'uv tool list --show-paths'."
    "$prefix/bin/python" -ISB - "$exe" "$prefix" "$repo" "$config" "${1:-existing}" <<'PY'
import filecmp, pathlib, re, sys, tomllib

exe, root, repo, config, expected = sys.argv[1:]
exe, root, config = map(pathlib.Path, (exe, root, config))
windows = exe.suffix == '.exe'
scripts = root / ('Scripts' if windows else 'bin')
original = scripts / exe.name
receipt = root / 'uv-receipt.toml'

def refuse():
    sys.exit('Cannot verify the standalone gramgrep tool. Check uv tool list --show-paths.')

try:
    if any(p.is_symlink() or p.is_junction() for p in (root, scripts, original, receipt)):
        refuse()
    if not receipt.is_file() or not original.is_file() or not exe.is_file():
        refuse()
    if windows:
        if exe.is_symlink() or not filecmp.cmp(original, exe, shallow=False):
            refuse()
    elif not exe.is_symlink() or exe.resolve() != original.resolve():
        refuse()
    if config.resolve().is_relative_to(root.resolve()):
        sys.exit('Keep Telegram data outside the uv tool directory.')
    with receipt.open('rb') as f:
        tool = tomllib.load(f)['tool']
    requirement, = tool['requirements']
    entry, = tool['entrypoints']
    if (set(tool) - {'requirements', 'python', 'entrypoints'}
            or requirement['name'] != 'gramgrep'
            or entry['name'] not in (exe.stem, exe.name) or entry.get('from', 'gramgrep') != 'gramgrep'
            or pathlib.Path(entry['install-path']) != exe):
        refuse()
    if set(requirement) == {'name', 'url'}:
        match = re.fullmatch(re.escape(repo) + r'/archive/([0-9a-f]{40})[.]tar[.]gz', requirement['url'])
        if not match:
            refuse()
        commit = match[1]
    elif expected == 'existing' and set(requirement) == {'name', 'git'}:
        source, _, revision = requirement['git'].partition('?')
        if source.removesuffix('.git') != repo:
            sys.exit('The existing gramgrep tool is from a different source.')
        commit = revision.removeprefix('rev=')
    else:
        refuse()
    if expected != 'existing' and commit != expected:
        sys.exit('The installed revision does not match the selected release.')
    if windows and 'git' in requirement and revision == 'rev=30d5ed091cfa73a05832025de9cc1e866d5942f1':
        if tool.get('python') != '3.13':
            refuse()
        print('preview')
except (OSError, ValueError, TypeError, KeyError, AttributeError):
    refuse()
PY
}

install_release() {
    local release tag commit version
    note "Checking stable releases at $repo"
    # uv provides the same Python used for installation, including on a bare Mac.
    release="$(curl -fsS --proto '=https' --connect-timeout 10 --max-time 30 --retry 2 \
        'https://api.github.com/repos/kxddry/gramgrep/tags?per_page=100' |
        uv run --quiet --no-config --no-project --isolated --python 3.13 python -ISB -c '
import json, re, sys

number = r"(0|[1-9][0-9]{0,8})"
stable = re.compile("v" + r"[.]".join([number] * 3))
try:
    releases = {}
    for item in json.load(sys.stdin):
        match = stable.fullmatch(item["name"])
        if match:
            releases[tuple(map(int, match.groups()))] = item
    latest = releases[max(releases)]
    sha = latest["commit"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        sys.exit("Invalid release commit.")
    print(latest["name"], sha)
except (KeyError, ValueError, TypeError):
    sys.exit("No valid stable release found.")
')" || fail "Could not read stable releases from GitHub. Check your connection and try again."
    read -r tag commit <<< "$release"
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "Invalid commit for $tag."
    [[ ! -e "$exe" && ! -L "$exe" && ! -e "$prefix" && ! -L "$prefix" ]] ||
        fail "The installation changed during the release check. Run the installer again."
    note "Installing gramgrep $tag (${commit:0:12}) with Python 3.13"
    uv tool install --quiet --no-config --python 3.13 "gramgrep @ $repo/archive/$commit.tar.gz" ||
        fail "uv could not install $tag. Fix the error above and rerun the installer."
    verify_tool "$commit"
    if ! version="$("$exe" --version)" || [[ "$version" != "gramgrep ${tag#v}" ]]; then
        # A rerun must not adopt a fresh install that failed its first launch.
        verify_tool "$commit"
        note "Rolling back the failed installation"
        uninstall_uv_tool
        fail "Could not verify gramgrep $tag. Removed the new tool. Your configuration is unchanged."
    fi
    success "Verified $version"
}

uninstall_uv_tool() {
    uv tool uninstall --quiet --offline --no-config gramgrep ||
        fail "uv could not remove gramgrep. Close clients and check 'uv tool list --show-paths'."
    [[ ! -e "$exe" && ! -L "$exe" && ! -e "$prefix" && ! -L "$prefix" ]] ||
        fail "Removal incomplete. Check 'uv tool list --show-paths'."
}

remove_tool() {
    success "Verified the uv installation"
    note "Keeping configuration, sessions and message history"
    printf '      %s\n' "$config"
    if [[ -e "$prefix/.gramgrep-runtime" || -L "$prefix/.gramgrep-runtime" ]]; then
        note "Check for a running server and stop a standalone HTTP instance"
        if ! "$dry_run"; then
            "$exe" stop || fail "Stop the server and disconnect clients before uninstalling."
            verify_tool
        fi
    fi
    if [[ -f "$config/clients.json" ]]; then
        note "Disconnect client entries created by this installation if still unchanged"
        if ! "$dry_run"; then
            if [[ -t 1 ]] && ( : </dev/tty ) 2>/dev/null; then
                "$exe" setup --disconnect all </dev/tty || note "Review remaining client entries after removal."
            else
                "$exe" setup --disconnect all </dev/null || note "Review remaining client entries after removal."
            fi
            verify_tool
        fi
    fi
    if "$dry_run"; then
        note "Would remove these paths with uv"
        printf '      %s\n      %s\n' "$exe" "$prefix"
        return
    fi
    note "Removing the launcher and its uv environment"
    uninstall_uv_tool
    success "Uninstalled gramgrep"
    printf '\n      Remove any manually added telegram entries from your clients.\n'
    printf '      To revoke access, end this session in Telegram > Settings > Devices.\n'
}

manage_tool() {
    local choice
    printf '\n  %s1%s   Set up Telegram or show client settings\n' "$accent" "$reset"
    printf '  %s2%s   Uninstall gramgrep and keep personal data\n' "$accent" "$reset"
    printf '  %s3%s   Exit\n\n' "$accent" "$reset"
    while true; do
        printf '      Choose [1]  '
        IFS= read -r choice || return 0
        case "$choice" in
            ''|1|setup) configure_telegram; return ;;
            2|uninstall)
                printf '\n      Remove %s and its uv environment.\n' "$exe"
                printf '      A standalone HTTP server will stop. Telegram files will stay.\n'
                printf '      Uninstall gramgrep? [y/N]  '
                IFS= read -r choice || return 0
                case "$choice" in
                    [yY]|[yY][eE][sS]) verify_tool; remove_tool ;;
                    *) note "Cancelled. No changes made." ;;
                esac
                return ;;
            3|q|exit) return ;;
            *) note "Choose 1, 2 or 3." ;;
        esac
    done
}

configure_telegram() (
    local help env_file="$config/.env"
    umask 077
    [[ ! -L "$config" && ! -L "$config/.env" ]] || fail "Check the linked configuration at $config."
    mkdir -p "$config"
    # With curl | bash, stdin is the installer. Only prompt on the terminal.
    if [[ -t 1 ]] && ( : </dev/tty ) 2>/dev/null; then
        exec </dev/tty
    else
        exec </dev/null
    fi
    # Keep supporting stable versions released before the combined setup wizard.
    help="$("$exe" --help)"
    if [[ $'\n'"$help" == *$'\n  setup  '* ]]; then
        if [[ -n "$client" ]]; then
            "$exe" setup --client "$client"
        else
            "$exe" setup
        fi
        return
    fi
    if [[ ! -e "$env_file" ]]; then
        if [[ ! -t 0 ]]; then
            note "Run the same command in a terminal to sign in."
            return
        fi
        "$exe" init --account personal --env-file "$env_file"
    fi
    # Older versions resolve relative database paths from the working directory.
    # This function runs in a subshell, so the operator stays in the original folder.
    cd -- "$config"
    "$exe" doctor --offline --env-file "$env_file"
    "$exe" config --mode stdio --client "${client:-all}" --env-file "$env_file"
)

main() {
    local bin exe prefix tools version
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -h|--help) usage; return ;;
            --dry-run) dry_run=true ;;
            --no-setup) setup=false ;;
            --uninstall) uninstall=true ;;
            --client)
                shift
                case "${1:-}" in
                    codex|t3-code|cursor|claude-code|claude-desktop|all) client="$1" ;;
                    *) fail "Choose a client with --client NAME. See --help." ;;
                esac ;;
            *) fail "Unknown option: $1. See --help." ;;
        esac
        shift
    done
    if "$uninstall" && { ! "$setup" || [[ -n "$client" ]]; }; then
        fail "Use --uninstall on its own or with --dry-run."
    fi
    if ! "$setup" && [[ -n "$client" ]]; then fail "--client requires setup."; fi
    [[ "$HOME" == /* ]] || fail "HOME must be an absolute path."

    banner
    if "$dry_run"; then note "Preview only. No changes will be made."; fi
    get_uv
    if command -v uv >/dev/null; then
        bin="$(uv tool dir --bin)"
        tools="$(uv tool dir)"
        [[ "$bin" == /* && "$tools" == /* ]] || fail "Expected absolute uv tool paths."
        prefix="$tools/gramgrep"
        exe="$bin/gramgrep"
        if [[ -e "$exe" || -L "$exe" || -e "$prefix" || -L "$prefix" ]]; then
            verify_tool
            if "$uninstall"; then remove_tool; return; fi
            if "$dry_run"; then
                note "Would keep $exe"
            else
                version="$("$exe" --version)" || fail "Could not start $exe. Check 'uv tool list --show-paths'."
                [[ "$version" =~ ^gramgrep\ [0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Unexpected gramgrep version output."
                success "Keeping $version"
                if [[ -z "$client" && -t 1 ]] && "$setup" && ( : </dev/tty ) 2>/dev/null; then
                    manage_tool </dev/tty
                    return
                fi
            fi
        elif "$uninstall"; then
            success "gramgrep is already absent from $prefix. Your data is unchanged."
            return
        elif "$dry_run"; then
            note "Would install the latest stable gramgrep with Python 3.13 at $exe"
        else
            [[ -z "${UV_CONSTRAINT:-}${UV_OVERRIDE:-}${UV_EXCLUDE:-}${UV_BUILD_CONSTRAINT:-}" ]] ||
                fail "Clear uv dependency overrides before running this installer."
            install_release
        fi
    fi
    if "$dry_run"; then
        if "$setup"; then
            note "Would run setup in $config and print settings for ${client:-your client}."
        else
            note "Would skip Telegram setup."
        fi
        return
    fi
    printf '      %s\n' "$exe"
    if "$setup"; then
        configure_telegram
        if [[ -t 1 ]]; then note "Run this command again to set up or uninstall."; fi
    else
        note "Setup skipped. Rerun without --no-setup to sign in."
    fi
}

main "$@"
