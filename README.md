# 拾句 · Shiju

**换个 AI，接着上次的对话。**

在 WorkBuddy 里定好了方案，想交给 Codex 继续实现？拾句帮你把上下文从一个 AI 工具带到另一个，不用重新解释需求、约束和已经做过的决定。

选中原会话，点击「复制给 AI」，把读取指引粘贴到新工具。接收方需要有权限读取本机原文件。每次交接由你发起，拾句不会在后台自动同步聊天记录。

**[下载 v1.6.1 Windows x64 便携版 · 9.74 MiB](https://github.com/gugupromax/shiju/releases/download/v1.6.1/Shiju-1.6.1-Windows-x64.zip)**　·　[正式版说明与 SHA256](https://github.com/gugupromax/shiju/releases/tag/v1.6.1)　·　[用户说明](用户说明.txt)

![拾句深色主界面，左侧按来源筛选，中间浏览会话，右侧预览与复制](docs/main.png)

## v1.6.1 电脑工作台

索引跟随源文件：会话被压缩、回退或编辑变短后，更新索引即按原始记录刷新；完全重复的消息只保留一条，消息计数不再虚高。清除停用索引在后台核对，期间界面与搜索不阻塞。旧版本占用数据目录时会提示先退出旧版。

宽屏常驻来源、结果和预览三栏，窗口缩小时可在「筛选」中选择来源和管理存储。

| 快捷键 | 操作 |
| --- | --- |
| Ctrl + K | 聚焦搜索，输入后按 Enter |
| ↓ / ↑ | 从搜索框按 ↓ 进入结果，再用方向键切换预览 |
| F3 / Shift + F3 | 下一条或上一条命中消息 |
| Ctrl + Alt + C | 复制给 AI |

## 第一次跨工具交接

1. 下载上方 ZIP，完整解压到本机可写目录。保留同级 `_运行库`，双击 `会话搜索.exe`。无需安装 Python。程序尚未签名，请先核对下载来源和校验值。
2. 浏览器打开后点击「扫描来源」，勾选想搜索的工具并保存。没有找到记录时，填写本地路径再扫描。
3. 按 **Ctrl + K** 搜索，也可直接从最近会话选择。在右侧预览中确认要交接的内容。
4. 点击「复制给 AI」，粘贴到目标工具，再补上你希望它继续做的事。例如「先读完这段对话，列出已确认的要求，再继续实现导出功能。」

## 交给下一个 AI 的内容

「复制给 AI」会生成包含原文件路径、会话编号和读取提示的文字。只需要文件位置时，点「复制路径」。如果浏览器不允许写入剪贴板，可在下方窗口按 Ctrl + C 手动复制。

![跨工具交接时复制的读取指引](docs/handoff.png)

分享前请检查路径和会话内容。纯网页聊天工具通常无法打开本机路径。截图均使用虚拟会话和示例路径。

## 找到要交接的会话

用空格分开关键词，用双引号匹配短语。下图取消勾选了 DSH，只查看 Codex 和 WorkBuddy 中包含「装备」和「清单」的会话。

![关键词高亮与来源筛选](docs/search.png)

### 千问办公（试验性支持）

千问办公（QwenWork）支持 .qwenworkcn 下的 .harness/*/qwenwork/qwenwork.db 和 projects 下的 JSONL，同时识别 .qoderworkcn/projects。可直接指定 qwenwork.db 文件或旧版 projects 目录。只读已提交的 WAL 数据。使用虚拟样例验证，实际版本兼容性待确认。

支持千问办公、WorkBuddy、Codex、DSH、Antigravity、Claude Code、Cursor、Gemini CLI、ZCode 和 OpenCode 的本地记录。Cursor 仅支持 JSONL 转录。加密记录和纯云端对话无法直接搜索。

<details>
<summary>查看十种来源与自定义路径</summary>

![选择来源和自定义路径](docs/sources.png)

</details>

## 本地运行

应用仅监听 127.0.0.1 的随机端口。每次启动生成随机令牌，首次访问后换成 HttpOnly、SameSite=Strict 的本地 Cookie，校验 Host 和 Origin。无登录、联网检索、遥测或外部模型。请使用可信的本机账户、磁盘和浏览器。系统剪贴板同步、浏览器扩展以及你选择的 AI 接收方由你管理。

## 数据边界

每个目录独立维护索引，首次使用需选来源。不要指向另一版本的搜索数据目录。不同目录之间不自动迁移或同步。历史文件缺失时保留已有搜索结果。重新打包请仅用干净产物，切勿分享使用过的程序目录。

## 第一次使用和退出

点击扫描来源，勾选 Agent 后保存。自定义目录或数据库文件要重新扫描。搜索时 Ctrl+K 聚焦，点击复制给 AI 后自行决定是否粘贴。原始文件只读，搜索数据含私密明文。点击退出工具停止服务，仅关闭浏览器需等待约 20 分钟空闲时间。
存储管理可手动回收，也可关闭自动回收。仅成功且无警告时检查阈值，默认开启，手动关闭后会保留选择。来源不可用或停用时保留记录。手动清除停用索引会先核实可重建性。若索引已清除但空间回收失败，请在释放磁盘空间后单独重试立即回收。

## 从源码启动

使用 Python 3.14 x64，在仓库根目录打开 PowerShell。首次安装依赖需要联网或本地安装包。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install zstandard==0.25.0
.\.venv\Scripts\python.exe -B 源码\app.py
```

## 开发测试

在仓库根目录执行。完整测试需要 Node.js、Google Chrome 和 Python Playwright。浏览器用例使用无头模式和虚拟会话。

```powershell
.\.venv\Scripts\python.exe -m pip install playwright
Set-Location 源码
..\.venv\Scripts\python.exe -B -m unittest discover -s tests -q
node tests/ui_smoke.cjs
Set-Location ..
```

## 许可证

拾句的自有代码和文档以 [MIT 许可证](LICENSE) 开源。复制或分发软件及其实质性部分时，请保留版权声明和许可声明。

第三方组件各自遵循原有许可。分发 Windows 便携包时，请随包保留 [第三方许可说明](第三方许可.txt) 和 [许可证目录](许可证/)，并遵守其中的组件条款。

## Windows x64 源码构建

在可写的新目录使用干净的源码副本，使用自备的 Python 3.14.3 x64、隔离环境及已备齐依赖的本地 wheelhouse。以下命令在包含“源码”的目录执行，不修改全局安装。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --find-links .\wheelhouse zstandard==0.25.0 pyinstaller==6.22.3 pyinstaller-hooks-contrib==2026.9
Set-Location 源码
..\.venv\Scripts\python.exe -B -m PyInstaller --distpath ..\out --workpath ..\work 会话搜索.spec
Set-Location ..
Copy-Item -LiteralPath LICENSE,用户说明.txt,第三方许可.txt,许可证 -Destination .\out\会话搜索 -Recurse
Compress-Archive -LiteralPath .\out\会话搜索 -DestinationPath .\会话搜索-自建.zip
```

只用全新源码目录及空输出目录。不得在打包前运行输出程序或从已使用的目录复制数据。解压到另一空目录后再验收。第三方 wheel、开发环境及解释器未随包附带。不保证不同机器构建结果逐字节相同。

外观默认深色。点击顶栏的太阳或月亮按钮切换，偏好单独保存在搜索数据目录的外观.txt，重新打开后生效。若偏好损坏则使用深色。

新增来源默认不勾选。在来源设置里重新扫描，勾选后保存。没有检测到文件时，可填写本机目录后再扫描。
Claude Code 默认读 %USERPROFILE%\.claude\projects 下的 JSONL，设置 CLAUDE_CONFIG_DIR 后使用其 projects 子目录。
Cursor 默认读 %USERPROFILE%\.cursor\projects 下 agent-transcripts 中的 JSONL，不读取 state.vscdb。
Gemini CLI 默认读 %USERPROFILE%\.gemini\tmp 下各项目 chats 目录中的 session-*.json 和 session-*.jsonl。
索引更新时可保存自动回收设置。立即回收需等更新结束。
