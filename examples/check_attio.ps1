param(
    [Parameter(Mandatory=$true)]
    [ValidateNotNullOrEmpty()]
    [string]$WorkspaceSlug,
    [switch]$SaveToken,
    [switch]$UseSavedToken
)

# Run locally. Input is hidden and never placed in command history or a file.
$ErrorActionPreference = 'Stop'
if ($SaveToken -and $UseSavedToken) { throw 'Choose either SaveToken or UseSavedToken.' }
if ($env:OS -ne 'Windows_NT' -and ($SaveToken -or $UseSavedToken)) {
    throw 'Encrypted local token storage is supported only on Windows.'
}
$pythonPath = Join-Path $PSScriptRoot '../.venv/Scripts/python.exe'
$tokenPath = Join-Path $PSScriptRoot '../.local/attio-token.dpapi'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Prepare the project venv first.'
}
$previousToken = $env:INDAVIO_ATTIO_TOKEN
$previousWorkspace = $env:INDAVIO_ATTIO_WORKSPACE_SLUG
$secureToken = $null
try {
    if ($UseSavedToken) {
        if (-not (Test-Path -LiteralPath $tokenPath)) { throw 'No saved Attio token. Run with SaveToken first.' }
        $secureToken = Get-Content -LiteralPath $tokenPath -Raw | ConvertTo-SecureString
    } else {
        $secureToken = Read-Host 'Attio read-only access token (hidden; do not paste into chat)' -AsSecureString
    }
    $env:INDAVIO_ATTIO_TOKEN = [System.Net.NetworkCredential]::new('', $secureToken).Password
    $env:INDAVIO_ATTIO_WORKSPACE_SLUG = $WorkspaceSlug
    $diagnosticOutput = & $pythonPath -m buhhu.integrations.attio
    $diagnosticExitCode = $LASTEXITCODE
    $diagnosticOutput
    if ($SaveToken -and $diagnosticExitCode -eq 0) {
        $result = $diagnosticOutput | ConvertFrom-Json
        if ($result.ready -ne $true -or $result.status -ne 'identity_verified') {
            throw 'Token will not be saved without a verified workspace identity.'
        }
        $tokenDirectory = Split-Path -Parent $tokenPath
        New-Item -Path $tokenDirectory -ItemType Directory -Force | Out-Null
        # Without an explicit Key, Windows uses DPAPI bound to the current user.
        $encryptedToken = ConvertFrom-SecureString -SecureString $secureToken
        Set-Content -LiteralPath ($tokenPath + '.tmp') -Value $encryptedToken -Encoding ASCII
        Move-Item -LiteralPath ($tokenPath + '.tmp') -Destination $tokenPath -Force
        Write-Output '{"provider":"attio","credential_storage":"saved_windows_dpapi"}'
    }
}
finally {
    $env:INDAVIO_ATTIO_TOKEN = $previousToken
    $env:INDAVIO_ATTIO_WORKSPACE_SLUG = $previousWorkspace
    if ($null -ne $secureToken) { $secureToken.Dispose() }
}
exit $diagnosticExitCode
