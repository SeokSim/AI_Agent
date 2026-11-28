param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('Install','Secrets','Check','Start','Stop','Restart','Status','Logs','Resolve')]
    [string]$Action,
    [int]$PostId,
    [string]$SentTs,
    [switch]$ConfirmedAbsent
)

$ErrorActionPreference = 'Stop'
$Runtime = Join-Path $PSScriptRoot '.runtime/slack'
$Venv = Join-Path $PSScriptRoot '.venv'
$Python = Join-Path $Venv 'Scripts/python.exe'
$Main = Join-Path $PSScriptRoot 'main.py'
$TokenFile = Join-Path $Runtime 'tokens.dpapi.json'
$PidFile = Join-Path $Runtime 'worker.pid'
$StopFile = Join-Path $Runtime 'stop'
$AgentLog = Join-Path $Runtime 'agent.log'
$TokenTypes = [ordered]@{ POLICY_SLACK_BOT_TOKEN='xoxb-'; POLICY_SLACK_APP_TOKEN='xapp-' }

function Read-Tokens {
    if ([IO.File]::Exists($TokenFile)) { [IO.File]::ReadAllText($TokenFile) | ConvertFrom-Json }
}

function Save-Tokens {
    $previous = Read-Tokens
    $encrypted = [ordered]@{}
    foreach ($key in $TokenTypes.Keys) {
        $prefix = $TokenTypes[$key]
        $secure = Read-Host -AsSecureString "$key ($prefix, Enter to keep saved token)"
        try {
            if (-not $secure.Length -and $previous.$key) { $encrypted[$key] = $previous.$key; continue }
            $plain = [Net.NetworkCredential]::new('', $secure).Password
            if (-not $plain.StartsWith($prefix, [StringComparison]::Ordinal) -or
                $plain.Length -le $prefix.Length -or $plain -match '\s') { throw "Invalid token type for $key." }
            $encrypted[$key] = ConvertFrom-SecureString -SecureString $secure
        } finally { $plain = $null; $secure.Dispose() }
    }
    $temporary = Join-Path $Runtime ([guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temporary, ($encrypted | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($TokenFile)) { [IO.File]::Replace($temporary, $TokenFile, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $TokenFile) }
    } finally { if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) } }
    Write-Output 'Policy_Manager Slack tokens saved using Windows DPAPI. Run -Action Check.'
}

function With-Tokens([scriptblock]$Body) {
    $saved = Read-Tokens
    if (-not $saved) { throw 'Run manage.ps1 -Action Secrets in your own PowerShell window first.' }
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

function Get-Worker {
    if (-not [IO.File]::Exists($PidFile)) { return }
    [int]$workerId = 0
    if (-not [int]::TryParse([IO.File]::ReadAllText($PidFile), [ref]$workerId) -or $workerId -le 0) { return }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $workerId"
    $serveCommand = '(?:^|\s)"?{0}"?\s+slack\s+serve(?:\s|$)' -f [regex]::Escape($Main)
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
    throw 'Codex CLI was not found.'
}

function Invoke-Slack([string[]]$Arguments) {
    & $Python -X utf8 $Main slack @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Policy_Manager command failed (exit $LASTEXITCODE)." }
}

function Start-Worker {
    if ($worker = Get-Worker) { Write-Output "Policy_Manager is running (PID $($worker.ProcessId))."; return }
    $binary = Find-Codex
    With-Tokens {
        if ([IO.File]::Exists($StopFile)) { [IO.File]::Delete($StopFile) }
        $arguments = @('-X','utf8',('"{0}"' -f $Main),'slack','serve','--codex',('"{0}"' -f $binary))
        $child = Start-Process -FilePath $Python -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
        for ($i = 0; $i -lt 40; $i++) {
            if ($child.WaitForExit(250)) { throw 'Worker exited. Run -Action Logs.' }
            if (Get-Worker) { break }
        }
        Write-Output "Policy_Manager process started (PID $($child.Id)). Run -Action Logs to check Socket Mode."
    }
}

function Stop-Worker {
    if ($worker = Get-Worker) {
        [IO.File]::WriteAllText($StopFile, 'stop')
        Wait-Process -Id $worker.ProcessId -Timeout 420 -ErrorAction SilentlyContinue
        if (Get-Worker) { throw 'The worker is finishing a request. Check Status before restarting.' }
    }
    Write-Output 'Policy_Manager is stopped.'
}

[IO.Directory]::CreateDirectory($Runtime) | Out-Null
switch ($Action) {
    'Install' {
        if (-not [IO.File]::Exists($Python)) {
            & python -m venv $Venv
            if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment setup failed.' }
        }
        & $Python -c 'import tomllib'
        if ($LASTEXITCODE -ne 0) { throw 'Policy_Manager requires Python 3.11 or newer.' }
        & $Python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements.txt')
        if ($LASTEXITCODE -ne 0) { throw 'Slack SDK installation failed.' }
        return
    }
    'Secrets' {
        if (Get-Worker) { throw 'Stop the worker before changing Slack tokens.' }
        Save-Tokens
        return
    }
    'Logs' {
        if ([IO.File]::Exists($AgentLog)) { Get-Content -Encoding UTF8 -LiteralPath $AgentLog -Tail 60 }
        else { Write-Output 'No log has been recorded yet.' }
        return
    }
    'Stop' { Stop-Worker; return }
}
if (-not [IO.File]::Exists($Python)) { throw 'Run manage.ps1 -Action Install first.' }
switch ($Action) {
    'Check' {
        if (Get-Worker) { throw 'Stop the worker before checking Socket Mode.' }
        With-Tokens { Invoke-Slack @('check','--codex',(Find-Codex)) }
    }
    'Start' { Start-Worker }
    'Restart' { Stop-Worker; Start-Worker }
    'Status' {
        if ($worker = Get-Worker) { Write-Output "Policy_Manager is running (PID $($worker.ProcessId))." }
        else { Write-Output 'Policy_Manager is stopped.' }
        Invoke-Slack @('status')
    }
    'Resolve' {
        if ($PostId -le 0 -or ([bool]$SentTs -eq [bool]$ConfirmedAbsent)) {
            throw 'Check the thread and supply -PostId with either -SentTs or -ConfirmedAbsent.'
        }
        if (Get-Worker) { throw 'Stop the worker before resolving a delivery.' }
        $options = if ($SentTs) { @('--sent-ts',$SentTs) } else { @('--confirmed-absent') }
        Invoke-Slack (@('resolve','--post-id',"$PostId") + $options)
    }
}
