[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'Low')]
param(
    [string]$BridgeRoot = (Join-Path $env:LOCALAPPDATA 'DLSS5Stream\bridge\dlss5_bridge'),
    [string]$Source,
    [switch]$NoBackup
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($Source)) {
    $Source = Join-Path $PSScriptRoot '..\bridge\dlss5_bridge'
}
$Source = (Resolve-Path -LiteralPath $Source).Path
if (-not (Test-Path -LiteralPath (Join-Path $Source '__init__.py'))) {
    throw "Bridge source was not found at `"$Source`". Run this script from the repository checkout."
}
if (-not (Test-Path -LiteralPath $BridgeRoot)) {
    throw "The official DLSS Anything bridge was not found at `"$BridgeRoot`". Install the Companion App first."
}
if (-not (Test-Path -LiteralPath (Join-Path $BridgeRoot '__init__.py'))) {
    throw "`"$BridgeRoot`" does not look like the official dlss5_bridge folder."
}

if (Get-Process -Name NeuralWorker -ErrorAction SilentlyContinue) {
    Write-Warning 'NeuralWorker.exe is running. Close Edge and the standalone DLSS 5 Video Player before continuing.'
}

$files = @(Get-ChildItem -LiteralPath $Source -File -Filter '*.py')
if ($files.Count -eq 0) {
    throw "No Python bridge files were found in `"$Source`"."
}

if (-not $NoBackup) {
    $backup = "$BridgeRoot.backup-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    if ($PSCmdlet.ShouldProcess($backup, 'Create bridge backup')) {
        Copy-Item -LiteralPath $BridgeRoot -Destination $backup -Recurse
        Write-Host "Backup created: $backup"
    }
}

foreach ($file in $files) {
    $target = Join-Path $BridgeRoot $file.Name
    if ($PSCmdlet.ShouldProcess($target, 'Copy bridge source')) {
        Copy-Item -LiteralPath $file.FullName -Destination $target -Force
    }
}

if ($PSCmdlet.ShouldProcess($BridgeRoot, 'Remove stale Python bytecode cache')) {
    $cache = Join-Path $BridgeRoot '__pycache__'
    if (Test-Path -LiteralPath $cache) {
        Remove-Item -LiteralPath $cache -Recurse -Force
    }
}

Write-Host "Applied $($files.Count) bridge source files to $BridgeRoot"
Write-Host 'Restart Edge; the bridge starts on the next video session.'
