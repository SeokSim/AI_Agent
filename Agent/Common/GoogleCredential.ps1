function Set-AgentGoogleCredentialPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RuntimeDirectory)

    $inputValue = Read-Host -AsSecureString 'Google service-account JSON file path outside AI_Agent (hidden, Enter to keep or skip)'
    if ($inputValue.Length -eq 0) { $inputValue.Dispose(); return }
    $keyFile = [Net.NetworkCredential]::new('', $inputValue).Password.Trim().Trim('"')
    try {
        $resolved = (Resolve-Path -LiteralPath $keyFile -ErrorAction Stop).ProviderPath
        $workspace = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..')).TrimEnd('\','/')
        if ($resolved.StartsWith($workspace + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'outside'
        }
        $record = [IO.File]::ReadAllText($resolved) | ConvertFrom-Json -ErrorAction Stop
        if ($record.type -ne 'service_account' -or -not $record.client_email -or -not $record.private_key) {
            throw 'format'
        }
    } catch {
        throw 'Select a readable Google service-account JSON file outside the workspace. The previous setting was preserved.'
    } finally {
        $inputValue.Dispose()
        $record = $null
        $keyFile = $null
    }
    $secretPath = ConvertTo-SecureString -String $resolved -AsPlainText -Force
    try {
        $encrypted = ConvertFrom-SecureString -SecureString $secretPath -ErrorAction Stop
        [IO.Directory]::CreateDirectory($RuntimeDirectory) | Out-Null
        $destination = Join-Path $RuntimeDirectory 'google-credential-path.dpapi'
        $temporary = Join-Path $RuntimeDirectory ([Guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllText($temporary, $encrypted)
            if ([IO.File]::Exists($destination)) {
                [IO.File]::Replace($temporary, $destination, [NullString]::Value)
            } else {
                [IO.File]::Move($temporary, $destination)
            }
        } finally {
            if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
        }
    } finally {
        $secretPath.Dispose()
    }
}

function Get-AgentGoogleCredentialPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RuntimeDirectory)

    $destination = Join-Path $RuntimeDirectory 'google-credential-path.dpapi'
    if (-not [IO.File]::Exists($destination)) { return }
    $protected = ConvertTo-SecureString -String ([IO.File]::ReadAllText($destination)) -ErrorAction Stop
    try {
        return [Net.NetworkCredential]::new('', $protected).Password
    } finally {
        $protected.Dispose()
    }
}
