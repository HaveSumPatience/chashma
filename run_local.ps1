# Starts Chashma on this laptop: the Stripe webhook listener plus the web app, then opens the browser.
# Usage (from the chashma folder):   .\run_local.ps1          sample AI answers, free
#                                    .\run_local.ps1 -RealAI  calls Claude (uses credits)
param([switch]$RealAI)

Set-Location $PSScriptRoot
$stripe = (Get-Command stripe -ErrorAction SilentlyContinue).Source
if (-not $stripe) { $stripe = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\stripe.exe" }

$listener = $null
if (Test-Path $stripe) {
    # The CLI's own signing secret for this machine; kept in this window's memory only.
    $env:STR_WEBHOOK_SECRET = (& $stripe listen --print-secret).Trim()
    $listener = Start-Process -FilePath $stripe -PassThru -WindowStyle Minimized -ArgumentList @(
        "listen", "--forward-to", "localhost:8000/stripe/webhook",
        "--events", "checkout.session.completed,invoice.paid,invoice.payment_action_required,invoice.payment_failed,billing.alert.triggered")
    Write-Host "Stripe listener started (minimised window)."
} else {
    Write-Host "Stripe CLI not found: payments work, but payment updates will not arrive on this laptop."
}

$env:CHASHMA_AI = if ($RealAI) { "real" } else { "fake" }
Write-Host "AI mode: $env:CHASHMA_AI. Opening http://localhost:8000 ... (Ctrl+C here to stop)"
Start-Job { Start-Sleep 3; Start-Process "http://localhost:8000" } | Out-Null
try {
    python -m uvicorn app.main:app --port 8000
} finally {
    if ($listener) { Stop-Process -Id $listener.Id -ErrorAction SilentlyContinue }
}
