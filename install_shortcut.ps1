$ErrorActionPreference = 'Stop'
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$shortcutPath = Join-Path $desktop 'Release Board.lnk'
$launcher = Join-Path $PSScriptRoot 'launch.vbs'
$icon = Join-Path $PSScriptRoot 'assets\app.ico'
foreach ($file in @($launcher, $icon)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Release Board file missing: $file"
    }
}
$shell = New-Object -ComObject WScript.Shell
# WScript.Shell may use the system ANSI code page when saving a .lnk.
$temp = Join-Path $desktop ([IO.Path]::GetRandomFileName() + '.lnk')
try {
    $shortcut = $shell.CreateShortcut($temp)
    $shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\wscript.exe'
    $shortcut.Arguments = '"' + $launcher + '"'
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.IconLocation = "$icon,0"
    $shortcut.Description = 'Release Board'
    $shortcut.Save()
    if ([IO.File]::Exists($shortcutPath)) {
        [IO.File]::Replace($temp, $shortcutPath, [System.Management.Automation.Language.NullString]::Value)
    } else {
        [IO.File]::Move($temp, $shortcutPath)
    }
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force }
}
Write-Output $shortcutPath
