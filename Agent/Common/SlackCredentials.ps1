param(
    [Parameter(Mandatory)][ValidateSet('Seal','Inspect','Verify')][string]$Action,
    [Parameter(Mandatory)][string]$TokenFile,
    [Parameter(Mandatory)][string]$BotKey,
    [Parameter(Mandatory)][string]$AppKey,
    [string]$Python,
    [string]$Verifier,
    [string]$ScopeFile
)

$ErrorActionPreference = 'Stop'
$names = [ordered]@{ SLACK_BOT_TOKEN = $BotKey; SLACK_APP_TOKEN = $AppKey }
$patterns = @{ SLACK_BOT_TOKEN = '^xoxb-[A-Za-z0-9-]+$'; SLACK_APP_TOKEN = '^xapp-[A-Za-z0-9-]+$' }
try {
    if ($BotKey -cnotmatch '^[A-Z][A-Z0-9_]*BOT_TOKEN$' -or $AppKey -cnotmatch '^[A-Z][A-Z0-9_]*APP_TOKEN$') {
        throw 'Unsupported token key names.'
    }
    if ($Action -eq 'Seal') {
        $sealed = [ordered]@{}
        foreach ($name in $names.Keys) {
            $value = [Environment]::GetEnvironmentVariable($name, 'Process')
            if ($value -cnotmatch $patterns[$name]) { throw 'Slack CLI did not supply both tokens.' }
            $secure = ConvertTo-SecureString -String $value -AsPlainText -Force
            try { $sealed[$names[$name]] = ConvertFrom-SecureString -SecureString $secure }
            finally { $secure.Dispose(); $value = $null }
        }
        $temp = Join-Path (Split-Path -Parent $TokenFile) ([guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllText($temp, ($sealed | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
            [IO.File]::Move($temp, $TokenFile)
        } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
        exit 0
    }

    $stored = [IO.File]::ReadAllText($TokenFile) | ConvertFrom-Json
    foreach ($name in $names.Keys) {
        $secure = ConvertTo-SecureString -String ($stored.($names[$name]))
        try { $value = [Net.NetworkCredential]::new('', $secure).Password }
        finally { $secure.Dispose() }
        if ($value -cnotmatch $patterns[$name]) { throw 'Invalid credential.' }
        if ($Action -eq 'Verify') { [Environment]::SetEnvironmentVariable($name, $value, 'Process') }
        $value = $null
    }
    if ($Action -eq 'Verify') {
        & $Python $Verifier _verify $ScopeFile
        exit $LASTEXITCODE
    }
    exit 0
} catch {
    exit 1
} finally {
    foreach ($name in $names.Keys) { [Environment]::SetEnvironmentVariable($name, [NullString]::Value, 'Process') }
}
