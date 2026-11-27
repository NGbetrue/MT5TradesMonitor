[CmdletBinding()]
param([string]$UpdatePublicKey, [switch]$AllowUnsignedDev, [string]$PythonPath)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = if ($PythonPath) { (Resolve-Path -LiteralPath $PythonPath).Path } else { Join-Path $root '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create a project .venv with Python 3.11 x64 and install requirements-build.txt first.'
}

$id = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + ([guid]::NewGuid().ToString('N').Substring(0, 8))
$version = & $python -c "import sys; sys.path.insert(0, sys.argv[1]); from monitor import __version__; print(__version__)" $root
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+\.\d+$') { throw 'Invalid project version.' }
$archiveName = "MT5TradesMonitor-$version-win-x64.zip"
$sourceName = "MT5TradesMonitor-$version-source.zip"
$work = Join-Path $root ('build\' + $id)
[void][System.IO.Directory]::CreateDirectory($work)
if (-not $UpdatePublicKey) { $UpdatePublicKey = Join-Path $root 'update-release.pub' }
if (Test-Path -LiteralPath $UpdatePublicKey -PathType Leaf) {
    $keyText = (Get-Content -LiteralPath $UpdatePublicKey -Raw -Encoding ascii).Trim()
    if ($keyText -cnotmatch '^[0-9a-f]{64}$') { throw 'Invalid Ed25519 public key: expected 64 lowercase hex characters.' }
    $publicCopy = Join-Path $work 'update-release.pub'
    [System.IO.File]::WriteAllText($publicCopy, $keyText, [System.Text.Encoding]::ASCII)
} elseif (-not $AllowUnsignedDev -or $PSBoundParameters.ContainsKey('UpdatePublicKey')) {
    throw 'Provide -UpdatePublicKey <public-key-file>. For a local offline build only, use -AllowUnsignedDev.'
}
$dist = Join-Path (Join-Path $root 'dist') ("v" + $version)
if ((Test-Path -LiteralPath (Join-Path $dist 'MT5TradesMonitor')) -or (Test-Path -LiteralPath (Join-Path $dist $archiveName)) -or (Test-Path -LiteralPath (Join-Path $dist $sourceName))) {
    $dist = Join-Path $dist $id
}
$spec = Join-Path $root 'MT5TradesMonitor.spec'
$preflight = @'
import os, platform, struct, sys
from importlib.metadata import version
from pathlib import Path
if (os.name, sys.version_info[:2], struct.calcsize('P'), platform.machine().upper()) != ('nt', (3, 11), 8, 'AMD64'):
    raise SystemExit('Use Windows CPython 3.11 x64.')
for file in ('requirements.txt', 'requirements-build.txt'):
    for line in Path(file).read_text(encoding='utf-8').splitlines():
        if line and not line.startswith(('#', '-r ')):
            name, pinned = line.split('==')
            if version(name) != pinned:
                raise SystemExit(f'Reinstall requirements-build.txt: expected {name}=={pinned}.')
import MetaTrader5, numpy
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from PySide6 import QtWidgets
'@
Push-Location -LiteralPath $root
$savedPublicKey = $env:MT5_BUILD_UPDATE_PUBLIC_KEY
try {
    $env:MT5_BUILD_UPDATE_PUBLIC_KEY = $publicCopy
    & $python -c $preflight
    if ($LASTEXITCODE -ne 0) { throw 'Dependency check failed.' }
    $helperOutput = Join-Path $work 'helper-out'
    & $python -m PyInstaller --workpath $work --distpath $helperOutput (Join-Path $root 'MT5Update.spec')
    if ($LASTEXITCODE -ne 0) { throw 'Update helper build failed.' }
    & $python -m PyInstaller --workpath $work --distpath $dist $spec
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed. Previous releases were not changed.' }

    $release = Join-Path $dist 'MT5TradesMonitor'
    $internal = Join-Path $release '_internal'
    $helper = Join-Path $internal 'MT5Update.exe'
    Copy-Item -LiteralPath (Join-Path $helperOutput 'MT5Update.exe') -Destination $helper
    Copy-Item -LiteralPath (Join-Path $root 'LICENSE') -Destination $release
    & $python (Join-Path $PSScriptRoot 'bundle_notices.py') (Join-Path $internal 'third-party-licenses')
    if ($LASTEXITCODE -ne 0) { throw 'Third-party redistribution notices could not be assembled.' }
    $helperCheck = Start-Process -FilePath $helper -ArgumentList '--self-test' -WorkingDirectory $work -WindowStyle Hidden -PassThru -Wait
    if ($helperCheck.ExitCode -ne 0) { throw 'Standalone updater self-test failed.' }
    foreach ($pattern in @('MetaTrader5\_core*.pyd', 'numpy\_core\_multiarray_umath*.pyd', 'PySide6\plugins\platforms\qwindows.dll', 'cryptography\hazmat\bindings\_rust*.pyd')) {
        if (-not (Get-ChildItem -Path (Join-Path $internal $pattern) -File -ErrorAction SilentlyContinue)) {
            throw "Missing required runtime library: $pattern"
        }
    }

    $docs = Join-Path $release 'docs'
    [void][System.IO.Directory]::CreateDirectory($docs)
    $guideName = [string]::Concat([char]0x9996, [char]0x6B21, [char]0x4F7F, [char]0x7528, '.md')
    Copy-Item -LiteralPath (Join-Path (Join-Path $root 'docs') $guideName) -Destination $docs
    $zip = Join-Path $dist $archiveName
    Compress-Archive -LiteralPath $release -DestinationPath $zip -CompressionLevel Optimal
    $verify = Join-Path $work ('verify-' + [char]0x9A8C + [char]0x6536)
    Expand-Archive -LiteralPath $zip -DestinationPath $verify
    $extracted = Join-Path $verify 'MT5TradesMonitor'
    if (-not (Test-Path -LiteralPath (Join-Path (Join-Path $extracted 'docs') $guideName) -PathType Leaf)) {
        throw 'Archive is missing the first-use guide.'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $extracted '_internal\third-party-licenses\README.txt') -PathType Leaf)) {
        throw 'Archive is missing third-party redistribution notices.'
    }
    $check = Start-Process -FilePath (Join-Path $extracted 'MT5TradesMonitor.exe') -ArgumentList '--self-test' -WorkingDirectory $extracted -WindowStyle Hidden -PassThru -Wait
    if ($check.ExitCode -ne 0) { throw "Extracted executable self-test failed: $($check.ExitCode)" }
    Write-Host 'Extracted executable self-test: passed (exit 0).'
    $sourceZip = Join-Path $dist $sourceName
    & $python (Join-Path $PSScriptRoot 'source_archive.py') $sourceZip
    if ($LASTEXITCODE -ne 0) { throw 'Source archive failed.' }
    $hashes = foreach ($artifact in @($zip, $sourceZip)) {
        ((Get-FileHash -LiteralPath $artifact -Algorithm SHA256).Hash.ToLowerInvariant()) + '  ' + [IO.Path]::GetFileName($artifact)
    }
    $hashes | Set-Content -LiteralPath (Join-Path $dist 'SHA256SUMS.txt') -Encoding ASCII
    Write-Host "Release: $release"
    Write-Host "Archive: $zip"
    Write-Host "Source: $sourceZip"
}
finally {
    $env:MT5_BUILD_UPDATE_PUBLIC_KEY = $savedPublicKey
    Pop-Location
}
