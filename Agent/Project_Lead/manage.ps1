param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Install','Secrets','Check','Doctor-Codex','Start','Stop','Restart','Status','Logs','Resolve')]
    [string]$Action,
    [int]$PostId,
    [string]$SentTs,
    [switch]$ConfirmedAbsent
)

$ErrorActionPreference = 'Stop'
$Runtime = Join-Path $PSScriptRoot '.runtime'
$Venv = Join-Path $PSScriptRoot '.venv'
$Python = Join-Path $Venv 'Scripts/python.exe'
$Main = Join-Path $PSScriptRoot 'main.py'
$SettingsFile = Join-Path $Runtime 'settings.json'
$CanonicalSettings = Join-Path $PSScriptRoot 'settings.toml'
$TokenFile = Join-Path $Runtime 'tokens.dpapi.json'
$PidFile = Join-Path $Runtime 'worker.pid'
$StopFile = Join-Path $Runtime 'stop'
$AgentLog = Join-Path $Runtime 'agent.log'
$TokenTypes = [ordered]@{ LEAD_SLACK_BOT_TOKEN='xoxb-'; LEAD_SLACK_APP_TOKEN='xapp-' }

function Read-Json($Path) {
    if ([IO.File]::Exists($Path)) { [IO.File]::ReadAllText($Path) | ConvertFrom-Json }
}

function Save-Json($Value, $Path) {
    $temporary = Join-Path $Runtime ([guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $Path) }
    } finally { if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) } }
}

function Get-Worker {
    if (-not [IO.File]::Exists($PidFile)) { return }
    [int]$workerId = 0
    if (-not [int]::TryParse([IO.File]::ReadAllText($PidFile), [ref]$workerId) -or $workerId -le 0) { return }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $workerId"
    $serveCommand = '(?:^|\s)"?{0}"?\s+serve(?:\s|$)' -f [regex]::Escape($Main)
    if ($process -and $process.CommandLine -match $serveCommand) { return $process }
}

function Find-Codex {
    $command = Get-Command codex.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $package = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
    if ($package) {
        $binary = Join-Path $package.InstallLocation 'app/resources/codex.exe'
        if ([IO.File]::Exists($binary)) { return $binary }
    }
    throw 'Codex CLI was not found. Install Codex or put codex.exe on PATH.'
}

function Save-SlackConfiguration {
    $hasCanonicalSettings = [IO.File]::Exists($CanonicalSettings)
    if (-not $hasCanonicalSettings) {
        $saved = Read-Json $SettingsFile
        $defaults = Read-Json (Join-Path $Runtime 'slack-defaults.json')
        $fields = [ordered]@{team_id='Workspace ID (T...)'; app_id='Slack App ID (A...)'; channel_id='Private channel ID (C... or G...)'; user_id='Allowed member ID (U... or W...)'}
        $patterns = @{team_id='^T[A-Z0-9]+$'; app_id='^A[A-Z0-9]+$'; channel_id='^[CG][A-Z0-9]+$'; user_id='^[UW][A-Z0-9]+$'}
        $settings = [ordered]@{channel_name='project-lead'}
        foreach ($field in $fields.Keys) {
            $current = if ($saved.$field) { $saved.$field } else { $defaults.$field }
            $hint = if ($current) { " (Enter for $current)" } else { '' }
            $value = (Read-Host "$($fields[$field])$hint").Trim()
            if (-not $value) { $value = $current }
            if ($value -cnotmatch $patterns[$field]) { throw "Invalid Slack ID for $field." }
            $settings[$field] = $value
        }
    }
    $oldTokens = Read-Json $TokenFile
    $encrypted = [ordered]@{}
    foreach ($key in $TokenTypes.Keys) {
        $prefix = $TokenTypes[$key]
        $secure = Read-Host -AsSecureString "Project_Lead $key ($prefix, Enter to keep saved token)"
        try {
            if (-not $secure.Length -and $oldTokens.$key) { $encrypted[$key] = $oldTokens.$key; continue }
            $plain = [Net.NetworkCredential]::new('', $secure).Password
            if (-not $plain.StartsWith($prefix, [StringComparison]::Ordinal) -or
                $plain.Length -le $prefix.Length -or $plain -match '\s') { throw "Invalid token type for $key." }
            $encrypted[$key] = ConvertFrom-SecureString -SecureString $secure
        } finally { $plain = $null; $secure.Dispose() }
    }
    Save-Json $encrypted $TokenFile
    if (-not $hasCanonicalSettings) { Save-Json $settings $SettingsFile }
    Write-Output 'Project_Lead settings and Windows DPAPI-protected tokens saved. Run -Action Check.'
}

