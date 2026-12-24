# Creates or updates the .env file in the project folder with your credentials.
#   - Alpaca paper keys: taken from your Windows environment variables ALPACA_API_KEY / ALPACA_SECRET_KEY
#     (where the bot has read them so far); if they are not there, you are asked (the secret stays hidden).
#   - Telegram bot token: you are asked (hidden while you paste it). Press Enter to keep the one in .env.
#   - Both are checked: Alpaca must accept the keys and the account must be a PAPER account; Telegram gets a
#     test message in the channel.
# Nothing is shown on screen or sent anywhere else. Run it again any time to change a value.
#   scripts\make_env.bat              (double-click)
#   scripts\make_env.bat -NewTelegramToken   (always ask for the Telegram token again)
param([switch]$NewTelegramToken, [switch]$NewAlpacaKeys)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$envPath = Join-Path $root ".env"
$examplePath = Join-Path $root ".env.example"

function Read-EnvFile($path) {
    $h = [ordered]@{}
    if (Test-Path $path) {
        foreach ($line in Get-Content $path -Encoding UTF8) {
            $t = $line.Trim()
            if ($t -eq "" -or $t.StartsWith("#") -or -not $t.Contains("=")) { continue }
            $k, $v = $t.Split("=", 2)
            $h[$k.Trim()] = $v.Trim()
        }
    }
    return $h
}
function Is-Placeholder($v) { return (-not $v) -or $v.StartsWith("put-") }
function Read-Hidden($prompt) {
    $sec = Read-Host -Prompt $prompt -AsSecureString
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try { return ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($b)).Trim().Trim('"').Trim("'") }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}
function Win-Env($name) {
    foreach ($scope in "Process", "User", "Machine") {
        $v = [Environment]::GetEnvironmentVariable($name, $scope)
        if ($v) { return $v.Trim() }
    }
    return $null
}

$cur = Read-EnvFile $envPath
$vals = Read-EnvFile $examplePath
foreach ($k in $cur.Keys) { $vals[$k] = $cur[$k] }      # keep everything already in .env

# ---- Alpaca ------------------------------------------------------------------------------------------
if ($NewAlpacaKeys -or (Is-Placeholder $vals["ALPACA_API_KEY"]) -or (Is-Placeholder $vals["ALPACA_SECRET_KEY"])) {
    $k = Win-Env "ALPACA_API_KEY"; if (-not $k) { $k = Win-Env "APCA_API_KEY_ID" }
    $s = Win-Env "ALPACA_SECRET_KEY"; if (-not $s) { $s = Win-Env "APCA_API_SECRET_KEY" }
    if ($k -and $s -and -not $NewAlpacaKeys) {
        Write-Host "Alpaca keys found in your Windows environment variables (not shown)."
    } else {
        Write-Host "Alpaca PAPER keys: Alpaca dashboard > Paper account > API Keys."
        $k = (Read-Host "API Key ID (starts with PK)").Trim().Trim('"').Trim("'")
        $s = Read-Hidden "Secret Key (hidden while you paste it, then press Enter)"
    }
    $vals["ALPACA_API_KEY"] = $k; $vals["ALPACA_SECRET_KEY"] = $s
} else {
    Write-Host "Alpaca keys: keeping the ones already in .env (run with -NewAlpacaKeys to change them)."
}
$k = $vals["ALPACA_API_KEY"]
if ($k.StartsWith("AK")) { Write-Host "That is a LIVE-money key (AK...). Use a PAPER key (PK...). .env not changed." -ForegroundColor Red; exit 1 }
if (-not $k.StartsWith("PK")) { Write-Host "Paper keys start with PK. .env not changed." -ForegroundColor Red; exit 1 }
try {
    $acct = Invoke-RestMethod -Uri "https://paper-api.alpaca.markets/v2/account" -TimeoutSec 20 -Headers @{
        "APCA-API-KEY-ID" = $vals["ALPACA_API_KEY"]; "APCA-API-SECRET-KEY" = $vals["ALPACA_SECRET_KEY"] }
    if (-not "$($acct.account_number)".StartsWith("PA")) { Write-Host "Account $($acct.account_number) is not a paper account. .env not changed." -ForegroundColor Red; exit 1 }
    Write-Host "Alpaca OK: paper account $($acct.account_number), equity `$$([math]::Round([double]$acct.equity, 2))" -ForegroundColor Green
} catch {
    Write-Host "Alpaca did not accept the keys ($($_.Exception.Message)). .env not changed." -ForegroundColor Red; exit 1
}

# ---- Telegram ----------------------------------------------------------------------------------------
if ($NewTelegramToken -or (Is-Placeholder $vals["TELEGRAM_BOT_TOKEN"])) {
    Write-Host ""
    Write-Host "Telegram bot token from @BotFather (use a NEW one if the old token was ever shared)."
    $t = Read-Hidden "Token (hidden while you paste it; Enter alone = no Telegram)"
    if ($t) { $vals["TELEGRAM_BOT_TOKEN"] = $t }
} else {
    Write-Host "Telegram token: keeping the one already in .env (run with -NewTelegramToken to change it)."
}
if (Is-Placeholder $vals["TELEGRAM_CHAT_ID"]) { $vals["TELEGRAM_CHAT_ID"] = "-1005961893636" }
if (-not (Is-Placeholder $vals["TELEGRAM_BOT_TOKEN"])) {
    try {
        $me = Invoke-RestMethod -Uri "https://api.telegram.org/bot$($vals['TELEGRAM_BOT_TOKEN'])/getMe" -TimeoutSec 20
        $null = Invoke-RestMethod -Method Post -TimeoutSec 20 -Uri "https://api.telegram.org/bot$($vals['TELEGRAM_BOT_TOKEN'])/sendMessage" `
            -Body @{ chat_id = $vals["TELEGRAM_CHAT_ID"]; text = "tradebot: Telegram logging is set up." }
        Write-Host "Telegram OK: @$($me.result.username) posted a test message in the channel." -ForegroundColor Green
    } catch {
        Write-Host "Telegram check failed ($($_.Exception.Message))." -ForegroundColor Yellow
        Write-Host "Check the token, the channel id, and that the bot is an ADMIN of the channel. Saved anyway." -ForegroundColor Yellow
    }
}

# ---- write .env (same order and comments as .env.example; extra keys at the end) -------------------------
$out = New-Object System.Collections.Generic.List[string]
$done = @{}
foreach ($line in Get-Content $examplePath -Encoding UTF8) {
    $t = $line.Trim()
    if ($t -and -not $t.StartsWith("#") -and $t.Contains("=")) {
        $key = $t.Split("=", 2)[0].Trim()
        $out.Add("$key=$($vals[$key])"); $done[$key] = $true
    } else { $out.Add($line) }
}
foreach ($key in $vals.Keys) { if (-not $done[$key]) { $out.Add("$key=$($vals[$key])") } }
[IO.File]::WriteAllLines($envPath, $out, (New-Object Text.UTF8Encoding $false))
# readable by your Windows user only
& icacls $envPath /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
Write-Host ""
Write-Host "Saved: $envPath (only your Windows user can read it; it is never uploaded by the deploy script)." -ForegroundColor Green
