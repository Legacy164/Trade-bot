# Deploys the bot to Koyeb as a worker service (no web port), using the values in .env.
#   - The keys and the Telegram token become Koyeb SECRETS (encrypted on Koyeb); the service reads them as
#     environment variables. The .env file itself is never uploaded.
#   - Only Dockerfile, requirements.txt and src/ are uploaded and built on Koyeb.
#   - Run it again after any change: it updates the secrets and redeploys the same service.
#
# One-time setup:  install the Koyeb CLI and log in (docs/KOYEB.md, step 2).
# Usage:           scripts\deploy_koyeb.bat
#                  scripts\deploy_koyeb.bat -Region fra -InstanceType eco-small
param(
    [string]$App = "tradebot",
    [string]$Service = "daily-bot",
    [string]$Region = "was",              # Washington, D.C.: closest to Alpaca and the US markets
    [string]$InstanceType = "eco-micro"   # 0.25 vCPU, 512 MB: enough for this bot
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Fail($msg) { Write-Host $msg -ForegroundColor Red; exit 1 }

$koyeb = Join-Path $root "tools\koyeb.exe"                # the CLI unzipped into tools\, or one on PATH
if (-not (Test-Path $koyeb)) {
    if (Get-Command koyeb -ErrorAction SilentlyContinue) { $koyeb = "koyeb" }
    else { Fail "The Koyeb CLI was not found. Put koyeb.exe in the tools folder (docs\KOYEB.md, step 2)." }
}
& $koyeb secrets list *> $null
if ($LASTEXITCODE -ne 0) { Fail "Not logged in to Koyeb. Run scripts\koyeb_login.bat, then run this again." }

if (-not (Test-Path ".env")) { Fail "No .env file. Run scripts\make_env.bat first." }
$vals = @{}
foreach ($line in Get-Content ".env" -Encoding UTF8) {
    $t = $line.Trim()
    if ($t -eq "" -or $t.StartsWith("#") -or -not $t.Contains("=")) { continue }
    $k, $v = $t.Split("=", 2); $vals[$k.Trim()] = $v.Trim()
}
if (-not "$($vals['ALPACA_API_KEY'])".StartsWith("PK")) { Fail "ALPACA_API_KEY in .env is not a paper key (PK...). Run scripts\make_env.bat." }
if (-not $vals["ALPACA_SECRET_KEY"] -or $vals["ALPACA_SECRET_KEY"].StartsWith("put-")) { Fail "ALPACA_SECRET_KEY missing in .env." }
$tg = $vals["TELEGRAM_BOT_TOKEN"]
$useTg = $tg -and -not $tg.StartsWith("put-")
if (-not $useTg) { Write-Host "No Telegram token in .env: the bot runs without Telegram logs." -ForegroundColor Yellow }

Write-Host ""
Write-Host "IMPORTANT: the bot must run in ONE place only." -ForegroundColor Yellow
Write-Host "If it is running in Docker on this PC, it will be stopped now so the two never trade at the same time." -ForegroundColor Yellow
$answer = Read-Host "Deploy to Koyeb ($App/$Service, $InstanceType in $Region) and stop the PC bot? Type yes"
if ($answer -ne "yes") { Fail "Cancelled. Nothing was changed." }

# ---- secrets ---------------------------------------------------------------------------------------
function Set-Secret($name, $value) {
    & $koyeb secrets update $name --value $value *> $null
    if ($LASTEXITCODE -ne 0) {
        & $koyeb secrets create $name --value $value *> $null
        if ($LASTEXITCODE -ne 0) { Fail "Could not create the Koyeb secret $name." }
        Write-Host "  secret $name created"
    } else { Write-Host "  secret $name updated" }
}
Write-Host "Saving secrets on Koyeb (values not shown)..."
Set-Secret "tradebot-alpaca-key" $vals["ALPACA_API_KEY"]
Set-Secret "tradebot-alpaca-secret" $vals["ALPACA_SECRET_KEY"]
if ($useTg) { Set-Secret "tradebot-telegram-token" $tg }

# ---- stop the PC bot ---------------------------------------------------------------------------------
if (Get-Command docker -ErrorAction SilentlyContinue) {
    & docker stop daily-bot *> $null
    if ($LASTEXITCODE -eq 0) { Write-Host "Stopped the daily-bot container on this PC." }
}

# ---- upload only what the image needs -----------------------------------------------------------------
$stage = Join-Path ([IO.Path]::GetTempPath()) ("tradebot-deploy-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Path $stage | Out-Null
try {
    Copy-Item Dockerfile, requirements.txt, .dockerignore -Destination $stage
    Copy-Item src -Destination (Join-Path $stage "src") -Recurse
    Get-ChildItem $stage -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

    $mode = $vals["ADDON_MODE"]; if (-not $mode) { $mode = "on" }
    $level = $vals["TELEGRAM_LEVEL"]; if (-not $level) { $level = "INFO" }
    $kargs = @("deploy", $stage, "$App/$Service",
        "--type", "worker", "--archive-builder", "docker",
        "--instance-type", $InstanceType, "--regions", $Region,
        "--min-scale", "1", "--max-scale", "1",
        "--deployment-strategy", "immediate",      # stop the old copy before the new one starts: never two bots
        "--env", "ALPACA_API_KEY={{secret.tradebot-alpaca-key}}",
        "--env", "ALPACA_SECRET_KEY={{secret.tradebot-alpaca-secret}}",
        "--env", "ADDON_MODE=$mode",
        "--env", "BOT=$(if ($vals['BOT']) { $vals['BOT'] } else { 'multi' })",
        "--env", "MAX_EXPOSURE_PCT=$(if ($vals['MAX_EXPOSURE_PCT']) { $vals['MAX_EXPOSURE_PCT'] } else { '100' })",
        "--env", "PARK_CASH=$(if ($vals['PARK_CASH']) { $vals['PARK_CASH'] } else { 'on' })",
        "--env", "BOT_NAME=Koyeb ($Region)",
        "--env", "BOT_DATA_DIR=/app/data")
    if ($useTg) {
        $kargs += @("--env", "TELEGRAM_BOT_TOKEN={{secret.tradebot-telegram-token}}",
                   "--env", "TELEGRAM_CHAT_ID=$($vals['TELEGRAM_CHAT_ID'])",
                   "--env", "TELEGRAM_LEVEL=$level",
                   "--env", "TELEGRAM_ADMINS=$($vals['TELEGRAM_ADMINS'])")
    }
    $kargs += @("--wait", "--wait-timeout", "15m")
    Write-Host "Uploading and building on Koyeb. This takes a few minutes..."
    & $koyeb @kargs
    if ($LASTEXITCODE -ne 0) {
        Fail "The deploy failed. See the Koyeb control panel > $App > $Service > Deployments for the build log. The PC bot is stopped: run scripts\start_bots.bat to run it here again."
    }
} finally {
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
}
Write-Host ""
Write-Host "Deployed. Live log: Koyeb control panel > $App > $Service > Logs (or your Telegram channel)." -ForegroundColor Green
Write-Host "The first lines should say: connected to Alpaca PAPER account ... and 'no saved state: rebuilt from Alpaca'."
Write-Host "Do NOT run scripts\start_bots.bat while the Koyeb service is running." -ForegroundColor Yellow
