# Private HTTPS for the dashboards with your own domain (Caddy + Pi-hole + Tailscale, no open ports).
# Run via "Phone app (HTTPS with your domain).cmd".
Set-Location -Path $PSScriptRoot
$envFile = Join-Path $PSScriptRoot ".env"

function EnvValue($name) {
    if (-not (Test-Path $envFile)) { return "" }
    $line = Select-String -Path $envFile -Pattern "^\s*$name\s*=\s*(.*)$" | Select-Object -Last 1
    if ($line) { return $line.Matches[0].Groups[1].Value.Trim().Trim('"') } else { return "" }
}

# 1. Cloudflare token (you add it; it never leaves this PC)
if (-not (EnvValue "CLOUDFLARE_API_TOKEN")) {
    Write-Host ""
    Write-Host "Step 1: add a Cloudflare API token to .env" -ForegroundColor Yellow
    Write-Host "  Cloudflare dashboard > My Profile > API Tokens > Create Token > 'Edit zone DNS' template"
    Write-Host "  Permissions: Zone / DNS / Edit  (add: Zone / Zone / Read)"
    Write-Host "  Zone Resources: Include > Specific zone > hoodinstall.com"
    Write-Host "  Then add this line to .env (opening it in Notepad now):"
    Write-Host "     CLOUDFLARE_API_TOKEN=<the token>" -ForegroundColor Cyan
    Write-Host "  Save, close Notepad, and run this again."
    if (-not (Test-Path $envFile)) { New-Item $envFile -ItemType File | Out-Null }
    Start-Process notepad.exe $envFile
    exit 1
}
$domain = EnvValue "HTTPS_DOMAIN"; if (-not $domain) { $domain = "home.hoodinstall.com" }

# 2. This PC's Tailscale address (what Pi-hole will point the names at)
$ts = Get-Command tailscale -ErrorAction SilentlyContinue
if (-not $ts) { Write-Host "Tailscale isn't installed on this PC." -ForegroundColor Red; exit 1 }
$ip = (& tailscale ip -4 | Select-Object -First 1).Trim()
if (-not $ip) { Write-Host "Tailscale isn't signed in on this PC." -ForegroundColor Red; exit 1 }

# 3. Free port 443: the old Tailscale Serve addresses (:443/:8443/:10000) are replaced by Caddy
Write-Host "Turning off the old Tailscale Serve addresses (replaced by your own domain)..."
& tailscale serve reset 2>&1 | Out-Null

# 4. Build and start Caddy (update.ps1 adds it once the token is in .env)
& (Join-Path $PSScriptRoot "update.ps1") -Force

# 5. Wait for the certificate (first time takes about a minute)
Write-Host ""
Write-Host "Getting the certificate from Let's Encrypt (up to 2 minutes)..."
$ok = $false
for ($i = 0; $i -lt 24 -and -not $ok; $i++) {
    Start-Sleep -Seconds 5
    $code = & curl.exe -s -o NUL -w "%{http_code}" --resolve "paper.${domain}:443:127.0.0.1" "https://paper.$domain/manifest.webmanifest" 2>$null
    if ($code -eq "200") { $ok = $true }
}
if ($ok) { Write-Host "Certificate OK." -ForegroundColor Green }
else {
    Write-Host "Caddy isn't answering with a valid certificate yet. Its log:" -ForegroundColor Yellow
    docker logs --tail 25 caddy
}

# 6. What to put in Pi-hole
Write-Host ""
Write-Host "Last step, in Pi-hole (one time):" -ForegroundColor Yellow
Write-Host "  Pi-hole v6: Settings > All settings > Miscellaneous > misc.dnsmasq_lines, add this line, Save & apply:"
Write-Host "     address=/$domain/$ip" -ForegroundColor Cyan
Write-Host "  (Pi-hole v5: put the same line in /etc/dnsmasq.d/05-home.conf and run 'pihole restartdns')"
Write-Host ""
Write-Host "Then, on any device using Tailscale + Pi-hole:"
Write-Host "  Paper      https://paper.$domain"
Write-Host "  Robinhood  https://robinhood.$domain"
Write-Host "  Webull     https://webull.$domain"
Write-Host "On the phone: open one in Chrome, sign in, then tap 'Install app'. Remove the old .ts.net app."
Write-Host ""
$res = Resolve-DnsName "paper.$domain" -Type A -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress } | Select-Object -First 1
if ($res -and $res.IPAddress -eq $ip) { Write-Host "Pi-hole check: paper.$domain -> $ip  OK" -ForegroundColor Green }
else { Write-Host "Pi-hole check: paper.$domain doesn't point at $ip from this PC yet (add the line above)." -ForegroundColor Yellow }
