[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:USERPROFILE 'Release-Board'),
    [string]$DeviceName,
    [string]$SyncUrl,
    [string]$SyncToken,
    [switch]$AutoImport,
    [switch]$NoShortcut,
    [switch]$NoLaunch,
    [switch]$Force
)

# Both distribution and upgrade use this exact list. Never copy the whole working directory.
function Get-ReleaseBoardFiles {
    @(
        'install.cmd', 'launch.ps1', 'launch.vbs', 'install_shortcut.ps1',
        'server.py', 'sync_server.py', 'sync_engine.py', 'state_store.py', 'scanner.py',
        'board_cli.py', 'mcp_server.py', 'config.example.json', 'LICENSE', 'README.md',
        'static/index.html', 'static/board.css', 'static/board.js', 'assets/app.ico',
        'scripts/install_windows.ps1', 'deploy/Dockerfile', 'deploy/docker-compose.example.yml'
    )
}
if ($MyInvocation.InvocationName -eq '.') { return }

$ErrorActionPreference = 'Stop'
$interactive = $PSBoundParameters.Count -eq 0
$source = Split-Path -Parent $PSScriptRoot
. (Join-Path $source 'launch.ps1')

function Confirm-ReleaseBoardAction([string]$Question) {
    return (Read-Host "$Question (y/N)") -match '^(y|yes|是)$'
}

