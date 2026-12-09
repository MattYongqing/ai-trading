# Installs the "PaperTrader Watchdog" scheduled task: runs watchdog.ps1 every 15 minutes, all day,
# and wakes the PC from sleep to do it (the bots need the PC awake at 3:45 pm anyway).
# Also run automatically by update.ps1 if the task is missing. Remove with:
#   Unregister-ScheduledTask -TaskName "PaperTrader Watchdog" -Confirm:$false
$name = "PaperTrader Watchdog"
$script = Join-Path $PSScriptRoot "watchdog.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`"" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(5) `
    -RepetitionInterval (New-TimeSpan -Minutes 15) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Minutes 12) -MultipleInstances IgnoreNew
try {
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
        -Description "Restarts Docker/the trading bots if they stop; Telegram alert on missed runs." -Force | Out-Null
    Write-Host "Installed '$name' (every 15 minutes)."
} catch {
    Write-Host "Couldn't install '$name': $_"
}
