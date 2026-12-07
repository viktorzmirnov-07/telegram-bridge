param([string]$TaskName = 'Private AI Telegram Bot')
$ErrorActionPreference = 'Stop'
$botPython = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$botScript = Join-Path $PSScriptRoot 'bot.py'
if (-not (Test-Path -LiteralPath $botPython)) { throw 'Create the virtual environment and install requirements.txt first.' }
$arguments = '"' + $botScript + '"'
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.Actions.Count -ne 1 -or $existing.Actions[0].Arguments -ne $arguments -or $existing.Actions[0].Execute -ne $botPython) {
        throw "The task '$TaskName' belongs to another installation. Choose a distinct task name or migrate the old task explicitly."
    }
    Write-Host "Task '$TaskName' already starts this checkout at sign-in."
    return
}
$action = New-ScheduledTaskAction -Execute $botPython -Argument $arguments -WorkingDirectory $PSScriptRoot
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -Hidden
Register-ScheduledTask -TaskName $TaskName -Action $action -Principal $principal -Trigger $trigger -Settings $settings -Description 'Run the Telegram Bridge bot at sign-in.' | Out-Null
Write-Host "Task '$TaskName' will start Telegram Bot when you sign in."
