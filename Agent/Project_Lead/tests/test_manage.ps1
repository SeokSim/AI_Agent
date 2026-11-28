$ErrorActionPreference = 'Stop'
$fixtureRoot = Join-Path ([IO.Path]::GetTempPath()) ('project lead test ' + [guid]::NewGuid())
$fixtureRuntime = Join-Path $fixtureRoot '.runtime'
$fixtureManage = Join-Path $fixtureRoot 'manage.ps1'
$fixtureSettings = Join-Path $fixtureRuntime 'settings.json'
$fixtureTokens = Join-Path $fixtureRuntime 'tokens.dpapi.json'
$fixturePid = Join-Path $fixtureRuntime 'worker.pid'
$fixtureStop = Join-Path $fixtureRuntime 'stop'
$fixtureMain = Join-Path $fixtureRoot 'main.py'
$fixtureVenv = Join-Path $fixtureRoot '.venv'
$fixtureScripts = Join-Path $fixtureVenv 'Scripts'
$fixturePython = Join-Path $fixtureScripts 'python.exe'
$fixtureArgs = [Collections.Generic.Queue[string]]::new()
$fixtureBot = 'xoxb-fixture-only'
$fixtureApp = 'xapp-fixture-only'
$fixtureState = @{ launches=0; stops=0; command='' }

function Assert-That($condition, $message) { if (-not $condition) { throw $message } }
function Read-Host([string]$Prompt, [switch]$AsSecureString) {
    $inputValue = $fixtureArgs.Dequeue()
    Assert-That ([bool]$AsSecureString -eq $Prompt.Contains('_TOKEN')) 'Unexpected input visibility.'
    if ($AsSecureString) {
        $value = [Security.SecureString]::new()
        foreach ($c in $inputValue.ToCharArray()) { $value.AppendChar($c) }
        $value.MakeReadOnly()
        return $value
    }
    return $inputValue
}
function Get-Command($Name, $ErrorAction) {
    Assert-That ($Name -eq 'codex.exe') 'Unexpected executable lookup.'
    return [pscustomobject]@{Source='C:\Mock Folder\codex.exe'}
}
function Get-CimInstance($ClassName, $Filter) {
    Assert-That ($ClassName -eq 'Win32_Process' -and $Filter -eq 'ProcessId = 1234') 'Unexpected PID lookup.'
    return [pscustomobject]@{ProcessId=1234; CommandLine=$fixtureState.command}
}
function Start-Process($FilePath, $ArgumentList, $WorkingDirectory, $WindowStyle, [switch]$PassThru) {
    Assert-That ($FilePath -eq $fixturePython -and $WorkingDirectory -eq $fixtureRoot -and $WindowStyle -eq 'Hidden') 'Unexpected worker launch.'
    Assert-That ($ArgumentList[2] -eq ('"{0}"' -f $fixtureMain) -and $ArgumentList[3] -eq 'serve') 'Wrong entry point.'
    Assert-That ($env:LEAD_SLACK_BOT_TOKEN -ceq $fixtureBot -and $env:LEAD_SLACK_APP_TOKEN -ceq $fixtureApp) 'DPAPI round trip failed.'
    $fixtureState.launches++
    $fixtureState.command = '"{0}" {1}' -f $fixturePython, ($ArgumentList -join ' ')
    [IO.File]::WriteAllText($fixturePid, '1234')
    $child = [pscustomobject]@{Id=1234}
    $child | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($milliseconds) return $false }
    return $child
}
function Wait-Process($Id, $Timeout, $ErrorAction) {
    Assert-That ($Id -eq 1234 -and [IO.File]::Exists($fixtureStop)) 'Missing graceful stop request.'
    $fixtureState.stops++
    [IO.File]::Delete($fixturePid)
}
try {
    [IO.Directory]::CreateDirectory($fixtureScripts) | Out-Null
    [IO.File]::WriteAllText($fixturePython, '')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '../manage.ps1') -Destination $fixtureManage
    foreach ($value in @('T111','A222','C333','U444',$fixtureBot,$fixtureApp)) { $fixtureArgs.Enqueue($value) }
    $result = & $fixtureManage -Action Secrets
    $settings = [IO.File]::ReadAllText($fixtureSettings) | ConvertFrom-Json
    Assert-That ($settings.team_id -ceq 'T111' -and $settings.app_id -ceq 'A222' -and
        $settings.channel_id -ceq 'C333' -and $settings.user_id -ceq 'U444' -and $settings.channel_name -ceq 'project-lead') 'Invalid saved scope.'
    $ciphertext = [IO.File]::ReadAllText($fixtureTokens)
    Assert-That ((@($result, $ciphertext, [IO.File]::ReadAllText($fixtureSettings)) -join ' ') -notmatch 'xoxb-fixture|xapp-fixture') 'Unencrypted fixture token in output or settings.'
    foreach ($value in 1..6) { $fixtureArgs.Enqueue('') }
    & $fixtureManage -Action Secrets | Out-Null
    Assert-That ([IO.File]::ReadAllText($fixtureTokens) -ceq $ciphertext -and $fixtureArgs.Count -eq 0) 'Empty input changed saved tokens.'
    $previousBot = $env:LEAD_SLACK_BOT_TOKEN
    $previousApp = $env:LEAD_SLACK_APP_TOKEN
    & $fixtureManage -Action Start | Out-Null
    & $fixtureManage -Action Start | Out-Null
    Assert-That ($fixtureState.launches -eq 1) 'Duplicate worker launched.'
    Assert-That ($env:LEAD_SLACK_BOT_TOKEN -ceq $previousBot -and $env:LEAD_SLACK_APP_TOKEN -ceq $previousApp) 'Token environment was not restored.'
    & $fixtureManage -Action Restart | Out-Null
    Assert-That ($fixtureState.launches -eq 2 -and $fixtureState.stops -eq 1 -and -not [IO.File]::Exists($fixtureStop)) 'Restart failed.'
    $fixtureState.command = '"C:\Another Role\main.py" serve'
    & $fixtureManage -Action Stop | Out-Null
    Assert-That ($fixtureState.stops -eq 1 -and -not [IO.File]::Exists($fixtureStop)) 'Wrong worker signaled.'
    Write-Output 'Project_Lead DPAPI, saved IDs, token reuse, hidden launch, duplicate start, restart and worker identity passed.'
} finally {
    foreach ($path in @($fixturePid,$fixtureStop,$fixtureTokens,$fixtureSettings,$fixturePython,$fixtureManage)) {
        if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) }
    }
    foreach ($path in @($fixtureRuntime,$fixtureScripts,$fixtureVenv,$fixtureRoot)) {
        if ([IO.Directory]::Exists($path)) { [IO.Directory]::Delete($path) }
    }
}
