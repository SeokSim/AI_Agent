$ErrorActionPreference = 'Stop'
$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$work = Join-Path $tempRoot ("policy-manager-test-" + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($work) | Out-Null
try {
    $manage = Join-Path $work 'manage.ps1'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '../manage.ps1') -Destination $manage
    $policyTestPrompts = [System.Collections.Generic.List[string]]::new()
    function Read-Host([string]$Prompt, [switch]$AsSecureString) {
        if (-not $AsSecureString) { throw 'Secrets asked for an unmasked setting.' }
        $policyTestPrompts.Add($Prompt)
        $value = if ($Prompt -match 'xoxb-') { 'xoxb-example-only' } else { 'xapp-example-only' }
        ConvertTo-SecureString -String $value -AsPlainText -Force
    }
    & $manage -Action Secrets
    if ($policyTestPrompts.Count -ne 2) { throw 'Secrets must prompt for exactly two tokens.' }
    $state = Get-Content -Raw -LiteralPath (Join-Path $work '.runtime/slack/tokens.dpapi.json') | ConvertFrom-Json
    foreach ($name in @('POLICY_SLACK_BOT_TOKEN', 'POLICY_SLACK_APP_TOKEN')) {
        $secure = ConvertTo-SecureString -String $state.$name
        try {
            $expected = if ($name -match '_BOT_') { 'xoxb-example-only' } else { 'xapp-example-only' }
            if ([Net.NetworkCredential]::new('', $secure).Password -ne $expected) { throw 'DPAPI round trip failed.' }
        } finally { $secure.Dispose() }
    }
    if (Test-Path -LiteralPath (Join-Path $work 'settings.toml')) { throw 'Secrets must leave settings.toml alone.' }
    'Two hidden prompts and DPAPI round trip verified'

    $syntax = [System.Management.Automation.Language.Parser]::ParseFile($manage, [ref]$null, [ref]$null)
    $withTokens = $syntax.Find({param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'With-Tokens'}, $false)
    . ([scriptblock]::Create($withTokens.Extent.Text))
    $absent = 'AI_AGENT_POLICY_TEST_ABSENT'
    $present = 'AI_AGENT_POLICY_TEST_PRESENT'
    $TokenTypes = [ordered]@{ $absent = 'xoxb-'; $present = 'xapp-' }
    function Read-Tokens { @{ $absent = $state.POLICY_SLACK_BOT_TOKEN; $present = $state.POLICY_SLACK_APP_TOKEN } }
    [Environment]::SetEnvironmentVariable($absent, [NullString]::Value, 'Process')
    [Environment]::SetEnvironmentVariable($present, 'prior-fixture-value', 'Process')
    try {
        With-Tokens {
            if ([Environment]::GetEnvironmentVariable($absent, 'Process') -ne 'xoxb-example-only' -or
                [Environment]::GetEnvironmentVariable($present, 'Process') -ne 'xapp-example-only') {
                throw 'Fixture tokens were not available inside the process scope.'
            }
        }
        if ($null -ne [Environment]::GetEnvironmentVariable($absent, 'Process') -or
            [Environment]::GetEnvironmentVariable($present, 'Process') -ne 'prior-fixture-value') {
            throw 'Token scope did not restore absent and existing environment variables.'
        }
    } finally {
        [Environment]::SetEnvironmentVariable($absent, [NullString]::Value, 'Process')
        [Environment]::SetEnvironmentVariable($present, [NullString]::Value, 'Process')
    }
    'Token scope restores absent and existing environment variables'
} finally {
    $resolved = (Resolve-Path -LiteralPath $work).Path
    if ((Split-Path -Parent $resolved).TrimEnd('\') -ne $tempRoot.TrimEnd('\') -or
        (Split-Path -Leaf $resolved) -notmatch '^policy-manager-test-[0-9a-f]{32}$') { throw 'Unexpected test workspace path.' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
