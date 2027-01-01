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
    # XML names the current owner SID with InteractiveToken, no password.
    $canonical = Join-Path $env:LOCALAPPDATA 'BybitScanner-Palantir-PC'
    if ($StateRoot -ine $canonical) { throw 'PALANTIR_STATE_ROOT_UNEXPECTED' }
    Register-ScheduledTask -TaskName $name -TaskPath '\' -Xml ($xml -join [Environment]::NewLine) -ErrorAction Stop | Out-Null
    Write-Output 'PALANTIR_TASK_REGISTERED'
}
finally {
    Pop-Location
}
