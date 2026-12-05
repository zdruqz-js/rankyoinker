# RankYoinker Updater (since 2.7.3-dev1)
#
# Runs as the Windows task "RankYoinker Updater" with SYSTEM rights, so updates need no UAC prompt.
# The installer registers the task (register_update_task.ps1); any local user may START it, nobody
# but admins may change it. The task therefore trusts NOTHING a user can influence:
#   * it takes no input from the caller,
#   * the allowed installers are the versions published on rankyoinker.de (stable + dev) whose
#     SHA-256 ALSO matches the .sha256 file of that GitHub release,
#   * the candidate (the installer the RankYoinker service downloaded into a user profile) is first
#     copied into a folder only SYSTEM/admins can access, then hashed, then started from there,
#   * only strictly newer versions than the installed one, and never below $MinVersion (older
#     installers would start the service as SYSTEM - they don't know about this task).
# Progress goes to setup\update-state.json (readable by users, writable only by admins/SYSTEM);
# the update waiter of the service waits for it and starts the service as the user afterwards.
#
# -ManifestFile is only for the CI test (.github/workflows/update-task-test.yml): the registered task
# never passes it, and a user running this script directly only has their own rights.
# Keep this file ASCII: Windows PowerShell 5.1 reads .ps1 files without BOM as ANSI.
param([string]$ManifestFile = '')

$ErrorActionPreference = 'Stop'
$SetupDir = $PSScriptRoot
$AppDir = Split-Path -Parent $SetupDir
$StateFile = Join-Path $SetupDir 'update-state.json'
$Work = Join-Path $AppDir 'update'
$Repo = 'https://github.com/zdruqz-js/rankyoinker/releases/download'
$VersionUrl = 'https://rankyoinker.de/api/version'
$MinVersion = '2.7.3-dev1'
$UninstKey = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{8F1E9C3A-2B44-4E1A-9C7D-RANKYOINKER1}}_is1'
# milliseconds: the waiter only accepts a state whose 'at' is not older than its own start
$RunAt = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
$Started = 0   # 1 once the installer runs - the waiter must not fall back to the UAC installer then

function State([string]$phase, $extra) {
  $o = [ordered]@{ at = $RunAt; t = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); phase = $phase }
  if ($extra) { foreach ($k in $extra.Keys) { $o[$k] = $extra[$k] } }
  try { ($o | ConvertTo-Json -Compress) | Set-Content -LiteralPath $StateFile -Encoding UTF8 } catch { }
}

# Sort key like isNewer() in index.html: 2.7.3-dev1 < 2.7.3-dev2 < 2.7.3 < 2.7.3.1
function VerKey([string]$v) {
  $m = [regex]::Match([string]$v, '^(\d{1,4})\.(\d{1,4})\.(\d{1,4})(?:\.(\d{1,4}))?(?:-dev(\d{1,4}))?$')
  if (-not $m.Success) { return '' }
  $w = 0; if ($m.Groups[4].Success) { $w = [int]$m.Groups[4].Value }
  $d = 99999; if ($m.Groups[5].Success) { $d = [int]$m.Groups[5].Value }
  return ('{0:D5}.{1:D5}.{2:D5}.{3:D5}.{4:D5}' -f [int]$m.Groups[1].Value, [int]$m.Groups[2].Value, [int]$m.Groups[3].Value, $w, $d)
}

