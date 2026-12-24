# Windows PowerShell 5.1 and PowerShell 7
[CmdletBinding()]
param([switch]$NoSetup)

& {
    $ErrorActionPreference = 'Stop'
    $repo = 'https://github.com/kxddry/tg-mcp'
    $config = Join-Path $env:USERPROFILE '.config/tg-mcp'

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
            Write-Host "Installing uv in $bin"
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

    function Install-Release {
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
        if (-not $latest) { throw "No stable release found at $repo." }
        $commit = $tags[$latest]
        if ($commit -cnotmatch '^[0-9a-f]{40}$') { throw "Invalid commit for v$latest." }

        # The v1.5.0 tag predates native Windows support. Retire this pin at the next release.
        if ($latest -le [version]'1.5.0') {
            $commit = '30d5ed091cfa73a05832025de9cc1e866d5942f1'
            $latest = [version]'1.5.0'
            Write-Host "Using the Windows preview at $commit."
        }
        Write-Host "Installing tg-mcp v$latest"
        Invoke-Checked $uv @('tool', 'install', '--quiet', '--no-config', '--python', '3.13', "git+$repo@$commit")
        if ((Invoke-Checked $exe @('--version')) -cne "tg-mcp $latest") {
            throw "Expected tg-mcp $latest after installation."
        }
    }

    function Confirm-ExistingTool {
        $prefix = Join-Path (Invoke-Checked $uv @('tool', 'dir')) 'tg-mcp'
        # uv copies Windows launchers. Check both the copy and the source before login.
        $check = @'
import filecmp, pathlib, sys, tomllib
exe, root, repo = sys.argv[1:]
root = pathlib.Path(root)
with (root / 'uv-receipt.toml').open('rb') as f:
    requirements = tomllib.load(f)['tool']['requirements']
if not any(r.get('name') == 'tg-mcp' and r.get('git', '').split('?')[0].removesuffix('.git') == repo
           for r in requirements):
    sys.exit('The existing tg-mcp tool is from a different source.')
if not filecmp.cmp(root / 'Scripts/tg-mcp.exe', exe, shallow=False):
    sys.exit('The existing tg-mcp.exe does not match the uv tool.')
'@
        Invoke-Checked (Join-Path $prefix 'Scripts/python.exe') @('-IS', '-c', $check, $exe, $prefix, $repo)
    }

    function Connect-Telegram {
        # Python 3.13 creates a private directory on Windows with mode 0700.
        $prefix = Join-Path (Invoke-Checked $uv @('tool', 'dir')) 'tg-mcp'
        $mkdir = 'import pathlib, sys; pathlib.Path(sys.argv[1]).mkdir(0o700, parents=True, exist_ok=True)'
        Invoke-Checked (Join-Path $prefix 'Scripts/python.exe') @('-IS', '-c', $mkdir, $config)
        Push-Location -LiteralPath $config
        try {
            if (-not (Test-Path -LiteralPath '.env')) {
                if ([Console]::IsInputRedirected) {
                    Write-Host "Run the installer in a terminal to sign in, or run tg-mcp init --account personal in $config."
                    return
                }
                Invoke-Checked $exe @('init', '--account', 'personal')
            }
            Invoke-Checked $exe @('doctor', '--offline')
            Invoke-Checked $exe @('config', '--mode', 'stdio')
        } finally {
            Pop-Location
        }
    }

    $git = (Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not $git) { throw 'Install Git for Windows and run the installer again.' }
    $oldEncoding, $oldPython, $oldPrompt = [Console]::OutputEncoding, $env:PYTHONUTF8, $env:GIT_TERMINAL_PROMPT
    try {
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $env:PYTHONUTF8 = '1'
        $env:GIT_TERMINAL_PROMPT = '0'
        $uv = Get-Uv
        $bin = Invoke-Checked $uv @('tool', 'dir', '--bin')
        $exe = Join-Path $bin 'tg-mcp.exe'
        if (Test-Path -LiteralPath $exe) {
            Confirm-ExistingTool
            $installed = Invoke-Checked $exe @('--version')
            Write-Host "Keeping $installed. Run tg-mcp update to check for updates."
        } else {
            Install-Release
        }
        Write-Host "Executable: $exe"
        if ($env:PATH.Split(';') -notcontains $bin) {
            $escapedBin = $bin -replace "['\u2018-\u201b]", '$0$0'
            Write-Host ("To use tg-mcp in this shell, run:" + [Environment]::NewLine +
                '  $env:PATH = ''' + $escapedBin + ';'' + $env:PATH')
        }
        if (-not $NoSetup) { Connect-Telegram }
    } finally {
        [Console]::OutputEncoding = $oldEncoding
        $env:PYTHONUTF8 = $oldPython
        $env:GIT_TERMINAL_PROMPT = $oldPrompt
    }
}
