[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Agent_Builder','Project_Lead','Project_Manager','Position_Analyst',
        'Project_Coach','Application_Writer','Policy_Manager')][string]$Role,
    [switch]$Check,
    [string[]]$Paths,
    [string]$Base,
    [string]$Source,
    [string]$Summary,
    [string]$Verification,
    [switch]$Reviewed,
    [switch]$Restricted
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'SlackBotCredential.ps1')
$python = Join-Path (Split-Path -Parent $PSScriptRoot) 'Records_Coordinator/.venv/Scripts/python.exe'
$sender = Join-Path $PSScriptRoot 'publish_code_change.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Records_Coordinator의 기존 Python 가상 환경을 확인해 주세요.'
}

$options = @("--role=$Role")
if ($Check) {
    $options += '--check'
} else {
    if (-not $Reviewed -or -not $Summary -or -not $Verification -or [bool]$Source -eq [bool]$Paths) {
        throw '변경 요약·검증·민감 자료 점검과 변경 경로 또는 기존 원본 SHA가 필요합니다.'
    }
    if ($Base) { $options += "--base=$Base" }
    if ($Source) { $options += "--source=$Source" }
    if ($Restricted) { $options += '--restricted' }
    $options += @("--summary=$Summary", "--verification=$Verification", '--reviewed')
    if ($Paths) { $options += @('--') + $Paths }
}

Use-RoleSlackBot -Role $Role -Operation {
    param($token)
    $variable = 'AI_AGENT_CODE_HISTORY_BOT_TOKEN'
    $previous = [Environment]::GetEnvironmentVariable($variable, 'Process')
    try {
        [Environment]::SetEnvironmentVariable($variable, $token, 'Process')
        & $python -B -X utf8 $sender @options
        if ($LASTEXITCODE -ne 0) { throw "코드 변경 통지 실패 (종료 코드 $LASTEXITCODE)." }
    } finally {
        $restore = if ($null -eq $previous) { [NullString]::Value } else { $previous }
        [Environment]::SetEnvironmentVariable($variable, $restore, 'Process')
    }
}
