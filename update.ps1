# Pull the latest code from GitHub and rebuild the containers, only when something changed.
#   .\update.ps1          update if there are new commits (skips during market hours)
#   .\update.ps1 -Force   rebuild now even if nothing changed or the market is open
# Your .env, config.yaml and state\ (journal, kill switch) are never touched.
param([switch]$Force)

$ErrorActionPreference = "Continue"   # native tools (git, docker) write progress to stderr; we check exit codes instead
Set-Location -Path $PSScriptRoot
$log = Join-Path $PSScriptRoot "state\update.log"
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "state") | Out-Null

function Log($msg) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Write-Host $line
    Add-Content -Path $log -Value $line
}

function Notify($text) {
    # Telegram alert using the bot settings in .env (silently skipped if not set)
    if (-not (Test-Path .env)) { return }
    $env_ = @{}
    Get-Content .env | Where-Object { $_ -match '^\s*([A-Z_]+)\s*=\s*(.*)$' } | ForEach-Object {
        $env_[$Matches[1]] = $Matches[2].Trim().Trim('"')
    }
    if ($env_.TELEGRAM_BOT_TOKEN -and $env_.TELEGRAM_CHAT_ID) {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        for ($try = 1; $try -le 3; $try++) {   # the network can be slow right after Docker restarts
            try {
                Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$($env_.TELEGRAM_BOT_TOKEN)/sendMessage" `
                    -Body @{ chat_id = $env_.TELEGRAM_CHAT_ID; text = $text } -TimeoutSec 20 | Out-Null
                return
            } catch {
                if ($try -eq 3) { Log "Telegram send failed after 3 tries: $_" } else { Start-Sleep -Seconds 10 }
            }
        }
    }
}

function Wait-Docker {
    for ($i = 0; $i -lt 2; $i++) {
        docker info *> $null
        if ($LASTEXITCODE -eq 0) { return $true }
        if ($i -eq 0) {
            $exe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
            if (Test-Path $exe) { Log "Starting Docker Desktop..."; Start-Process $exe }
            for ($t = 0; $t -lt 36; $t++) {   # wait up to 3 minutes
                Start-Sleep -Seconds 5
                docker info *> $null
                if ($LASTEXITCODE -eq 0) { return $true }
            }
        }
    }
    return $false
}

# Robinhood services run only after you've connected Robinhood (Connect Robinhood.cmd).
# The Webull bot runs once config.webull.yaml exists (copy it from config.webull.example.yaml).
$profiles = @()
if (Test-Path (Join-Path $PSScriptRoot "state\robinhood\robinhood_oauth.json")) {
    $profiles += "robinhood"
    if (-not (Test-Path config.robinhood.yaml)) { Copy-Item config.robinhood.example.yaml config.robinhood.yaml }
}
if (Test-Path (Join-Path $PSScriptRoot "config.webull.yaml")) { $profiles += "webull" }
# Private HTTPS (Caddy) runs once a Cloudflare API token is in .env.
$envFile = Join-Path $PSScriptRoot ".env"
if ((Test-Path $envFile) -and (Select-String -Path $envFile -Pattern '^\s*CLOUDFLARE_API_TOKEN\s*=\s*\S' -Quiet)) { $profiles += "https" }
$env:COMPOSE_PROFILES = ($profiles -join ",")

# Make sure the watchdog task exists (added Dec 2026; installs itself on the next update)
if (-not (Get-ScheduledTask -TaskName "PaperTrader Watchdog" -ErrorAction SilentlyContinue)) {
    & (Join-Path $PSScriptRoot "install-watchdog.ps1") | Out-Null
    if (Get-ScheduledTask -TaskName "PaperTrader Watchdog" -ErrorAction SilentlyContinue) { Log "Installed the watchdog (every 15 minutes)." }
}

