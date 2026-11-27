$ErrorActionPreference = 'Stop'
$CoachTestPrompts = [Collections.Generic.Queue[object]]::new()

function Expect-Input([string]$Label, [string]$Text, [switch]$Hidden) {
    $CoachTestPrompts.Enqueue(@{Label=$Label; Text=$Text; Hidden=[bool]$Hidden})
}

function Read-Host([string]$Prompt, [switch]$AsSecureString) {
    if (-not $CoachTestPrompts.Count) { throw "Unexpected input prompt: $Prompt" }
    $expected = $CoachTestPrompts.Dequeue()
    if (-not $Prompt.StartsWith($expected.Label) -or $expected.Hidden -ne [bool]$AsSecureString) {
        throw "Unexpected input prompt or input mode: $Prompt"
    }
    if ($AsSecureString) {
        $secure = [Security.SecureString]::new()
        foreach ($character in $expected.Text.ToCharArray()) { $secure.AppendChar($character) }
        $secure.MakeReadOnly()
        return $secure
    }
    return $expected.Text
}

function Assert-Equal($Actual, $Expected, [string]$Label) {
    if ($Actual -cne $Expected) { throw "$Label failed." }
}

function Assert-ProtectedToken([string]$Ciphertext, [string]$Expected) {
    $secure = ConvertTo-SecureString $Ciphertext
    try {
        Assert-Equal ([Net.NetworkCredential]::new('', $secure).Password) $Expected 'Windows DPAPI round trip'
    } finally {
        $secure.Dispose()
    }
}

$Fixture = Join-Path ([IO.Path]::GetTempPath()) ("project-coach-test-" + [guid]::NewGuid())
$TemporaryScript = Join-Path $Fixture 'manage.ps1'
$Runtime = Join-Path $Fixture '.runtime'
$SettingsFile = Join-Path $Runtime 'settings.json'
$DefaultsFile = Join-Path $Runtime 'slack-defaults.json'
$TokenFile = Join-Path $Runtime 'tokens.dpapi.json'
$InitialBot = 'xoxb-fixture-first'
$UpdatedBot = 'xoxb-fixture-second'
$Application = 'xapp-fixture'
$BotKey = 'PROJECT_COACH_SLACK_BOT_TOKEN'
$AppKey = 'PROJECT_COACH_SLACK_APP_TOKEN'
New-Item -ItemType Directory -Path $Fixture | Out-Null
try {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '../manage.ps1') -Destination $TemporaryScript
    [IO.Directory]::CreateDirectory($Runtime) | Out-Null
    @'
{"app_id":"A111","channel_id":"C111","user_id":"U111"}
'@ | Set-Content -LiteralPath $DefaultsFile -Encoding utf8
    Expect-Input 'Slack App ID' ''
    Expect-Input 'Private channel ID' ''
    Expect-Input 'Allowed member ID' ''
    Expect-Input 'Bot User' $InitialBot -Hidden
    Expect-Input 'App-Level' $Application -Hidden
    $console = & $TemporaryScript -Action Secrets
    Assert-Equal $CoachTestPrompts.Count 0 'First run prompts'
    $settings = Get-Content -LiteralPath $SettingsFile -Raw | ConvertFrom-Json
    Assert-Equal $settings.app_id 'A111' 'Default App ID'
    Assert-Equal $settings.channel_id 'C111' 'Default private channel'
    Assert-Equal $settings.user_id 'U111' 'Default member'
    $originalTokens = Get-Content -LiteralPath $TokenFile -Raw
    $stored = $originalTokens | ConvertFrom-Json
    Assert-ProtectedToken $stored.$BotKey $InitialBot
    Assert-ProtectedToken $stored.$AppKey $Application
    if ((@($console, $originalTokens, (Get-Content -LiteralPath $SettingsFile -Raw)) -join ' ') -match 'xoxb-fixture|xapp-fixture') {
        throw 'Unencrypted token appeared in saved data or output.'
    }

    Expect-Input 'Bot User' '' -Hidden
    Expect-Input 'App-Level' '' -Hidden
    & $TemporaryScript -Action Secrets | Out-Null
    Assert-Equal $CoachTestPrompts.Count 0 'Saved ID reuse prompts'
    Assert-Equal (Get-Content -LiteralPath $TokenFile -Raw) $originalTokens 'Enter retains both saved tokens'

    Expect-Input 'Slack App ID' ''
    Expect-Input 'Private channel ID' ''
    Expect-Input 'Allowed member ID' ''
    Expect-Input 'Bot User' $UpdatedBot -Hidden
    Expect-Input 'App-Level' '' -Hidden
    & $TemporaryScript -Action configure | Out-Null
    Assert-Equal $CoachTestPrompts.Count 0 'Legacy configure prompts'
    $after = Get-Content -LiteralPath $TokenFile -Raw | ConvertFrom-Json
    Assert-ProtectedToken $after.$BotKey $UpdatedBot
    Assert-Equal $after.$AppKey $stored.$AppKey 'Unchanged app-level token'
    Assert-Equal (Get-Content -LiteralPath $SettingsFile -Raw | ConvertFrom-Json).channel_id 'C111' 'Preserved channel'
    Write-Output 'Secrets, DPAPI, default IDs, and configure compatibility passed.'
} finally {
    foreach ($path in @($SettingsFile, $DefaultsFile, $TokenFile, $TemporaryScript)) {
        if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) }
    }
    if ([IO.Directory]::Exists($Runtime)) { [IO.Directory]::Delete($Runtime) }
    [IO.Directory]::Delete($Fixture)
}
