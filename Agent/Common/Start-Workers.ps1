# Start the configured Slack workers and verify one connected worker per role.
[CmdletBinding(DefaultParameterSetName='Recover')]
param(
    [Parameter(Mandatory, ParameterSetName='Inspect')][switch]$InspectOnly,
    [Parameter(Mandatory, ParameterSetName='Release')][string]$RestartRole,
    [Parameter(Mandatory, ParameterSetName='Release')][int]$ExpectedProcessId,
    [Parameter(Mandatory, ParameterSetName='Release')][long]$ExpectedStartMs,
    [Parameter(Mandatory, ParameterSetName='Release')][long]$DeployedAfterMs,
    [switch]$AsJson
)

$ErrorActionPreference = 'Stop'

function Get-CodexPackages {
    # Appx package lookup is supported by the Windows PowerShell module.
    $windowsPowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $query = @'
$ErrorActionPreference = 'Stop'
$desktop = Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | Select-Object -First 1
$runtime = Get-AppxPackage -Name 'OpenAI.CodexPrimaryRuntime*' | Sort-Object Version -Descending | Select-Object -First 1
[pscustomobject]@{ Desktop = $desktop.InstallLocation; Runtime = $runtime.InstallLocation } | ConvertTo-Json -Compress
'@
    $result = & $windowsPowerShell -NoLogo -NoProfile -NonInteractive -Command $query 2>$null
    if ($LASTEXITCODE -eq 0 -and $result) { $result | ConvertFrom-Json }
}

$modernShell = Get-Command pwsh.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$codex = Get-Command codex.exe -CommandType Application -ErrorAction SilentlyContinue
$git = Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue
$packages = if (-not $codex -or -not $git -or ($PSVersionTable.PSVersion.Major -lt 7 -and -not $modernShell)) { Get-CodexPackages }

if ($PSVersionTable.PSVersion.Major -lt 7) {
    $executable = if ($modernShell) { $modernShell.Source }
                  elseif ($packages.Runtime) { Join-Path $packages.Runtime 'dependencies\native\powershell\pwsh.exe' }
    if (-not $executable -or -not [IO.File]::Exists($executable)) { throw 'PowerShell 7 or the installed Codex runtime is required.' }
    $forward = @(if ($InspectOnly) { '-InspectOnly' }
                 if ($RestartRole) {
                     '-RestartRole'; $RestartRole; '-ExpectedProcessId'; [string]$ExpectedProcessId
                     '-ExpectedStartMs'; [string]$ExpectedStartMs; '-DeployedAfterMs'; [string]$DeployedAfterMs
                 }
                 if ($AsJson) { '-AsJson' })
    & $executable -NoLogo -NoProfile -NonInteractive -File $PSCommandPath @forward
    if ($LASTEXITCODE -ne 0) { throw "Worker recovery exited with code $LASTEXITCODE." }
    return
}

$extraPath = @(if (-not $codex -and $packages.Desktop) {
    $binary = Join-Path $packages.Desktop 'app\resources\codex.exe'
    if ([IO.File]::Exists($binary)) { Split-Path -Parent $binary }
}
if (-not $git -and $packages.Runtime) {
    $binary = Join-Path $packages.Runtime 'dependencies\native\git\cmd\git.exe'
    if ([IO.File]::Exists($binary)) { Split-Path -Parent $binary }
})

$agentRoot = Split-Path -Parent $PSScriptRoot
$runtimeRoot = Join-Path $PSScriptRoot '.runtime'
[IO.Directory]::CreateDirectory($runtimeRoot) | Out-Null

