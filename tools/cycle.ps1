$ErrorActionPreference = "Continue"
Set-Location "$PSScriptRoot\.."

# Optional trade-alert webhook. Set NOTIFY_WEBHOOK_URL in the environment, or
# put the URL in secrets/webhook_url.txt (gitignored). Never commit a webhook URL.
if (-not $env:NOTIFY_WEBHOOK_URL) {
    $urlFile = Join-Path (Get-Location) "secrets\webhook_url.txt"
    if (Test-Path $urlFile) {
        $env:NOTIFY_WEBHOOK_URL = (Get-Content -Raw $urlFile).Trim()
    }
}

$log = "logs\cycle-$(Get-Date -Format yyyy-MM-dd).log"
"=== $(Get-Date -Format o)" | Add-Content $log
& .\.venv\Scripts\python.exe -m kalshi_bot run --once --live *>> $log
& .\.venv\Scripts\python.exe tools\notify.py *>> $log
