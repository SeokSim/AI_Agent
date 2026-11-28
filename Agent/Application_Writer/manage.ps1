param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("Secrets", "Check", "Start", "Stop", "Restart", "Status", "Resolve")]
    [string]$Action,
    [int]$OutboxId,
    [string]$SlackTs,
    [switch]$Absent
)

$ErrorActionPreference = "Stop"
$writerRuntime = Join-Path $PSScriptRoot ".runtime"
$writerPython = Join-Path $PSScriptRoot ".venv/Scripts/python.exe"
$writerMain = Join-Path $PSScriptRoot "main.py"
$writerLegacyMain = Join-Path $PSScriptRoot "slack_bot.py"
$writerPid = Join-Path $writerRuntime "server.pid"
$writerStop = Join-Path $writerRuntime "stop"
$writerTokens = [ordered]@{
    APPLICATION_WRITER_SLACK_BOT_TOKEN = @("OAuth & Permissions > Bot User OAuth Token", "xoxb-")
    APPLICATION_WRITER_SLACK_APP_TOKEN = @("Basic Information > App-Level Tokens > Generate Token and Scopes (connections:write)", "xapp-")
}

function Get-WriterProcess {
    if (Test-Path -LiteralPath $writerPid) {
        $idText = (Get-Content -LiteralPath $writerPid -Raw).Trim()
        if ($idText -match '^[0-9]+$') {
            $process = Get-CimInstance Win32_Process -Filter "ProcessId=$idText"
            if ($process) {
                foreach ($entryPoint in @($writerMain, $writerLegacyMain)) {
                    $entryPattern = [regex]::Escape($entryPoint)
                    if ($process.CommandLine -match ('(?:^|\s)(?:"{0}"|{0})\s+serve(?:\s|$)' -f $entryPattern)) {
                        return $process
                    }
                }
            }
        }
    }
}

function Invoke-WithWriterTokens([scriptblock]$Operation) {
    $previous = @{}
    try {
        foreach ($name in $writerTokens.Keys) {
            $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
            $file = Join-Path $writerRuntime "$name.clixml"
            if (-not (Test-Path -LiteralPath $file)) { throw "Run manage.ps1 -Action Secrets and enter the dedicated Slack app tokens." }
            $secure = Import-Clixml -LiteralPath $file
            $credential = [System.Net.NetworkCredential]::new("", $secure)
            [Environment]::SetEnvironmentVariable($name, $credential.Password, "Process")
        }
        & $Operation
    } finally {
        foreach ($name in $previous.Keys) {
            if ($null -eq $previous[$name]) {
                [Environment]::SetEnvironmentVariable($name, [NullString]::Value, "Process")
            } else {
                [Environment]::SetEnvironmentVariable($name, $previous[$name], "Process")
            }
        }
    }
}

function Start-Writer {
    if ($current = Get-WriterProcess) {
        Write-Output "Application writer is already running (PID $($current.ProcessId))."
        return
    }
    if (Test-Path -LiteralPath $writerStop) { Remove-Item -LiteralPath $writerStop }
    Invoke-WithWriterTokens {
        $process = Start-Process -FilePath $writerPython -ArgumentList ('"{0}" serve' -f $writerMain) -WindowStyle Hidden -PassThru -WorkingDirectory $PSScriptRoot
        Write-Output "Starting application writer (launcher PID $($process.Id)). Check Status and .runtime/application_writer.log."
    }
}

function Stop-Writer {
    if ($current = Get-WriterProcess) {
        Set-Content -LiteralPath $writerStop -Value "stop"
        Wait-Process -Id $current.ProcessId -Timeout 600 -ErrorAction Stop
    }
    Write-Output "Application writer is stopped."
}

New-Item -ItemType Directory -Force -Path $writerRuntime | Out-Null
if ($Action -eq "Secrets") {
    foreach ($name in $writerTokens.Keys) {
        $location, $prefix = $writerTokens[$name]
        $file = Join-Path $writerRuntime "$name.clixml"
        $secure = Read-Host -AsSecureString "$location ($prefix, Enter to keep the stored value)"
        if ($secure.Length -eq 0) {
            if (-not (Test-Path -LiteralPath $file)) { throw "No existing token for $location. Run manage.ps1 -Action Secrets again." }
            continue
        }
        $credential = [System.Net.NetworkCredential]::new("", $secure)
        if (-not $credential.Password.StartsWith($prefix)) { throw "Wrong token type for $location" }
        $secure | Export-Clixml -LiteralPath $file
    }
    return
}
if (-not (Test-Path -LiteralPath $writerPython)) { throw "Install the application writer virtual environment first. See SLACK.md." }

switch ($Action) {
    "Start" { Start-Writer }
    "Stop" { Stop-Writer }
    "Restart" { Stop-Writer; Start-Writer }
    "Check" { Invoke-WithWriterTokens { & $writerPython $writerMain check }; exit $LASTEXITCODE }
    "Status" {
        if ($current = Get-WriterProcess) { Write-Output "Application writer running (PID $($current.ProcessId))." }
        else { Write-Output "Application writer is stopped." }
        & $writerPython $writerMain status
        exit $LASTEXITCODE
    }
    "Resolve" {
        if (Get-WriterProcess) { throw "Stop the application writer before resolving delivery." }
        if ($OutboxId -lt 1 -or ($Absent.IsPresent -eq [bool]$SlackTs)) {
            throw "Use -OutboxId and exactly one of -SlackTs or -Absent."
        }
        if ($Absent) { & $writerPython $writerMain resolve $OutboxId --absent }
        else { & $writerPython $writerMain resolve $OutboxId --slack-ts $SlackTs }
        exit $LASTEXITCODE
    }
}
