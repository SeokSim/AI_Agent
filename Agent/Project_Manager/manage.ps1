param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("Secrets", "SlackIdentity", "Start", "Stop", "Restart", "Status", "Check", "Sync")]
    [string]$Action
)

$ErrorActionPreference = "Stop"
$pmRuntime = Join-Path $PSScriptRoot ".runtime"
$pmPython = Join-Path $PSScriptRoot ".venv/Scripts/python.exe"
$pmMain = Join-Path $PSScriptRoot "main.py"
$pmPidPath = Join-Path $pmRuntime "server.pid"
$pmStopPath = Join-Path $pmRuntime "stop"
$pmLegacyGooglePath = Join-Path $pmRuntime "google-key-path.txt"
$pmGoogleHelper = Join-Path $PSScriptRoot "../Common/GoogleCredential.ps1"
$pmProtectedGooglePath = Join-Path $pmRuntime "google-credential-path.dpapi"
$pmSecrets = [ordered]@{
    SLACK_BOT_TOKEN = "Slack OAuth & Permissions > Bot User OAuth Token (xoxb-)"
    SLACK_APP_TOKEN = "Slack Basic Information > App-Level Tokens (xapp-)"
}
New-Item -ItemType Directory -Force -Path $pmRuntime | Out-Null
if (Test-Path -LiteralPath $pmGoogleHelper -PathType Leaf) {
    Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security')
    . $pmGoogleHelper
}

function Get-RunningAgent {
    if (Test-Path -LiteralPath $pmPidPath) {
        $workerId = (Get-Content -LiteralPath $pmPidPath -Raw).Trim()
        if ($workerId -match '^[0-9]+$') {
            $process = Get-CimInstance Win32_Process -Filter "ProcessId=$workerId"
            if ($process -and $process.CommandLine -like "*$pmMain*" -and $process.CommandLine -match '\bserve\b') {
                return $process
            }
        }
    }
}

function With-Credentials([scriptblock]$Operation) {
    $previous = @{}
    try {
        foreach ($name in $pmSecrets.Keys) {
            $file = Join-Path $pmRuntime "$name.clixml"
            if (Test-Path -LiteralPath $file) {
                $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
                $secure = Import-Clixml -LiteralPath $file
                $credential = [System.Net.NetworkCredential]::new("", $secure)
                [Environment]::SetEnvironmentVariable($name, $credential.Password, "Process")
            }
        }
        if ([string]::IsNullOrWhiteSpace($env:GOOGLE_APPLICATION_CREDENTIALS)) {
            $path = $null
            if (Test-Path -LiteralPath $pmProtectedGooglePath -PathType Leaf) {
                if (-not (Get-Command Get-AgentGoogleCredentialPath -ErrorAction SilentlyContinue)) {
                    throw "Restore Agent/Common/GoogleCredential.ps1 to read the protected Google credential path."
                }
                $path = Get-AgentGoogleCredentialPath -RuntimeDirectory $pmRuntime
            } elseif (Test-Path -LiteralPath $pmLegacyGooglePath -PathType Leaf) {
                $path = (Get-Content -LiteralPath $pmLegacyGooglePath -Raw).Trim()
            }
            if ($path) {
                $name = "GOOGLE_APPLICATION_CREDENTIALS"
                $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
                [Environment]::SetEnvironmentVariable($name, $path, "Process")
            }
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

function Start-Agent {
    if ($current = Get-RunningAgent) {
        Write-Output "Project_Manager is already running (PID $($current.ProcessId))."
        return
    }
    if (Test-Path -LiteralPath $pmStopPath) { Remove-Item -LiteralPath $pmStopPath }
    With-Credentials {
        $process = Start-Process -FilePath $pmPython -ArgumentList ('"{0}" serve' -f $pmMain) -WindowStyle Hidden -PassThru -WorkingDirectory $PSScriptRoot
        Start-Sleep -Seconds 2
        $process.Refresh()
        if ($process.HasExited) { throw "Project_Manager exited. Check .runtime/project_manager.log." }
        Write-Output "Project_Manager is starting. Check .runtime/project_manager.log for Socket Mode startup."
    }
}

function Stop-Agent {
    if ($current = Get-RunningAgent) {
        Set-Content -LiteralPath $pmStopPath -Value "stop"
        $deadline = (Get-Date).AddSeconds(600)
        do {
            Start-Sleep -Seconds 1
            $active = Get-Process -Id $current.ProcessId -ErrorAction SilentlyContinue
        } while ($active -and (Get-Date) -lt $deadline)
        if ($active) { throw "Project_Manager is still finishing its current work. Check the log." }
    }
    Write-Output "Project_Manager is stopped."
}

if ($Action -eq "Secrets") {
    if (-not (Get-Command Set-AgentGoogleCredentialPath -ErrorAction SilentlyContinue)) {
        throw "Restore Agent/Common/GoogleCredential.ps1 before changing Project_Manager credentials."
    }
    foreach ($name in $pmSecrets.Keys) {
        $secure = Read-Host -AsSecureString "$($pmSecrets[$name]) (Enter to keep)"
        try {
            if ($secure.Length -gt 0) { $secure | Export-Clixml -LiteralPath (Join-Path $pmRuntime "$name.clixml") }
        } finally { if ($null -ne $secure) { $secure.Dispose() } }
    }
    Set-AgentGoogleCredentialPath -RuntimeDirectory $pmRuntime
    return
}
if (-not (Test-Path -LiteralPath $pmPython)) { throw "Install the Project_Manager virtual environment first." }

switch ($Action) {
    "Start" { Start-Agent }
    "Stop" { Stop-Agent }
    "Restart" { Stop-Agent; Start-Agent }
    "Status" {
        if ($current = Get-RunningAgent) { Write-Output "Project_Manager running (PID $($current.ProcessId))." }
        else { Write-Output "Project_Manager is stopped." }
        & $pmPython $pmMain pending
    }
    "Check" { With-Credentials { & $pmPython $pmMain doctor }; exit $LASTEXITCODE }
    "Sync" { With-Credentials { & $pmPython $pmMain sync }; exit $LASTEXITCODE }
    "SlackIdentity" { With-Credentials { & $pmPython $pmMain slack-identity }; exit $LASTEXITCODE }
}
