# One-time setup: check GitHub for updates automatically.
#   Run once from this folder:  powershell -ExecutionPolicy Bypass -File .\install-autoupdate.ps1
#   Remove it later with:       Unregister-ScheduledTask -TaskName "PaperTrader AutoUpdate" -Confirm:$false
#
# Runs update.ps1 every day at 6:00 pm and when you sign in to Windows. update.ps1 only
# rebuilds when there is new code, never during market hours, and sends a Telegram message
# when it updates or fails.

$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "update.ps1"
$name = "PaperTrader AutoUpdate"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`"" `
    -WorkingDirectory $PSScriptRoot
$triggers = @(
    (New-ScheduledTaskTrigger -Daily -At "6:00PM"),
    (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)
)
$triggers[1].Delay = "PT3M"   # give Docker Desktop a few minutes to start after sign-in
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings `
    -Description "Pulls the paper trader from GitHub and rebuilds Docker when there is new code." -Force | Out-Null

git config --global --add safe.directory ($PSScriptRoot -replace '\\', '/') 2>$null

Write-Host "Installed '$name': daily at 6:00 pm and at sign-in."
Write-Host "Running a first update now..."
& $script -Force
