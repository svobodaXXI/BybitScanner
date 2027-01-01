# Explicit owner-only registration; no Robot or trading changes.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$StateRoot,
    [Parameter(Mandatory)][switch]$Register
)
$ErrorActionPreference = 'Stop'
if (-not $Register) { throw 'PALANTIR_REGISTRATION_NOT_AUTHORIZED' }
$repo = Split-Path -Parent $PSScriptRoot
$Python = (Resolve-Path -LiteralPath $Python).ProviderPath
$StateRoot = (Resolve-Path -LiteralPath $StateRoot).ProviderPath
if ([IO.Path]::GetFileName($Python) -ine 'python.exe') { throw 'PYTHON_EXE_REQUIRED' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'BybitScanner-Palantir-PC'
# Do not replace existing or alternative Palantir tasks.
$existing = @(Get-ScheduledTask -ErrorAction Stop | Where-Object {
    $_.TaskName -eq $name -or @($_.Actions | Where-Object {
        $_.Arguments -match 'windows_palantir|BybitScanner-Palantir-PC'
    }).Count -gt 0
})
if ($existing.Count -gt 0) { throw 'PALANTIR_TASK_ALREADY_PRESENT' }
Push-Location -LiteralPath $repo
try {
    $xml = & $Python -E -s -m tools.windows_palantir_poller --state-root $StateRoot --task-xml --account-sid $identity.User.Value
    if ($LASTEXITCODE -ne 0 -or -not $xml) { throw 'PALANTIR_CONFIG_UNPROVEN' }
    # Password logon required for a before-login task with network and user DPAPI.
    # Windows Task Scheduler stores the Windows credential; never put it in code,
    # command-line arguments, logs, or the GitHub diagnostic credential file.
    $password = Read-Host "Windows password for $($identity.Name)" -AsSecureString
    if ($password.Length -eq 0) { throw 'WINDOWS_PASSWORD_REQUIRED' }
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($password)
    try {
        $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
        Register-ScheduledTask -TaskName $name -TaskPath '\' -Xml ($xml -join [Environment]::NewLine) -User $identity.Name -Password $plain -ErrorAction Stop | Out-Null
    }
    finally {
        $plain = $null
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
        $password.Dispose()
    }
    Write-Output 'PALANTIR_TASK_REGISTERED'
}
finally {
    Pop-Location
}
