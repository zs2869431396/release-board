# Release Board · 发布看板 v3.0.1

**把需求、AI 会话、Git 分支和待发布的改动放在一起。** Release Board 是一款本地运行的桌面伴侣，也提供通用的 stdio MCP 服务。你可以在编辑器里交接一项工作，回到看板查看它在哪条分支、是否已进测试，还有什么需要在上线前确认。

适合同时维护多个仓库、分支和工作树的个人开发者。界面为中文，首次打开使用浅色主题，可切换深浅色并记住选择。Windows 桌面版使用 Electron，后端使用 Python 标准库，界面使用原生 HTML、CSS 和 JavaScript。

## 快速开始

### Windows 图形安装（推荐）

1. 双击 **`Release-Board-Setup.exe`**，按中文向导为当前用户安装。使用默认位置或选择专用空目录。安装包内置 Electron 43.2.0 和官方 Python 3.12.10（Windows x64），无需系统 Python。
2. 保持勾选 **立即打开 Release Board** 并点 **完成**。以后可从桌面或开始菜单打开。
3. 使用自托管服务器时，确认服务器地址，点 **通过网页登录（推荐）**。确认浏览器中显示的是你的设备，且两端核对码一致，点 **允许此设备登录**。也可展开 **或直接输入账号密码登录**。仅在本机使用时，直接点 **选择本地项目文件夹…**。只有扫描本地仓库时才需要 Git。

点击关闭按钮后，窗口会隐藏到系统托盘，后台同步继续运行。单击托盘图标或再次启动应用可恢复窗口。要彻底退出，请右键托盘图标并选择 **退出**。升级或卸载前请先备份数据、退出看板及相关 AI 客户端。可从 Windows「设置 → 应用」卸载。

