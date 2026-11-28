function Use-RoleSlackBot {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Role,
        [Parameter(Mandatory)][scriptblock]$Operation
    )

    $credentials = @{
        Agent_Builder       = @('slack-tokens.dpapi.json', 'BUILDER_SLACK_BOT_TOKEN')
        Project_Lead        = @('tokens.dpapi.json', 'LEAD_SLACK_BOT_TOKEN')
        Project_Manager     = @('SLACK_BOT_TOKEN.clixml')
        Position_Analyst    = @('tokens.dpapi.json', 'POSITION_SLACK_BOT_TOKEN')
        Project_Coach       = @('tokens.dpapi.json', 'PROJECT_COACH_SLACK_BOT_TOKEN')
        Application_Writer  = @('APPLICATION_WRITER_SLACK_BOT_TOKEN.clixml')
        Policy_Manager      = @('slack/tokens.dpapi.json', 'POLICY_SLACK_BOT_TOKEN')
        Records_Coordinator = @('tokens.dpapi.json', 'RECORDS_SLACK_BOT_TOKEN')
    }
    if (-not $credentials.ContainsKey($Role)) { throw '지원하지 않는 Slack 역할입니다.' }
    $spec = $credentials[$Role]
    $runtime = Join-Path (Split-Path -Parent $PSScriptRoot) "$Role/.runtime"
    $file = Join-Path $runtime $spec[0]
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "$Role Slack 봇 자격 증명이 없습니다." }
    $encrypted = if ($spec.Count -eq 1) {
        Import-Clixml -LiteralPath $file
    } else {
        $stored = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
        ConvertTo-SecureString $stored.($spec[1])
    }
    try {
        $token = [Net.NetworkCredential]::new('', $encrypted).Password
        if ($token -cnotmatch '^xoxb-[A-Za-z0-9-]+$') { throw "$Role Slack 봇 자격 증명을 확인해 주세요." }
        & $Operation $token
    } finally {
        $token = $null
        $encrypted.Dispose()
    }
}
