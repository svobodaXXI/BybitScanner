param(
    [string]$RepoRoot = 'C:\BybitScanner',
    [switch]$CommandCenter,
    [string]$DesktopDirectory = [Environment]::GetFolderPath('Desktop')
)

$ErrorActionPreference = 'Stop'

function Decode-Utf8Base64([string]$Text) {
    return [System.Text.Encoding]::UTF8.GetString(
        [System.Convert]::FromBase64String($Text)
    )
}

$repo = [System.IO.Path]::GetFullPath($RepoRoot)
if (-not (Test-Path -LiteralPath $repo -PathType Container)) {
    throw "Repository root not found: $repo"
}

$desktop = $DesktopDirectory
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw 'Desktop directory is unavailable'
}

$robotShortcut = Decode-Utf8Base64 '0JfQsNC/0YPRgdC6INGA0L7QsdC+0YLQsC5sbms='

$stopShortcut = Decode-Utf8Base64 '0J7RgdGC0LDQvdC+0LLQuNGC0Ywg0YDQvtCx0L7RgtCwLmxuaw=='
$managerShortcut = 'BybitScanner VPS Manager.lnk'
$managerRoot = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'BybitScanner\VPSManager'))
$managerExe = Join-Path $managerRoot 'BybitScanner-VPS-Manager.exe'
$robotPath = Join-Path $desktop $robotShortcut
$stopPath = Join-Path $desktop $stopShortcut
$managerPath = Join-Path $desktop $managerShortcut
$shell = New-Object -ComObject WScript.Shell
# WScript.Shell can fail to save Cyrillic filenames on a Windows machine
# using a different ANSI code page. COM works on private ASCII-named copies;
# PowerShell/.NET carries the actual Unicode paths.
$stageRoot = Join-Path ([IO.Path]::GetTempPath()) ('bs-owner-links-' + [guid]::NewGuid().ToString('N'))
if ($stageRoot -match '[^\x00-\x7F]') {
    throw 'SHORTCUT_STAGING_PATH_NOT_ASCII'
}
New-Item -ItemType Directory -Path $stageRoot | Out-Null

function Same-Path([string]$Left, [string]$Right) {
    return ($Left -and $Right -and [string]::Equals(
        [IO.Path]::GetFullPath($Left), [IO.Path]::GetFullPath($Right),
        [StringComparison]::OrdinalIgnoreCase))
}

function Read-Link([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Owner shortcut not found: $Path"
    }
    $stage = Join-Path $stageRoot ([guid]::NewGuid().ToString('N') + '.lnk')
    Copy-Item -LiteralPath $Path -Destination $stage
    return $shell.CreateShortcut($stage)
}

function Save-Link($Link, [string]$Path) {
    $Link.Save()
    Copy-Item -LiteralPath $Link.FullName -Destination $Path -Force
}

function Assert-ManagerLink($Link) {
    if (-not (Same-Path $Link.TargetPath $managerExe) -or $Link.Arguments -ne '') {
        throw 'UNEXPECTED_MANAGER_SHORTCUT_TARGET_OR_ARGUMENTS'
    }
}

