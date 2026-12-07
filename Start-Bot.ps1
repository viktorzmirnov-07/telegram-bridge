$ErrorActionPreference = 'Stop'
$botScript = Join-Path $PSScriptRoot 'bot.py'
$botPython = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$dataDir = if ($env:TELEGRAM_BRIDGE_DATA_DIR) { $env:TELEGRAM_BRIDGE_DATA_DIR } else { Join-Path $PSScriptRoot '.local' }
if (-not (Test-Path -LiteralPath (Join-Path $dataDir 'config.json'))) {
    throw 'Configure the bot with Setup-Telegram-Bot.bat first.'
}
if (-not (Test-Path -LiteralPath $botPython)) {
    throw 'Create the virtual environment and install requirements.txt first.'
}
function Find-BotProcess {
    Get-CimInstance Win32_Process | Where-Object {
        $_.Name -in @('python.exe', 'pythonw.exe') -and $_.CommandLine -and $_.CommandLine.Contains($botScript)
    }
}
if (Find-BotProcess) {
    Write-Host 'Telegram Bot is already running from this checkout.'
    return
}
Start-Process -FilePath $botPython -ArgumentList ('"' + $botScript + '"') -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
Start-Sleep -Seconds 2
if (-not (Find-BotProcess)) {
    throw "Telegram Bot exited. Check bot.log under $dataDir."
}
Write-Host 'Telegram Bot is running in the background.'
