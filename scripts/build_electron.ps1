[CmdletBinding()]
param(
    [switch]$IncludeDefaults,
    [string]$OutputName = 'Release-Board-Setup.exe'
)

$ErrorActionPreference = 'Stop'
if ($OutputName -notmatch '\A[a-z0-9][a-z0-9._-]{0,250}\.exe\z' -or
    $OutputName -match '\A(con|prn|aux|nul|com[0-9]|lpt[0-9])\.') {
    throw 'OutputName must be a safe .exe filename without a directory.'
}
$env:ELECTRON_RUN_AS_NODE = $null
$root = Split-Path -Parent $PSScriptRoot
$desktop = Join-Path $root 'desktop'
$dist = Join-Path $root 'dist'
$cache = Join-Path $dist '.cache'
$stage = Join-Path $desktop '.stage'
$packaged = Join-Path $desktop 'dist\win-unpacked\resources'
$files = @(
    'server.py', 'state_store.py', 'scanner.py', 'sync_engine.py', 'sync_server.py',
    'board_cli.py', 'mcp_server.py', 'ai_connect.py', 'updater.py', 'LICENSE', 'assets/app.ico',
    'static/index.html', 'static/board.css', 'static/board.js'
)
# Keep public builds generic even if a developer has local defaults.
if ($IncludeDefaults) {
    $path = Join-Path $root 'defaults.json'
    $defaults = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
    $url = $null
    if ($defaults -isnot [pscustomobject] -or @($defaults.PSObject.Properties).Count -ne 1 -or
        $defaults.defaultServerUrl -isnot [string] -or
        -not [uri]::TryCreate($defaults.defaultServerUrl, [UriKind]::Absolute, [ref]$url) -or
        $url.Scheme -ne 'https' -or $url.UserInfo -or $url.Query -or $url.Fragment) {
        throw 'Personal builds require defaults.json with only an HTTPS defaultServerUrl.'
    }
    $files += 'defaults.json'
}
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Get-VerifiedPythonArchive {
    $name = 'python-3.12.10-embed-amd64.zip'
    # SHA2_256 message digest in the PSF's python-3.12.10-embed-amd64.zip.sigstore.
    $expected = '4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3'
    $zip = Join-Path $cache $name
    $source = $zip
    if (-not [IO.File]::Exists($zip)) {
        $source = Join-Path $stage $name
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.10/$name" -UseBasicParsing -OutFile $source
    }
    if ((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $expected) {
        throw "Python archive failed SHA256 verification: $source"
    }
    if ($source -ne $zip) { [IO.File]::Move($source, $zip) }
    return $zip
}

function Assert-ReleaseFiles([string]$Folder, [string[]]$Manifest) {
    $private = '(^|/)(config\.json|state\.json|data|cloud-data|edge-profile|__pycache__|\.env(\..*)?|[^/]*\.(lock|env|pyc))(/|$)'
    $actual = @(Get-ChildItem -LiteralPath $Folder -Force -Recurse | ForEach-Object {
        $name = $_.FullName.Substring($Folder.Length + 1).Replace('\','/')
        if ($name -match $private -or ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Private or redirected entry in release: $name"
        }
        if (-not $_.PSIsContainer) { $name }
    })
    if (Compare-Object $Manifest $actual -CaseSensitive) { throw "Unexpected release contents in $Folder" }
    Write-Output "Verified $($actual.Count) files in $Folder"
}

foreach ($folder in $desktop, $dist, $cache, (Join-Path $desktop 'dist')) {
    if ([IO.Directory]::CreateDirectory($folder).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing redirected build directory: $folder"
    }
}
Push-Location -LiteralPath $desktop
try {
    if (-not (Test-Path -LiteralPath 'node_modules\electron\package.json') -or
        -not (Test-Path -LiteralPath 'node_modules\.bin\electron-builder.cmd')) {
        if (Test-Path -LiteralPath 'package-lock.json') {
            & npm.cmd ci --no-audit --no-fund
        } else {
            & npm.cmd install --no-audit --no-fund
        }
        if ($LASTEXITCODE -ne 0) { throw 'Desktop dependency installation failed.' }
    }
    & node.exe -e "if (require('electron/package.json').version !== require('./package.json').devDependencies.electron) process.exit(1)"
    if ($LASTEXITCODE -ne 0) { throw 'Unexpected Electron version. Run npm ci in desktop first.' }

    # Never package, reuse or remove a staging tree owned by a different build.
    $null = New-Item -Path $stage -ItemType Directory
    try {
        $backend = Join-Path $stage 'backend'
        foreach ($name in $files) {
            $item = Get-Item -LiteralPath (Join-Path $root $name)
            if (($item.Attributes -bor $item.Directory.Attributes) -band [IO.FileAttributes]::ReparsePoint) {
                throw "Refusing redirected source: $name"
            }
            $target = Join-Path $backend $name
            $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
            [IO.File]::Copy($item.FullName, $target)
        }
        $runtime = Join-Path $stage 'runtime\python'
        $archive = [IO.Compression.ZipFile]::OpenRead((Get-VerifiedPythonArchive))
        try {
            $runtimeFiles = @($archive.Entries | ForEach-Object { 'python/' + $_.FullName })
            [IO.Compression.ZipFileExtensions]::ExtractToDirectory($archive, $runtime)
        } finally { $archive.Dispose() }
        [IO.File]::WriteAllLines((Join-Path $runtime 'python312._pth'),
            @('python312.zip', '.', '..\..\backend'), [Text.Encoding]::ASCII)
        Assert-ReleaseFiles $backend $files
        Assert-ReleaseFiles (Join-Path $stage 'runtime') $runtimeFiles

        & npx.cmd electron-builder --win nsis --x64 --publish never "-c.nsis.artifactName=$OutputName"
        if ($LASTEXITCODE -ne 0) { throw 'Electron NSIS build failed.' }
        # Builder's debug dump includes absolute paths from the build machine.
        [IO.File]::Delete((Join-Path $desktop 'dist\builder-debug.yml'))
        Assert-ReleaseFiles (Join-Path $packaged 'backend') $files
        Assert-ReleaseFiles (Join-Path $packaged 'runtime') $runtimeFiles

        $output = Join-Path $dist $OutputName
        $temp = Join-Path $dist ([IO.Path]::GetRandomFileName())
        try {
            [IO.File]::Copy((Join-Path $desktop "dist\$OutputName"), $temp)
            if ([IO.File]::Exists($output)) {
                [IO.File]::Replace($temp, $output, [System.Management.Automation.Language.NullString]::Value)
            } else {
                [IO.File]::Move($temp, $output)
            }
        } finally {
            if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
        }
        Write-Output $output
        Write-Output "Bytes: $((Get-Item -LiteralPath $output).Length)"
        Write-Output "SHA256: $((Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash)"
    } finally {
        $target = (Resolve-Path -LiteralPath $stage).ProviderPath
        if ($target -eq $stage -and [IO.Path]::GetDirectoryName($target) -eq $desktop -and
            -not ((Get-Item -LiteralPath $target).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $target -Recurse -Force
        }
    }
} finally {
    Pop-Location
}