$workers = [ordered]@{
    Agent_Builder       = @('serve.pid', 'builder.log', 'Socket Mode 연결 완료', 'builder.py')
    Project_Lead        = @('worker.pid', 'agent.log', 'Socket Mode 연결 완료')
    Project_Manager     = @('server.pid', 'project_manager.log', 'Socket Mode 시작')
    Position_Analyst    = @('serve.pid', 'position-analyst.log', 'Socket Mode 연결 완료', 'slack_bot.py')
    Project_Coach       = @('serve.pid', 'project-coach.log', 'Socket Mode 연결 완료', 'coach_slack.py')
    Application_Writer  = @('server.pid', 'application_writer.log', 'Socket Mode 준비 완료', 'slack_bot.py')
    Policy_Manager      = @('slack\worker.pid', 'slack\agent.log', 'Socket Mode 연결 완료')
    Records_Coordinator = @('worker.pid', 'agent.log', 'Slack Socket Mode 확인')
}
if ($RestartRole -and ($RestartRole -cnotin $workers.Keys -or $ExpectedProcessId -lt 0 -or
    $ExpectedStartMs -lt 0 -or $DeployedAfterMs -le 0)) { throw 'Invalid release worker selection.' }

$roles = foreach ($name in $workers.Keys) {
    if ($RestartRole -and $name -cne $RestartRole) { continue }
    $folder = Join-Path $agentRoot $name
    $runtime = Join-Path $folder '.runtime'
    $spec = $workers[$name]
    $entryPoints = @('main.py')
    if ($spec.Count -gt 3) { $entryPoints += $spec[3] }
    $entries = ($entryPoints | ForEach-Object { [regex]::Escape((Join-Path $folder $_)) }) -join '|'
    $command = if ($name -eq 'Policy_Manager') { 'slack\s+serve' } else { 'serve' }
    [pscustomobject]@{
        Name = $name
        StartScript = Join-Path $folder 'manage.ps1'
        PidFile = Join-Path $runtime $spec[0]
        Log = Join-Path $runtime $spec[1]
        ConnectedMarker = $spec[2]
        ProcessPattern = '(?:^|\s)"?(?:{0})"?\s+{1}(?=\s|$)' -f $entries, $command
    }
}

function Get-PythonProcesses {
    Get-CimInstance -ClassName Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'"
}

function Get-WorkerState($role, $processes) {
    $candidates = @($processes | Where-Object { $_.CommandLine -match $role.ProcessPattern })
    $candidateIds = @($candidates | ForEach-Object { $_.ProcessId })
    # A Windows venv launcher and its interpreter form a single worker process tree.
    $roots = @($candidates | Where-Object { $_.ParentProcessId -notin $candidateIds })
    $worker = $null
    if ($roots.Count -eq 1 -and [IO.File]::Exists($role.PidFile)) {
        try {
            $workerId = [IO.File]::ReadAllText($role.PidFile).Trim()
            $worker = $candidates | Where-Object { [string]$_.ProcessId -eq $workerId } | Select-Object -First 1
        } catch [IO.FileNotFoundException] {
            # The worker may remove its PID as it stops.
        }
    }
    [pscustomobject]@{ Trees = $roots.Count; Process = $worker }
}

function Get-SocketStart($role, [datetime]$creationTime) {
    $marker = [regex]::Escape($role.ConnectedMarker)
    $eventPattern = '^(?<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+INFO\s+(?<event>' + $marker + '|Socket Mode 종료)(?:\s|$)'
    $paths = @(foreach ($suffix in @('', '.1', '.2', '.3', '.4', '.5')) {
        $path = $role.Log + $suffix
        if ([IO.File]::Exists($path)) { $path }
    })
    $latest = $creationTime
    $connected = $null
    foreach ($entry in ($paths | ForEach-Object { Select-String -LiteralPath $_ -Encoding UTF8 -Pattern $eventPattern -ErrorAction SilentlyContinue })) {
        $event = $entry.Matches[0].Groups
        $time = [datetime]::ParseExact($event['time'].Value, 'yyyy-MM-dd HH:mm:ss,fff', [Globalization.CultureInfo]::InvariantCulture)
        if ($time -ge $latest) {
            $latest = $time
            $connected = if ($event['event'].Value -eq $role.ConnectedMarker) { $time } else { $null }
        }
    }
    $connected
}