桌面版默认把 `config.json`、`data\` 和 `window-state.json` 保存在 `%APPDATA%\Release Board`，常规卸载会保留这些数据。升级自 1.1.0 时请勿将新版装进旧版目录。首次启动若新目录中没有配置，应用会从 `%LOCALAPPDATA%\Release-Board` 复制已有配置和项目数据，保留原件及目标目录已有文件。自定义旧版目录需手动迁移。迁移后请重新复制 AI 接入指令，更新 MCP 路径。

### Windows ZIP 安装（可选）

完整解压 `Release-Board-Windows.zip`，双击 `install.cmd`。按回车可安装到 `%USERPROFILE%\Release-Board`。安装程序会检查 Python 3.12 或更高版本，缺少时可选择通过 winget 安装。扫描本地仓库还需 Git。安装后可从桌面或开始菜单打开看板，安装窗口会列出本机的 MCP 命令。

升级前请关闭看板服务并备份数据，再将新版安装到原位置。已有项目、`data/` 和 `edge-profile/` 会保留。未填写的同步设置保持原值。安装和启动时会优先查找安装目录的 `runtime\python`，ZIP 包不含解释器。

传入参数时安装程序不再提问。`-InstallDir` 指定目录，`-DeviceName` 设置设备名，`-AutoImport` 用已有登录状态导入本机缺少的项目。`-NoShortcut` 跳过快捷方式，`-NoLaunch` 跳过启动，`-Force` 允许在其他目录替换同名程序文件。新安装请在看板中登录，安装脚本不再接收服务器和凭据参数。

### 从源码启动

准备 Python 3.12 或更高版本和 Git，将两者加入 PATH。将仓库地址替换为当前页面的克隆地址，选择一个自己有写入权限的目录。

```powershell
git clone <repository-url> Release-Board
cd Release-Board
.\launch.ps1
```

Windows 上，启动脚本会查找 Python，启动或复用本机服务，并通过 Edge、Chrome 或默认浏览器打开看板。也可以运行 `.\install_shortcut.ps1`，以后从桌面的 **Release Board** 快捷方式打开。

在 macOS、Linux 或 Windows 终端中，可直接运行 `python server.py`，然后打开 [本机看板](http://127.0.0.1:18420/)。系统使用 `python3` 时，相应替换命令中的 `python`。在终端按 Ctrl+C 结束前台服务。

### 指定本机数据目录与端口

直接启动 Python 服务时，可用 `RELEASE_BOARD_DATA_DIR` 指定可写的私有目录，用于保存 `config.json`、`data/` 和锁文件。首次写入时自动创建目录。未设置或留空时沿用脚本所在目录。静态资源、脚本和内置解释器始终从安装位置加载。更改目录不会自动迁移已有数据。

Electron 也优先使用 `RELEASE_BOARD_DATA_DIR`，指定后跳过旧版迁移。未指定时，源码模式使用仓库根目录，安装版使用上述用户数据目录。桌面版会启动并管理自己的回环服务。若配置端口被占用，本次启动改用空闲端口，保留原配置。

`board_cli.py` 和 `mcp_server.py` 也读取该环境变量。显式传入 `--data-dir "<数据目录>"` 时优先使用命令行参数。看板复制的 AI 接入指令会自动带上独立的数据目录，手动配置时需将 `"--data-dir"` 和目录绝对路径作为两个参数追加到脚本路径之后。

`RELEASE_BOARD_PORT` 可在启动 `server.py` 时临时覆盖配置端口，取值为 1 到 65535 的整数。服务仍只监听 `127.0.0.1`，绑定成功后向标准输出写入一行含 `ready`、`host`、`port` 的 JSON。端口覆盖不会写回配置。

### 添加第一个项目

1. 点 **选择本地项目文件夹…** 或项目列表旁的 **＋**。已安装 T3 Code 时可直接点选发现的项目，自动填写目录和分支。支持原生文件夹选择的桌面窗口会在选定后自动探测，也可在添加项目时点 **浏览文件夹…**。浏览器中请粘贴可信的本地 Git 工作区路径，点 **自动探测**。可以使用包含空格的路径和仓库子目录。
2. 确认项目名称、测试分支、主分支和 Git 提交署名。使用单一主干时，两个分支可以相同。想跟踪测试与正式版本的差异时，选两个不同的分支。
3. 保存后，首个项目自动成为默认项目。点 **记一条需求**，写下验收条件，在详情中关联分支或会话。

首次打开无需准备配置文件。也可以在 Release Board 目录通过命令行完成注册和首次同步。下面的命令使用示例项目 ID，请替换仓库路径。

```powershell
python board_cli.py project-add "C:\path\to\your-repo" --id demo-app
python board_cli.py projects
python board_cli.py --project demo-app sync --no-fetch --no-azure
python board_cli.py --project demo-app req-add "按标签搜索" --branch feat/search --status doing
python board_cli.py --project demo-app req-list
```

`--project` 指定项目，`--cwd` 可通过仓库、子目录或关联工作树匹配项目。省略两者时使用默认项目。用 `python board_cli.py --help` 查看命令，在子命令后添加 `--json` 可取得结构化结果。

## 从需求到发布

| 想了解什么 | 在哪里看 |
| --- | --- |
| 各阶段有多少需求 | 一屏总览顶部按未开工、开发中、已给测试、已上线分别计数。点击任一卡片即可查看该阶段的需求清单。 |
| 上一次开发到哪里了 | 需求详情保留验收点、当前分支和历史参与会话，可复制开工指令交给下一个智能体。 |
| 哪些分支还没进测试 | 按提交署名区分自己和同事的分支。同一提交的本地、远端别名合并显示，可手动标注、暂缓或归档。 |
| 这次准备上线什么 | 纯 Git 项目比较 `mainBranch..qaBranch`。能识别的合并请求按 PR 聚合，其他提交逐条展示。备注以 `⚠`、`注意` 或 `上线前` 开头时会突出显示。 |
| 哪些需求需要跟进 | 看板会提示长期未更新的需求和可能的状态变化。同步不会自动将需求标为已上线。可复制发布摘要、需求清单或近七天周报。 |

Git 关系、移植说明和提交标题用于推断分支进度。改写历史、浅克隆或重复的提交标题可能影响判断。纯 Git 模式的主分支只是发布基准，实际部署结果请另行核实。已手动修改的字段会锁定，CLI 和 MCP 默认尊重这些锁。只有明确同意覆盖时才使用 `--force` 或 `force: true`。

## 自动显示 T3 Code 会话

桌面服务每 2.5 秒检查 T3 Code 数据库和 WAL 文件的修改时间及大小，变化后只读扫描已绑定项目的近期会话，无需配置 MCP 或让智能体主动上报。相同目录、关联工作树及 `origin` 相同的本机仓库副本会合并展示。每次最多合并 25 条，已结束的委派子任务会被过滤。默认读取 `~/.t3/userdata/statev2.sqlite`，可用 `T3_USERDATA_DIR` 指定数据目录。未安装 T3 Code 或数据库暂时不可读时，Git 刷新仍可用。

总览显示会话标题、状态、分支、设备、智能体和更新时间。开启云同步的项目会同步这些元数据及会话 ID，不上传对话正文、本地路径或提供方账号标识。请避免在标题和分支名中写入敏感信息。

## 接入 AI 工具（可选）

在本机看板打开 **云同步 → 一键接入本机 AI**，选择已安装的 T3 Code、Codex 或 Claude Code，点击 **一键接入**。看板会用本机解释器、MCP 脚本及当前数据目录注册用户级 `release-board`。已有配置先备份为同目录下的 `.bak` 文件，再原子替换。解析失败时会停止写入。备份可能含有其他服务的凭据，请妥善保管。**已接入** 表示配置匹配，客户端可能需要重启才会加载工具。

如需手动配置，可以点击 **复制 AI 接入指令**，粘贴到 AI 客户端，让它配置并验证 `release-board`。指令会带上本机解释器和脚本的绝对路径，不含账号凭据。无需开启云同步。下面的手动示例适用于自行配置的客户端。

客户端直接启动 `mcp_server.py`，无需先运行网页服务。请将下面的脚本路径替换为本机的**绝对路径**。若客户端找不到 `python`，请将其替换为 Python 解释器的完整路径。在 Windows 上使用控制台解释器，以便通过标准输入输出通信。

### T3 Code

如果曾用 v3.0.0 的一键接入功能写入平铺配置，请重新点击一次 **一键接入**。看板会将启动命令和参数写入 T3 Code 的 `transport`，并保留已有的 `transport.env` 环境变量。

可请 T3 Code 的智能体使用 `t3_mcp_server_update` 注册本地 stdio 服务。以下是工具参数，服务名为 `release-board`。

```json
{
  "name": "release-board",
  "server": {
    "command": "python",
    "args": ["C:/path/to/Release-Board/mcp_server.py"],
    "enabled": true
  }
}
```

### Codex CLI

在用户级 `~/.codex/config.toml` 中加入下列配置。详见 [Codex MCP 指南](https://developers.openai.com/codex/mcp/)。

```toml
[mcp_servers.release-board]
command = "python"
args = ["C:/path/to/Release-Board/mcp_server.py"]
```

### Claude Code

按 [Claude Code MCP 指南](https://code.claude.com/docs/en/mcp) 注册用户级服务。

```powershell
claude mcp add --transport stdio --scope user release-board -- python "C:/path/to/Release-Board/mcp_server.py"
```

### Cursor

将以下条目合并到用户级 `~/.cursor/mcp.json`。详见 [Cursor MCP 配置](https://cursor.com/docs/context/mcp)。

```json
{
  "mcpServers": {
    "release-board": {
      "command": "python",
      "args": ["C:/path/to/Release-Board/mcp_server.py"]
    }
  }
}
```

### 交接示例

重新连接 MCP 后，可以对智能体说“用 `board_context` 读取当前仓库的未完成需求，列出关联分支，先不要修改任何内容”。多项目时，传入 `repoPath` 或 `project`，避免误用默认项目。跨仓库使用前请先注册对应仓库。

| MCP 工具 | 用途 |
| --- | --- |
| `board_context` | 查看进行中的需求、分支、待发布条目、提醒与近期会话 |
| `board_req_upsert` | 按标题创建需求，或凭需求 ID 更新进度和交接信息 |
| `board_branch_upsert` | 记录分支摘要、状态和备注 |
| `board_sessions_sync` | 合并客户端主动提供的会话元数据，本地保留 40 条，跨设备列表最多 60 条 |
| `board_sync` | 刷新 Git 和可选的 Azure 数据，并更新已配置的 Markdown 文件 |

## 配置与工作原理

[config.example.json](config.example.json) 展示了一个纯 Git 项目和一个可选的 Azure 项目。推荐先通过界面注册仓库，然后参考示例修改本地 `config.json`。不要用示例覆盖现有配置。项目 ID 使用小写英文字母、数字和短横线，保持稳定即可在换机后继续使用原有历史。

- `port` 默认为 `18420`，改动后重启服务。`staleDays` 默认为 `7`，用于提醒处于开发或测试阶段的需求。
- `ownerAuthors` 按 Git 提交的作者名匹配，支持多个署名。`alwaysMineBranches` 可指定自己的分支，`cutoffDate` 可用 `YYYY-MM-DD` 忽略较早的分支。若需合并临时分支的重复记录，可将 `temporaryBranchPrefixes` 设为前缀数组，例如 `["scratch/"]`。
- `azure` 设为 `null` 即可只使用 Git。启用 Azure 时需要已登录且有读取权限的 Azure CLI。配置测试机、正式机及预览资源组，使用 VM 的 `sourceSha` 标签核对版本。预览机名称由 `previewPrefix` 加槽位名组成。查询失败时看板会提示缓存状态。
- `obsidianMemoPath` 和 `obsidianRequirementsPath` 可分别指定发布备忘录和需求文档。保存时会重写这些 Markdown 文件，请选择单独的私有输出路径。默认均关闭。

`server.py` 只监听 IPv4 回环地址并校验请求来源。浏览器、`board_cli.py` 和 `mcp_server.py` 通过 `state_store.py` 共享同一份配置和项目快照。每个项目使用独立的目录、文件锁和原子替换写入。`scanner.py` 调用本地 Git 和可选的 Azure CLI。浏览器通过 SSE 接收本机或云端更新，每 15 秒检查一次数据版本。打开对话框或编辑文本时会暂缓重绘，保留正在输入的内容。

## 可选的自托管同步

默认每台服务器只有一个所有者账号，也可接入已有主站。**同一服务器的所有获准账号共享全部项目**，设备管理按账号隔离。仅在本机使用无需注册。云端服务仅依赖 Python 3.12 标准库，无需 Git 或项目仓库。

### 启动服务器与首次建号（默认独立模式）

- 在受信任的网络中运行 `python sync_server.py`。默认 `HOST=127.0.0.1`、`PORT=18421`、`DATA_DIR=./cloud-data`。也可以在仓库根目录运行 `docker compose -f deploy/docker-compose.example.yml up -d --build`。示例只发布到宿主机回环地址，容器根目录只读，数据写入命名卷。
- **请先建号，再开放外部访问。** 首次打开网页，填写账号名、密码并确认密码，点 **创建并登录**。首个成功提交者成为所有者，之后关闭注册。账号名为 2–40 个英文字母、数字、点、短横线或下划线，登录时不区分大小写。密码为 6–128 个字符，建议使用独立的长随机密码。
- 无人值守启动时，可通过部署环境同时注入 `ADMIN_USERNAME` 与 `ADMIN_PASSWORD`。仅在没有账号时初始化，建号后可以撤去这两个变量。重新设置环境变量不会覆盖已有账号。请勿将凭据写入源码、镜像或命令历史。
- 服务端将密码的加盐 PBKDF2-HMAC-SHA256 摘要、签名密钥、浏览器会话和设备会话摘要写入 `DATA_DIR/auth.json`。将整个数据目录放在私有持久存储上并加密备份。不要单独删除认证文件，否则重启后服务将重新开放首次建号。
- 跨设备访问使用 HTTPS 反向代理，保留原始 `Host`，由代理覆盖 `X-Forwarded-Proto` 为 `https`，设置 `COOKIE_SECURE=1`，限制只有可信代理能直接连接应用。`GET /healthz` 可检查服务。每个来源地址在 5 分钟内失败 10 次后会限流，代理还可按客户端地址限流。
- 从旧版升级前先备份，并在私有网络完成建号。仅在旧客户端迁移期可显式设置 `SYNC_TOKEN`（至少 16 个字符）以兼容旧 Bearer 请求。它不用于网页登录或 Cookie 签名，改密不会撤销它。各设备完成账号登录后应移除此变量并重启。

### 可选的主站账号接入

在服务环境或 [Compose 示例](deploy/docker-compose.example.yml) 中设置以下变量，重启同步服务。接入后由主站验证账号、管理密码，独立账号、首次建号、`ADMIN_*` 和旧版 `SYNC_TOKEN` 不参与认证。建议切换认证来源前备份数据并移除不再使用的设备。

| 环境变量 | 说明 |
| --- | --- |
| `EXTERNAL_AUTH_BASE_URL` | 留空使用独立模式。填写可信主站 API 的 HTTP(S) 基地址，如 `https://portal.example.com`，不含账号、密码、查询参数或片段。仅在可信内网使用 HTTP。 |
| `EXTERNAL_AUTH_COOKIE` | 指定唯一转发的会话 Cookie 名，默认 `session`。 |
| `EXTERNAL_AUTH_LOGIN_URL` | 选填用户可访问的 HTTP(S) 登录页，如 `https://portal.example.com/login`。配置后网页会显示 **前往主站登录**。 |
| `EXTERNAL_AUTH_ALLOWED_ROLES` | 允许的角色，以逗号分隔，不区分大小写，如 `admin,owner`。**留空允许所有有效的主站账号访问整个看板**。 |

