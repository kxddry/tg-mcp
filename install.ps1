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
Run from any folder to install. Run the same command again to set up or uninstall.
  & { irm https://raw.githubusercontent.com/kxddry/gramgrep/main/install.ps1 | iex }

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
    $repo = 'https://github.com/kxddry/gramgrep'
    $config = Join-Path $env:USERPROFILE '.config/gramgrep'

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
  ${accent}  _.-'  .'/    /// ${reset}${bold}gramgrep${reset}
  ${accent}  '-. .' /${reset}     Telegram for agents.
  ${accent}    |'  /
      |/\_/       $action${reset}

"@
        } else {
            Write-Host "${accent}///${reset} ${bold}gramgrep${reset}  /  $action"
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
            if ($Uninstall) { throw 'Cannot locate uv. Use the same user and uv installation that installed gramgrep.' }
            if ($DryRun) {
                Write-Note "Would install uv in $bin, then the latest stable gramgrep with Python 3.13."
                return
            }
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
        if ($env:UV_CONSTRAINT -or $env:UV_OVERRIDE -or $env:UV_EXCLUDE -or $env:UV_BUILD_CONSTRAINT) {
            throw 'Clear uv dependency overrides before running this installer.'
        }
        Write-Note "Checking stable releases at $repo"
        $number = '(?:0|[1-9][0-9]{0,8})'
        $pattern = "^v($number\.$number\.$number)$"
        $tags = @{}
        $releases = Invoke-RestMethod -UseBasicParsing -TimeoutSec 30 -MaximumRedirection 0 -Uri 'https://api.github.com/repos/kxddry/gramgrep/tags?per_page=100'
        foreach ($ref in $releases) {
            if ($ref.name -cmatch $pattern) {
                $tags[[version]$Matches[1]] = $ref.commit.sha
            }
        }
        $latest = $tags.Keys | Sort-Object -Descending | Select-Object -First 1
        if (-not $latest -or $latest -lt [version]'1.6.0') {
            throw "Windows requires a stable gramgrep release at or above v1.6.0."
        }
        $commit = $tags[$latest]
        if ($commit -isnot [string] -or $commit -cnotmatch '^[0-9a-f]{40}$') { throw "Invalid commit for v$latest." }

        if ($UpgradePreview) {
            if (!(Test-Tool)) { throw 'The preview changed during the release check. Run the installer again.' }
        } elseif ((Test-Path -LiteralPath $exe) -or (Test-Path -LiteralPath $prefix)) {
            throw 'The installation changed during the release check. Run the installer again.'
        }
        Write-Note "Installing gramgrep v$latest ($($commit.Substring(0,12))) with Python 3.13"
        Invoke-Checked $uv @('tool', 'install', '--quiet', '--no-config', '--python', '3.13', "gramgrep @ $repo/archive/$commit.tar.gz")
        $null = Test-Tool $commit
        try {
            $installed = Invoke-Checked $exe @('--version')
            if ($installed -isnot [string] -or $installed -cne "gramgrep $latest") {
                throw "Expected gramgrep $latest after installation."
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
'@
        $kind = Invoke-Checked $python @('-ISB', '-c', $check, $exe, $prefix, $repo, $config, $Expected)
        return $kind -ceq 'preview'
    }

    function Uninstall-UvTool {
        Invoke-Checked $uv @('tool', 'uninstall', '--quiet', '--offline', '--no-config', 'gramgrep')
        if ((Test-Path -LiteralPath $exe) -or (Test-Path -LiteralPath $prefix)) {
            throw "Removal incomplete. Check 'uv tool list --show-paths'."
        }
    }

    function Remove-Tool {
        Write-OK "Verified the uv installation"
        Write-Note "Keeping configuration, sessions and message history"
        Write-Host "      $config"
        if (Test-Path -LiteralPath (Join-Path $prefix '.gramgrep-runtime')) {
            Write-Note 'Check for a running server and stop a standalone HTTP instance'
            if (!$DryRun) {
                Invoke-Checked $exe @('stop')
                $null = Test-Tool
            }
        }
        if (Test-Path -LiteralPath (Join-Path $config 'clients.json') -PathType Leaf) {
            Write-Note 'Disconnect client entries created by this installation if still unchanged'
            if (!$DryRun) {
                try { Invoke-Checked $exe @('setup', '--disconnect', 'all') }
                catch { Write-Note 'Review remaining client entries after removal.' }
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
        Write-OK 'Uninstalled gramgrep'
        Write-Host
        Write-Host '      Remove any manually added telegram entries from your clients.'
        Write-Host '      To revoke access, end this session in Telegram > Settings > Devices.'
    }

    function Show-ToolMenu {
        Write-Host
        Write-Host "  ${accent}1${reset}   Set up Telegram or show client settings"
        Write-Host "  ${accent}2${reset}   Uninstall gramgrep and keep personal data"
        Write-Host "  ${accent}3${reset}   Exit"
        Write-Host
        while ($true) {
            $choice = Read-Host '      Choose [1]'
            if ($null -eq $choice) { return }
            switch -Regex ($choice.Trim()) {
                '^(1|setup)?$' { Connect-Telegram; return }
                '^(2|uninstall)$' {
                    Write-Host
                    Write-Host "      Remove $exe and its uv environment."
                    Write-Host '      A standalone HTTP server will stop. Telegram files will stay.'
                    if ((Read-Host '      Uninstall gramgrep? [y/N]') -match '^(y|yes)$') {
                        $null = Test-Tool
                        Remove-Tool
                    } else { Write-Note 'Cancelled. No changes made.' }
                    return
                }
                '^(3|q|exit)$' { return }
                default { Write-Note 'Choose 1, 2 or 3.' }
            }
        }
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
        $options = @()
        if ($Client) { $options = @('--client', $Client) }
        # Keep supporting stable versions released before the combined setup wizard.
        if ((Invoke-Checked $exe @('--help')) -match '^\s+setup\s{2,}') {
            Invoke-Checked $exe (@('setup') + $options)
            return
        }
        $envFile = Join-Path $config '.env'
        if (-not (Test-Path -LiteralPath $envFile)) {
            if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected) {
                Write-Note 'Run the same command in a terminal to sign in.'
                return
            }
            Invoke-Checked $exe @('init', '--account', 'personal', '--env-file', $envFile)
        }
        # Older versions resolve relative database paths from the working directory.
        Push-Location -LiteralPath $config
        try {
            Invoke-Checked $exe @('doctor', '--offline', '--env-file', $envFile)
        } finally {
            Pop-Location
        }
        Invoke-Checked $exe (@('config', '--mode', 'stdio', '--env-file', $envFile) + $options)
    }

    $oldEncoding, $oldPython = [Console]::OutputEncoding, $env:PYTHONUTF8
    try {
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $env:PYTHONUTF8 = '1'
        Write-Banner
        if ($DryRun) { Write-Note 'Preview only. No changes will be made.' }
        $uv = Get-Uv
        if ($uv) {
            $bin = Invoke-Checked $uv @('tool', 'dir', '--bin')
            $prefix = Join-Path (Invoke-Checked $uv @('tool', 'dir')) 'gramgrep'
            if (![IO.Path]::IsPathRooted($bin) -or ![IO.Path]::IsPathRooted($prefix)) {
                throw 'Expected absolute uv tool paths.'
            }
            $python = Join-Path $prefix 'Scripts/python.exe'
            $exe = Join-Path $bin 'gramgrep.exe'
            if ((Test-Path -LiteralPath $exe) -or (Test-Path -LiteralPath $prefix)) {
                $preview = Test-Tool
                if ($Uninstall) { Remove-Tool; return }
                if ($DryRun) {
                    if ($preview) { Write-Note 'Would check the Windows preview for migration to stable.' }
                    else { Write-Note "Would keep $exe" }
                } else {
                    $installed = Invoke-Checked $exe @('--version')
                    if ($installed -isnot [string] -or $installed -cnotmatch '^gramgrep [0-9]+\.[0-9]+\.[0-9]+$') {
                        throw 'Unexpected gramgrep version output.'
                    }
                    if ($preview -and $installed -ceq 'gramgrep 1.5.0') {
                        Write-Note 'Upgrading the Windows preview.'
                        Install-Release -UpgradePreview
                    } else {
                        Write-OK "Keeping $installed"
                        if (!$NoSetup -and !$Client -and ![Console]::IsInputRedirected -and ![Console]::IsOutputRedirected) {
                            Show-ToolMenu
                            return
                        }
                    }
                }
            } elseif ($Uninstall) {
                Write-OK "gramgrep is already absent from $prefix. Your data is unchanged."
                return
            } elseif ($DryRun) {
                Write-Note "Would install the latest stable gramgrep with Python 3.13 at $exe"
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
        if ($NoSetup) { Write-Note 'Setup skipped. Rerun without -NoSetup to sign in.' }
        else {
            Connect-Telegram
            if (![Console]::IsOutputRedirected) { Write-Note 'Run this command again to set up or uninstall.' }
        }
    } finally {
        [Console]::OutputEncoding = $oldEncoding
        $env:PYTHONUTF8 = $oldPython
    }
}
