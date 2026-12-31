# LiteCode updater: downloads the latest build from your Google Drive
# (LiteCode folder -> litecode-update.zip), applies it over this folder
# WITHOUT touching your .env keys, saved chats (.litecode) or IoT data
# (none of those are inside the zip), then starts the server.
# Run it by double-clicking update-litecode.bat.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$DriveFileId = '1z9fekUv_0IdQqsv8DlP0B7euBh1cAeYQ'
$zip   = Join-Path $env:TEMP 'litecode-update.zip'
$stage = Join-Path $env:TEMP ('litecode-stage-' + [guid]::NewGuid().ToString('N'))
$uri   = 'https://drive.google.com/uc?export=download&id=' + $DriveFileId

Write-Host 'Downloading the latest LiteCode build from your Google Drive...'
curl.exe -L --fail --retry 3 -o $zip $uri
if ($LASTEXITCODE -ne 0) { throw 'Download failed. Check your internet connection, then run update-litecode.bat again.' }
if ((Get-Item $zip).Length -lt 10000) { throw 'Downloaded file is suspiciously small - Drive may have returned a web page instead of the zip. Run update-litecode.bat again.' }

New-Item -ItemType Directory -Path $stage | Out-Null
Expand-Archive -LiteralPath $zip -DestinationPath $stage -Force
$stagedRoot = Join-Path $stage 'litecode'
if (-not (Test-Path $stagedRoot)) { $stagedRoot = $stage }

function Read-Ver([string]$p) { if (Test-Path $p) { (Get-Content $p -Raw).Trim() } else { '' } }
$localVer = Read-Ver (Join-Path $root 'LITECODE_VERSION.txt')
$newVer   = Read-Ver (Join-Path $stagedRoot 'LITECODE_VERSION.txt')

if ($localVer -ne '' -and $localVer -eq $newVer) {
    Write-Host ('Already up to date: ' + $newVer)
} else {
    Write-Host ('Updating LiteCode: ' + $localVer + ' -> ' + $newVer)
    Copy-Item -Path (Join-Path $stagedRoot '*') -Destination $root -Recurse -Force
    Write-Host 'Update applied. Your .env keys and saved chats (.litecode) were NOT touched.'
}
Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue

Write-Host ''
Write-Host 'Starting LiteCode - open http://127.0.0.1:8765 in your browser.'
Write-Host '(Keep this window open while using LiteCode. Ctrl+C or close it to stop.)'
Write-Host ''
if (Get-Command python -ErrorAction SilentlyContinue) { python litecode.py --web } else { py litecode.py --web }