主站需在基地址下提供以下端点。请求超时为 5 秒，服务不会跟随重定向，也不直接访问主站数据库。

- `GET /api/auth/me` 只接收指定的会话 Cookie。成功返回 HTTP 200 和 `{"user":{"username":"…","display_name":"…","role":"admin","status":"active"}}`，未登录时返回 `{"user":null}`。账号名不能为空，`status` 可省略，存在时必须为 `active`。显示名可省略，配置角色限制时需要 `role`。
- `POST /api/auth/login` 接收 JSON 字段 `username` 和 `password`，成功时返回相同用户结构及 `Set-Cookie`。网页只转发指定名称的 Cookie。若要跨站点复用会话，主站须为看板和主站设置共同适用的 Cookie，例如仅在所有子域均受信任时为 `portal.example.com` 和 `board.example.com` 设置 `Domain=example.com; Path=/; Secure; HttpOnly; SameSite=Lax`。看板服务能接触该会话和直接登录时提交的密码，请使用受信任的服务与 HTTPS。
- `POST /api/auth/logout` 接收该 Cookie，注销会话并返回相同名称、域和路径的清除指令。网页退出也会退出主站。桌面直接输入密码登录后，服务会尝试注销临时主站会话。通过浏览器授权时，原网页会话保留。
- 每次浏览器请求都向主站验证会话。桌面授权后使用独立的 90 天设备会话，无需保存主站密码或 Cookie。主站退出、停用账号或变更用户角色不会自动撤回已签发的设备会话，停用前请在 **账号与安全** 移除该账号的设备。

