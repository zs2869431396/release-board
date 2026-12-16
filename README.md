# Release Board · 发布看板

**把需求、AI 会话、Git 分支和待发布的改动放在一起。** Release Board 是一款本地运行的桌面伴侣，也提供通用的 stdio MCP 服务。你可以在编辑器里交接一项工作，回到看板查看它在哪条分支、是否已进测试，还有什么需要在上线前确认。

适合同时维护多个仓库、分支和工作树的个人开发者。界面为中文，支持深浅色主题。应用和测试均使用 Python 标准库及原生 HTML、CSS、JavaScript，无需安装 Python 依赖或构建前端。

## 快速开始

准备 Python 3.12 和 Git，将两者加入 PATH。将仓库地址替换为当前页面的克隆地址，选择一个自己有写入权限的目录。

```powershell
git clone <repository-url> Release-Board
cd Release-Board
.\launch.ps1
```

Windows 上，启动脚本会查找 Python，启动或复用本机服务，并通过 Edge、Chrome 或默认浏览器打开看板。也可以运行 `.\install_shortcut.ps1`，以后从桌面的 **Release Board** 快捷方式打开。

在 macOS、Linux 或 Windows 终端中，可直接运行 `python server.py`，然后打开 [本机看板](http://127.0.0.1:18420/)。系统使用 `python3` 时，相应替换命令中的 `python`。在终端按 Ctrl+C 结束前台服务。

### 添加第一个项目

1. 点 **添加项目**，粘贴一个可信的本地 Git 工作区路径，点 **自动探测**。可以使用包含空格的路径和仓库子目录。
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
| 上一次开发到哪里了 | 需求详情保留验收点、当前分支和历史参与会话，可复制开工指令交给下一个智能体。 |
| 哪些分支还没进测试 | 按提交署名区分自己和同事的分支。同一提交的本地、远端别名合并显示，可手动标注、暂缓或归档。 |
| 这次准备上线什么 | 纯 Git 项目比较 `mainBranch..qaBranch`。能识别的合并请求按 PR 聚合，其他提交逐条展示。备注以 `⚠`、`注意` 或 `上线前` 开头时会突出显示。 |
| 哪些需求需要跟进 | 看板会提示长期未更新的需求和可能的状态变化。同步不会自动将需求标为已上线。可复制发布摘要、需求清单或近七天周报。 |

Git 关系、移植说明和提交标题用于推断分支进度。改写历史、浅克隆或重复的提交标题可能影响判断。纯 Git 模式的主分支只是发布基准，实际部署结果请另行核实。已手动修改的字段会锁定，CLI 和 MCP 默认尊重这些锁。只有明确同意覆盖时才使用 `--force` 或 `force: true`。

## 接入 AI 工具

客户端直接启动 `mcp_server.py`，无需先运行网页服务。请将下面的脚本路径替换为本机的**绝对路径**。若客户端找不到 `python`，请将其替换为 Python 解释器的完整路径。在 Windows 上使用控制台解释器，以便通过标准输入输出通信。

### T3 Code

可请 T3 Code 的智能体使用 `t3_mcp_server_update` 注册本地 stdio 服务。以下是工具参数，服务名为 `release_board`。

```json
{
  "name": "release_board",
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
[mcp_servers.release_board]
command = "python"
args = ["C:/path/to/Release-Board/mcp_server.py"]
```

### Claude Code

按 [Claude Code MCP 指南](https://code.claude.com/docs/en/mcp) 注册用户级服务。

```powershell
claude mcp add --transport stdio --scope user release_board -- python "C:/path/to/Release-Board/mcp_server.py"
```

### Cursor

将以下条目合并到用户级 `~/.cursor/mcp.json`。详见 [Cursor MCP 配置](https://cursor.com/docs/context/mcp)。

```json
{
  "mcpServers": {
    "release_board": {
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
| `board_sessions_sync` | 合并客户端主动提供的会话元数据，最近列表保留 40 条 |
| `board_sync` | 刷新 Git 和可选的 Azure 数据，并更新已配置的 Markdown 文件 |

## 配置与工作原理

[config.example.json](config.example.json) 展示了一个纯 Git 项目和一个可选的 Azure 项目。推荐先通过界面注册仓库，然后参考示例修改本地 `config.json`。不要用示例覆盖现有配置。项目 ID 使用小写英文字母、数字和短横线，保持稳定即可在换机后继续使用原有历史。

- `port` 默认为 `18420`，改动后重启服务。`staleDays` 默认为 `7`，用于提醒处于开发或测试阶段的需求。
- `ownerAuthors` 按 Git 提交的作者名匹配，支持多个署名。`alwaysMineBranches` 可指定自己的分支，`cutoffDate` 可用 `YYYY-MM-DD` 忽略较早的分支。若需合并临时分支的重复记录，可将 `temporaryBranchPrefixes` 设为前缀数组，例如 `["scratch/"]`。
- `azure` 设为 `null` 即可只使用 Git。启用 Azure 时需要已登录且有读取权限的 Azure CLI。配置测试机、正式机及预览资源组，使用 VM 的 `sourceSha` 标签核对版本。预览机名称由 `previewPrefix` 加槽位名组成。查询失败时看板会提示缓存状态。
- `obsidianMemoPath` 和 `obsidianRequirementsPath` 可分别指定发布备忘录和需求文档。保存时会重写这些 Markdown 文件，请选择单独的私有输出路径。默认均关闭。

`server.py` 只监听 IPv4 回环地址并校验请求来源。浏览器、`board_cli.py` 和 `mcp_server.py` 通过 `state_store.py` 共享同一份配置和项目快照。每个项目使用独立的目录、文件锁和原子替换写入。`scanner.py` 调用本地 Git 和可选的 Azure CLI。浏览器会定期检查数据版本，可按需启用自动同步。

## 隐私与换机

**公开源码时只提交经过检查的源文件。** `.gitignore` 排除了 `config.json`、`data/`、`edge-profile/`、旧版根目录 `state.json`、缓存、锁和临时文件。忽略规则无法清除已经提交的历史，也不会加密磁盘内容。发布前请检查 `git status --short` 和 `git diff --cached`，避免直接分享整个工作目录。

- 项目路径、分支、作者、提交标题、需求内容和会话标识都可能包含私密信息。请勿把密码、访问令牌或签名链接写入看板。配置文件中无需填写云凭据。
- 刷新默认可以执行 `git fetch --all --prune`，并查询已启用的 Azure 服务。只读本地 Git 引用时，使用 `sync --no-fetch --no-azure`，或向 `board_sync` 传入 `{"fetch":false,"includeAzure":false}`。
- 仅授权可信的本机程序和 MCP 客户端。工具结果会提供给调用方，可能进入其模型上下文。分享剪贴板内容、报告或截图前先检查隐私信息。

**换机时迁移私有数据**

1. 停止写入，关闭看板服务及相关 MCP 客户端。将 `config.json` 与 `data/<项目ID>/state.json` 一起备份到个人加密存储。另行备份尚未推送的代码和本地分支。
2. 在新电脑重新克隆 Release Board 和各项目仓库。将配置和项目快照按原来的相对位置恢复，保留项目 ID，修正 `repoPath`、Markdown 输出路径和 MCP 启动路径。
3. 运行 `python board_cli.py projects` 和 `python board_cli.py --project demo-app req-list` 核对数据，再刷新分支。浏览器资料、锁文件及 Python 缓存无需迁移。

移除项目只会取消注册，已有记录会保留。若要重新接入原有快照，请在私有配置中恢复相同 ID 的项目条目。使用新 ID 可以建立独立的空白看板。

若旧版本曾将多条提交归为一个发布项，刷新后看板会按 PR 和提交重新分组。主提交相同的新条目会沿用原备注及其手动锁定状态，已有备注优先。新分组的上线内容需要重新核对。

## 开发与验证

在仓库根目录运行以下命令。单元与集成测试使用临时 Git 仓库，浏览器冒烟测试另需安装 Microsoft Edge。

```powershell
python -m unittest discover -s tests -t . -v
python -m tests.edge_smoke --screenshots data/screenshots
```

浏览器测试会创建独立的临时用户目录，依次检查首次添加项目、演示看板、会话交接和跨项目编辑。省略 `--screenshots` 即可跳过截图保存。

[MIT License](LICENSE) · Copyright 2026 Release Board contributors
