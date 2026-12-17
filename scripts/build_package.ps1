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
2. 给每台电脑起不同的名称。只在本机使用时跳过云同步，打开看板后选择「添加项目」。登录后添加项目时默认勾选云同步，可在保存前关闭。
3. 首次使用独立服务器时，在受信任的网络中打开网页创建账号。接入主站的服务器可直接使用主站账号。部署方法见 `README.md` 的「可选的自托管同步」。
4. 在欢迎页确认服务器地址，点「通过网页登录（推荐）」。核对两端的号码后，点「允许此设备登录」。也可展开「或直接输入账号密码登录」。已有本地项目时，点「云同步」登录，选择要共享的项目，保存后点「立即同步」。
5. 其他电脑用同一账号登录，可在「账号与同步」中导入云端项目。代码仓库需另行克隆。
6. 手机浏览器可通过同一 HTTPS 地址登录。共用设备请在离开前退出登录。

请保管好账号和本机配置文件，不要分享安装后的目录。停止同步不会删除已经上传的数据。

升级前关闭看板服务并备份私有数据，重新解压新版安装包，安装到原位置。安装程序保留已有项目、数据和浏览器资料。
'@

$OutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
if ([IO.Path]::GetExtension($OutputPath) -ne '.zip') { throw '输出文件需要使用 .zip 扩展名。' }
$folder = [IO.Path]::GetDirectoryName($OutputPath)
$null = [IO.Directory]::CreateDirectory($folder)
$temp = Join-Path $folder ([IO.Path]::GetRandomFileName())
$files = Get-ReleaseBoardFiles
foreach ($module in 'ai_connect.py', 'updater.py') {
    if ($module -notin $files) { throw "Missing client module in the ZIP manifest: $module" }
}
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
