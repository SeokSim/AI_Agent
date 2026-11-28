param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('install','Secrets','configure','Check','doctor','doctor-codex','start','stop','restart','status','logs','resolve')]
    [string]$Action,
    [int]$PostId,
    [string]$SentTs,
    [switch]$ConfirmedAbsent
)

$ErrorActionPreference = 'Stop'
if ($Action -eq 'Check') { $Action = 'doctor' }
$Runtime = Join-Path $PSScriptRoot '.runtime'
$Venv = Join-Path $PSScriptRoot '.venv'
$Python = Join-Path $Venv 'Scripts/python.exe'
$Main = Join-Path $PSScriptRoot 'main.py'
$LegacyMain = Join-Path $PSScriptRoot 'slack_bot.py'
$workerPaths = @([regex]::Escape($Main), [regex]::Escape($LegacyMain)) -join '|'
$WorkerPattern = '(?:^|\s)"?(?:' + $workerPaths + ')"?\s+serve(?:\s|$)'
$Settings = Join-Path $Runtime 'settings.json'
$CanonicalSettings = Join-Path $PSScriptRoot 'settings.toml'
$SettingsTool = Join-Path $PSScriptRoot '../Common/slack_settings.py'
$Secrets = Join-Path $Runtime 'tokens.dpapi.json'
$PidFile = Join-Path $Runtime 'serve.pid'
$StopFile = Join-Path $Runtime 'stop'
$Log = Join-Path $Runtime 'position-analyst.log'
$TokenNames = @('POSITION_SLACK_BOT_TOKEN', 'POSITION_SLACK_APP_TOKEN')

