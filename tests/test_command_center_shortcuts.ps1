# Windows shortcut contract test; creates only disposable .lnk files.
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ('bs-shortcuts-' + [guid]::NewGuid().ToString('N'))
$previousAppData = $env:LOCALAPPDATA
function Assert($Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}
try {
    $repo = Join-Path $root 'repo'
    $desktop = Join-Path $root 'desktop'
    $env:LOCALAPPDATA = Join-Path $root 'appdata'
    $managerRoot = Join-Path $env:LOCALAPPDATA 'BybitScanner\VPSManager'
    foreach ($directory in @($repo, $desktop, $managerRoot)) {
        New-Item -ItemType Directory -Path $directory | Out-Null
    }
    $sync = Join-Path (Split-Path $PSScriptRoot -Parent) 'tools\sync_owner_shortcuts.ps1'
    $manager = Join-Path $managerRoot 'BybitScanner-VPS-Manager.exe'
    New-Item -ItemType File -Path $manager | Out-Null
    foreach ($name in @('start_scanner.bat', 'start_robot_runtime.bat', 'stop_robot_runtime.bat')) {
        New-Item -ItemType File -Path (Join-Path $repo $name) | Out-Null
    }
    function Decode([string]$Encoded) {
        [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Encoded))
    }
    $robot = Join-Path $desktop (Decode '0JfQsNC/0YPRgdC6INGA0L7QsdC+0YLQsC5sbms=')
    $stop = Join-Path $desktop (Decode '0J7RgdGC0LDQvdC+0LLQuNGC0Ywg0YDQvtCx0L7RgtCwLmxuaw==')
    $scanner = Join-Path $desktop 'start_scanner.lnk'
    $oldManager = Join-Path $desktop 'BybitScanner VPS Manager.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $icon = "$env:SystemRoot\System32\shell32.dll,0"
    function Write-Link($Path, $Target, $Arguments, $Workdir) {
        $stage = Join-Path $root ([guid]::NewGuid().ToString('N') + '.lnk')
        $link = $shell.CreateShortcut($stage)
        $link.TargetPath = $Target
        $link.Arguments = $Arguments
        $link.WorkingDirectory = $Workdir
        $link.IconLocation = $icon
        $link.Save()
        Move-Item -LiteralPath $stage -Destination $Path -Force
    }
    function Read-TestLink([string]$Path) {
        $stage = Join-Path $root ([guid]::NewGuid().ToString('N') + '.lnk')
        Copy-Item -LiteralPath $Path -Destination $stage
        return $shell.CreateShortcut($stage)
    }
    Write-Link $robot (Join-Path $repo 'start_robot_runtime.bat') 'ALL' $repo
    Write-Link $stop (Join-Path $repo 'stop_robot_runtime.bat') '' $repo
    Write-Link $scanner (Join-Path $repo 'start_scanner.bat') '' $repo
    Write-Link $oldManager $manager '' $managerRoot
    $icon = (Read-TestLink $robot).IconLocation

    & $sync -RepoRoot $repo -DesktopDirectory $desktop
    Assert ((Read-TestLink $robot).Arguments -eq 'ALL') 'legacy intent changed'
    Assert (Test-Path -LiteralPath $stop) 'legacy stop missing'
    Assert (Test-Path -LiteralPath $oldManager) 'legacy manager missing'

    # A same-name foreign shortcut must not be archived or overwritten.
    Write-Link $oldManager (Join-Path $repo 'start_scanner.bat') '' $repo
    $before = (Get-FileHash -LiteralPath $robot).Hash
    $refused = $false
    try { & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter }
    catch { $refused = $_.Exception.Message -like '*UNEXPECTED_MANAGER_SHORTCUT*' }
    Assert $refused 'foreign shortcut migration not refused'
    Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $before) 'robot changed on refusal'
    Assert (Test-Path -LiteralPath $stop) 'stop retired on refusal'
    Assert (Test-Path -LiteralPath $oldManager) 'foreign shortcut retired'
    Write-Link $oldManager $manager '' $managerRoot

    $result = & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter
    Assert ($result -contains 'OWNER SHORTCUTS = COMMAND_CENTER') 'migration receipt missing'
    $link = (Read-TestLink $robot)
    Assert ($link.TargetPath -eq $manager) 'wrong manager target'
    Assert ($link.Arguments -eq '') 'runtime arguments leaked'
    Assert ($link.WorkingDirectory -eq $managerRoot) 'wrong workdir'
    Assert ($link.IconLocation -eq $icon) 'icon changed'
    Assert (-not (Test-Path -LiteralPath $stop)) 'obsolete stop still present'
    Assert (-not (Test-Path -LiteralPath $oldManager)) 'duplicate manager still present'
    $backup = @((Get-ChildItem -LiteralPath (Join-Path $managerRoot 'shortcut-backups') -Directory))
    Assert ($backup.Count -eq 1) 'backup not unique'
    foreach ($path in @($robot, $stop, $oldManager)) {
        Assert (Test-Path -LiteralPath (Join-Path $backup[0].FullName ([IO.Path]::GetFileName($path)))) 'backup link missing'
    }
    $migratedHash = (Get-FileHash -LiteralPath $robot).Hash
    & $sync -RepoRoot $repo -DesktopDirectory $desktop
    & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter
    Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $migratedHash) 'migration was reverted or rewritten'
    Assert ((Read-TestLink $scanner).TargetPath -eq (Join-Path $repo 'start_scanner.bat')) 'scanner target changed'
    Assert (@(Get-ChildItem -LiteralPath (Join-Path $managerRoot 'shortcut-backups') -Directory).Count -eq 1) 'migration was repeated'

    Remove-Item -LiteralPath $manager
    $refused = $false
    try { & $sync -RepoRoot $repo -DesktopDirectory $desktop }
    catch { $refused = $_.Exception.Message -like '*COMMAND_CENTER_NOT_INSTALLED*' }
    Assert $refused 'missing executable was not refused'
    Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $migratedHash) 'missing executable reverted robot'
    'COMMAND_CENTER_SHORTCUT_TESTS_OK'
}
finally {
    $env:LOCALAPPDATA = $previousAppData
    if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force }
}
