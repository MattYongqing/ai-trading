# Watchdog: runs every 15 minutes (Task Scheduler, "PaperTrader Watchdog").
#  1. Docker Desktop down?      -> start it, bring the bots back up, Telegram you.
#  2. A bot container stopped?  -> start it again, Telegram you.
#  3. A bot missed today's run? -> Telegram you (once per bot per day). Uses trader/health.py.
# Quiet when everything is fine. Log: state\watchdog.log
Set-Location -Path $PSScriptRoot
$ErrorActionPreference = "Continue"
$stateDir = Join-Path $PSScriptRoot "state"
$log = Join-Path $stateDir "watchdog.log"
$sentFile = Join-Path $stateDir "watchdog_sent.json"

function Log($msg) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $log -Value $line
    if ((Get-Item $log).Length -gt 512KB) { Get-Content $log -Tail 2000 | Set-Content "$log.tmp"; Move-Item -Force "$log.tmp" $log }
}

function Notify($text) {
    if (-not (Test-Path .env)) { return }
    $e = @{}
    Get-Content .env | Where-Object { $_ -match '^\s*([A-Z_]+)\s*=\s*(.*)$' } | ForEach-Object { $e[$Matches[1]] = $Matches[2].Trim().Trim('"') }
    if (-not ($e.TELEGRAM_BOT_TOKEN -and $e.TELEGRAM_CHAT_ID)) { return }
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    for ($try = 1; $try -le 3; $try++) {
        try {
            Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$($e.TELEGRAM_BOT_TOKEN)/sendMessage" `
                -Body @{ chat_id = $e.TELEGRAM_CHAT_ID; text = "Watchdog: $text" } -TimeoutSec 20 | Out-Null
            return
        } catch { Start-Sleep -Seconds 10 }
    }
    Log "Telegram send failed: $text"
}

# Send a given alert at most once per period (key -> last sent time)
function NotifyOnce($key, $text, $hours) {
    $sent = @{}
    if (Test-Path $sentFile) { try { (Get-Content $sentFile -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $sent[$_.Name] = $_.Value } } catch {} }
    $last = if ($sent[$key]) { [datetime]$sent[$key] } else { [datetime]::MinValue }
    if ((Get-Date) - $last -lt (New-TimeSpan -Hours $hours)) { return }
    Notify $text
    $sent[$key] = (Get-Date).ToString("o")
    $sent | ConvertTo-Json | Set-Content $sentFile
}

function DockerUp { docker info *> $null; return ($LASTEXITCODE -eq 0) }

# Same profiles as update.ps1
$profiles = @()
if (Test-Path (Join-Path $stateDir "robinhood\robinhood_oauth.json")) { $profiles += "robinhood" }
if (Test-Path config.webull.yaml) { $profiles += "webull" }
if ((Test-Path .env) -and (Select-String -Path .env -Pattern '^\s*CLOUDFLARE_API_TOKEN\s*=\s*\S' -Quiet)) { $profiles += "https" }
$env:COMPOSE_PROFILES = ($profiles -join ",")

# Don't fight an update that's rebuilding right now
$upd = Get-ScheduledTask -TaskName "PaperTrader AutoUpdate" -ErrorAction SilentlyContinue
if ($upd -and $upd.State -eq "Running") { exit 0 }

# 1. Docker
if (-not (DockerUp)) {
    Log "Docker is not running; starting Docker Desktop."
    $exe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    if (Test-Path $exe) { Start-Process $exe }
    $ok = $false
    for ($t = 0; $t -lt 48; $t++) { Start-Sleep -Seconds 5; if (DockerUp) { $ok = $true; break } }   # up to 4 minutes
    if (-not $ok) {
        # Docker Desktop sometimes hangs: restart its WSL engine once and try again
        Log "Docker didn't come up; restarting WSL and Docker Desktop."
        Get-Process "Docker Desktop" -ErrorAction SilentlyContinue | Stop-Process -Force
        wsl --shutdown 2>$null
        Start-Sleep -Seconds 5
        if (Test-Path $exe) { Start-Process $exe }
        for ($t = 0; $t -lt 48; $t++) { Start-Sleep -Seconds 5; if (DockerUp) { $ok = $true; break } }
    }
    if (-not $ok) {
        Log "Docker still down."
        NotifyOnce "docker-down" "Docker Desktop is down on the PC and won't start, so the trading bots are NOT running. Open Docker Desktop on the PC." 2
        exit 1
    }
    docker compose up -d 2>&1 | Out-Null
    Log "Docker was down; restarted it and the bots."
    Notify "Docker Desktop had stopped on the PC; I restarted it and the bots are running again."
}

# 2. Containers
$wanted = @("papertrader", "swing-bot", "dashboard") +
    $(if ($profiles -contains "robinhood") { @("robinhood-bot", "robinhood-dashboard") } else { @() }) +
    $(if ($profiles -contains "webull") { @("webull-bot", "webull-dashboard") } else { @() }) +
    $(if ($profiles -contains "https") { @("caddy") } else { @() })
$running = @(docker compose ps --status running --services 2>$null)
$down = @($wanted | Where-Object { $running -notcontains $_ })
if ($down.Count -gt 0) {
    docker compose up -d 2>&1 | Out-Null
    Start-Sleep -Seconds 10
    $running = @(docker compose ps --status running --services 2>$null)
    $still = @($wanted | Where-Object { $running -notcontains $_ })
    Log "Containers were down: $($down -join ', '); still down after restart: $($still -join ', ')"
    if ($still.Count -gt 0) {
        NotifyOnce "containers-$($still -join ',')" "These won't stay up: $($still -join ', '). Run 'docker compose logs $($still[0])' on the PC to see why." 6
    } else {
        Notify "Restarted stopped containers: $($down -join ', ')."
    }
}

# 3. Missed runs (checked inside the bot container, which has the journals and Alpaca's market calendar)
$out = @(docker compose exec -T papertrader python -m trader.health 2>$null)
foreach ($line in $out) {
    if ($line -match "didn't run today") {
        $bot = ($line -split " didn't")[0]
        Log $line
        NotifyOnce "missed-$bot-$(Get-Date -Format yyyy-MM-dd)" "$line Check the dashboard or 'docker compose logs' on the PC." 24
    }
}
