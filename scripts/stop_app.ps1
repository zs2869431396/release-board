# Runs from the installer's private temporary directory, never from the destination.
param([Parameter(Mandatory)][string]$InstallDir)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
$runtime = Join-Path $root 'runtime\python'
$filter = "Name='pythonw.exe' OR Name='python.exe'"
foreach ($entry in Get-CimInstance -ClassName Win32_Process -Filter $filter) {
    if (-not $entry.ExecutablePath -or -not $entry.CommandLine) { continue }
    # Match the script argument, never an arbitrary substring in a Python command or its data.
    if ($entry.CommandLine -notmatch '^\s*(?:"[^"]+"|\S+)(?:\s+-[IBSuE]+)*\s+(?:"([^"]+)"|(\S+))(?:\s|$)') { continue }
    $scriptPath = ($Matches[1] + $Matches[2]).Replace('/', '\')
    if ([IO.Path]::GetFileName($scriptPath) -notin 'server.py','mcp_server.py','sync_server.py','board_cli.py') { continue }
    if ([IO.Path]::IsPathRooted($scriptPath)) {
        if ([IO.Path]::GetDirectoryName($scriptPath) -ne $root) { continue }
    } elseif ([IO.Path]::GetDirectoryName($entry.ExecutablePath) -ne $runtime -or
              [IO.Path]::GetDirectoryName($scriptPath) -notin '', '.') { continue }

    $process = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
    if (-not $process -or $process.HasExited) { continue }
    if ([Math]::Abs(($process.StartTime - $entry.CreationDate).TotalSeconds) -gt 0.01) { continue }
    $event = $null
    if ([Threading.EventWaitHandle]::TryOpenExisting("Local\ReleaseBoard-Stop-$($process.Id)", [ref]$event)) {
        try { $null = $event.Set() } finally { $event.Dispose() }
        if ($process.WaitForExit(10000)) { continue }
        throw 'Release Board is still stopping.'
    }
    # Older releases and stdio clients have no shutdown event.
    if (-not $process.HasExited) { Stop-Process -InputObject $process -ErrorAction Stop }
    if (-not $process.WaitForExit(5000)) { throw 'Release Board is still running.' }
}
