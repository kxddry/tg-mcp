# Windows PowerShell 5.1 and PowerShell 7
[CmdletBinding()]
param(
    [switch]$NoSetup,
    [string]$Client,
    [switch]$Uninstall,
    [switch]$DryRun,
    [switch]$Help
)

& {
    $ErrorActionPreference = 'Stop'
    if ($Help) {
        Write-Host @'
Usage: .\install.ps1 [-DryRun] [-Client NAME | -NoSetup]
       .\install.ps1 -Uninstall [-DryRun]

  -Client NAME  Show just one client (codex, t3-code, cursor, claude-code,
                claude-desktop) or all.
  -NoSetup      Verify the tool and skip Telegram setup.
  -Uninstall    Remove the verified uv tool. Keep your configuration,
                sessions, local data, uv and Python.
  -DryRun       Preview the steps without downloads, login or changes.
'@
        return
    }
    if ($Uninstall -and ($NoSetup -or $Client)) { throw 'Use -Uninstall on its own or with -DryRun.' }
    if ($NoSetup -and $Client) { throw '-Client requires setup.' }
    if ($Client) {
        if ($Client -notin 'codex','t3-code','cursor','claude-code','claude-desktop','all') {
            throw 'Choose a client with -Client NAME. See -Help.'
        }
        $Client = $Client.ToLowerInvariant()
    }
    $repo = 'https://github.com/kxddry/tg-mcp'
    $config = Join-Path $env:USERPROFILE '.config/tg-mcp'

    $accent = $green = $bold = $reset = ''
    if (![Console]::IsOutputRedirected -and $Host.UI.SupportsVirtualTerminal -and
        $null -eq $env:NO_COLOR -and $env:TERM -ne 'dumb') {
        $esc = [char]27
        $accent, $green, $bold, $reset = "$esc[1;38;5;202m", "$esc[1;32m", "$esc[1m", "$esc[0m"
    }

    function Write-Banner {
        $action = if ($Uninstall) { 'Uninstall' } else { 'Install' }
        if ($DryRun) { $action += ' preview' }
        if (![Console]::IsOutputRedirected -and [Console]::WindowWidth -ge 44) {
            # Keep the source ASCII for Windows PowerShell 5.1.
            Write-Host @"

  ${accent}      _..-'/${reset}
  ${accent}  _.-'  .'/    /// ${reset}${bold}tg-mcp${reset}
  ${accent}  '-. .' /${reset}     Telegram for agents.
  ${accent}    |'  /
      |/\_/       $action${reset}

"@
        } else {
            Write-Host "${accent}///${reset} ${bold}tg-mcp${reset}  /  $action"
            Write-Host
        }
    }
    function Write-Note([string]$Text) { Write-Host "  ${accent}>${reset}   $Text" }
    function Write-OK([string]$Text) { Write-Host "  ${green}OK${reset}  $Text" }

    function Invoke-Checked([string]$Program, [string[]]$Arguments) {
        & $Program @Arguments
        if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE." }
    }

    function Get-Uv {
        $command = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) { return $command.Source }

        $bin = Join-Path $env:USERPROFILE '.local/bin'
        $file = Join-Path $bin 'uv.exe'
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            if ($Uninstall) { throw 'Cannot locate uv. Use the same user and uv installation that installed tg-mcp.' }
            if ($DryRun) {
                Write-Note "Would install uv in $bin, then the latest stable tg-mcp with Python 3.13."
                return
            }
            if (-not $git) { throw 'Install Git for Windows and run the installer again.' }
            Write-Note "Installing uv in $bin (shell profiles stay unchanged)"
            $oldDir, $oldFlag = $env:UV_INSTALL_DIR, $env:UV_NO_MODIFY_PATH
            try {
                $env:UV_INSTALL_DIR = $bin
                $env:UV_NO_MODIFY_PATH = '1'
                $installer = Invoke-RestMethod -UseBasicParsing -Uri 'https://astral.sh/uv/install.ps1'
                & ([scriptblock]::Create($installer)) | Out-Host
            } finally {
                $env:UV_INSTALL_DIR = $oldDir
                $env:UV_NO_MODIFY_PATH = $oldFlag
            }
        }
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "uv.exe missing from $bin." }
        return $file
    }

    function Install-Release([switch]$UpgradePreview) {
        if (-not $git) { throw 'Install Git for Windows and run the installer again.' }
        if ($env:UV_CONSTRAINT -or $env:UV_OVERRIDE -or $env:UV_EXCLUDE -or $env:UV_BUILD_CONSTRAINT) {
            throw 'Clear uv dependency overrides before running this installer.'
        }
        Write-Note "Checking stable releases at $repo"
        $number = '(?:0|[1-9][0-9]{0,8})'
        $pattern = "^(\S+)\s+refs/tags/v($number\.$number\.$number)(\^\{\})?$"
        $tags = @{}
        foreach ($ref in (Invoke-Checked $git @('ls-remote', '--tags', $repo, 'v*'))) {
            if ($ref -cmatch $pattern) {
                $version = [version]$Matches[2]
                # Prefer the peeled commit of an annotated tag regardless of ref order.
                if ($Matches[3] -or -not $tags.ContainsKey($version)) { $tags[$version] = $Matches[1] }
            }
        }
        $latest = $tags.Keys | Sort-Object -Descending | Select-Object -First 1
        if (-not $latest -or $latest -lt [version]'1.6.0') {
            throw "Windows requires a stable tg-mcp release at or above v1.6.0."
        }
        $commit = $tags[$latest]
        if ($commit -cnotmatch '^[0-9a-f]{40}$') { throw "Invalid commit for v$latest." }

        if ($UpgradePreview) {
            if (!(Test-Tool)) { throw 'The preview changed during the release check. Run the installer again.' }
        } elseif ((Test-Path -LiteralPath $exe) -or (Test-Path -LiteralPath $prefix)) {
            throw 'The installation changed during the release check. Run the installer again.'
        }
        Write-Note "Installing tg-mcp v$latest ($($commit.Substring(0,12))) with Python 3.13"
        Invoke-Checked $uv @('tool', 'install', '--quiet', '--no-config', '--python', '3.13', "git+$repo@$commit")
        $null = Test-Tool $commit
        try {
            $installed = Invoke-Checked $exe @('--version')
            if ($installed -isnot [string] -or $installed -cne "tg-mcp $latest") {
                throw "Expected tg-mcp $latest after installation."
            }
        } catch {
            if (!$UpgradePreview) {
                $null = Test-Tool $commit
                Write-Note 'Rolling back the failed installation'
                Uninstall-UvTool
            }
            throw
        }
        Write-OK "Verified $installed"
    }

    function Test-Tool([string]$Expected = 'existing') {
        # Reject redirected tool directories before starting their interpreter.
        foreach ($dir in @($prefix, (Join-Path $prefix 'Scripts'))) {
            if (!(Test-Path -LiteralPath $dir -PathType Container) -or
                ((Get-Item -Force -LiteralPath $dir).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Cannot verify $dir. Check 'uv tool list --show-paths'."
            }
        }
        $check = @'
import filecmp, pathlib, sys, tomllib

exe, root, repo, config, expected = sys.argv[1:]
exe, root, config = map(pathlib.Path, (exe, root, config))
windows = exe.suffix == '.exe'
scripts = root / ('Scripts' if windows else 'bin')
original = scripts / exe.name
receipt = root / 'uv-receipt.toml'

def refuse():
    sys.exit('Cannot verify the standalone tg-mcp tool. Check uv tool list --show-paths.')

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
            or set(requirement) != {'name', 'git'} or requirement['name'] != 'tg-mcp'
            or entry['name'] not in (exe.stem, exe.name) or entry.get('from', 'tg-mcp') != 'tg-mcp'
            or pathlib.Path(entry['install-path']) != exe):
        refuse()
    source, _, revision = requirement['git'].partition('?')
    if source.removesuffix('.git') != repo:
        sys.exit('The existing tg-mcp tool is from a different source.')
    if expected != 'existing' and revision != 'rev=' + expected:
        sys.exit('The installed revision does not match the selected release.')
    if windows and revision == 'rev=30d5ed091cfa73a05832025de9cc1e866d5942f1':
        if tool.get('python') != '3.13':
            refuse()
        print('preview')
except (OSError, ValueError, TypeError, KeyError, AttributeError):
    refuse()
'@
        $kind = Invoke-Checked $python @('-ISB', '-c', $check, $exe, $prefix, $repo, $config, $Expected)
        return $kind -ceq 'preview'
    }

    function Uninstall-UvTool {
        Invoke-Checked $uv @('tool', 'uninstall', '--quiet', '--offline', '--no-config', 'tg-mcp')
        if ((Test-Path -LiteralPath $exe) -or (Test-Path -LiteralPath $prefix)) {
            throw "Removal incomplete. Check 'uv tool list --show-paths'."
        }
    }

    function Remove-Tool {
        Write-OK "Verified the uv installation"
        Write-Note "Keeping configuration, sessions and message history"
        Write-Host "      $config"
        if (Test-Path -LiteralPath (Join-Path $prefix '.tg-mcp-runtime')) {
            Write-Note 'Check for a running server and stop a standalone HTTP instance'
            if (!$DryRun) {
                Invoke-Checked $exe @('stop')
                $null = Test-Tool
            }
        }
        if ($DryRun) {
            Write-Note "Would remove these paths with uv"
            Write-Host "      $exe"
            Write-Host "      $prefix"
            return
        }
        Write-Note "Removing the launcher and its uv environment"
        Uninstall-UvTool
        Write-OK 'Uninstalled tg-mcp'
        Write-Host
        Write-Host '      Remove the telegram entry from your MCP client.'
        Write-Host '      To revoke access, end this session in Telegram > Settings > Devices.'
    }

    function Connect-Telegram {
        # Python 3.13 creates a private directory on Windows with mode 0700.
        $mkdir = @'
import pathlib, sys
config = pathlib.Path(sys.argv[1])
if any(p.is_symlink() or p.is_junction() for p in (config, config / '.env')):
    sys.exit('Check the linked configuration at ' + str(config))
config.mkdir(0o700, parents=True, exist_ok=True)
'@
        Invoke-Checked $python @('-ISB', '-c', $mkdir, $config)
        Push-Location -LiteralPath $config
        try {
            $options = @()
            if ($Client) { $options = @('--client', $Client) }
            # Keep supporting stable versions released before the combined setup wizard.
            if ((Invoke-Checked $exe @('--help')) -match '^\s+setup\s{2,}') {
                Invoke-Checked $exe (@('setup') + $options)
                return
            }
            if (-not (Test-Path -LiteralPath '.env')) {
                if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected) {
                    Write-Host "Run the installer in a terminal to sign in, or run tg-mcp init --account personal in $config."
                    return
                }
                Invoke-Checked $exe @('init', '--account', 'personal')
            }
            Invoke-Checked $exe @('doctor', '--offline')
            Invoke-Checked $exe (@('config', '--mode', 'stdio') + $options)
        } finally {
            Pop-Location
        }
    }

    $git = (Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    $oldEncoding, $oldPython, $oldPrompt = [Console]::OutputEncoding, $env:PYTHONUTF8, $env:GIT_TERMINAL_PROMPT
    try {
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $env:PYTHONUTF8 = '1'
        $env:GIT_TERMINAL_PROMPT = '0'
        Write-Banner
        if ($DryRun) { Write-Note 'Preview only. No changes will be made.' }
        $uv = Get-Uv
        if ($uv) {
            $bin = Invoke-Checked $uv @('tool', 'dir', '--bin')
            $prefix = Join-Path (Invoke-Checked $uv @('tool', 'dir')) 'tg-mcp'
            if (![IO.Path]::IsPathRooted($bin) -or ![IO.Path]::IsPathRooted($prefix)) {
                throw 'Expected absolute uv tool paths.'
            }
            $python = Join-Path $prefix 'Scripts/python.exe'
            $exe = Join-Path $bin 'tg-mcp.exe'
            if ((Test-Path -LiteralPath $exe) -or (Test-Path -LiteralPath $prefix)) {
                $preview = Test-Tool
                if ($Uninstall) { Remove-Tool; return }
                if ($DryRun) {
                    if ($preview) { Write-Note 'Would check the Windows preview for migration to stable.' }
                    else { Write-Note "Would keep $exe" }
                } else {
                    $installed = Invoke-Checked $exe @('--version')
                    if ($installed -isnot [string] -or $installed -cnotmatch '^tg-mcp [0-9]+\.[0-9]+\.[0-9]+$') {
                        throw 'Unexpected tg-mcp version output.'
                    }
                    if ($preview -and $installed -ceq 'tg-mcp 1.5.0') {
                        Write-Note 'Upgrading the Windows preview.'
                        Install-Release -UpgradePreview
                    } else {
                        Write-OK "Keeping $installed. Run tg-mcp update to check for updates."
                    }
                }
            } elseif ($Uninstall) {
                Write-OK "tg-mcp is already absent from $prefix. Your data is unchanged."
                return
            } elseif ($DryRun) {
                Write-Note "Would install the latest stable tg-mcp with Python 3.13 at $exe"
            } else {
                Install-Release
            }
        }
        if ($DryRun) {
            if ($NoSetup) { Write-Note 'Would skip Telegram setup.' }
            else {
                $target = if ($Client) { $Client } else { 'your client' }
                Write-Note "Would run setup in $config and print settings for $target."
            }
            return
        }
        Write-Host "      $exe"
        $found = Get-Command tg-mcp.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found.Source -ne $exe) {
            $escapedBin = $bin -replace "['\u2018-\u201b]", '$0$0'
            Write-Host
            Write-Host ("      To use tg-mcp in this shell, run" + [Environment]::NewLine +
                '      $env:PATH = ''' + $escapedBin + ';'' + $env:PATH')
        }
        if ($NoSetup) { Write-Note 'Setup skipped. Rerun without -NoSetup to sign in.' }
        else { Connect-Telegram }
    } finally {
        [Console]::OutputEncoding = $oldEncoding
        $env:PYTHONUTF8 = $oldPython
        $env:GIT_TERMINAL_PROMPT = $oldPrompt
    }
}
