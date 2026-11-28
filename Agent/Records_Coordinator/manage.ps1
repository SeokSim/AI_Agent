param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Install','Secrets','Check','Start','Status','Stop','Restart','Logs','ApproveMeetingCatalog','RecoverMeeting')]
    [string]$Action,
    [switch]$WorkspaceOnly,
    [string]$DataSourceId,
    [string]$PreviousDataSourceId,
    [string]$ThreadUrl,
    [switch]$ConfirmAbsent
)

$ErrorActionPreference = 'Stop'
$Runtime = Join-Path $PSScriptRoot '.runtime'
$Venv = Join-Path $PSScriptRoot '.venv'
$Python = Join-Path $Venv 'Scripts/python.exe'
$Main = Join-Path $PSScriptRoot 'main.py'
$PidFile = Join-Path $Runtime 'worker.pid'
$StopFile = Join-Path $Runtime 'stop'
$SlackFile = Join-Path $Runtime 'tokens.dpapi.json'
$NotionFile = Join-Path $Runtime 'notion-token.dpapi'
$AgentLog = Join-Path $Runtime 'agent.log'
$botFormat = '^xoxb-[A-Za-z0-9-]+$'
$appFormat = '^xapp-[A-Za-z0-9-]+$'
$TokenPatterns = [ordered]@{ RECORDS_SLACK_BOT_TOKEN=$botFormat; RECORDS_SLACK_APP_TOKEN=$appFormat }
. (Join-Path $PSScriptRoot '../Common/GoogleCredential.ps1')

function Read-SlackSecrets {
    if ([IO.File]::Exists($SlackFile)) { [IO.File]::ReadAllText($SlackFile) | ConvertFrom-Json }
}

