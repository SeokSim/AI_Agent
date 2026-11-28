param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('install','configure','Secrets','Check','doctor','doctor-codex','start','stop','restart','status','logs','resolve')]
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
$LegacyMain = Join-Path $PSScriptRoot 'coach_slack.py'
$Settings = Join-Path $Runtime 'settings.json'
$CanonicalSettings = Join-Path $PSScriptRoot 'settings.toml'
$SettingsTool = Join-Path $PSScriptRoot '../Common/slack_settings.py'
$TokenFile = Join-Path $Runtime 'tokens.dpapi.json'
$PidFile = Join-Path $Runtime 'serve.pid'
$StopFile = Join-Path $Runtime 'stop'
$Log = Join-Path $Runtime 'project-coach.log'
$TokenNames = @('PROJECT_COACH_SLACK_BOT_TOKEN', 'PROJECT_COACH_SLACK_APP_TOKEN')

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
    $entrypoints = @([regex]::Escape($Main), [regex]::Escape($LegacyMain)) -join '|'
    $serveCommand = '(?:^|\s)"?(?:{0})"?\s+serve(?:\s|$)' -f $entrypoints
    if ($process -and $process.CommandLine -match $serveCommand) {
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

function Invoke-Coach([string[]]$Arguments) {
    & $Python -X utf8 $Main @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Project Coach command failed (exit $LASTEXITCODE)." }
}

function With-Tokens([scriptblock]$Body) {
    $stored = Read-Json $TokenFile
    if (-not $stored) { throw 'Run manage.ps1 -Action Secrets in a local PowerShell window first.' }
    $previous = @{}
    try {
        foreach ($name in $TokenNames) {
            $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            if (-not $stored.$name) { throw 'Run manage.ps1 -Action Secrets to supply both Slack tokens.' }
            $secure = ConvertTo-SecureString -String $stored.$name
            try {
                $plain = [System.Net.NetworkCredential]::new('', $secure).Password
                [Environment]::SetEnvironmentVariable($name, $plain, 'Process')
            } finally {
                $plain = $null
                $secure.Dispose()
            }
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

function Get-SlackSettings([switch]$UseSaved) {
    $defaults = $null
    if (Test-Path -LiteralPath $CanonicalSettings -PathType Leaf) {
        $saved = & $Python -X utf8 $SettingsTool read $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw 'Cannot read settings.toml.' }
        $saved = $saved | ConvertFrom-Json
    } else {
        $saved = Read-Json $Settings
        $defaults = Read-Json (Join-Path $Runtime 'slack-defaults.json')
    }
    $fields = [ordered]@{app_id='Slack App ID from Basic Information (A...)'; channel_id='Private channel ID (C... or G...)'; user_id='Allowed member ID (U... or W...)'}
    $patterns = @{app_id='^A[A-Z0-9]+$'; channel_id='^[CG][A-Z0-9]+$'; user_id='^[UW][A-Z0-9]+$'}
    $values = [ordered]@{channel_name='project-coach'}
    foreach ($key in $fields.Keys) {
        $existing = if ($saved) { $saved.$key }
        if ($UseSaved -and $existing -cmatch $patterns[$key]) {
            $values[$key] = $existing
            continue
        }
        $default = if ($existing -cmatch $patterns[$key]) { $existing } else { $defaults.$key }
        $hint = if ($default) { " (Enter for $default)" } else { '' }
        $value = (Read-Host "$($fields[$key])$hint").Trim()
        if (-not $value) { $value = $default }
        if ($value -cnotmatch $patterns[$key]) { throw "Invalid ID: $key" }
        $values[$key] = $value
    }
    return $values
}

function Get-EncryptedSlackTokens {
    $saved = Read-Json $TokenFile
    $encrypted = [ordered]@{}
    $labels = @('Bot User OAuth Token (xoxb-)', 'App-Level Token with connections:write (xapp-)')
    $prefixes = @('xoxb-', 'xapp-')
    for ($i = 0; $i -lt $TokenNames.Count; $i++) {
        $key = $TokenNames[$i]
        $secure = Read-Host -AsSecureString "$($labels[$i]) (hidden input, Enter to keep saved token)"
        try {
            if ($secure.Length -eq 0 -and $saved -and $saved.$key) {
                $encrypted[$key] = $saved.$key
                continue
            }
            $value = [System.Net.NetworkCredential]::new('', $secure).Password
            if (-not $value.StartsWith($prefixes[$i], [StringComparison]::Ordinal) -or
                $value.Length -le $prefixes[$i].Length -or $value -match '\s') {
                throw "Invalid token type: $($labels[$i])"
            }
            $encrypted[$key] = ConvertFrom-SecureString -SecureString $secure
        } finally {
            $value = $null
            $secure.Dispose()
        }
    }
    return $encrypted
}

function Start-Coach {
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

function Stop-Coach {
    if (-not (Get-Worker)) { return $true }
    [IO.File]::WriteAllText($StopFile, '')
    Write-Host 'Shutdown requested. Any current coaching turn is saved before the worker exits.'
    for ($i = 0; $i -lt 420; $i++) {
        if (-not (Get-Worker)) { return $true }
        if ($i -gt 0 -and $i % 30 -eq 0) { Write-Host 'Still waiting for the active coaching turn to be saved.' }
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
if ($Action -in @('configure', 'Secrets')) {
    if (Get-Worker) { throw 'Stop the worker before changing Slack configuration.' }
    $hasCanonicalSettings = Test-Path -LiteralPath $CanonicalSettings -PathType Leaf
    if ($Action -eq 'configure' -or -not $hasCanonicalSettings) {
        $values = Get-SlackSettings -UseSaved:($Action -eq 'Secrets')
    }
    $encrypted = Get-EncryptedSlackTokens
    Save-Json $encrypted $TokenFile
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
if ($Action -eq 'stop') { if (Stop-Coach) { Write-Output 'Worker is stopped.' }; return }
if (-not (Test-Path -LiteralPath $Python)) { throw 'Run install first.' }

switch ($Action) {
    'doctor-codex' { Invoke-Coach @('doctor-codex', '--codex', (Find-Codex)) }
    'doctor' {
        if (Get-Worker) { throw 'Stop the worker first so the diagnostic Socket Mode connection cannot consume its events.' }
        With-Tokens { Invoke-Coach @('doctor', '--codex', (Find-Codex)) }
    }
    'start' { Start-Coach }
    'restart' {
        if (-not (Stop-Coach)) { throw 'Worker is still stopping. Check status and run start after it stops.' }
        Start-Coach
    }
    'status' {
        if ($worker = Get-Worker) { Write-Output "Worker running (PID $($worker.ProcessId))." }
        else { Write-Output 'Worker is stopped.' }
        Invoke-Coach @('status')
    }
    'resolve' {
        if ($PostId -le 0 -or ([bool]$SentTs -eq [bool]$ConfirmedAbsent)) {
            throw 'Specify -PostId and either -SentTs or -ConfirmedAbsent after checking the Slack thread.'
        }
        $arguments = @('resolve', '--post-id', "$PostId")
        if ($SentTs) { $arguments += @('--sent-ts', $SentTs) }
        else { $arguments += '--confirmed-absent' }
        if (Get-Worker) { throw 'Stop the worker before resolving a delivery.' }
        Invoke-Coach $arguments
    }
}