### 连接多台电脑与手机

1. 桌面欢迎页点 **通过网页登录（推荐）**。默认浏览器打开授权页，已登录的用户只需核对设备名称与两端核对码，点 **允许此设备登录**。只批准自己刚发起且核对码一致的请求。未登录时可先登录或在独立模式下首次建号。授权请求有效期为 5 分钟，只能领取一次。
2. 授权成功后桌面端自动导入本机缺少的云端项目，已注册项目和保留的本地快照不会被覆盖。也可展开 **或直接输入账号密码登录** 并点 **登录并同步**。服务器地址可直接填写主机名，默认使用 HTTPS。开发测试可显式使用 `http://localhost:18421` 或 `http://127.0.0.1:18421`。
3. 已有本地项目时，点侧栏 **云同步** 或标题栏的状态按钮登录。在 **账号与同步** 中填写设备名称，逐个开启要共享的项目，点 **保存设置** 和 **立即同步**。登录后添加本机项目默认勾选云同步，可在保存前关闭。已有项目的选择保持不变。也可以展开 **从云端导入项目** 单独导入。导入的项目不含本地仓库，代码需另行克隆。
4. 网页空看板上点 **＋ 新建项目**，输入名称即可创建项目。侧栏 **账号与安全** 可移除设备，手机端先打开右上角菜单。独立模式可在此修改密码，改密后其他会话失效。独立浏览器会话有效期为 30 天，主站会话由主站管理，桌面设备会话为 90 天。移除设备或退出登录会停止该设备同步，本机项目仍然保留。离线退出时仍会清除本机登录状态，可从其他设备移除旧会话。切换服务器后需重新选择要上传的项目。

