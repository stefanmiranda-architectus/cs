# Install cs (https://github.com/stefanmiranda-architectus/cs) on Windows.
#
#   irm https://raw.githubusercontent.com/stefanmiranda-architectus/cs/main/install.ps1 | iex
#
# Installs uv (https://docs.astral.sh/uv/) if it's missing, then installs cs with it into
# %USERPROFILE%\.local\bin. uv brings its own Python, so nothing else is needed.
# Env: $env:CS_REF = '<branch|tag|commit>' to install a specific version (default: main).
#
# Works on Windows PowerShell 5.1 and PowerShell 7. The body runs in its own script block so
# `irm | iex` doesn't leak $ErrorActionPreference or variables into your session.
& {
    $ErrorActionPreference = 'Stop'
    $setQuiet = $false
    try {
        $Repo = 'https://github.com/stefanmiranda-architectus/cs'
        $Ref = if ($env:CS_REF) { $env:CS_REF } else { 'main' }
        $uvBinDir = if ($env:XDG_BIN_HOME) { $env:XDG_BIN_HOME } else { Join-Path $env:USERPROFILE '.local\bin' }

        if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
            throw 'git is required (cs works on git repositories). Install it first, e.g.: winget install Git.Git'
        }

        # Find uv by full path rather than changing PATH first: uv's installer and
        # `uv tool update-shell` only add the folder to your user PATH if it isn't there yet.
        $uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
        if (-not $uv -and (Test-Path (Join-Path $uvBinDir 'uv.exe'))) { $uv = Join-Path $uvBinDir 'uv.exe' }
        if (-not $uv) {
            Write-Host 'Installing uv (used to install and update cs) ...'
            $env:UV_PRINT_QUIET = '1'
            $setQuiet = $true
            Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
            $uv = Join-Path $uvBinDir 'uv.exe'
            if (-not (Test-Path $uv)) { throw "uv was installed but not found at $uv; open a new terminal and re-run" }
        }

        Write-Host "Installing cs from $Repo ($Ref) ..."
        & $uv tool install --quiet --force --python 3.13 "git+$Repo@$Ref"
        if ($LASTEXITCODE -ne 0) { throw 'uv tool install failed' }

        # Windows PowerShell 5.1 turns native stderr into a terminating error under 'Stop'.
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & $uv tool update-shell --quiet *> $null } catch { } finally { $ErrorActionPreference = $previousPreference }

        $binDir = (& $uv tool dir --bin | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or -not $binDir) { throw 'uv tool dir --bin failed' }
        Write-Host ''
        Write-Host "cs is installed in $binDir."
        & (Join-Path $binDir 'cs.exe') doctor
        Write-Host ''
        if (-not (($env:Path -split ';') -contains $binDir)) { Write-Host "Open a new terminal so 'cs' is on your PATH." }
        Write-Host "Next: cd into a git project and run 'cs'. Update later with 'cs self-update'."
    }
    finally {
        if ($setQuiet) { Remove-Item Env:\UV_PRINT_QUIET -ErrorAction SilentlyContinue }
    }
}
