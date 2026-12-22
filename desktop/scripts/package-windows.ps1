# SPDX-License-Identifier: LicenseRef-MITNC-1.0
# Package an existing Tauri no-bundle build for x86_64-pc-windows-gnu.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WebView2Sdk,
    [string]$ReleaseDir
)
$ErrorActionPreference = 'Stop'
$desktop = Split-Path -Parent $PSScriptRoot
$project = Split-Path -Parent $desktop
if (-not $ReleaseDir) {
    $ReleaseDir = if ($env:CARGO_TARGET_DIR) { Join-Path $env:CARGO_TARGET_DIR 'release' }
        else { Join-Path $desktop 'src-tauri\target\release' }
}
$exe = Get-Item -LiteralPath (Join-Path $ReleaseDir 'jig-firewall.exe')
$loader = Get-Item -LiteralPath (Join-Path $ReleaseDir 'WebView2Loader.dll')
$version = (Get-Content -Raw -LiteralPath (Join-Path $desktop 'package.json') | ConvertFrom-Json).version
if ($exe.VersionInfo.ProductVersion -ne $version) { throw 'Build version differs from package.json.' }

$destination = Join-Path $project 'dist\desktop'
New-Item -ItemType Directory -Force -Path $destination | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem
$sdk = [System.IO.Compression.ZipFile]::OpenRead((Resolve-Path -LiteralPath $WebView2Sdk).Path)
try {
    $reference = $sdk.GetEntry('build/native/x64/WebView2Loader.dll').Open()
    try { $expected = (Get-FileHash -InputStream $reference -Algorithm SHA256).Hash }
    finally { $reference.Dispose() }
    if ((Get-FileHash -LiteralPath $loader.FullName -Algorithm SHA256).Hash -ne $expected) {
        throw 'The loader does not match this WebView2 SDK. Supply the matching NuGet archive.'
    }
    foreach ($file in @('LICENSE.txt','NOTICE.txt')) {
        [System.IO.Compression.ZipFileExtensions]::ExtractToFile(
            $sdk.GetEntry($file), (Join-Path $destination "WebView2-$file"), $true)
    }
} finally { $sdk.Dispose() }
Copy-Item -LiteralPath $exe.FullName -Destination (Join-Path $destination 'Jig-Firewall.exe')
Copy-Item -LiteralPath $loader.FullName -Destination $destination
Copy-Item -LiteralPath (Join-Path $project 'LICENSE') -Destination $destination
Copy-Item -LiteralPath (Join-Path $desktop 'README.md') -Destination $destination
& node (Join-Path $PSScriptRoot 'notices.mjs') (Join-Path $destination 'THIRD-PARTY-NOTICES.txt')
if ($LASTEXITCODE -ne 0) { throw 'Cannot generate third-party notices.' }
$names = @('Jig-Firewall.exe','WebView2Loader.dll','WebView2-LICENSE.txt','WebView2-NOTICE.txt',
           'LICENSE','README.md','THIRD-PARTY-NOTICES.txt')
$hashes = foreach ($name in $names) {
    $fileHash = Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $destination $name)
    "$($fileHash.Hash.ToLowerInvariant())  $name"
}
$hashes | Set-Content -LiteralPath (Join-Path $destination 'SHA256SUMS.txt') -Encoding ascii
Write-Output "Jig Firewall $version | $destination"