# The installed executable path stays unchanged so the existing self-updater
# continues to own it. A migrated shortcut must never be reverted by a later
# ordinary synchronization (including when the executable is temporarily absent).
try {
$robotLink = Read-Link $robotPath
$migrated = Same-Path $robotLink.TargetPath $managerExe

if ($CommandCenter -or $migrated) {
    if (-not (Test-Path -LiteralPath $managerExe -PathType Leaf)) {
        throw 'COMMAND_CENTER_NOT_INSTALLED'
    }
    if ($migrated) {
        Assert-ManagerLink $robotLink
        if (-not (Same-Path $robotLink.WorkingDirectory $managerRoot)) {
            throw 'UNEXPECTED_COMMAND_CENTER_WORKDIR'
        }
        if ((Test-Path -LiteralPath $stopPath) -or (Test-Path -LiteralPath $managerPath)) {
            throw 'COMMAND_CENTER_MIGRATION_INCOMPLETE'
        }
        if ($CommandCenter) {
            'OWNER SHORTCUTS = COMMAND_CENTER'
            return
        }
    }
    else {
        # Only the explicitly requested cutover can archive the old shortcuts.
        # Validate all three links before touching any of them.
        if (-not (Same-Path $robotLink.TargetPath (Join-Path $repo 'start_robot_runtime.bat')) -or
            $robotLink.Arguments -notin @('', 'ALL')) {
            throw 'UNEXPECTED_ROBOT_SHORTCUT_TARGET_OR_ARGUMENTS'
        }
        $stopLink = Read-Link $stopPath
        if (-not (Same-Path $stopLink.TargetPath (Join-Path $repo 'stop_robot_runtime.bat')) -or
            $stopLink.Arguments -ne '') {
            throw 'UNEXPECTED_STOP_SHORTCUT_TARGET_OR_ARGUMENTS'
        }
        Assert-ManagerLink (Read-Link $managerPath)

        # Preserve the old icon even when Windows used the BAT file association.
        $icon = $robotLink.IconLocation
        if (-not $icon -or $icon -eq ',0') {
            $class = (Get-Item -LiteralPath 'Registry::HKEY_CLASSES_ROOT\.bat').GetValue('')
            if (-not $class -or $class -match '[\\/]') {
                throw 'ROBOT_SHORTCUT_ICON_UNPROVEN'
            }
            $icon = (Get-Item -LiteralPath "Registry::HKEY_CLASSES_ROOT\$class\DefaultIcon").GetValue('')
            if (-not $icon -or $icon -eq '%1') {
                throw 'ROBOT_SHORTCUT_ICON_UNPROVEN'
            }
            $icon = [Environment]::ExpandEnvironmentVariables($icon)
        }

        $backup = Join-Path (Join-Path $managerRoot 'shortcut-backups') ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $backup | Out-Null
        $savedRobot = Join-Path $backup $robotShortcut
        Copy-Item -LiteralPath $robotPath -Destination $savedRobot
        $retired = @($stopPath, $managerPath)
        try {
            $robotLink.TargetPath = $managerExe
            $robotLink.Arguments = ''
            $robotLink.WorkingDirectory = $managerRoot
            $robotLink.IconLocation = $icon
            Save-Link $robotLink $robotPath
            $verify = Read-Link $robotPath
            Assert-ManagerLink $verify
            if (-not (Same-Path $verify.WorkingDirectory $managerRoot) -or
                $verify.IconLocation -ne $icon) {
                throw 'COMMAND_CENTER_SHORTCUT_VERIFICATION_FAILED'
            }
            foreach ($oldPath in $retired) {
                Move-Item -LiteralPath $oldPath -Destination (Join-Path $backup ([IO.Path]::GetFileName($oldPath)))
            }
        }
        catch {
            # No executable is launched. Restore the original links on failure;
            # keep the backup directory for operator recovery.
            Copy-Item -LiteralPath $savedRobot -Destination $robotPath -Force
            foreach ($oldPath in $retired) {
                $saved = Join-Path $backup ([IO.Path]::GetFileName($oldPath))
                if ((Test-Path -LiteralPath $saved) -and -not (Test-Path -LiteralPath $oldPath)) {
                    Move-Item -LiteralPath $saved -Destination $oldPath
                }
            }
            throw
        }
        "SHORTCUT_BACKUP=$backup"
        'OWNER SHORTCUTS = COMMAND_CENTER'
        return
    }
}

$targets = [ordered]@{}
$targets.Add('start_scanner.lnk', 'start_scanner.bat')
if (-not $migrated) {
    $targets.Add($robotShortcut, 'start_robot_runtime.bat')
    $targets.Add($stopShortcut, 'stop_robot_runtime.bat')
}

# "Zapusk robota" is the owner's normal one-action full PAPER runtime start:
# pass ALL explicitly so Robot + Scanner semantics never depend on an implicit default.
# SCANNER remains available through start_scanner.bat.
$intentArguments = @{}
$intentArguments[$robotShortcut] = 'ALL'

foreach ($name in $targets.Keys) {
    $expectedArguments = ''
    if ($intentArguments.ContainsKey($name)) {
        $expectedArguments = $intentArguments[$name]
    }

    $launcher = [System.IO.Path]::GetFullPath((Join-Path $repo $targets[$name]))
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
        throw "Tracked launcher not found: $launcher"
    }

    $shortcutPath = Join-Path $desktop $name
    if (-not (Test-Path -LiteralPath $shortcutPath -PathType Leaf)) {
        throw "Owner shortcut not found: $shortcutPath"
    }

    $shortcut = Read-Link $shortcutPath
    $shortcut.TargetPath = $launcher
    $shortcut.Arguments = $expectedArguments
    $shortcut.WorkingDirectory = $repo
    Save-Link $shortcut $shortcutPath

    $verify = Read-Link $shortcutPath
    $actualTarget = [System.IO.Path]::GetFullPath($verify.TargetPath)
    $actualWorkdir = [System.IO.Path]::GetFullPath($verify.WorkingDirectory)
    if (
        -not [string]::Equals($actualTarget, $launcher, [System.StringComparison]::OrdinalIgnoreCase) -or
        -not [string]::Equals($actualWorkdir, $repo, [System.StringComparison]::OrdinalIgnoreCase) -or
        -not [string]::Equals($verify.Arguments, $expectedArguments, [System.StringComparison]::Ordinal)
    ) {
        throw "Shortcut verification failed: $shortcutPath"
    }

    [PSCustomObject]@{
        Shortcut = $shortcutPath
        Target = $actualTarget
        WorkingDirectory = $actualWorkdir
        Arguments = $verify.Arguments
    }
}

if ($migrated) {
    'OWNER SHORTCUTS = COMMAND_CENTER'
}
else {
    'OWNER SHORTCUTS = CANONICAL'
}
}
finally {
    Remove-Item -LiteralPath $stageRoot -Recurse -Force
}
