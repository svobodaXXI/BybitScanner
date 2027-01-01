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
$bindingPath = Join-Path $managerRoot 'paper-runtime-root.txt'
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

function Assert-ManagerLink($Link, [switch]$AllowLegacyVersion) {
    if (-not $Link.TargetPath) { throw 'UNEXPECTED_MANAGER_SHORTCUT_TARGET_OR_ARGUMENTS' }
    $target = [IO.Path]::GetFullPath($Link.TargetPath)
    $parent = [IO.Path]::GetDirectoryName($target)
    $canonical = Same-Path $target $managerExe
    $legacy = ($AllowLegacyVersion -and
        (Same-Path ([IO.Path]::GetDirectoryName($parent)) $managerRoot) -and
        ([IO.Path]::GetFileName($parent) -match '^release-[0-9a-f]{40}$') -and
        ([IO.Path]::GetFileName($target) -eq [IO.Path]::GetFileName($managerExe)))
    if ((-not $canonical -and -not $legacy) -or $Link.Arguments -ne '' -or
        -not (Same-Path $Link.WorkingDirectory $parent) -or
        -not (Test-Path -LiteralPath $target -PathType Leaf) -or
        ((Get-Item -LiteralPath $target).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        ((Get-Item -LiteralPath $parent).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'UNEXPECTED_MANAGER_SHORTCUT_TARGET_OR_ARGUMENTS'
    }
}

function Assert-PaperRoot([string]$Root) {
    # GUI launch uses cmd.exe; do not allow paths that can be expanded as shell syntax.
    if (-not [IO.Path]::IsPathRooted($Root) -or $Root -notmatch '^[A-Za-z]:\\' -or
        $Root -match '[\x00-\x1f"%&|<>^()!]' -or
        -not [string]::Equals($Root, [IO.Path]::GetFullPath($Root), [StringComparison]::OrdinalIgnoreCase) -or
        -not (Test-Path -LiteralPath $Root -PathType Container) -or
        ((Get-Item -LiteralPath $Root).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        -not (Test-Path -LiteralPath (Join-Path $Root '.git'))) {
        throw 'PC_PAPER_OWNER_UNPROVEN'
    }
    foreach ($name in @('start_robot_runtime.bat', 'stop_robot_runtime.bat',
                         'command_center_runtime.bat', 'windows_release.bat')) {
        $path = Join-Path $Root $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or
            ((Get-Item -LiteralPath $path).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'PC_PAPER_RELEASE_INCOMPATIBLE'
        }
    }
}

function Assert-LegacyPaperLinks($Start, $Stop, [string]$Root) {
    if (-not (Same-Path $Start.TargetPath (Join-Path $Root 'start_robot_runtime.bat')) -or
        -not (Same-Path $Start.WorkingDirectory $Root) -or $Start.Arguments -notin @('', 'ALL')) {
        throw 'UNEXPECTED_ROBOT_SHORTCUT_TARGET_OR_ARGUMENTS'
    }
    if (-not (Same-Path $Stop.TargetPath (Join-Path $Root 'stop_robot_runtime.bat')) -or
        -not (Same-Path $Stop.WorkingDirectory $Root) -or $Stop.Arguments -ne '') {
        throw 'UNEXPECTED_STOP_SHORTCUT_TARGET_OR_ARGUMENTS'
    }
}

function Read-PaperBinding {
    if (-not (Test-Path -LiteralPath $bindingPath)) { return $null }
    $item = Get-Item -LiteralPath $bindingPath
    if ($item.PSIsContainer -or $item.Length -gt 4096 -or
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'PC_PAPER_OWNER_UNPROVEN'
    }
    $value = [IO.File]::ReadAllText($bindingPath, [Text.UTF8Encoding]::new($false, $true))
    Assert-PaperRoot $value
    return $value
}

function Save-PaperBinding([string]$Root) {
    $existing = Read-PaperBinding
    if ($existing) {
        if (-not (Same-Path $existing $Root)) { throw 'PC_PAPER_OWNER_BINDING_CONFLICT' }
        return
    }
    # Publish once, without overwriting an existing binding, in the same
    # installation directory used by canonical AND versioned Manager builds.
    $stage = $bindingPath + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        [IO.File]::WriteAllText($stage, $Root, [Text.UTF8Encoding]::new($false))
        [IO.File]::Move($stage, $bindingPath)
    }
    finally {
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Force }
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
        if ((Test-Path -LiteralPath $stopPath) -or (Test-Path -LiteralPath $managerPath)) {
            throw 'COMMAND_CENTER_MIGRATION_INCOMPLETE'
        }
        $existing = Read-PaperBinding
        if (-not $existing) {
            # An earlier Manager-only cutover did not save its root. Require
            # explicit repair and the original backed-up start AND stop links,
            # not a scanner link that might have been pointed elsewhere.
            if (-not $CommandCenter -or -not $PSBoundParameters.ContainsKey('RepoRoot')) {
                throw 'PC_PAPER_OWNER_UNBOUND'
            }
            $backupRoot = Join-Path $managerRoot 'shortcut-backups'
            $proven = $false
            if (Test-Path -LiteralPath $backupRoot -PathType Container) {
                foreach ($dir in (Get-ChildItem -LiteralPath $backupRoot -Directory)) {
                    $savedStart = Join-Path $dir.FullName $robotShortcut
                    $savedStop = Join-Path $dir.FullName $stopShortcut
                    if ((Test-Path -LiteralPath $savedStart -PathType Leaf) -and
                        (Test-Path -LiteralPath $savedStop -PathType Leaf)) {
                        try {
                            Assert-LegacyPaperLinks (Read-Link $savedStart) (Read-Link $savedStop) $repo
                            $proven = $true
                        } catch { continue }
                    }
                }
            }
            if (-not $proven) { throw 'PC_PAPER_OWNER_UNPROVEN' }
            Assert-PaperRoot $repo
            Save-PaperBinding $repo
        }
        elseif ($CommandCenter -and -not (Same-Path $existing $repo)) {
            throw 'PC_PAPER_OWNER_BINDING_CONFLICT'
        }
        'OWNER SHORTCUTS = COMMAND_CENTER'
        return
    }
    else {
        # Only the explicitly requested cutover can archive the old shortcuts.
        # Validate all three links before touching any of them.
        if (-not $PSBoundParameters.ContainsKey('RepoRoot')) {
            throw 'PC_PAPER_OWNER_ROOT_REQUIRED'
        }
        Assert-LegacyPaperLinks $robotLink (Read-Link $stopPath) $repo
        Assert-ManagerLink (Read-Link $managerPath) -AllowLegacyVersion
        Assert-PaperRoot $repo
        $existing = Read-PaperBinding
        if ($existing -and -not (Same-Path $existing $repo)) {
            throw 'PC_PAPER_OWNER_BINDING_CONFLICT'
        }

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
            Save-PaperBinding $repo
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

# A routine checkout sync must not steal an already canonical legacy
# trading shortcut from a separate PAPER checkout.
if ([IO.Path]::GetFileName($robotLink.TargetPath) -eq 'start_robot_runtime.bat' -and
    -not (Same-Path $robotLink.TargetPath (Join-Path $repo 'start_robot_runtime.bat'))) {
    throw 'PC_PAPER_OWNER_ROOT_MISMATCH'
}

$targets = [ordered]@{}
$targets.Add('start_scanner.lnk', 'start_scanner.bat')
$targets.Add($robotShortcut, 'start_robot_runtime.bat')
$targets.Add($stopShortcut, 'stop_robot_runtime.bat')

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

'OWNER SHORTCUTS = CANONICAL'
}
finally {
    Remove-Item -LiteralPath $stageRoot -Recurse -Force
}
