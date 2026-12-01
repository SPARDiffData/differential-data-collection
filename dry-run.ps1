# Starts a diffdata dry run on Windows: a fresh start beside whatever is already there.
# For testing only: producers use install.ps1. Run in PowerShell, not as administrator:
#
#   irm https://raw.githubusercontent.com/SPARDiffData/differential-data-collection/main/dry-run.ps1 | iex
#
# It downloads install.ps1, renames .diffdata and diffdata-data in your user folder to
# <name>-before-<run name> if they're there, then runs install.ps1 with a new code folder,
# ddc-<run name>, also in your user folder. install.ps1 still takes $env:DIFFDATA_TEAM_FILE.
#
# It never deletes, opens or copies anything, and never replaces a file or folder. It stops
# before moving anything if install.ps1 can't be downloaded, if it runs as administrator, or if
# Claude Code runs it. If a folder can't be moved, it stops before installing. It stops with
# `return`, which leaves the person's PowerShell window open.

& {
    $ErrorActionPreference = 'Stop'
    $InstallUrl = 'https://raw.githubusercontent.com/SPARDiffData/differential-data-collection/main/install.ps1'
    function Fail([string]$Text) { Write-Host "diffdata dry run: $Text" -ForegroundColor Red }

    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Fail "Don't run this as administrator: open PowerShell normally and run the line again. Nothing was changed."
        return
    }
    if (Test-Path Env:CLAUDECODE) {
        Fail 'Run this yourself, in your own PowerShell, not through Claude. Nothing was changed.'
        return
    }
    $UserFolder = $env:USERPROFILE
    if (-not $UserFolder -or -not (Test-Path -LiteralPath $UserFolder -PathType Container)) {
        Fail "Couldn't find your user folder. Nothing was changed."
        return
    }
    $installer = $null
    try { $installer = [string](Invoke-RestMethod $InstallUrl) } catch { }
    if (-not $installer) {
        Fail "Couldn't download the installer. Check your connection, then run the line again. Nothing was changed."
        return
    }

    $run = Get-Date -Format 'MMdd-HHmmss'
    foreach ($name in ".diffdata-before-$run", "diffdata-data-before-$run", "ddc-$run") {
        if (Test-Path -LiteralPath (Join-Path $UserFolder $name)) {
            Fail "$name is already in your user folder. Wait a second, then run the line again. Nothing was changed."
            return
        }
    }
    foreach ($name in '.diffdata', 'diffdata-data') {
        $old = Join-Path $UserFolder $name
        if (Get-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue) {
            try { Rename-Item -LiteralPath $old -NewName "$name-before-$run" -Force } catch { }
            if (Get-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue) {
                Fail "Couldn't move $name. Close anything using it and get help. Nothing was deleted or installed."
                return
            }
            Write-Host "Moved $name to $name-before-$run"
        }
    }
    Write-Host "RUN-NAME: $run"
    Write-Host 'If the installer stops, fix the problem, then run the dry-run line again, not the install line.'
    Write-Host 'Anything already moved keeps its new name.'
    $before = $env:DIFFDATA_REPO
    try {
        $env:DIFFDATA_REPO = Join-Path $UserFolder "ddc-$run"
        Invoke-Expression $installer
    }
    finally {
        $env:DIFFDATA_REPO = $before
    }
}