function With-Tokens([scriptblock]$Body) {
    $saved = Read-Json $TokenFile
    if (-not $saved -or -not ([IO.File]::Exists($CanonicalSettings) -or [IO.File]::Exists($SettingsFile))) {
        throw 'Run Project_Lead/manage.ps1 -Action Secrets in your own PowerShell window first.'
    }
    $previous = @{}
    try {
        foreach ($key in $TokenTypes.Keys) {
            $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
            $secure = ConvertTo-SecureString -String $saved.$key
            try { [Environment]::SetEnvironmentVariable($key, [Net.NetworkCredential]::new('', $secure).Password, 'Process') }
            finally { $secure.Dispose() }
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

function Invoke-Lead([string[]]$Arguments) {
    & $Python -X utf8 $Main @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Project_Lead command failed (exit $LASTEXITCODE)." }
}

function Start-Lead {
    if ($worker = Get-Worker) { Write-Output "Project_Lead already running (PID $($worker.ProcessId))."; return }
    $binary = Find-Codex
    With-Tokens {
        if ([IO.File]::Exists($StopFile)) { [IO.File]::Delete($StopFile) }
        $arguments = @('-X','utf8',('"{0}"' -f $Main),'serve','--codex',('"{0}"' -f $binary))
        $child = Start-Process -FilePath $Python -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
        for ($i = 0; $i -lt 40; $i++) {
            if ($child.WaitForExit(250)) { throw 'Worker exited during startup. Check .runtime/agent.log.' }
            if ($worker = Get-Worker) {
                Write-Output "Project_Lead launched (PID $($worker.ProcessId)). Check Logs for the Socket Mode connection."
                return
            }
        }
        Write-Output "Process launched (PID $($child.Id)); worker startup is pending. Check Status and Logs."
    }
}

function Stop-Lead {
    if ($worker = Get-Worker) {
        [IO.File]::WriteAllText($StopFile, 'stop')
        Wait-Process -Id $worker.ProcessId -Timeout 420 -ErrorAction SilentlyContinue
        if (Get-Worker) { throw 'The worker is still finishing a request. Check Status before restarting.' }
    }
    Write-Output 'Project_Lead is stopped.'
}

[IO.Directory]::CreateDirectory($Runtime) | Out-Null
switch ($Action) {
    'Install' {
        if (-not [IO.File]::Exists($Python)) {
            & python -m venv $Venv
            if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment setup failed.' }
        }
        & $Python -c 'import tomllib'
        if ($LASTEXITCODE -ne 0) { throw 'Project_Lead requires Python 3.11 or newer.' }
        & $Python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements.txt')
        if ($LASTEXITCODE -ne 0) { throw 'Slack SDK installation failed.' }
        return
    }
    'Secrets' {
        if (Get-Worker) { throw 'Stop the worker before changing Slack configuration.' }
        Save-SlackConfiguration
        return
    }
    'Logs' {
        if ([IO.File]::Exists($AgentLog)) { Get-Content -Encoding UTF8 -LiteralPath $AgentLog -Tail 60 }
        else { Write-Output 'No log has been recorded yet.' }
        return
    }
    'Stop' { Stop-Lead; return }
}
if (-not [IO.File]::Exists($Python)) { throw 'Run Project_Lead/manage.ps1 -Action Install first.' }
switch ($Action) {
    'Doctor-Codex' { Invoke-Lead @('doctor-codex','--codex',(Find-Codex)) }
    'Check' {
        if (Get-Worker) { throw 'Stop the worker before checking Socket Mode.' }
        With-Tokens { Invoke-Lead @('check','--codex',(Find-Codex)) }
    }
    'Start' { Start-Lead }
    'Restart' { Stop-Lead; Start-Lead }
    'Status' {
        if ($worker = Get-Worker) { Write-Output "Project_Lead running (PID $($worker.ProcessId))." }
        else { Write-Output 'Project_Lead is stopped.' }
        Invoke-Lead @('status')
    }
    'Resolve' {
        if ($PostId -le 0 -or ([bool]$SentTs -eq [bool]$ConfirmedAbsent)) {
            throw 'Check the Slack thread and supply -PostId with either -SentTs or -ConfirmedAbsent.'
        }
        if (Get-Worker) { throw 'Stop the worker before resolving a delivery.' }
        $options = if ($SentTs) { @('--sent-ts',$SentTs) } else { @('--confirmed-absent') }
        Invoke-Lead (@('resolve','--post-id',"$PostId") + $options)
    }
}
