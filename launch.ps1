$ErrorActionPreference = 'Stop'
function Find-ReleaseBoardPython {
    param([string]$Root = $PSScriptRoot, [switch]$Console)
    # The verified embedded distribution is self-contained, including the app's import path.
    $runtime = Join-Path $Root 'runtime\python'
    if (Test-Path -LiteralPath (Join-Path $runtime 'python312._pth') -PathType Leaf) {
        foreach ($name in 'pythonw.exe', 'python.exe') {
            if ($Console -and $name -eq 'pythonw.exe') { continue }
            $exe = Join-Path $runtime $name
            if (Test-Path -LiteralPath $exe -PathType Leaf) {
                return [pscustomobject]@{ Executable = $exe; Prefix = '' }
            }
        }
    }
    $candidates = @(
        Join-Path $Root 'runtime\python\pythonw.exe'
        Join-Path $Root 'runtime\python\python.exe'
        foreach ($name in 'pythonw.exe', 'python.exe', 'py.exe') {
            Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty Source
        }
        $bases = @($env:ProgramFiles)
        if ($env:LOCALAPPDATA) { $bases += Join-Path $env:LOCALAPPDATA 'Programs\Python' }
        foreach ($base in $bases) {
            if (-not $base) { continue }
            $installs = Get-ChildItem -LiteralPath $base -Directory -Filter 'Python*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending
            foreach ($install in $installs) {
                Join-Path $install.FullName 'pythonw.exe'
                Join-Path $install.FullName 'python.exe'
            }
        }
    )
    foreach ($exe in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { continue }
        # Avoid opening the Store when only an app execution alias is installed.
        if ($exe -like '*\Microsoft\WindowsApps\*.exe') { continue }
        if ($Console -and [IO.Path]::GetFileName($exe) -eq 'pythonw.exe') { continue }
        $prefix = if ([IO.Path]::GetFileName($exe) -eq 'py.exe') { '-3 ' } else { '' }
        $probe = $prefix + '-I -S -c "import sys; sys.exit(sys.version_info < (3, 12))"'
        try {
            $check = Start-Process -FilePath $exe -ArgumentList $probe -WindowStyle Hidden -PassThru
            if (-not $check.WaitForExit(4000)) { $check.Kill(); continue }
            if ($check.ExitCode -eq 0) {
                return [pscustomobject]@{ Executable = $exe; Prefix = $prefix }
            }
        } catch { continue }
    }
    return $null
}

# The installer dot-sources the same interpreter probe without starting the app.
if ($MyInvocation.InvocationName -eq '.') { return }
$root = $PSScriptRoot

function Test-ReleaseBoardHealth {
    $request = [Net.HttpWebRequest]::Create("$url/api/health")
    $request.Proxy = $null
    $request.Timeout = 350
    $request.ReadWriteTimeout = 350
    $request.AllowAutoRedirect = $false
    try {
        $response = $request.GetResponse()
        try {
            $reader = [IO.StreamReader]::new($response.GetResponseStream())
            try { $health = $reader.ReadToEnd() | ConvertFrom-Json }
            finally { $reader.Dispose() }
            return ($health.ok -and $health.port -eq $port -and $health.pid -and $health.versionToken)
        } finally { $response.Dispose() }
    } catch [Net.WebException] {
        return $false
    }
}

try {
    $port = 18420
    $configPath = Join-Path $root 'config.json'
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($null -ne $config.port) { $port = [int]$config.port }
    }
    $url = "http://127.0.0.1:$port"
    if (-not (Test-ReleaseBoardHealth)) {
        $python = Find-ReleaseBoardPython
        if (-not $python) { throw 'Release Board needs Python 3.12 or newer. Run install.cmd to set it up.' }
        $server = Join-Path $root 'server.py'
        Start-Process -FilePath $python.Executable -WorkingDirectory $root -ArgumentList ($python.Prefix + '-B "' + $server + '"') -WindowStyle Hidden
        $watch = [Diagnostics.Stopwatch]::StartNew()
        do {
            Start-Sleep -Milliseconds 130
            $ready = Test-ReleaseBoardHealth
        } until ($ready -or $watch.ElapsedMilliseconds -ge 5000)
        if (-not $ready) { throw "Release Board could not start at $url. Check config.json and port $port." }
    }
    $paths = foreach ($browser in @('Microsoft\Edge\Application\msedge.exe', 'Google\Chrome\Application\chrome.exe')) {
        foreach ($folder in @([Environment]::GetEnvironmentVariable('ProgramFiles(x86)'), $env:ProgramFiles, $env:LOCALAPPDATA)) {
            if ($folder) { Join-Path $folder $browser }
        }
    }
    $exe = $paths | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if ($exe) {
        $arguments = "--app=$url --user-data-dir=""$root\edge-profile"" --window-size=1140,840 --no-first-run --no-default-browser-check --disable-background-mode"
        Start-Process -FilePath $exe -ArgumentList $arguments -WorkingDirectory $root
    } else {
        Start-Process -FilePath $url
    }
} catch {
    $shell = New-Object -ComObject WScript.Shell
    $null = $shell.Popup($_.Exception.Message, 0, 'Release Board', 16)
    exit 1
}