function Install-ReleaseBoardFiles {
    $files = Get-ReleaseBoardFiles
    foreach ($name in $files) {
        if (-not [IO.File]::Exists((Join-Path $source $name))) { throw "安装包缺少 $name，请重新解压。" }
    }
    if ($source -eq $InstallDir.TrimEnd('\')) { return }
    if (-not $Force -and -not [IO.File]::Exists((Join-Path $InstallDir 'launch.vbs'))) {
        foreach ($name in $files) {
            if ([IO.File]::Exists((Join-Path $InstallDir $name))) {
                throw "目标目录中已有同名文件 $name，请选择空目录。确认可以替换程序文件时可使用 -Force。"
            }
        }
    }
    foreach ($name in $files) {
        $target = Join-Path $InstallDir $name
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
        [IO.File]::Copy((Join-Path $source $name), $target, $true)
    }
}

function Get-ReleaseBoardInterpreter {
    $python = Find-ReleaseBoardPython -Root $InstallDir -Console
    if (-not $python -and $interactive -and (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        if (Confirm-ReleaseBoardAction '需要 Python 3.12 或更高版本。现在用 winget 安装吗？') {
            & winget.exe install --id Python.Python.3.12 -e --source winget | Out-Host
            $python = Find-ReleaseBoardPython -Root $InstallDir -Console
        }
    }
    if (-not $python) {
        throw '请安装 Python 3.12 或更高版本后重试。可运行 winget install --id Python.Python.3.12 -e --source winget，或将解释器放在安装目录的 runtime\python 中。'
    }
    return $python
}

function Set-ReleaseBoardConfiguration([bool]$Import) {
    # Send settings to the isolated interpreter over stdin. Its stdout contains counts only.
    $code = @'
import json, socket, sys
from pathlib import Path
root = Path.cwd()
sys.path.insert(0, str(root))
from state_store import exclusive, load_config, save_config
from sync_engine import import_remote_project, list_remote_projects, test_connection, updated_options

def configure():
    request = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    patch = {key: value.strip() for key, value in request['sync'].items() if value and value.strip()}
    settings = load_config(root)
    fresh = not (root / 'config.json').exists()
    if fresh:
        patch.setdefault('deviceName', socket.gethostname())
    if 'serverUrl' in patch or 'token' in patch:
        patch['enabled'] = True
    options = updated_options(settings, patch)
    count = 0
    if options['enabled']:
        connection = test_connection(options)
        if not connection['ok']:
            if request['import'] or patch.get('enabled'):
                return dict(error='connection')
            count = -1
        else:
            count = connection['projectCount']
    elif request['import']:
        return dict(error='disabled')
    if fresh or patch:
        with exclusive(root / '.config.lock'):
            current = load_config(root)
            if current.get('sync') != settings.get('sync'):
                return dict(error='changed')
            current['sync'] = options
            settings = save_config(root, current)
    imported = 0
    if request['import'] and count:
        remote = list_remote_projects(options)
        if not remote['ok']:
            return dict(error='connection')
        existing = {p['id'] for p in settings['projects']}
        for project in remote['projects']:
            if project['id'] in existing:
                continue
            if not import_remote_project(root, project['id'])['ok']:
                return dict(error='import')
            imported += 1
    return dict(enabled=options['enabled'], count=count, imported=imported)

try:
    print(json.dumps(configure()))
except Exception:
    print(json.dumps(dict(error='config')))
'@
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $request = @{sync = @{deviceName = $DeviceName; serverUrl = $SyncUrl; token = $SyncToken}; import = $Import}
    $arguments = @()
    if ($python.Prefix) { $arguments += $python.Prefix.Trim() }
    $arguments += @('-I', '-B', '-S', '-c', $code)
    Push-Location -LiteralPath $InstallDir
    try {
        $line = $request | ConvertTo-Json -Compress | & $python.Executable @arguments
        if ($LASTEXITCODE -ne 0 -or -not $line) { throw '无法运行配置程序，请检查 Python 及安装目录。' }
        $result = $line | ConvertFrom-Json
    } finally { Pop-Location }
    switch ($result.error) {
        'connection' { throw '连接失败，请检查同步地址、访问令牌和网络后重试。' }
        'disabled'   { throw '自动导入需要先配置同步服务器地址和访问令牌。' }
        'changed'    { throw '同步设置已被其他程序修改，请重新安装。' }
        'import'     { throw '部分项目导入失败，请在云同步设置中重试。' }
        'config'     { throw '无法更新配置或导入项目，请检查 config.json、项目数据和写入权限。' }
    }
    return $result
}

try {
    if ($interactive) {
        Write-Host '安装 Release Board · 发布看板'
        $path = Read-Host "安装位置（回车使用 $InstallDir）"
        if ($path) { $InstallDir = $path.Trim('"') }
        $DeviceName = Read-Host '本机设备名称（回车保留原设置，新安装使用电脑名）'
        if (Confirm-ReleaseBoardAction '要配置云同步吗？跳过会保留已有设置') {
            $SyncUrl = Read-Host '同步服务器地址'
            $secret = Read-Host '访问令牌（输入时隐藏，回车保留已保存的令牌）' -AsSecureString
            $SyncToken = [Net.NetworkCredential]::new('', $secret).Password
        }
    }
    $InstallDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
    $python = Get-ReleaseBoardInterpreter
    Install-ReleaseBoardFiles
    $result = Set-ReleaseBoardConfiguration $AutoImport.IsPresent
    $SyncToken = $null
    if ($result.count -lt 0) {
        Write-Warning '暂时无法连接云端。已有设置已保留，可稍后在看板中测试连接。'
    } elseif ($result.enabled) {
        Write-Host "云端连接成功，共有 $($result.count) 个项目。"
        if ($interactive -and $result.count -gt 0 -and (Confirm-ReleaseBoardAction '导入本机还没有的云端项目吗？')) {
            $DeviceName = $SyncUrl = $null
            $result = Set-ReleaseBoardConfiguration $true
        }
        Write-Host "本次新导入 $($result.imported) 个项目。"
    } else { Write-Host '仅本地使用。以后可在看板中开启云同步。' }

    if (-not $NoShortcut) {
        $desktop = & (Join-Path $InstallDir 'install_shortcut.ps1')
        $programs = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
        $null = [IO.Directory]::CreateDirectory($programs)
        $startMenu = Join-Path $programs 'Release Board.lnk'
        [IO.File]::Copy($desktop, $startMenu, $true)
        Write-Host "桌面快捷方式　$desktop"
        Write-Host "开始菜单　$startMenu"
    }
    Write-Host "已安装到　$InstallDir"
    Write-Host '在 T3 Code、Codex 或 Claude Code 中使用以下 MCP 命令'
    Write-Host ('"{0}" {1}"{2}"' -f $python.Executable, $python.Prefix, (Join-Path $InstallDir 'mcp_server.py'))
    if (-not $NoLaunch) { & (Join-Path $InstallDir 'launch.ps1') }
} catch {
    Write-Host "安装未完成。$($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
