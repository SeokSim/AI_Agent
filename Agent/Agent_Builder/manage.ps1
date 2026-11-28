param(
    [Parameter(Mandatory,Position=0)]
    [ValidateSet('Secrets','Check','Start','Stop','Restart','Status','Resolve','Install')]
    [string]$Action,
    [int]$PostId,
    [string]$SentTs,
    [switch]$ConfirmedAbsent
)

$ErrorActionPreference = 'Stop'
$runtime = Join-Path $PSScriptRoot '.runtime'
$entry = Join-Path $PSScriptRoot 'main.py'
$legacyEntry = Join-Path $PSScriptRoot 'builder.py'
$workerEntry = [regex]::Escape($entry) + '|' + [regex]::Escape($legacyEntry)
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
$tokensFile = Join-Path $runtime 'slack-tokens.dpapi.json'
$stopFile = Join-Path $runtime 'stop'
$tokenTypes = [ordered]@{ BUILDER_SLACK_BOT_TOKEN='xoxb-'; BUILDER_SLACK_APP_TOKEN='xapp-' }
[IO.Directory]::CreateDirectory($runtime) | Out-Null

function Get-BuilderWorker {
    $pidFile = Join-Path $runtime 'serve.pid'
    if (!(Test-Path -LiteralPath $pidFile)) { return }
    $number = [IO.File]::ReadAllText($pidFile).Trim()
    if ($number -notmatch '^\d+$') { return }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$number"
    if ($proc -and $proc.CommandLine -match $workerEntry -and $proc.CommandLine -match '\bserve\b') { return $proc }
}

function Save-BuilderSecrets {
    $old = if ([IO.File]::Exists($tokensFile)) { [IO.File]::ReadAllText($tokensFile) | ConvertFrom-Json }
    $next = [ordered]@{}
    foreach ($name in $tokenTypes.Keys) {
        $secure = Read-Host -AsSecureString "Agent_Builder $name ($($tokenTypes[$name]), Enter to keep)"
        try {
            if (!$secure.Length -and $old -and $old.$name) { $next[$name] = $old.$name; continue }
            $value = [Net.NetworkCredential]::new('', $secure).Password
            if (!$value.StartsWith($tokenTypes[$name]) -or $value -match '\s') { throw "Expected $($tokenTypes[$name]) for $name." }
            $next[$name] = ConvertFrom-SecureString -SecureString $secure
        } finally { $value = $null; $secure.Dispose() }
    }
    $tempFile = Join-Path $runtime ([Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($tempFile, ($next | ConvertTo-Json))
        if ([IO.File]::Exists($tokensFile)) { [IO.File]::Replace($tempFile, $tokensFile, [NullString]::Value) }
        else { [IO.File]::Move($tempFile, $tokensFile) }
    } finally { if ([IO.File]::Exists($tempFile)) { [IO.File]::Delete($tempFile) } }
    Write-Output 'Agent_Builder tokens saved for this Windows user. Run -Action Check.'
}

function Invoke-WithBuilderTokens([scriptblock]$Work) {
    if (![IO.File]::Exists($tokensFile)) { throw 'Run Agent_Builder/manage.ps1 -Action Secrets in your own PowerShell window first.' }
    $saved = [IO.File]::ReadAllText($tokensFile) | ConvertFrom-Json
    $original = @{}
    try {
        foreach ($name in $tokenTypes.Keys) {
            $original[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            $secure = ConvertTo-SecureString -String $saved.$name
            try { [Environment]::SetEnvironmentVariable($name, [Net.NetworkCredential]::new('', $secure).Password, 'Process') }
            finally { $secure.Dispose() }
        }
        & $Work
    } finally {
        foreach ($name in $original.Keys) {
            if ($null -eq $original[$name]) {
                [Environment]::SetEnvironmentVariable($name, [NullString]::Value, 'Process')
            } else {
                [Environment]::SetEnvironmentVariable($name, $original[$name], 'Process')
            }
        }
    }
}

function Start-Builder {
    if (Get-BuilderWorker) { Write-Output 'Agent_Builder is already running.'; return }
    if ([IO.File]::Exists($stopFile)) { [IO.File]::Delete($stopFile) }
    Invoke-WithBuilderTokens {
        $proc = Start-Process -FilePath $python -ArgumentList @('-X','utf8',('"{0}"' -f $entry),'serve') -WindowStyle Hidden -WorkingDirectory $PSScriptRoot -PassThru
        if ($proc.WaitForExit(1500)) { throw 'Worker exited during startup. Check .runtime/builder.log.' }
        Write-Output 'Worker launched. Check Status and .runtime/builder.log for the verified connection.'
    }
}

function Stop-Builder {
    if ($proc = Get-BuilderWorker) {
        [IO.File]::WriteAllText($stopFile,'stop')
        Wait-Process -Id $proc.ProcessId -Timeout 300 -ErrorAction Stop
    }
}

if ($Action -eq 'Secrets') { Save-BuilderSecrets; return }
if ($Action -eq 'Install') {
    if (!(Test-Path -LiteralPath $python)) {
        & python -m venv (Join-Path $PSScriptRoot '.venv')
        if ($LASTEXITCODE -ne 0) { throw 'Virtual environment setup failed.' }
    }
    & $python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Slack SDK installation failed.' }
    return
}
if ($Action -eq 'Stop') { Stop-Builder; return }
if (!(Test-Path -LiteralPath $python)) {
    $python = Join-Path $PSScriptRoot '../Position_Analyst/.venv/Scripts/python.exe'
    if (!(Test-Path -LiteralPath $python)) { throw 'Run -Action Install to prepare Python and the Slack SDK.' }
}
switch ($Action) {
    'Start' { Start-Builder }
    'Restart' { Stop-Builder; Start-Builder }
    'Status' {
        if (Get-BuilderWorker) { Write-Output 'Agent_Builder is running.' } else { Write-Output 'Agent_Builder is stopped.' }
        & $python -X utf8 $entry status
        if ($LASTEXITCODE -ne 0) { throw 'Cannot read the local thread status.' }
    }
    'Check' {
        if (Get-BuilderWorker) { throw 'Stop the worker before checking Socket Mode.' }
        Invoke-WithBuilderTokens { & $python -X utf8 $entry check; if ($LASTEXITCODE -ne 0) { throw 'Slack check failed.' } }
    }
    'Resolve' {
        if ($PostId -le 0 -or ([bool]$SentTs -eq [bool]$ConfirmedAbsent)) { throw 'Supply -PostId and either -SentTs or -ConfirmedAbsent.' }
        $options = if ($SentTs) { @('--sent-ts',$SentTs) } else { @('--confirmed-absent') }
        & $python -X utf8 $entry resolve --post-id $PostId @options
        if ($LASTEXITCODE -ne 0) { throw 'Cannot update delivery status.' }
    }
}