function Save-Json($Value, $Path) {
    $temporary = "$Path.$PID.tmp"
    [System.IO.File]::WriteAllText($temporary, (ConvertTo-Json -InputObject $Value -Depth 4), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $temporary -Destination $Path -Force
}

function Read-Json($Path) {
    if (Test-Path -LiteralPath $Path) { return (Get-Content -Raw -Encoding UTF8 -LiteralPath $Path | ConvertFrom-Json) }
}

function Get-Worker {
    if (-not (Test-Path -LiteralPath $PidFile)) { return }
    [int]$workerId = 0
    if (-not [int]::TryParse((Get-Content -Raw -LiteralPath $PidFile), [ref]$workerId)) { return }
    $process = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $workerId"
    if ($process -and $process.CommandLine -match $WorkerPattern) {
        return $process
    }
}

function Find-Codex {
    $command = Get-Command 'codex.exe' -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $package = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
    if ($package) {
        $binary = Join-Path $package.InstallLocation 'app/resources/codex.exe'
        if (Test-Path -LiteralPath $binary) { return $binary }
    }
    throw 'Codex CLI was not found. Install Codex or put codex.exe on PATH.'
}

function Invoke-Position([string[]]$Arguments) {
    & $Python -X utf8 $Main @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Position Analyst command failed (exit $LASTEXITCODE)." }
}

function With-Tokens([scriptblock]$Body) {
    $stored = Read-Json $Secrets
    if (-not $stored) { throw 'Run -Action Secrets in a local PowerShell window first.' }
    $previous = @{}
    try {
        foreach ($name in $TokenNames) {
            $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            $secure = ConvertTo-SecureString -String $stored.$name
            $plain = [System.Net.NetworkCredential]::new('', $secure).Password
            [Environment]::SetEnvironmentVariable($name, $plain, 'Process')
            $plain = $null
        }
        & $Body
    } finally {
        foreach ($name in $previous.Keys) {
            if ($null -eq $previous[$name]) {
                [Environment]::SetEnvironmentVariable($name, [NullString]::Value, 'Process')
            } else {
                [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
            }
        }
    }
}

function Start-Position {
    if ($worker = Get-Worker) { Write-Output "Already running (PID $($worker.ProcessId))."; return }
    $binary = Find-Codex
    if (Test-Path -LiteralPath $StopFile) { Remove-Item -LiteralPath $StopFile }
    With-Tokens {
        $found = Start-Process -FilePath $Python -ArgumentList @('-X', 'utf8', ('"{0}"' -f $Main), 'serve', '--codex', ('"{0}"' -f $binary)) `
            -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
        if ($found.WaitForExit(1500)) { throw 'Worker stopped during startup. Run logs for details.' }
        Write-Output "Worker launched (PID $($found.Id)). Run logs for the Socket Mode connection result."
    }
}

function Stop-Position {
    if (-not (Get-Worker)) { return $true }
    [IO.File]::WriteAllText($StopFile, '')
    Write-Host 'Shutdown requested. Any current analysis is saved before the worker exits.'
    for ($i = 0; $i -lt 420; $i++) {
        if (-not (Get-Worker)) { return $true }
        if ($i -gt 0 -and $i % 30 -eq 0) { Write-Host 'Still waiting for the active analysis to be saved.' }
        Start-Sleep -Seconds 1
    }
    Write-Host 'The worker is still finishing a request. Check status before starting it again.'
    return $false
}

New-Item -Path $Runtime -ItemType Directory -Force | Out-Null
if ($Action -eq 'install') {
    if (-not (Test-Path -LiteralPath $Python)) {
        & python -m venv $Venv
        if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment creation failed.' }
    }
    & $Python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    return
}
if ($Action -in @('Secrets', 'configure')) {
    if (Get-Worker) { throw 'Stop the worker before changing Slack configuration.' }
    $old = Read-Json $Settings
    $oldTokens = Read-Json $Secrets
    $values = [ordered]@{}
    $fields = [ordered]@{app_id='Slack App ID from Basic Information (A...)'; channel_id='Private channel ID (C... or G...)'; user_id='Allowed member ID (U... or W...)'}
    $patterns = @{app_id='^A[A-Z0-9]+$'; channel_id='^[CG][A-Z0-9]+$'; user_id='^[UW][A-Z0-9]+$'}
    $hasCanonicalSettings = Test-Path -LiteralPath $CanonicalSettings -PathType Leaf
    if ($Action -eq 'configure' -or -not $hasCanonicalSettings) {
        if ($hasCanonicalSettings) {
            $old = & $Python -X utf8 $SettingsTool read $PSScriptRoot
            if ($LASTEXITCODE -ne 0) { throw 'Cannot read settings.toml.' }
            $old = $old | ConvertFrom-Json
        }
        $values['channel_name'] = if ($old -and $old.channel_name) { $old.channel_name } else { 'position-analyst' }
        if (-not $hasCanonicalSettings -and $old) {
            foreach ($key in @('team_id', 'bot_user_id')) {
                if ($old.$key) { $values[$key] = $old.$key }
            }
        }
        foreach ($key in $fields.Keys) {
            $value = (Read-Host "$($fields[$key]) (Enter to keep saved value)").Trim()
            if (-not $value -and $old) { $value = $old.$key }
            if ($value -notmatch $patterns[$key]) { throw "Invalid ID: $key" }
            $values[$key] = $value
        }
    }
    $encrypted = [ordered]@{}
    $labels = @('Bot User OAuth Token (xoxb-)', 'App-Level Token with connections:write (xapp-)')
    $prefixes = @('xoxb-', 'xapp-')
    for ($i = 0; $i -lt $TokenNames.Count; $i++) {
        $key = $TokenNames[$i]
        $secure = Read-Host -AsSecureString "$($labels[$i]) (hidden input, Enter to keep saved token)"
        if ($secure.Length -eq 0 -and $oldTokens -and $oldTokens.$key) {
            $encrypted[$key] = $oldTokens.$key
            continue
        }
        $value = [System.Net.NetworkCredential]::new('', $secure).Password
        if (-not $value.StartsWith($prefixes[$i]) -or $value -match '\s') { throw "Invalid token type: $($labels[$i])" }
        $value = $null
        $encrypted[$key] = ConvertFrom-SecureString -SecureString $secure
    }
    Save-Json $encrypted $Secrets
    if (-not $hasCanonicalSettings) {
        Save-Json $values $Settings
    } elseif ($Action -eq 'configure') {
        ($values | ConvertTo-Json -Compress) | & $Python -X utf8 $SettingsTool write $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw 'Cannot update settings.toml.' }
    }
    Write-Output 'Slack settings and Windows DPAPI encrypted tokens saved. Run -Action Check next.'
    return
}
if ($Action -eq 'logs') {
    if (Test-Path -LiteralPath $Log) { Get-Content -Encoding UTF8 -LiteralPath $Log -Tail 60 }
    else { Write-Output 'No log has been recorded yet.' }
    return
}
if ($Action -eq 'stop') { if (Stop-Position) { Write-Output 'Worker is stopped.' }; return }
if (-not (Test-Path -LiteralPath $Python)) { throw 'Run install first.' }

switch ($Action) {
    'doctor-codex' { Invoke-Position @('doctor-codex', '--codex', (Find-Codex)) }
    'doctor' {
        if (Get-Worker) { throw 'Stop the worker first so the diagnostic Socket Mode connection cannot consume its events.' }
        With-Tokens { Invoke-Position @('doctor', '--codex', (Find-Codex)) }
    }
    'start' { Start-Position }
    'restart' {
        if (-not (Stop-Position)) { throw 'Worker is still stopping. Check status and run start after it stops.' }
        Start-Position
    }
    'status' {
        if ($worker = Get-Worker) { Write-Output "Worker running (PID $($worker.ProcessId))." }
        else { Write-Output 'Worker is stopped.' }
        Invoke-Position @('status')
    }
    'resolve' {
        if ($PostId -le 0 -or ([bool]$SentTs -eq [bool]$ConfirmedAbsent)) {
            throw 'Specify -PostId and either -SentTs or -ConfirmedAbsent after checking the Slack thread.'
        }
        $arguments = @('resolve', '--post-id', "$PostId")
        if ($SentTs) { $arguments += @('--sent-ts', $SentTs) }
        else { $arguments += '--confirmed-absent' }
        Invoke-Position $arguments
    }
}
