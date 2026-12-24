#!/usr/bin/env bash
set -euo pipefail

repo=https://github.com/kxddry/tg-mcp

fail() {
    printf 'tg-mcp: %s\n' "$*" >&2
    exit 1
}

install_uv() {
    local bin="$HOME/.local/bin"
    if [[ ! -x "$bin/uv" ]]; then
        printf 'Installing uv in %s\n' "$bin"
        curl -fsSL --proto '=https' --proto-redir '=https' https://astral.sh/uv/install.sh |
            UV_INSTALL_DIR="$bin" UV_NO_MODIFY_PATH=1 sh
    fi
    export PATH="$bin:$PATH"
}

install_release() {
    local exe="$1" refs ref sha tag='' commit='' version
    local number='(0|[1-9][0-9]{0,8})'
    local stable="^refs/tags/v${number}\\.${number}\\.${number}$"

    refs="$(GIT_TERMINAL_PROMPT=0 git ls-remote --tags --sort=-version:refname "$repo" 'v*')"
    while read -r sha ref; do
        if [[ "$ref" =~ $stable ]]; then
            tag="${ref#refs/tags/}"
            commit="$sha"
            break
        fi
    done <<< "$refs"
    [[ -n "$tag" ]] || fail "No stable release found at $repo."

    # Annotated tags have a separate peeled commit, lightweight tags point to it directly.
    while read -r sha ref; do
        if [[ "$ref" == "refs/tags/$tag^{}" ]]; then
            commit="$sha"
            break
        fi
    done <<< "$refs"
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "Invalid commit for $tag."
    printf 'Installing tg-mcp %s\n' "$tag"
    uv tool install --quiet --no-config --python 3.13 "git+$repo@$commit"
    version="$("$exe" --version)"
    [[ "$version" == "tg-mcp ${tag#v}" ]] || fail "Expected $tag, got $version."
}

check_existing_tool() {
    local exe="$1" prefix
    prefix="$(uv tool dir)/tg-mcp"
    [[ "$exe" -ef "$prefix/bin/tg-mcp" ]] || fail "Refusing to replace $exe."
    # Check the package origin before asking for Telegram credentials.
    "$prefix/bin/python" -IS - "$prefix/uv-receipt.toml" "$repo" <<'PY'
import sys
import tomllib

with open(sys.argv[1], "rb") as receipt:
    requirements = tomllib.load(receipt)["tool"]["requirements"]
if not any(
    req.get("name") == "tg-mcp" and req.get("git", "").partition("?")[0].removesuffix(".git") == sys.argv[2]
    for req in requirements
):
    sys.exit("The existing tg-mcp tool is from a different source. Check 'uv tool list --show-paths'.")
PY
}

configure_telegram() {
    local exe="$1" config="$HOME/.config/tg-mcp"
    umask 077
    mkdir -p "$config"
    cd "$config"
    if [[ ! -e .env ]]; then
        # With curl | bash, stdin is the installer. Read login prompts from the terminal.
        if ! ( : </dev/tty ) 2>/dev/null; then
            printf 'To sign in from a terminal, run:\n  cd %q\n' "$config"
            printf '  %q init --account personal\n  %q doctor --offline\n  %q config --mode stdio\n' "$exe" "$exe" "$exe"
            return
        fi
        "$exe" init --account personal </dev/tty
    fi
    "$exe" doctor --offline
    "$exe" config --mode stdio
}

main() {
    local bin exe version original_path="$PATH"
    case "${1:-}" in
        -h|--help) printf 'Usage: bash install.sh [--no-setup]\n'; return ;;
        ''|--no-setup) ;;
        *) fail "Unknown option: $1" ;;
    esac
    [[ "$#" -le 1 ]] || fail 'Usage: bash install.sh [--no-setup]'
    command -v git >/dev/null || fail 'Install Git and run the installer again.'
    command -v uv >/dev/null || install_uv
    bin="$(uv tool dir --bin)"
    exe="$bin/tg-mcp"
    if [[ -e "$exe" || -L "$exe" ]]; then
        check_existing_tool "$exe"
        version="$("$exe" --version)"
        printf 'Keeping %s. Run tg-mcp update to check for updates.\n' "$version"
    else
        install_release "$exe"
    fi
    printf 'Executable: %s\n' "$exe"
    if [[ ! "$(PATH="$original_path" command -v tg-mcp || true)" -ef "$exe" ]]; then
        printf "To use tg-mcp in your shell, run:\n  export PATH=%q:\"\$PATH\"\n" "$bin"
    fi
    if [[ "${1:-}" != --no-setup ]]; then
        configure_telegram "$exe"
    fi
}

main "$@"