try {
  State 'start' $null
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

  # 1. Official versions (rankyoinker.de) - each one must match its GitHub release
  $entries = @()
  if ($ManifestFile) {
    # PS 5.1 hands a JSON array over as ONE object - foreach enumerates it
    $j = Get-Content -LiteralPath $ManifestFile -Raw | ConvertFrom-Json
    foreach ($x in $j) { $entries += $x }
  } else {
    foreach ($u in @($VersionUrl, ($VersionUrl + '?channel=dev'))) {
      try { $j = Invoke-RestMethod -Uri $u -UseBasicParsing -TimeoutSec 20 -UserAgent 'RankYoinker-Updater'; foreach ($x in $j) { $entries += $x } } catch { }
    }
  }
  $wc = New-Object Net.WebClient
  $wc.Headers['User-Agent'] = 'RankYoinker-Updater'
  $allowed = @{}
  foreach ($e in $entries) {
    $v = [string]$e.version
    $h = ([string]$e.sha256).ToLower()
    if (-not (VerKey $v) -or $h -notmatch '^[0-9a-f]{64}$' -or $allowed.ContainsKey($h)) { continue }
    $gh = ''
    try { $gh = (($wc.DownloadString("$Repo/v$v/RankYoinker-SetupV$v.exe.sha256")).Trim() -split '\s+')[0].ToLower() } catch { }
    if ($gh -eq $h) { $allowed[$h] = $v }
  }
  if ($allowed.Count -eq 0) { State 'error' @{ why = 'manifest' }; exit 2 }

  # 2. Installed version
  $installed = ''
  try { $installed = [string](Get-ItemProperty -LiteralPath $UninstKey).DisplayVersion } catch { }
  $instKey = VerKey $installed
  $minKey = VerKey $MinVersion

  # 3. Candidates: installers the service downloaded into a user profile
  $cands = @()
  foreach ($k in @(Get-ChildItem 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList' -ErrorAction SilentlyContinue)) {
    try {
      $p = [string](Get-ItemProperty -LiteralPath $k.PSPath).ProfileImagePath
      if (-not $p) { continue }
      $f = Join-Path ([Environment]::ExpandEnvironmentVariables($p)) 'AppData\Local\RankYoinker\rankyoinker-update.exe'
      $i = Get-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
      if ($i -and -not ($i.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $i.Length -gt 0 -and $i.Length -lt 300MB) { $cands += $i }
    } catch { }
  }
  if ($cands.Count -eq 0) { State 'rejected' @{ why = 'nofile' }; exit 3 }

  # 4. Copy into a folder only SYSTEM/admins can read or write, hash the COPY, pick the newest match
  if (-not (Test-Path -LiteralPath $Work)) { New-Item -ItemType Directory -Path $Work | Out-Null }
  & icacls.exe $Work /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
  $setup = Join-Path $Work 'RankYoinker-Setup.exe'
  $pick = $null
  $why = 'hash'
  foreach ($c in @($cands | Sort-Object LastWriteTimeUtc -Descending)) {
    Remove-Item -LiteralPath $setup -Force -ErrorAction SilentlyContinue
    try { Copy-Item -LiteralPath $c.FullName -Destination $setup -Force } catch { continue }
    $h = (Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash.ToLower()
    if (-not $allowed.ContainsKey($h)) { $why = 'hash'; continue }
    $v = $allowed[$h]
    $vk = VerKey $v
    if ($vk -lt $minKey) { $why = 'tooold'; continue }
    if ($instKey -and $vk -le $instKey) { $why = 'notnewer'; continue }
    $pick = $v
    break
  }
  if (-not $pick) {
    Remove-Item -LiteralPath $setup -Force -ErrorAction SilentlyContinue
    State 'rejected' @{ why = $why; installed = $installed }
    exit 4
  }

  # 5. Install silently. install_all.py sees SYSTEM and skips everything per-user (autostart,
  #    starting the service) - the waiter starts the service as the user afterwards.
  State 'install' @{ version = $pick; installed = $installed }
  $log = Join-Path $Work 'setup.log'
  $p = Start-Process -FilePath $setup -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/CLOSEAPPLICATIONS', ('/LOG="' + $log + '"')) -PassThru
  $null = $p.Handle
  $Started = 1
  if (-not $p.WaitForExit(900000)) { State 'error' @{ why = 'timeout'; version = $pick; started = 1 }; exit 5 }
  $code = $p.ExitCode
  try { Copy-Item -LiteralPath $log -Destination (Join-Path $SetupDir 'update-setup.log') -Force } catch { }
  Remove-Item -LiteralPath $setup -Force -ErrorAction SilentlyContinue
  State 'done' @{ version = $pick; code = $code }
  exit 0
} catch {
  $msg = [string]$_.Exception.Message
  if ($msg.Length -gt 200) { $msg = $msg.Substring(0, 200) }
  State 'error' @{ why = 'exception'; msg = $msg; started = $Started }
  exit 1
}
