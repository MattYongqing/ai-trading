# Pull the latest code and rebuild. Run from this folder:  .\update.ps1
# Your .env, config.yaml and state\ (journal, kill switch) are not touched.
git pull --ff-only
if ($LASTEXITCODE -ne 0) { Write-Host "git pull failed - see message above"; exit 1 }
if (-not (Test-Path config.yaml)) { Copy-Item config.example.yaml config.yaml }
if (Test-Path .venv) { .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt }
docker compose up -d --build
