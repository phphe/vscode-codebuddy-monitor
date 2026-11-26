# VscodeCodebuddyMonitor

常驻 Windows 通知区域的小工具：监视 VS Code 里 **CodeBuddy（tencent-cloud.coding-copilot）** 面板的任务状态，
任务完成 / 需要确认 / 出错时弹一条 **Windows 系统通知**，点通知直接切回对应的 VS Code 窗口。

只读：不注入 VS Code、不改插件或项目文件，只通过 Windows UI Automation 读取 CodeBuddy 会话 tab 的标题。

## 前置条件

- Windows 11（通知卡片、托盘、UIA 读取都依赖现代 Windows 组件）
- VS Code，并安装 **CodeBuddy** 扩展（`tencent-cloud.coding-copilot`），面板需处于打开状态
- [uv](https://github.com/astral-sh/uv)（用来创建虚拟环境和装依赖）
- Python 3.12（不必单独安装，`uv venv --python 3.12` 会自动获取）

## 从零安装

```bat
:: 1. 获取代码（clone 或下载解压后进入目录）
cd <本仓库所在目录>

:: 2. 创建虚拟环境（会放到当前目录的 .venv）
uv venv .venv --python 3.12

:: 3. 安装依赖
uv pip install --python .venv\Scripts\python.exe uiautomation comtypes pystray pillow
```

不需要管理员权限，程序没有安装步骤，删除目录即可卸载（注册表项见文末“通知”一节）。

## 启动与停止

- **启动**：双击 `run.vbs`（无控制台窗口）。启动失败时会弹出提示框，并把原因追加到 `logs\launcher.log`。
- **停止**：双击 `stop.vbs`。它读取 `logs\vscode-codebuddy-monitor.pid` 里的 PID，确认该进程确实是 `agent_monitor.py` 后结束它，并删除 PID 文件；
  没在运行时（PID 文件不存在或进程已退出）会给出提示，不会误杀其它 python 进程。

命令行方式（调试时更方便）：

```bat
.venv\Scripts\python.exe agent_monitor.py
```

前台运行时按 `Ctrl+C` 退出。

## 托盘图标

运行期间 Windows 通知区域常驻一个图标（蓝色显示器）：

- **悬停**：显示 `VscodeCodebuddyMonitor 运行中 · 面板 N · 任务 M · 状态`，状态取当前最高优先级（出错 / 待确认 / 工作中 / 未读 / 空闲）。
- **右键**：`打开日志`、`退出`。
- **退出**与 `stop.vbs` 效果一致：结束进程并清理 `logs\vscode-codebuddy-monitor.pid`，日志记一行 `托盘菜单：退出`。

> Windows 11 默认会把新图标收进任务栏右下角的 **“^” 溢出区**。首次看不到图标时，点开 `^` 找到它，
> 或把它拖到任务栏常显；系统“隐藏的图标”设置里也能调整。

## 日志与 PID 文件

- 日志：`logs\vscode-codebuddy-monitor.log`，超过 5 MB 自动轮转为 `.log.1`
- 启动失败记录：`logs\launcher.log`
- 运行中 PID：`logs\vscode-codebuddy-monitor.pid`（启动时写入，正常退出或 `stop.vbs` 停止后删除）

路径都相对脚本所在目录，与双击时的当前目录无关。

关键日志行示例：

```
2026-11-24 20:56:27.608 [DEBUG] 基线 '迁移 Remotion 模板与预览项目' hwnd=32639030 state=idle
2026-11-24 20:57:10.201 [INFO] 状态确认 '迁移 ...': running -> idle
2026-11-24 20:57:10.210 [INFO] 已发通知: CodeBuddy 任务完成 | 迁移 ... / remotion-templates ...
```

## 状态怎么来的

CodeBuddy 的会话 tab 在无障碍树里是 `TabItemControl`，名称带状态前缀（实测）：

| 名称 | 含义 |
| --- | --- |
| `Running 迁移 xxx Close tab` | 工作中 |
| `Waiting for confirmation 迁移 xxx Close tab` | 需要你确认 |
| `Error 迁移 xxx Close tab` | 出错 |
| `Unread 迁移 xxx Close tab` | 已完成、未查看 |
| `迁移 xxx Close tab` | 空闲 / 已完成 |

### 等你回答（need_input）

CodeBuddy 在任务中途向你提问时，**tab 前缀仍然是 `Running `**，但聊天区会插入一张提问卡，工具据此判定为
`need_input`（等你回答）。提问卡的结构特征（实测）：

- 卡片容器：`GroupControl`，ClassName 以 `question-floating-module_` 开头，并含 `_questionFloating`
- 选项按钮：`ButtonControl`，ClassName 含 `_optionItem`，Name 形如 `A 选项文本`
- 自定义回答框：`EditControl`，ClassName 含 `_customInput`，占位文案「输入自定义回答…」

只要当前选中的会话处于 `Running` 且输入区出现提问卡，该会话就标记为 `need_input`；同一张提问卡只提醒一次，
你回答后卡片消失，状态回到 `running` / `idle` 等正常流程。判定只读 UIA，不会点击任何按钮。

工具只做定向读取：在窗口里按 ClassName 找 `session-tabs` 容器，读它的直接子节点，不做全树遍历；
容器元素会缓存复用，单次轮询约几毫秒。

## 通知

- 用 Windows 自带 toast，点击 → 通过 `vscodecodebuddymonitor://focus/<hwnd>` 协议把窗口恢复到前台。
- 首次运行会写两个 **当前用户** 注册表项（不需要管理员）：
  - `HKCU\Software\Classes\AppUserModelId\VscodeCodebuddyMonitor.CodeBuddy` —— 让 toast 能显示、并在系统通知设置里有名字
  - `HKCU\Software\Classes\vscodecodebuddymonitor` —— 点击通知时的切窗协议
- 不想用了：删除上面两个注册表项即可。
- 通知依赖上面的协议注册；注册失败时程序仍会运行，但点击通知可能无法切窗。

## 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--interval` | 2.0 | 轮询间隔（秒），最小 0.5。想更灵敏可设 1，想更省资源可设 5 |
| `--confirm` | 1.5 | 状态变化后等多少秒再读一次确认，避免一闪而过的误报 |
| `--rescan` | 30 | 重新枚举 VS Code 窗口、重找面板的间隔（秒）。新开的窗口最多这么久后被纳入监视 |
| `--duration` | 0 | 运行多少秒后自动退出，0 = 一直运行 |
| `--once` | – | 只读一次，打印每个窗口的 tab 状态后退出（排查用） |
| `--test-toast` | – | 发一条测试通知后退出（验证通知是否正常） |
| `--no-toast` | – | 只写日志不发通知（调试用） |
| `--debug` | – | 打印每次轮询细节和 60 秒一次的统计 |
| `--log` | `logs/vscode-codebuddy-monitor.log` | 日志路径 |

示例：更灵敏 + 调试

```bat
.venv\Scripts\python.exe agent_monitor.py --interval 1 --confirm 1 --debug
```

## 提醒规则

- 只有“状态发生变化且新状态持续 `--confirm` 秒”才提醒；运行中开始新任务不会提醒。
- `Running → need_input`（聊天区出现提问卡）算一次状态变化，会提醒一次；卡片存在期间不会反复提醒。
- **完成**只按边沿判断：`Running` / `Waiting for confirmation` → 无前缀（或 `Unread`）才算完成；
  首次发现某个会话时只记基线，不会把“还没开始”当成完成。
- **当前在前台的 VS Code 窗口不提醒**（你正看着它），其他窗口照常提醒。
- 窗口被遮挡、最小化都不影响读取；万一某个窗口读不到（窗口正在关闭、面板没开），直接跳过，不报错。

## 已知限制

- 只适配 CodeBuddy 面板的 tab aria-label（`tencent-cloud.coding-copilot`）；其它 agent 插件（Continue、Copilot Chat 等）不保证可用。
- `need_input` 依赖 CodeBuddy 前端的 CSS Module 类名前缀 `question-floating-module_*`（`_questionFloating` / `_optionItem` / `_customInput`）；
  若某版本改掉这些类名，会退回按输入框占位文案「自定义回答」匹配，该文案可能随版本或界面语言变化，届时需更新判据。
- 需要 CodeBuddy 面板处于打开状态（辅助侧栏里）；面板没开时该窗口不监视，打开后最多 `--rescan` 秒自动纳入。
- 通知依赖协议注册与 AUMID；未注册成功时只在日志里记录状态变化，点击通知无法切窗。
- 开启“勿扰 / 专注助手”时不会弹横幅，通知只会进通知中心（系统行为，与本工具无关）。
- 偶发的 `COMError -2147220991`（Chromium 无障碍偶发失效）已被逐节点 try/except + 读取线程看门狗处理：
  单次失败只跳过该窗口，连续无响应会自动重启读取线程，主循环不会卡死。

## License

MIT，版权归 phphe（2026），详见 [LICENSE](LICENSE)。
