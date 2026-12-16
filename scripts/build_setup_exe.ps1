[CmdletBinding()]
param(
    [string]$MakensisPath,
    [string]$PythonEmbedZip
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dist = Join-Path $root 'dist'
$cache = Join-Path $dist '.cache'
$output = Join-Path $dist 'Release-Board-Setup.exe'
. (Join-Path $PSScriptRoot 'install_windows.ps1')
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Find-ReleaseBoardCompiler {
    if ($MakensisPath) { return (Get-Item -LiteralPath $MakensisPath -ErrorAction Stop).FullName }
    $compiler = Get-Command makensis.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($compiler) { return $compiler.Source }
    foreach ($base in ($env:ProgramFiles, [Environment]::GetEnvironmentVariable('ProgramFiles(x86)'))) {
        if ($base) {
            $path = Join-Path $base 'NSIS\makensis.exe'
            if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
        }
    }
    $cached = Get-ChildItem -Path "$env:LOCALAPPDATA\electron-builder\Cache\nsis\*\makensis.exe" -File -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | Select-Object -First 1
    if ($cached) { return $cached.FullName }
    throw 'Install NSIS 3 or pass -MakensisPath with the path to makensis.exe.'
}

function Get-ReleaseBoardRuntime {
    $name = 'python-3.12.10-embed-amd64.zip'
    # SHA-256 from the Python Software Foundation's .zip.sigstore message digest.
    $sha256 = '4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3'
    $zip = if ($PythonEmbedZip) { (Get-Item -LiteralPath $PythonEmbedZip).FullName } else { Join-Path $cache $name }
    if (-not $PythonEmbedZip -and -not [IO.File]::Exists($zip)) {
        $download = Join-Path $build $name
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.10/$name" -UseBasicParsing -OutFile $download
        if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $sha256) {
            throw 'Downloaded Python archive failed SHA256 verification.'
        }
        [IO.File]::Move($download, $zip)
    }
    if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $sha256) {
        throw "Python archive failed SHA256 verification: $zip"
    }
    return $zip
}

$compiler = Find-ReleaseBoardCompiler
foreach ($folder in $dist, $cache) {
    if ([IO.Directory]::CreateDirectory($folder).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing redirected build directory: $folder"
    }
}
$build = Join-Path $dist ('.stage-' + [Guid]::NewGuid().ToString('N'))
$stage = Join-Path $build 'app'
$runtime = Join-Path $stage 'runtime\python'
$null = New-Item -ItemType Directory -Path $stage
try {
    $zip = Get-ReleaseBoardRuntime
    $files = Get-ReleaseBoardFiles
    foreach ($name in $files) {
        $item = Get-Item -LiteralPath (Join-Path $root $name)
        if (($item.Attributes -bor $item.Directory.Attributes) -band [IO.FileAttributes]::ReparsePoint) {
            throw "Refusing redirected source: $name"
        }
        $target = Join-Path $stage $name
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
        [IO.File]::Copy($item.FullName, $target)
    }

    $archive = [IO.Compression.ZipFile]::OpenRead($zip)
    try {
        $files += @($archive.Entries | ForEach-Object { 'runtime/python/' + $_.FullName })
        [IO.Compression.ZipFileExtensions]::ExtractToDirectory($archive, $runtime)
    } finally { $archive.Dispose() }
    $pth = Join-Path $runtime 'python312._pth'
    [IO.File]::WriteAllLines($pth, @('python312.zip', '.', '..\..'), [Text.Encoding]::ASCII)
    foreach ($exe in 'python.exe', 'pythonw.exe') {
        if (-not [IO.File]::Exists((Join-Path $runtime $exe))) { throw "Missing $exe" }
    }

    $private = '(^|/)(config\.json|state\.json|data|cloud-data|edge-profile|__pycache__|\.env(\..*)?|[^/]*\.(lock|env|pyc))(/|$)'
    $staged = @(Get-ChildItem -LiteralPath $stage -Force -Recurse | ForEach-Object {
        $name = $_.FullName.Substring($stage.Length + 1).Replace('\','/')
        if ($name -match $private -or ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Unexpected file or directory in staging: $name"
        }
        if (-not $_.PSIsContainer) { $name }
    })
    if (Compare-Object $files $staged -CaseSensitive) { throw 'Staged files differ from the release manifest.' }
    Write-Output "Verified $($staged.Count) staged files against the public manifest and the pinned Python archive."

    # Uninstall exactly what shipped. Remove directories only if empty, even for a custom install path.
    $remove = Join-Path $build 'remove.nsh'
    $deletions = foreach ($name in $files) {
        'Delete "$INSTDIR\' + $name.Replace('/','\') + '"'
        if ($name.EndsWith('.py')) {
            'Delete "$INSTDIR\__pycache__\' + [IO.Path]::GetFileNameWithoutExtension($name) + '.*.pyc"'
        }
    }
    [IO.File]::WriteAllLines($remove, $deletions, [Text.Encoding]::UTF8)
    $setup = Join-Path $build 'Release-Board-Setup.exe'
    & $compiler /V2 "/DSTAGE=$stage" "/DREMOVE_FILES=$remove" "/DSETUP=$setup" (Join-Path $PSScriptRoot 'installer.nsi')
    if ($LASTEXITCODE -ne 0 -or -not [IO.File]::Exists($setup)) { throw 'NSIS compilation failed.' }
    if ([IO.File]::Exists($output)) {
        [IO.File]::Replace($setup, $output, [System.Management.Automation.Language.NullString]::Value)
    } else {
        [IO.File]::Move($setup, $output)
    }
    Write-Output $output
    Write-Output ("Bytes: {0}" -f (Get-Item -LiteralPath $output).Length)
    Write-Output ("SHA256: {0}" -f (Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash)
} finally {
    $target = (Resolve-Path -LiteralPath $build).ProviderPath
    if ([IO.Path]::GetDirectoryName($target) -eq $dist -and $target -eq $build) {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}