换机后，看板会尝试将导入的项目与本机 T3 Code 工作区配对。优先使用仓库指纹。没有指纹的旧项目按名称匹配，忽略大小写、连字符、下划线和空格，先找完全匹配，再找唯一的前缀匹配。候选不唯一时会保留未绑定状态。需要手动绑定时，打开已导入的项目，点 **绑定本机文件夹** 并选择对应的 Git 仓库。桌面端会自动探测分支、保留原项目和需求并立即刷新。可点标题旁的编辑按钮修改本机项目设置。本机浏览器中可以直接粘贴路径，云端网页不提供本地绑定。

服务端在私有 `auth.json` 中保存短期授权请求和轮询凭据的摘要。批准后，待领取的设备凭据会暂时以明文保存在请求中，领取时立即删除，超时未领取的请求和对应会话在下次访问时清理。桌面端只在内存中保留待确认请求，取消、关闭登录对话框或退出应用后停止领取。不要分享授权链接、核对码或认证文件。

### 配置和命令行

桌面端将服务器地址、账号名、设备标识、设备名和设备会话保存在本机私有配置中，不保存密码。每台设备使用独立的 `deviceId`，默认使用主机名作为 `deviceName`。`timeoutSeconds` 默认为 10。桌面端在本地编辑、导入会话和刷新后后台同步，MCP 每次写入后会立即尝试同步，网络超时最长 5 秒。后台监听 Git 引用和项目快照，Git 变化只触发本地扫描，不拉取远端或查询 Azure。即使窗口已隐藏到托盘，监听和同步仍会运行。断网时可继续本机工作，重新连接后会核对并合并变更。