function Save-SecretFile([string]$Path, [string]$Content) {
    $temporary = Join-Path $Runtime ([guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temporary, $Content, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $Path) }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Get-Worker {
    if (-not [IO.File]::Exists($PidFile)) { return }
    [int]$workerId = 0
    if (-not [int]::TryParse([IO.File]::ReadAllText($PidFile), [ref]$workerId) -or $workerId -le 0) { return }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $workerId"
    $command = '(?:^|\s)"?{0}"?\s+serve(?:\s|$)' -f [regex]::Escape($Main)
    if ($process -and $process.CommandLine -match $command) { $process }
}

function Find-Codex {
    $command = Get-Command codex.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $package = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
    if ($package) {
        $binary = Join-Path $package.InstallLocation 'app/resources/codex.exe'
        if ([IO.File]::Exists($binary)) { return $binary }
    }
    throw 'Install Codex or put codex.exe on PATH.'
}

function Save-Secrets {
    $old = Read-SlackSecrets
    $saved = [ordered]@{}
    foreach ($key in $TokenPatterns.Keys) {
        $secure = Read-Host -AsSecureString "$key (Enter to keep or skip)"
        try {
            if (-not $secure.Length) {
                if ($old -and $old.$key) { $saved[$key] = $old.$key }
                continue
            }
            if ([Net.NetworkCredential]::new('', $secure).Password -cnotmatch $TokenPatterns[$key]) {
                throw "Invalid token type for $key."
            }
            $saved[$key] = ConvertFrom-SecureString -SecureString $secure
        } finally { $secure.Dispose() }
    }
    if ($saved.Count -eq 1) { throw 'Provide both Slack tokens, or skip both to use the common installer.' }
    if ($saved.Count -eq 2) { Save-SecretFile $SlackFile ($saved | ConvertTo-Json -Compress) }
    Set-AgentGoogleCredentialPath -RuntimeDirectory $Runtime
    $notion = Read-Host -AsSecureString 'Notion integration token (Enter to keep or skip)'
    try {
        if ($notion.Length) {
            if ([Net.NetworkCredential]::new('', $notion).Password -cnotmatch '^(ntn_|secret_)[A-Za-z0-9_-]+$') {
                throw 'Enter the Notion internal integration token.'
            }
            Save-SecretFile $NotionFile (ConvertFrom-SecureString -SecureString $notion)
        }
    } finally { $notion.Dispose() }
}

function With-Credentials([scriptblock]$Body, [switch]$NotionOnly) {
    $names = @($TokenPatterns.Keys) + @('RECORDS_GOOGLE_PATH','RECORDS_NOTION_TOKEN')
    $previous = @{}
    try {
        foreach ($name in $names) {
            $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            [Environment]::SetEnvironmentVariable($name, [NullString]::Value, 'Process')
        }
        if (-not $NotionOnly) {
            $slack = Read-SlackSecrets
            foreach ($key in $TokenPatterns.Keys) {
                if ($slack -and $slack.$key) {
                    $secure = ConvertTo-SecureString -String $slack.$key
                    try { [Environment]::SetEnvironmentVariable($key, [Net.NetworkCredential]::new('', $secure).Password, 'Process') }
                    finally { $secure.Dispose() }
                }
            }
        }
        if (-not $WorkspaceOnly) {
            if (-not $NotionOnly) {
                $google = Get-AgentGoogleCredentialPath -RuntimeDirectory $Runtime
                if ($google) { [Environment]::SetEnvironmentVariable('RECORDS_GOOGLE_PATH', $google, 'Process') }
            }
            if ([IO.File]::Exists($NotionFile)) {
                $secure = ConvertTo-SecureString -String ([IO.File]::ReadAllText($NotionFile))
                try { [Environment]::SetEnvironmentVariable('RECORDS_NOTION_TOKEN', [Net.NetworkCredential]::new('', $secure).Password, 'Process') }
                finally { $secure.Dispose() }
            }
        }
        & $Body
    } finally {
        foreach ($key in $previous.Keys) {
            if ($null -eq $previous[$key]) {
                [Environment]::SetEnvironmentVariable($key, [NullString]::Value, 'Process')
            } else {
                [Environment]::SetEnvironmentVariable($key, $previous[$key], 'Process')
            }
        }
    }
}

function Stop-Worker {
    if ($worker = Get-Worker) {
        [IO.File]::WriteAllText($StopFile, 'stop')
        Wait-Process -Id $worker.ProcessId -Timeout 20 -ErrorAction SilentlyContinue
        if (Get-Worker) { throw 'Stop requested. Check Status until the current operation completes.' }
    }
    Write-Output 'Records_Coordinator is stopped.'
}

function Start-Worker {
    if (Get-Worker) { Write-Output 'Records_Coordinator is already running.'; return }
    $binary = Find-Codex
    With-Credentials {
        if ([IO.File]::Exists($StopFile)) { [IO.File]::Delete($StopFile) }
        $arguments = @('-X','utf8',('"{0}"' -f $Main),'serve','--codex',('"{0}"' -f $binary))
        if ($WorkspaceOnly) { $arguments += '--workspace-only' }
        $child = Start-Process -FilePath $Python -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
        for ($i = 0; $i -lt 40; $i++) {
            if ($child.WaitForExit(250)) { throw 'Worker startup failed. Run Check and consult Logs.' }
            if ($worker = Get-Worker) {
                Write-Output "Worker launched (PID $($worker.ProcessId)). Verify Socket Mode in Logs."
                return
            }
        }
        Write-Output "Worker startup pending (PID $($child.Id)). Check Status and Logs."
    }
}

[IO.Directory]::CreateDirectory($Runtime) | Out-Null
switch ($Action) {
    'Install' {
        if (-not [IO.File]::Exists($Python)) { & python -m venv $Venv; if ($LASTEXITCODE) { throw 'Virtual environment setup failed.' } }
        & $Python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements.txt')
        if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
        return
    }
    'Secrets' {
        if (Get-Worker) { throw 'Stop the worker before changing credentials.' }
        Save-Secrets
        return
    }
    'Stop' { Stop-Worker; return }
    'Logs' {
        if ([IO.File]::Exists($AgentLog)) { Get-Content -LiteralPath $AgentLog -Encoding UTF8 -Tail 60 }
        return
    }
}
if (-not [IO.File]::Exists($Python)) { throw 'Run manage.ps1 -Action Install first.' }
switch ($Action) {
    { $_ -in @('ApproveMeetingCatalog','RecoverMeeting') } {
        if ($WorkspaceOnly -or (Get-Worker)) { throw 'Stop the records worker before catalogue maintenance.' }
        With-Credentials -NotionOnly -Body {
            if ($Action -eq 'ApproveMeetingCatalog') {
                if (-not $DataSourceId) { throw 'Specify the approved data source ID.' }
                $arguments = @('-X','utf8',$Main,'approve-catalog','--data-source-id',$DataSourceId)
                if ($PreviousDataSourceId) { $arguments += @('--previous-data-source-id',$PreviousDataSourceId) }
            } else {
                if (-not $ThreadUrl) { throw 'Specify the original Slack thread permalink.' }
                $arguments = @('-X','utf8',$Main,'recover-meeting','--thread-url',$ThreadUrl)
                if ($ConfirmAbsent) { $arguments += '--confirm-absent' }
            }
            & $Python @arguments
            if ($LASTEXITCODE) { throw 'Catalogue maintenance needs attention.' }
        }
        return
    }
    'Check' {
        if (Get-Worker) { throw 'Stop the worker before opening a Socket Mode connection for Check.' }
        With-Credentials {
            $arguments = @('-X', 'utf8', $Main, 'check', '--codex', (Find-Codex))
            if ($WorkspaceOnly) { $arguments += '--workspace-only' }
            & $Python @arguments
            if ($LASTEXITCODE) { throw 'One or more checks need attention.' }
        }
    }
    'Start' { Start-Worker }
    'Restart' { Stop-Worker; Start-Worker }
    'Status' {
        if ($worker = Get-Worker) {
            $mode = if ($worker.CommandLine -match '(?:^|\s)--workspace-only(?:\s|$)') { 'workspace tools' } else { 'records' }
            Write-Output "Records_Coordinator running (PID $($worker.ProcessId), $mode)."
        }
        else { Write-Output 'Records_Coordinator is stopped.' }
        & $Python -X utf8 $Main status
    }
}
