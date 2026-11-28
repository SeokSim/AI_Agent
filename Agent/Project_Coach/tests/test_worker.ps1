$ErrorActionPreference = 'Stop'
$WorkerTestRoot = Join-Path ([IO.Path]::GetTempPath()) ("project coach test " + [guid]::NewGuid())
$WorkerTestRuntime = Join-Path $WorkerTestRoot '.runtime'
$WorkerTestStop = Join-Path $WorkerTestRuntime 'stop'
$WorkerTestPython = Join-Path $WorkerTestRoot '.venv/Scripts/python.exe'
$WorkerTestManage = Join-Path $WorkerTestRoot 'manage.ps1'
$WorkerTestPid = Join-Path $WorkerTestRuntime 'serve.pid'
$WorkerTestTokens = Join-Path $WorkerTestRuntime 'tokens.dpapi.json'
$WorkerTestProcess = [pscustomobject]@{ ProcessId = 1234; CommandLine = '' }
$WorkerTestLaunches = [Collections.Generic.List[object]]::new()

function Get-CimInstance($ClassName, $Filter) {
    if ($ClassName -ne 'Win32_Process' -or $Filter -ne 'ProcessId = 1234') { throw 'Unexpected process lookup.' }
    if ([IO.File]::Exists($WorkerTestStop)) { $WorkerTestProcess.CommandLine = '' }
    if ($WorkerTestProcess.CommandLine) { return $WorkerTestProcess }
}

function Get-Command($Name, $ErrorAction) {
    if ($Name -ne 'codex.exe') { throw 'Unexpected executable lookup.' }
    return [pscustomobject]@{ Source = 'C:\Mock PowerShell\codex.exe' }
}

function Start-Process($FilePath, $ArgumentList, $WorkingDirectory, $WindowStyle, [switch]$PassThru) {
    $WorkerTestLaunches.Add(@{FilePath=$FilePath; Args=$ArgumentList; Cwd=$WorkingDirectory; Window=$WindowStyle})
    $child = [pscustomobject]@{ Id = 4321 }
    $child | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($Timeout) return $false }
    return $child
}

try {
    [IO.Directory]::CreateDirectory($WorkerTestRuntime) | Out-Null
    [IO.Directory]::CreateDirectory((Split-Path $WorkerTestPython)) | Out-Null
    [IO.File]::WriteAllText($WorkerTestPython, '')
    [IO.File]::WriteAllText($WorkerTestPid, '1234')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '../manage.ps1') -Destination $WorkerTestManage

    foreach ($entry in @('coach_slack.py', 'main.py')) {
        $WorkerTestProcess.CommandLine = '"{0}" -X utf8 "{1}" serve --codex "C:\Mock PowerShell\codex.exe"' -f $WorkerTestPython, (Join-Path $WorkerTestRoot $entry)
        if ((& $WorkerTestManage -Action Start) -notmatch 'Already running') { throw "Active worker not detected for $entry." }
    }

    foreach ($command in @(
        '"C:\OtherRole\main.py" serve',
        ('"{0}" status --codex serve' -f (Join-Path $WorkerTestRoot 'main.py')),
        ('"{0}" serve-later' -f (Join-Path $WorkerTestRoot 'main.py'))
    )) {
        $WorkerTestProcess.CommandLine = $command
        & $WorkerTestManage -Action Stop | Out-Null
        if ([IO.File]::Exists($WorkerTestStop)) { throw 'A different command was treated as the coach worker.' }
    }

    @{
        PROJECT_COACH_SLACK_BOT_TOKEN = ConvertFrom-SecureString (ConvertTo-SecureString 'xoxb-test-worker' -AsPlainText -Force)
        PROJECT_COACH_SLACK_APP_TOKEN = ConvertFrom-SecureString (ConvertTo-SecureString 'xapp-test-worker' -AsPlainText -Force)
    } | ConvertTo-Json | Set-Content -LiteralPath $WorkerTestTokens -Encoding utf8
    $WorkerTestProcess.CommandLine = '"{0}" -X utf8 "{1}" serve' -f $WorkerTestPython, (Join-Path $WorkerTestRoot 'coach_slack.py')
    $botKey = 'PROJECT_COACH_SLACK_BOT_TOKEN'
    $appKey = 'PROJECT_COACH_SLACK_APP_TOKEN'
    if ((Test-Path -LiteralPath "Env:$botKey") -or (Test-Path -LiteralPath "Env:$appKey")) {
        throw 'Run this mock test in a PowerShell process without coach token environment variables.'
    }
    [Environment]::SetEnvironmentVariable($appKey, 'xapp-previous-fixture', 'Process')
    try {
        $restarted = & $WorkerTestManage -Action Restart
        if ((Test-Path -LiteralPath "Env:$botKey") -or
            [Environment]::GetEnvironmentVariable($appKey, 'Process') -cne 'xapp-previous-fixture') {
            throw 'The worker did not restore the original process environment.'
        }
    } finally {
        [Environment]::SetEnvironmentVariable($botKey, [NullString]::Value, 'Process')
        [Environment]::SetEnvironmentVariable($appKey, [NullString]::Value, 'Process')
    }
    if ($restarted -notmatch 'Worker launched' -or $WorkerTestLaunches.Count -ne 1) { throw 'Legacy worker restart failed.' }
    $launch = $WorkerTestLaunches[0]
    $expected = '"{0}"' -f (Join-Path $WorkerTestRoot 'main.py')
    if ($launch.Args[2] -cne $expected -or $launch.Args[3] -cne 'serve' -or $launch.Window -cne 'Hidden') {
        throw 'Restart did not launch the new entry point in a hidden window.'
    }
    Write-Output 'Current and legacy worker detection, restart, and process environment restoration passed.'
} finally {
    foreach ($path in @($WorkerTestStop, $WorkerTestPid, $WorkerTestTokens, $WorkerTestPython, $WorkerTestManage)) {
        if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) }
    }
    foreach ($path in @($WorkerTestRuntime, (Split-Path $WorkerTestPython), (Join-Path $WorkerTestRoot '.venv'), $WorkerTestRoot)) {
        if ([IO.Directory]::Exists($path)) { [IO.Directory]::Delete($path) }
    }
}