登录后，桌面端会接收云端新增项目和已开启同步的项目变化。手动导入模式会保留登录时尚未选择的云端项目，之后新建的项目仍可自动导入。保留了同名 ID 快照的项目不会被覆盖。反向代理应关闭 `/api/events` 的响应缓冲，读取超时应超过 25 秒的保活间隔。桌面端每 20 秒核对远端版本，以便在事件流不可用或丢失通知时恢复同步。在线设备包括已连接事件流的设备，以及断开或发送心跳后 45 秒内的设备。

```powershell
python board_cli.py sync-remote-projects
python board_cli.py sync-cloud --project demo-app
python board_cli.py sync-cloud --all
python board_cli.py sessions-sync --project demo-app --file sessions.json --device-name laptop --environment-id dev
```

桌面服务提供同源 JSON 接口。

- `GET /api/sync/server-status?serverUrl=...` 无凭据探测首次建号状态、主站接入状态和登录链接。`POST /api/sync/setup` 和 `POST /api/sync/login` 接受 `serverUrl`、`username`、`password` 和可选的 `deviceName`。登录时 `importAll` 默认开启。登录响应仅包含公开配置和同步结果。
- `POST /api/sync/browser-login/start` 接受 `serverUrl` 和可选的 `deviceName`、`importAll`，返回授权链接和核对码。用 `loginId` 调用 `POST /api/sync/browser-login/poll` 获取结果，调用 `POST /api/sync/browser-login/cancel` 取消等待。每个来源地址在 5 分钟内最多发起 20 个授权请求。
- `POST /api/sync/logout` 退出登录。`POST /api/sync/password` 接受 `currentPassword` 与 `newPassword`。`GET /api/sync/devices` 列出设备，向 `POST /api/sync/devices/revoke` 提交 `id` 可移除对应会话。
- `GET /api/sync/config` 返回脱敏设置和各项目状态。`POST /api/sync/config` 可提交 `{"projects":{"demo-app":true}}`。`POST /api/sync/now` 接受 `{"project":"demo-app"}` 或 `{"all":true}`。使用 `GET /api/sync/remote-projects` 查找项目，再向 `POST /api/sync/import` 提交 `{"projectId":"demo-app"}`。
- `GET /api/events` 发送 `ready` 和 `update` 事件。云端支持设备令牌和网页登录会话。设备可用 `POST /api/sync/heartbeat` 更新在线状态。本机 `/api/state` 和 `/api/sync/config` 返回 `onlineDevices` 和 `realtime`。
- `GET /api/projects/discover` 返回本机 T3 Code 项目。`GET /api/mcp-info` 返回本机 MCP 启动路径、命令和接入指令。`GET /api/ai/clients` 返回检测结果。`POST /api/ai/connect` 接受 `{"clients":["t3","codex","claude"]}`，省略列表时接入所有已安装的客户端。
- `GET /api/app/update-check` 检查新版。安装版通过受限的桌面桥调用 `POST /api/app/update-install`。浏览器不能直接启动安装程序。

