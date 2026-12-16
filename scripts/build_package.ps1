[CmdletBinding()]
param([string]$OutputPath)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $OutputPath) { $OutputPath = Join-Path $root 'dist\Release-Board-Windows.zip' }
. (Join-Path $PSScriptRoot 'install_windows.ps1')
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$guideName = '安装与多电脑同步说明.md'
$guide = @'
# 安装与多电脑同步

1. 将整个压缩包解压到可写目录，双击 `install.cmd`。按回车可采用默认位置。安装需要 Python 3.12 或更高版本，扫描本地仓库还需要 Git。
2. 给每台电脑起不同的名称。只在本机使用时跳过云同步，打开看板后选择「添加项目」。新项目默认仅保存在本机。
3. 多台电脑使用同一台自托管服务器。请向管理员获取 HTTPS 地址和访问令牌。自建服务请参阅 `README.md` 的「可选的自托管同步」。
4. 第一台电脑打开「云同步」，启用同步，填写地址和令牌，选择要共享的项目，测试连接并保存，再点「立即同步」。
5. 其他电脑可在安装时确认导入，或在「云同步设置」展开「从云端导入项目」。导入后可直接查看需求、会话和分支快照。代码仓库需另行克隆。
6. 在手机浏览器打开相同的 HTTPS 地址，用令牌登录。共用设备请在离开前退出登录。

共享令牌可以读写所有云端项目。请保管好令牌和配置文件，不要分享安装后的目录。停止同步不会删除已经上传的数据。

升级前关闭看板服务并备份私有数据，重新解压新版安装包，安装到原位置。安装程序保留已有项目、数据和浏览器资料。
'@

$OutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
if ([IO.Path]::GetExtension($OutputPath) -ne '.zip') { throw '输出文件需要使用 .zip 扩展名。' }
$folder = [IO.Path]::GetDirectoryName($OutputPath)
$null = [IO.Directory]::CreateDirectory($folder)
$temp = Join-Path $folder ([IO.Path]::GetRandomFileName())
$files = Get-ReleaseBoardFiles
try {
    $zip = [IO.Compression.ZipFile]::Open($temp, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($name in $files) {
            $path = Join-Path $root $name
            $item = Get-Item -LiteralPath $path
            if (($item.Attributes -bor $item.Directory.Attributes) -band [IO.FileAttributes]::ReparsePoint) {
                throw "不能打包重定向的文件或目录 $name"
            }
            $null = [IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $path, $name)
        }
        $writer = [IO.StreamWriter]::new($zip.CreateEntry($guideName).Open(), [Text.UTF8Encoding]::new($false))
        try { $writer.WriteLine($guide) } finally { $writer.Dispose() }
    } finally { $zip.Dispose() }

    # Reopen the archive and verify what will actually be shipped before replacing a previous build.
    $zip = [IO.Compression.ZipFile]::OpenRead($temp)
    try {
        $private = '(^|/)(config\.json|state\.json|data|cloud-data|edge-profile|__pycache__|\.env(\..*)?|[^/]*\.(lock|env|pyc))(/|$)'
        $names = @($zip.Entries | ForEach-Object { $_.FullName.Replace('\','/') })
        if (($names -match $private) -or (Compare-Object ($files + $guideName) $names -CaseSensitive)) {
            throw '压缩包文件清单不符合要求，已取消发布。'
        }
    } finally { $zip.Dispose() }
    if ([IO.File]::Exists($OutputPath)) {
        [IO.File]::Replace($temp, $OutputPath, [System.Management.Automation.Language.NullString]::Value)
    } else {
        [IO.File]::Move($temp, $OutputPath)
    }
    Write-Output $OutputPath
} finally {
    if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
}
