# 注册本地 PG 每日备份计划任务（QI-DL-044）：每日 03:30 运行 deploy/pg/backup.sh
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_pg_backup_task.ps1 [-At "03:30"]
# 卸载：Unregister-ScheduledTask -TaskName QIPgDailyBackup -Confirm:$false
param(
    [string]$At = "03:30"
)
$ErrorActionPreference = "Stop"

$here = $PSScriptRoot
$repo = Split-Path -Parent $here
$backupSh = Join-Path $repo "deploy\pg\backup.sh"
if (-not (Test-Path $backupSh)) { throw "找不到 backup.sh：$backupSh" }

$gitBash = "C:\Program Files\Git\bin\bash.exe"
if (-not (Test-Path $gitBash)) { throw "找不到 Git Bash：$gitBash" }

# Windows 路径 → Git Bash 路径（D:\a\b → /d/a/b）
$p = $backupSh -replace "\\", "/"
$drive = $p.Substring(0, 1).ToLower()
$rest = $p.Substring(2)
$bashPath = "/$drive$rest"

$action = New-ScheduledTaskAction -Execute $gitBash `
    -Argument "-lc `"bash '$bashPath'`"" `
    -WorkingDirectory $repo

$trigger = New-ScheduledTaskTrigger -Daily -At $At

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName "QIPgDailyBackup" `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "QuantInsight 本地 PG 每日备份（pg_dump → 工作区 _archive/backups/pg，保留 30 份；QI-DL-044）" -Force | Out-Null

Write-Host "已注册计划任务 QIPgDailyBackup（每日 $At）"
Get-ScheduledTask -TaskName "QIPgDailyBackup" | Select-Object TaskName, State | Format-Table