### 客户端更新

桌面端优先检查已登录服务器的 `GET /api/client/latest`。未登录或服务器没有发行包时检查公开的 GitHub Releases，结果缓存 15 分钟。检测到新版本时，点击侧栏的更新提示即可下载并校验。Windows 安装版在 SHA-256 校验通过后退出，后台运行静默升级并重新打开应用。没有可核验的摘要时停止安装。请只连接可信的同步服务器，摘要校验依赖发布源提供的正确摘要。

自托管发布时，将安装程序放到 `DATA_DIR/releases/`，完成上传后再原子替换同目录的 `latest.json`。清单包含 `version`（语义化版本号）、`file`（同目录文件名）、`sha256`（64 位十六进制）和可选的 `notes`。下载端点为 `GET /api/client/download`。两个端点都要求设备令牌或网页登录会话，不接受客户端指定的下载路径。公开 GitHub 发行包使用 Release 的 Windows EXE 资产及其 SHA-256 摘要。

### 数据范围与合并规则

- 同步内容包括项目名称、仓库指纹、基准分支、需求及其会话历史、分支标注、近期会话和各设备的轻量快照。快照包括分支名、提交摘要、版本标识、待发布项和环境状态。仓库路径、文档路径、云资源配置、完整提交列表和源码留在设备上。未推送分支仅共享摘要，仍需自行备份代码。
- `repoFingerprint` 是去掉凭据、协议、默认端口和 `.git` 后的标准化 Git origin 主机与仓库路径的 SHA-256 摘要。无可识别的网络 origin 时为空。原始地址不会作为仓库信息上传。知道候选仓库地址的人可以比对摘要。
- 需求按编号、分支按规范化名称合并。不同字段分别比较更新时间，手动锁定字段受保护。请保持各设备时钟准确。同一编号代表同一需求，切换设备新建需求前请先同步，以免离线独立建单分配相同编号。删除记录会阻止旧副本重新出现。
- 关闭项目同步会停止该项目后续同步，已经上传的记录仍保留在服务器。本机设备凭据和两端快照以明文保存在磁盘上。同步前请检查内容，自动脱敏无法识别所有敏感信息。

## 隐私与换机

**公开源码时只提交经过检查的源文件。** `.gitignore` 排除了 `config.json`、`defaults.json`、`cloud-data/`、`data/`、`edge-profile/`、旧版根目录 `state.json`、缓存、锁和临时文件。忽略规则无法清除已经提交的历史，也不会加密磁盘内容。发布前请检查 `git status --short` 和 `git diff --cached`，避免直接分享整个工作目录。

- 项目路径、分支、作者、提交标题、需求内容和会话标识都可能包含私密信息。请勿把密码、设备凭据或签名链接写入看板内容。
- 刷新默认可以执行 `git fetch --all --prune`，并查询已启用的 Azure 服务。只读本地 Git 引用时，使用 `sync --no-fetch --no-azure`，或向 `board_sync` 传入 `{"fetch":false,"includeAzure":false}`。
- 仅授权可信的本机程序和 MCP 客户端。工具结果会提供给调用方，可能进入其模型上下文。分享剪贴板内容、报告或截图前先检查隐私信息。

**换机时迁移私有数据**

1. 如有云端账号，先退出登录。停止写入，关闭看板服务及相关 MCP 客户端。将 `config.json` 与 `data/<项目ID>/state.json` 一起备份到个人加密存储。另行备份尚未推送的代码和本地分支。
2. 在新电脑重新克隆 Release Board 和各项目仓库。将配置和项目快照按原来的相对位置恢复，保留项目 ID，修正 `repoPath`、Markdown 输出路径和 MCP 启动路径。重新登录前清空复制过来的 `sync.deviceId`，让新电脑生成独立标识。
3. 运行 `python board_cli.py projects` 和 `python board_cli.py --project demo-app req-list` 核对数据，再刷新分支。浏览器资料、锁文件及 Python 缓存无需迁移。

移除项目只会取消注册，已有记录会保留。若要重新接入原有快照，请在私有配置中恢复相同 ID 的项目条目。使用新 ID 可以建立独立的空白看板。

若旧版本曾将多条提交归为一个发布项，刷新后看板会按 PR 和提交重新分组。主提交相同的新条目会沿用原备注及其手动锁定状态，已有备注优先。新分组的上线内容需要重新核对。