$lock = $null
$lockWait = [Diagnostics.Stopwatch]::StartNew()
do {
    try {
        $lock = [IO.File]::Open((Join-Path $runtimeRoot 'start-workers.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    } catch [IO.IOException] {
        if ($_.Exception.HResult -notin @(-2147024864, -2147024863)) { throw }
        if ($lockWait.Elapsed.TotalSeconds -ge 180) { throw 'Another worker recovery is still in progress.' }
        Start-Sleep -Milliseconds 250
    }
} until ($null -ne $lock)

$originalPath = $env:Path
try {
    if ($extraPath.Count) { $env:Path = ($extraPath -join ';') + ';' + $originalPath }
    $actions = @{}
    foreach ($role in $roles) {
        if ($InspectOnly) { $actions[$role.Name] = 'inspected'; continue }
        $state = Get-WorkerState $role @(Get-PythonProcesses)
        if ($RestartRole) {
            if ($state.Trees -gt 1 -or ($state.Trees -eq 1 -and -not $state.Process)) {
                throw "Verify the existing process and PID for $RestartRole."
            }
            if ($state.Process) {
                $started = ([DateTimeOffset]$state.Process.CreationDate).ToUnixTimeMilliseconds()
                if ($state.Process.ProcessId -ne $ExpectedProcessId -or $started -ne $ExpectedStartMs) {
                    # A previous invocation may already have restarted the worker before losing its receipt.
                    if ($started -lt $DeployedAfterMs) { throw "Unexpected older process for $RestartRole." }
                    $actions[$role.Name] = 'kept-new'
                    continue
                }
            }
            & $role.StartScript -Action Restart | Out-Null
            $actions[$role.Name] = 'restart-requested'
            continue
        }
        if ($state.Trees -gt 0) {
            $actions[$role.Name] = 'kept'
            continue
        }
        try {
            & $role.StartScript -Action Start | Out-Null
            $actions[$role.Name] = 'start-requested'
        } catch {
            $actions[$role.Name] = 'start-error'
        }
    }

    $connectionWait = [Diagnostics.Stopwatch]::StartNew()
    do {
        $processes = @(Get-PythonProcesses)
        $results = @(foreach ($role in $roles) {
            $state = Get-WorkerState $role $processes
            $worker = $state.Process
            $socketStart = if ($worker) { Get-SocketStart $role $worker.CreationDate }
            $verifiedPid = if ($worker) { $worker.ProcessId }
            $status = if ($state.Trees -gt 1) { 'duplicate' }
                      elseif ($socketStart) { 'connected' }
                      elseif ($state.Trees -eq 1) { 'unconfirmed' }
                      else { 'stopped' }
            [pscustomobject]@{
                Role = $role.Name
                Action = $actions[$role.Name]
                Workers = $state.Trees
                Pid = $verifiedPid
                Status = $status
                SocketStarted = $socketStart
                StartMs = if ($worker) { ([DateTimeOffset]$worker.CreationDate).ToUnixTimeMilliseconds() } else { 0 }
                SocketMs = if ($socketStart) { ([DateTimeOffset]$socketStart).ToUnixTimeMilliseconds() } else { 0 }
            }
        })
        $pending = @($results | Where-Object Status -ne 'connected')
        if ($InspectOnly -or $pending.Count -eq 0) { break }
        if ($connectionWait.Elapsed.TotalSeconds -lt 45) { Start-Sleep -Seconds 1 }
    } while ($connectionWait.Elapsed.TotalSeconds -lt 45)

    if ($AsJson) {
        ConvertTo-Json -InputObject @($results | Select-Object Role,Workers,Pid,Status,StartMs,SocketMs) -Compress
    } else {
        $results | Select-Object Role,Action,Workers,Pid,Status,SocketStarted
    }
    if (-not $InspectOnly -and $pending.Count -gt 0) {
        $logs = ($roles | Where-Object Name -in $pending.Role | ForEach-Object { $_.Log }) -join [Environment]::NewLine
        throw "Slack recovery was not verified for every role. Check these logs:$([Environment]::NewLine)$logs"
    }
} finally {
    $env:Path = $originalPath
    $lock.Dispose()
}