try {
    # Don't restart the bot while it might be trading (9:25 am - 4:05 pm ET on weekdays).
    $et = [System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId((Get-Date), "Eastern Standard Time")
    $mins = $et.Hour * 60 + $et.Minute
    $marketHours = ($et.DayOfWeek -ne "Saturday") -and ($et.DayOfWeek -ne "Sunday") -and ($mins -ge 565) -and ($mins -le 965)
    if ($marketHours -and -not $Force) { Log "Market hours (ET); skipping. Use -Force to update anyway."; exit 0 }

    git fetch --quiet origin main
    if ($LASTEXITCODE -ne 0) { throw "git fetch failed (no internet, or GitHub sign-in needed)" }
    $local = (git rev-parse HEAD).Trim()
    $remote = (git rev-parse origin/main).Trim()

    # Containers only read .env when they are created, so restart them if it changed.
    $envHashFile = Join-Path $PSScriptRoot "state\.env.sha256"
    $envHash = if (Test-Path .env) { (Get-FileHash .env -Algorithm SHA256).Hash } else { "" }
    $envChanged = -not (Test-Path $envHashFile) -or ((Get-Content $envHashFile -ErrorAction SilentlyContinue) -ne $envHash)

    # Rebuild if the running containers were built from different code than this folder has
    # (e.g. someone pulled the code without rebuilding).
    $builtFile = Join-Path $PSScriptRoot "state\.built_commit"
    $built = if (Test-Path $builtFile) { (Get-Content $builtFile -ErrorAction SilentlyContinue | Select-Object -First 1) } else { "" }
    $needsBuild = ($built -ne $local)

    if ($local -eq $remote -and -not $Force -and -not $needsBuild) {
        # No new code. Still make sure the bot is running with the current .env.
        if (Wait-Docker) {
            if ($envChanged) {
                docker compose up -d --force-recreate 2>&1 | Out-Null
                if ($LASTEXITCODE -eq 0) { Set-Content $envHashFile $envHash; Log ".env changed; containers restarted."; Notify "Paper trader restarted with updated .env settings." }
            } else {
                $running = docker compose ps --status running --services 2>$null
                $wanted = @("papertrader", "swing-bot") + $(if ($profiles -contains "robinhood") { @("robinhood-bot") } else { @() }) + $(if ($profiles -contains "webull") { @("webull-bot") } else { @() })
                if (($wanted | Where-Object { -not ($running -match $_) }).Count -gt 0) { Log "Containers not running; starting them."; docker compose up -d 2>&1 | Out-Null }
            }
        }
        Log "Up to date ($($local.Substring(0,7)))."
        exit 0
    }

    $changes = if ($local -ne $remote) { git log --oneline "$local..$remote" 2>$null } else { $null }
    if ($local -ne $remote) {
        git pull --ff-only --quiet origin main
        if ($LASTEXITCODE -ne 0) { throw "git pull failed: local code files were edited. Run 'git status' to see which." }
    }
    if (-not (Test-Path config.yaml)) { Copy-Item config.example.yaml config.yaml }
    if (-not (Test-Path config.swing.yaml)) { Copy-Item config.swing.example.yaml config.swing.yaml }
    if (Test-Path .venv\Scripts\python.exe) {
        # uv-made environments have no pip; add it, and never let a broken .venv stop the update
        & .\.venv\Scripts\python.exe -m pip --version *> $null
        if ($LASTEXITCODE -ne 0) { & .\.venv\Scripts\python.exe -m ensurepip --upgrade *> $null }
        & .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Log "Note: couldn't update .venv packages (run 'Fix Python env.cmd'); Docker update continues." }
    }

    if (-not (Wait-Docker)) { throw "Docker Desktop is not running and could not be started" }
    docker compose up -d --build --force-recreate 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "docker compose build failed; run 'docker compose up -d --build' to see why" }
    Set-Content $envHashFile $envHash
    Set-Content $builtFile (git rev-parse HEAD).Trim()

    $new = (git rev-parse --short HEAD).Trim()
    Log "Updated to $new"
    $msg = "Paper trader updated to $new"
    if ($changes) { $msg += "`n" + (($changes | Select-Object -First 8) -join "`n") }
    Notify $msg
}
catch {
    Log "UPDATE FAILED: $_"
    Notify "Paper trader auto-update failed: $_"
    exit 1
}
