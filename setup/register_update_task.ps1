# Registers (or removes) the Windows task "RankYoinker Updater" (since 2.7.3-dev1).
# Called by install_all.py (runs elevated / as SYSTEM inside the installer) and uninstall_all.py.
#
# The task runs setup\update_task.ps1 as SYSTEM, has no trigger and may be STARTED by every
# authenticated user (read + execute), but only SYSTEM and administrators may change or delete it.
# install_all.py only calls this when the program folder is under Program Files (admin-only
# writable) - a SYSTEM task must never run a script that a normal user could replace.
# Keep this file ASCII (Windows PowerShell 5.1 reads .ps1 without BOM as ANSI).
param([string]$AppDir = '', [switch]$Remove, [string]$ExtraArgs = '')

$ErrorActionPreference = 'Stop'
$Name = 'RankYoinker Updater'
$Sddl = 'D:(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;AU)'

$svc = New-Object -ComObject Schedule.Service
$svc.Connect()
$root = $svc.GetFolder('\')

if ($Remove) {
  try { $root.DeleteTask($Name, 0) } catch { }
  Write-Output 'removed'
  exit 0
}
if (-not $AppDir) { Write-Output 'no AppDir'; exit 2 }

function Esc([string]$s) { return [Security.SecurityElement]::Escape($s) }

$script = Join-Path $AppDir 'setup\update_task.ps1'
if (-not (Test-Path -LiteralPath $script)) { Write-Output "missing $script"; exit 3 }
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$cwd = Join-Path $env:SystemRoot 'System32'
# -ExtraArgs is only used by the CI test (test manifest); the installer never passes it
$arg = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $script + '"'
if ($ExtraArgs) { $arg = $arg + ' ' + $ExtraArgs }

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>RankYoinker</Author>
    <Description>Installs official RankYoinker updates without a UAC prompt. Only installers whose SHA-256 matches the version published on rankyoinker.de and GitHub are accepted. Removed when RankYoinker is uninstalled.</Description>
  </RegistrationInfo>
  <Triggers />
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$(Esc $ps)</Command>
      <Arguments>$(Esc $arg)</Arguments>
      <WorkingDirectory>$(Esc $cwd)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

# 6 = TASK_CREATE_OR_UPDATE, 5 = TASK_LOGON_SERVICE_ACCOUNT
$task = $null
try { $task = $root.RegisterTask($Name, $xml, 6, 'SYSTEM', $null, 5, $Sddl) }
catch { $task = $root.RegisterTask($Name, $xml, 6, $null, $null, 5, $Sddl) }
# The SDDL argument of RegisterTask is not applied on every Windows build - set it explicitly too
try { $task.SetSecurityDescriptor($Sddl, 0) } catch { Write-Output ('SetSecurityDescriptor: ' + $_.Exception.Message) }

$t = $root.GetTask($Name)
Write-Output ('registered user=' + $t.Definition.Principal.UserId + ' sd=' + $t.GetSecurityDescriptor(4))
exit 0
