# Windows shortcut contract test; creates only disposable .lnk files.
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ('bs-shortcuts-' + [guid]::NewGuid().ToString('N'))
$previousAppData = $env:LOCALAPPDATA
function Assert($Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}
try {
    $repo = Join-Path $root 'BybitScanner-Paper-Release'
    $editor = Join-Path $root 'BybitScanner'
    $desktop = Join-Path $root 'desktop'
    $env:LOCALAPPDATA = Join-Path $root 'appdata'
    $managerRoot = Join-Path $env:LOCALAPPDATA 'BybitScanner\VPSManager'
    foreach ($directory in @($repo, $editor, $desktop, $managerRoot)) {
        New-Item -ItemType Directory -Path $directory | Out-Null
    }
    $sync = Join-Path (Split-Path $PSScriptRoot -Parent) 'tools\sync_owner_shortcuts.ps1'
    $manager = Join-Path $managerRoot 'BybitScanner-VPS-Manager.exe'
    New-Item -ItemType File -Path $manager | Out-Null
    $versionRoot = Join-Path $managerRoot ('release-' + ('f' * 40))
    New-Item -ItemType Directory -Path $versionRoot | Out-Null
    $legacyExe = Join-Path $versionRoot 'BybitScanner-VPS-Manager.exe'
    New-Item -ItemType File -Path $legacyExe | Out-Null
    $binding = Join-Path $managerRoot 'paper-runtime-root.txt'
    foreach ($checkout in @($repo, $editor)) {
        New-Item -ItemType Directory -Path (Join-Path $checkout '.git') | Out-Null
        foreach ($name in @('start_scanner.bat', 'start_robot_runtime.bat', 'stop_robot_runtime.bat',
                             'command_center_runtime.bat', 'windows_release.bat')) {
            New-Item -ItemType File -Path (Join-Path $checkout $name) | Out-Null
        }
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
    Write-Link $oldManager $legacyExe '' $versionRoot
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
    Write-Link $oldManager $legacyExe '' $versionRoot

    # A split checkout must not be silently retargeted, in either mode.
    foreach ($cutover in @($false, $true)) {
        $refused = $false
        try { & $sync -RepoRoot $editor -DesktopDirectory $desktop -CommandCenter:$cutover }
        catch { $refused = $_.Exception.Message -like '*PAPER_OWNER_ROOT_MISMATCH*' -or
                           $_.Exception.Message -like '*UNEXPECTED_ROBOT_SHORTCUT*' }
        Assert $refused 'wrong checkout accepted'
        Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $before) 'wrong checkout rewrote robot'
        Assert (-not (Test-Path -LiteralPath $binding)) 'wrong checkout bound'
    }
    # Exact filename outside a direct release-<SHA> directory is insufficient.
    $wrongDir = Join-Path $managerRoot 'release-not-a-sha'
    New-Item -ItemType Directory -Path $wrongDir | Out-Null
    $wrongExe = Join-Path $wrongDir 'BybitScanner-VPS-Manager.exe'
    New-Item -ItemType File -Path $wrongExe | Out-Null
    foreach ($wrong in @(
        @{Target=$wrongExe; Workdir=$wrongDir; Arguments=''},
        @{Target=$legacyExe; Workdir=$managerRoot; Arguments=''},
        @{Target=$legacyExe; Workdir=$versionRoot; Arguments='--operation start'}
    )) {
        Write-Link $oldManager $wrong.Target $wrong.Arguments $wrong.Workdir
        $refused = $false
        try { & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter }
        catch { $refused = $_.Exception.Message -like '*UNEXPECTED_MANAGER_SHORTCUT*' }
        Assert $refused 'invalid versioned manager accepted'
        Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $before) 'robot changed on refusal'
        Assert (-not (Test-Path -LiteralPath $binding)) 'invalid manager bound'
    }
    Write-Link $oldManager $legacyExe '' $versionRoot
    # The old PAPER release must be upgraded separately before cutover.
    Remove-Item -LiteralPath (Join-Path $repo 'windows_release.bat')
    $refused = $false
    try { & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter }
    catch { $refused = $_.Exception.Message -like '*PC_PAPER_RELEASE_INCOMPATIBLE*' }
    Assert $refused 'incompatible trading release accepted'
    Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $before) 'incompatible release rewrote robot'
    Assert (-not (Test-Path -LiteralPath $binding)) 'incompatible release bound'
    New-Item -ItemType File -Path (Join-Path $repo 'windows_release.bat') | Out-Null
    $scannerHash = (Get-FileHash -LiteralPath $scanner).Hash

    $result = & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter
    Assert ($result -contains 'OWNER SHORTCUTS = COMMAND_CENTER') 'migration receipt missing'
    $link = (Read-TestLink $robot)
    Assert ($link.TargetPath -eq $manager) 'wrong manager target'
    Assert ($link.Arguments -eq '') 'runtime arguments leaked'
    Assert ($link.WorkingDirectory -eq $managerRoot) 'wrong workdir'
    Assert ($link.IconLocation -eq $icon) 'icon changed'
    Assert ([IO.File]::ReadAllText($binding) -eq $repo) 'wrong PAPER binding'
    Assert (Test-Path -LiteralPath $legacyExe) 'legacy installed EXE removed'
    Assert (-not (Test-Path -LiteralPath $stop)) 'obsolete stop still present'
    Assert (-not (Test-Path -LiteralPath $oldManager)) 'duplicate manager still present'
    $backup = @((Get-ChildItem -LiteralPath (Join-Path $managerRoot 'shortcut-backups') -Directory))
    Assert ($backup.Count -eq 1) 'backup not unique'
    foreach ($path in @($robot, $stop, $oldManager)) {
        Assert (Test-Path -LiteralPath (Join-Path $backup[0].FullName ([IO.Path]::GetFileName($path)))) 'backup link missing'
    }
    $migratedHash = (Get-FileHash -LiteralPath $robot).Hash
    Assert ((Read-TestLink (Join-Path $backup[0].FullName ([IO.Path]::GetFileName($oldManager)))).TargetPath -eq $legacyExe) 'versioned manager backup changed'
    & $sync -RepoRoot $editor -DesktopDirectory $desktop
    & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter
    Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $migratedHash) 'migration was reverted or rewritten'
    Assert ((Read-TestLink $scanner).TargetPath -eq (Join-Path $repo 'start_scanner.bat')) 'scanner target changed'
    Assert (@(Get-ChildItem -LiteralPath (Join-Path $managerRoot 'shortcut-backups') -Directory).Count -eq 1) 'migration was repeated'

    Assert ((Get-FileHash -LiteralPath $scanner).Hash -eq $scannerHash) 'scanner rewritten'
    # Existing successful old cutover can recover binding from its start/stop
    # backup only; an editor checkout may not claim it.
    Remove-Item -LiteralPath $binding
    $refused = $false
    try { & $sync -RepoRoot $editor -DesktopDirectory $desktop }
    catch { $refused = $_.Exception.Message -like '*PC_PAPER_OWNER_UNBOUND*' }
    Assert $refused 'ordinary sync invented binding'
    $refused = $false
    try { & $sync -RepoRoot $editor -DesktopDirectory $desktop -CommandCenter }
    catch { $refused = $_.Exception.Message -like '*PC_PAPER_OWNER_UNPROVEN*' }
    Assert $refused 'old cutover bound wrong checkout'
    & $sync -RepoRoot $repo -DesktopDirectory $desktop -CommandCenter
    Assert ([IO.File]::ReadAllText($binding) -eq $repo) 'old cutover binding recovery failed'
    Assert ((Get-FileHash -LiteralPath $robot).Hash -eq $migratedHash) 'repair rewrote robot'
    Assert ((Get-FileHash -LiteralPath $scanner).Hash -eq $scannerHash) 'repair rewrote scanner'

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
