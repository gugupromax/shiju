# 拾句 · Shiju

记得聊过的一句话，却忘了在哪个 AI 工具里？拾句在本机搜索提问和回复，帮你找到原会话文件。

**Windows x64 · 1.5 RC5 · 本地离线**　当前仓库提供源码和构建说明，不含 EXE 或示例索引。

## 从一句话找回会话

1. 打开「扫描来源」，勾选要索引的工具并保存。也可以填写自己的路径后重新扫描。
2. 输入关键词，或用双引号匹配短语。按 Agent 筛选，在右侧预览上下文。
3. 点击「复制路径」或「复制给 AI」。后者会附上会话编号、相关文件和读取说明。你决定是否粘贴到其他工具。

支持 WorkBuddy、Codex、DSH、Antigravity、ZCode、OpenCode、Claude Code、Cursor 和 Gemini CLI 的本地记录。Cursor 仅支持 JSONL 转录。部分工具版本或加密记录可能没有可读正文。详见[用户说明](用户说明.txt)。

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

## 本地运行

应用仅监听 127.0.0.1 的随机端口。每次启动生成随机令牌，首次访问后换成 HttpOnly、SameSite=Strict 的本地 Cookie，校验 Host 和 Origin。无登录、联网检索、遥测或外部模型。请使用可信的本机账户、磁盘和浏览器。系统剪贴板同步、浏览器扩展以及你选择的 AI 接收方由你管理。

## 数据边界

每个目录独立维护索引，首次使用需选来源。不要指向另一版本的搜索数据目录。不同目录之间不自动迁移或同步。历史文件缺失时保留已有搜索结果。重新打包请仅用干净产物，切勿分享使用过的程序目录。随附源码供审阅，作者尚未指定公开再分发许可。

## 第一次使用和退出

点击扫描来源，勾选 Agent 后保存。自定义目录或数据库文件要重新扫描。搜索时 Ctrl+K 聚焦，点击复制给 AI 后自行决定是否粘贴。原始文件只读，搜索数据含私密明文。点击退出工具停止服务，仅关闭浏览器需等待约 20 分钟空闲时间。
存储管理可手动回收，也可关闭自动回收。仅成功且无警告时检查阈值，默认开启，手动关闭后会保留选择。来源不可用或停用时保留记录。手动清除停用索引会先核实可重建性。若索引已清除但空间回收失败，请在释放磁盘空间后单独重试立即回收。

## Windows x64 源码构建

在可写的新目录使用干净的源码副本，使用自备的 Python 3.14.3 x64、隔离环境及已备齐依赖的本地 wheelhouse。以下命令在包含“源码”的目录执行，不修改全局安装。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --find-links .\wheelhouse zstandard==0.25.0 pyinstaller==6.22.3 pyinstaller-hooks-contrib==2026.9
Set-Location 源码
..\.venv\Scripts\python.exe -B -m PyInstaller --distpath ..\out --workpath ..\work 会话搜索.spec
Set-Location ..
Copy-Item -LiteralPath README.md,用户说明.txt,第三方许可.txt,许可证,源码 -Destination .\out\会话搜索 -Recurse
Compress-Archive -LiteralPath .\out\会话搜索 -DestinationPath .\会话搜索-自建.zip
```

只用全新源码目录及空输出目录。不得在打包前运行输出程序或从已使用的目录复制数据。解压到另一空目录后再验收。第三方 wheel、开发环境及解释器未随包附带。不保证不同机器构建结果逐字节相同。

外观默认深色。点击顶栏的太阳或月亮按钮切换，偏好单独保存在搜索数据目录的外观.txt，重新打开后生效。若偏好损坏则使用深色。

新增来源默认不勾选。在来源设置里重新扫描，勾选后保存。没有检测到文件时，可填写本机目录后再扫描。
Claude Code 默认读 %USERPROFILE%\.claude\projects 下的 JSONL，设置 CLAUDE_CONFIG_DIR 后使用其 projects 子目录。
Cursor 默认读 %USERPROFILE%\.cursor\projects 下 agent-transcripts 中的 JSONL，不读取 state.vscdb。
Gemini CLI 默认读 %USERPROFILE%\.gemini\tmp 下各项目 chats 目录中的 session-*.json 和 session-*.jsonl。
索引更新时可保存自动回收设置。立即回收需等更新结束。