## 开发与验证

在仓库根目录运行以下命令。单元与集成测试使用临时 Git 仓库，浏览器冒烟测试另需安装 Microsoft Edge。

```powershell
python -m unittest discover -s tests -t . -v
python -m tests.edge_smoke --screenshots dist/screenshots
python -m tests.edge_sync --screenshots dist/verify-screenshots
python -m tests.edge_desktop --screenshots dist/verify-v2-ui
python -m tests.edge_v3 --screenshots dist/verify-v3-ui
```

浏览器测试会创建独立的临时用户目录，检查首次添加项目、会话交接、跨项目编辑、同步设置、云端登录和移动端布局。同步冒烟测试使用两个独立的 Edge 用户目录和本机模拟主站，验证网页授权、拒绝、取消、角色限制和桌面自动导入。省略 `--screenshots` 即可跳过截图保存。

本机页面加 `?desktopPreview=1` 可预览桌面标题栏。真实桌面窗口通过 `window.releaseBoardDesktop` 提供 `isElectron`、`minimize()`、`toggleMaximize()`、`close()`、`isMaximized()`、`onMaximizedChanged(callback)`、`pickDirectory(defaultPath)`、`openExternal(url)`、`installUpdate()` 和 `getInfo()`。最大化回调接收布尔值，文件夹选择返回路径，取消时返回空值。外部链接仅允许 HTTP 和 HTTPS。`edge_desktop` 在 Edge 中模拟窗口控件和文件夹选择，验证状态筛选和两种主题下的窗口布局。

### 构建 Windows 安装包

准备 Node.js、npm 和 Git。在 Windows 仓库根目录运行下列命令。构建脚本按 `desktop/package-lock.json` 安装缺少的依赖，使用 electron-builder 和 NSIS 生成 `dist/Release-Board-Setup.exe`。脚本会校验 [Python 官方嵌入包](https://www.python.org/downloads/release/python-31210/) 的 SHA-256，缓存到 `dist/.cache/`，并在打包前后核对后端和运行环境清单。开发时可在 `desktop/` 运行 `npm.cmd ci` 和 `npm.cmd start`。

```powershell
node --test tests/desktop_settings.test.js
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_electron.ps1
python -m tests.electron_smoke
```

公开构建默认不携带服务器地址。个人构建可在仓库根目录创建 Git 忽略的 `defaults.json`，内容仅为 `{"defaultServerUrl":"https://board.example.com"}`，在上述构建命令末尾添加 `-IncludeDefaults`。源码模式也会读取该文件。预填后仍可点 **切换** 编辑地址。请勿在文件中写入账号或凭据，也不要公开含有私有地址的安装包。

在没有安装或运行 Electron 版 Release Board 的测试账户中运行 `tests.electron_smoke`。测试静默安装到临时目录，应用子进程的 PATH 仅包含 Windows 系统目录。测试会占用配置端口、导入本机同步项目、执行 MCP 命令、从已安装的 Electron 窗口截图，最后静默卸载并核对快捷方式和注册信息。截图与尺寸诊断默认写入 `dist/verify-v2-electron/`，可用 `--screenshots` 指定输出目录。

仅在隔离的自动化测试中使用 `RELEASE_BOARD_ALLOW_MULTI=1` 和 `RELEASE_BOARD_CLOSE_QUITS=1`。前者允许多实例，后者使关闭按钮退出应用。设置 `RELEASE_BOARD_CAPTURE_PNG` 后，应用加载页面、保存截图和同名 `.json` 诊断并退出。配合 `RELEASE_BOARD_WINDOW_SIZE=860x560` 可固定窗口尺寸和 1 倍截图缩放。请使用独立的数据目录和示例项目，避免截取私人内容。

旧版浏览器安装包仍由 `scripts/build_setup_exe.ps1` 构建，使用 `python -m tests.setup_smoke --test-launcher` 验证。旧脚本会覆盖同名的安装包，仅在需要旧版时运行。

如需 ZIP 包，运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_package.ps1` 生成 `dist/Release-Board-Windows.zip`，可用 `-OutputPath` 指定其他 ZIP 路径。脚本只打包列出的程序文件和安装说明，并复查压缩包清单。

[MIT License](LICENSE) · Copyright 2026 Release Board contributors
