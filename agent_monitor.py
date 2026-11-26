#!/usr/bin/env python3
"""VscodeCodebuddyMonitor：监视 VS Code 里 CodeBuddy 面板的任务状态，用 Windows 系统通知提醒。

原理（已实测确认）：
    CodeBuddy 的会话 tab 是 UIA 里的 TabItemControl，其可访问名称带着状态前缀：
        "Running <标题> Close tab"                -> 工作中
        "Waiting for confirmation <标题> Close tab" -> 需要确认
        "Error <标题> Close tab"                  -> 出错
        "Unread <标题> Close tab"                 -> 已完成但未查看
        "<标题> Close tab"                        -> 空闲/已完成
    只做定向读取：在窗口里按 ClassName 找 'session-tabs' 容器，再读它的直接子节点，
    不做全树遍历。

用法见 README.md。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime

# ---------------------------------------------------------------- 常量

AUMID = "VscodeCodebuddyMonitor.CodeBuddy"
PROTOCOL = "vscodecodebuddymonitor"
TAB_SUFFIX = " Close tab"

RUNNING = "running"
WAITING = "waiting"
NEED_INPUT = "need_input"
ERROR = "error"
UNREAD = "unread"
IDLE = "idle"

PREFIX_MAP = (
    ("Running ", RUNNING),
    ("Waiting for confirmation ", WAITING),
    ("Error ", ERROR),
    ("Unread ", UNREAD),
)
ACTIVE_STATES = (RUNNING, WAITING, NEED_INPUT)
DONE_STATES = (IDLE, UNREAD)

CREATE_NO_WINDOW = 0x08000000
GA_ROOT = 2

_user32 = ctypes.WinDLL("user32", use_last_error=True)

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
LOG_PATH = os.path.join(LOG_DIR, "vscode-codebuddy-monitor.log")
PID_PATH = os.path.join(LOG_DIR, "vscode-codebuddy-monitor.pid")


# ---------------------------------------------------------------- 日志

class Logger:
    def __init__(self, path: str, verbose: bool = False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.verbose = verbose
        self._lock = threading.Lock()
        self._rotate_if_needed()

    def _rotate_if_needed(self):
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > 5 * 1024 * 1024:
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass

    def __call__(self, msg: str, level: str = "INFO"):
        if level == "DEBUG" and not self.verbose:
            return
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S.%f}"[:-3] + f" [{level}] {msg}"
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass
            try:
                print(line, flush=True)
            except Exception:  # noqa: BLE001  (pythonw 下没有 stdout)
                pass


# ---------------------------------------------------------------- Win32 辅助

def _proc_image_path(pid: int) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def foreground_hwnd() -> int:
    try:
        return int(_user32.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def is_foreground(hwnd: int) -> bool:
    fg = foreground_hwnd()
    if not fg:
        return False
    try:
        root = int(_user32.GetAncestor(fg, GA_ROOT) or fg)
    except Exception:  # noqa: BLE001
        root = fg
    return root == hwnd


# ---------------------------------------------------------------- UIA 读取

def list_code_windows():
    """枚举所有 VS Code 顶层窗口。返回 [{pid, hwnd, title, control}]。"""
    import uiautomation as auto

    out = []
    try:
        children = auto.GetRootControl().GetChildren()
    except Exception as exc:  # noqa: BLE001
        return out, f"{type(exc).__name__}: {exc}"

    for w in children:
        try:
            pid = w.ProcessId
            if not pid:
                continue
            path = _proc_image_path(pid)
            if not path.lower().replace("/", "\\").endswith("\\code.exe"):
                continue
            hwnd = int(w.NativeWindowHandle or 0)
            try:
                title = w.Name or ""
            except Exception:  # noqa: BLE001
                title = ""
            out.append({"pid": pid, "hwnd": hwnd, "title": title, "control": w})
        except Exception:  # noqa: BLE001  (窗口正在关闭等)
            continue
    return out, None


def parse_tab_name(name: str):
    """'Running 标题 Close tab' -> ('running', '标题')。"""
    text = name or ""
    if text.endswith(TAB_SUFFIX):
        text = text[: -len(TAB_SUFFIX)]
    for prefix, state in PREFIX_MAP:
        if text.startswith(prefix):
            return state, text[len(prefix):]
    return IDLE, text


def find_tabs_container(win, timeout: float = 0.2):
    """按 ClassName 定位 session-tabs 容器（只在窗口扫描时调用）。"""
    import uiautomation as auto

    try:
        container = auto.GroupControl(searchFromControl=win["control"], searchDepth=45,
                                      ClassName="session-tabs")
        if container.Exists(timeout, 0.05):
            return container
    except Exception:  # noqa: BLE001  (含 COMError -2147220991)
        pass
    return None


def parse_tabs(children):
    """把 session-tabs 容器的直接子节点解析成 tab 列表。"""
    tabs = []
    for ch in children or []:
        try:
            cls = ch.ClassName or ""
            if "session-tab" not in cls.split():
                continue
            raw = ch.Name or ""
            state, title = parse_tab_name(raw)
            tabs.append({"title": title, "state": state, "raw": raw,
                         "selected": "session-tab-active" in cls.split()})
        except Exception:  # noqa: BLE001
            continue
    return tabs


def scan_windows(log: Logger):
    """枚举窗口并定位每个窗口的 session-tabs 容器。返回窗口缓存列表。"""
    windows, err = list_code_windows()
    if err:
        log(f"枚举窗口失败: {err}", "WARN")
    for win in windows:
        win["container"] = find_tabs_container(win)
        win["input_area"] = find_chat_input_area(win)
    return windows


CHAT_INPUT_AREA_CLASS = "cb-chat-module_input-area-container"
QUESTION_CLASS_PREFIX = "question-floating-module_"
QUESTION_FALLBACK_TEXT = "自定义回答"


def find_chat_input_area(win, timeout: float = 0.2):
    """定位 CodeBuddy 聊天输入区容器（提问卡出现在它下面）。找不到返回 None。"""
    import uiautomation as auto

    try:
        chat = auto.GroupControl(searchFromControl=win["control"], searchDepth=45,
                                 AutomationId="chat-container")
        if not chat.Exists(timeout, 0.05):
            return None
        queue = [(chat, 0)]
        while queue:
            node, depth = queue.pop(0)
            if depth >= 8:
                continue
            for ch in node.GetChildren():
                try:
                    cls = ch.ClassName or ""
                except Exception:  # noqa: BLE001
                    continue
                if CHAT_INPUT_AREA_CLASS in cls:
                    return ch
                queue.append((ch, depth + 1))
    except Exception:  # noqa: BLE001  (含 COMError -2147220991)
        pass
    return None


def has_question_card(win) -> bool:
    """输入区里是否出现了提问卡（选项按钮 / 自定义回答框）。只读，不点击。"""
    area = win.get("input_area")
    if area is None:
        return False
    try:
        if not area.Exists(0.05):
            win["input_area"] = None
            return False
        queue = [(area, 0)]
        while queue:
            node, depth = queue.pop(0)
            if depth >= 10:
                continue
            for ch in node.GetChildren():
                try:
                    cls = ch.ClassName or ""
                    name = ch.Name or ""
                except Exception:  # noqa: BLE001
                    continue
                if cls.startswith(QUESTION_CLASS_PREFIX) and (
                        "_questionFloating" in cls or "_optionItem" in cls or "_customInput" in cls):
                    return True
                # 结构缺失时的退路：按输入框占位文案判断（可能随版本/语言变化）
                if ch.ControlTypeName == "EditControl" and QUESTION_FALLBACK_TEXT in name:
                    return True
                queue.append((ch, depth + 1))
    except Exception:  # noqa: BLE001
        win["input_area"] = None
    return False


def poll_cached(wins, log: Logger):
    """用缓存的容器做一次低成本读取。容器失效就标记失效，等下次扫描重建。"""
    snaps = []
    for win in wins:
        container = win.get("container")
        if container is None:
            continue
        try:
            tabs = parse_tabs(container.GetChildren())
        except Exception as exc:  # noqa: BLE001
            # 元素失效（页面重渲染/窗口关闭）：立刻重找一次，失败就等下次扫描
            log(f"[{win['hwnd']}] 容器失效: {type(exc).__name__}", "DEBUG")
            container = find_tabs_container(win, 0.15)
            win["container"] = container
            if container is None:
                continue
            try:
                tabs = parse_tabs(container.GetChildren())
            except Exception:  # noqa: BLE001
                win["container"] = None
                continue
        card = has_question_card(win)
        if card:
            for tab in tabs:
                if tab.get("selected") and tab["state"] == RUNNING:
                    tab["state"] = NEED_INPUT
            if not win.get("_card_logged"):
                win["_card_logged"] = True
                names = [t["title"] for t in tabs if t.get("selected")]
                shown = repr(names[0]) if names else "(无选中会话)"
                log(f"[{win['hwnd']}] 检测到提问卡（等待用户回答）: {shown}")
        elif win.get("_card_logged"):
            win["_card_logged"] = False
            log(f"[{win['hwnd']}] 提问卡已消失", "DEBUG")
        snaps.append({"hwnd": win["hwnd"], "pid": win["pid"], "title": win.get("title", ""),
                      "ok": True, "tabs": tabs})
    return snaps


def take_snapshot(log: Logger):
    """一次性读取所有窗口状态（--once 调试用）。"""
    windows = scan_windows(log)
    return poll_cached(windows, log)


# ---------------------------------------------------------------- 通知

PS_HEAD = ("$ErrorActionPreference='Stop';"
           "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
           "ContentType=WindowsRuntime]|Out-Null;"
           "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
           "ContentType=WindowsRuntime]|Out-Null;")


def _ps_encoded(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def build_toast_xml(title: str, body_lines, hwnd: int, launch_uri: str = "") -> str:
    texts = "".join(f"<text>{_xml_escape(t)}</text>" for t in [title, *body_lines])
    launch = f' launch="{_xml_escape(launch_uri)}"' if launch_uri else ""
    activation = ' activationType="protocol"' if launch_uri else ""
    return (
        f'<toast{activation}{launch} duration="short">'
        f'<visual><binding template="ToastGeneric">{texts}</binding></visual>'
        f'<audio src="ms-winsoundevent:Notification.Default"/>'
        f"</toast>"
    )


def _xml_escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def show_toast(title: str, body_lines, hwnd: int, log: Logger) -> bool:
    """用系统 toast 发通知；点击后通过 vscodecodebuddymonitor:// 协议切回窗口。"""
    launch_uri = f"{PROTOCOL}://focus/{hwnd}" if hwnd else ""
    xml = build_toast_xml(title, body_lines, hwnd, launch_uri)
    b64 = base64.b64encode(xml.encode("utf-8")).decode("ascii")
    script = (PS_HEAD
              + f"$xml=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'));"
              + "$doc=New-Object Windows.Data.Xml.Dom.XmlDocument;$doc.LoadXml($xml);"
              + f"$n=[Windows.UI.Notifications.ToastNotification]::new($doc);"
              + f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{AUMID}').Show($n);"
              + "Write-Output 'OK'")
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", _ps_encoded(script)],
            capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW)
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode == 0:
            log(f"已发通知: {title} | {' / '.join(str(x) for x in body_lines)}")
            return True
        log(f"通知发送失败 rc={proc.returncode}: {stderr[:300]}", "WARN")
        return False
    except Exception as exc:  # noqa: BLE001
        log(f"通知异常: {type(exc).__name__}: {exc}", "WARN")
        return False


def ensure_registration(log: Logger):
    """注册 AUMID（让 toast 能显示）和 vscodecodebuddymonitor:// 协议（让点击能切窗）。"""
    import winreg

    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pythonw):
        pythonw = sys.executable
    focus_script = os.path.join(HERE, "focus_window.py")

    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              rf"Software\Classes\AppUserModelId\{AUMID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "VscodeCodebuddyMonitor · CodeBuddy 状态提醒")
            winreg.SetValueEx(key, "ShowInSettings", 0, winreg.REG_DWORD, 1)

        cmd = f'"{pythonw}" "{focus_script}" "%1"'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              rf"Software\Classes\{PROTOCOL}") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, f"URL:{PROTOCOL} 协议")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              rf"Software\Classes\{PROTOCOL}\shell\open\command") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, cmd)
        log("已注册 AUMID 与 vscodecodebuddymonitor:// 协议", "DEBUG")
    except Exception as exc:  # noqa: BLE001
        log(f"注册失败（通知仍可用，点击切窗可能失效）: {type(exc).__name__}: {exc}", "WARN")


# ---------------------------------------------------------------- 状态机

class Tracker:
    """按 (hwnd, 会话标题) 追踪状态，带二次确认去抖和完成边沿判断。"""

    def __init__(self, confirm_seconds: float, log: Logger, notify):
        self.confirm = confirm_seconds
        self.log = log
        self.notify = notify              # callable(hwnd, title, kind, tab_title)
        self.states = {}                  # key -> state（已确认）
        self.pending = {}                 # key -> (state, first_seen_monotonic)
        self.last_seen = {}               # key -> monotonic
        self.window_titles = {}           # hwnd -> window title

    def _prune(self, now: float):
        for key, ts in list(self.last_seen.items()):
            if now - ts > 600:
                self.last_seen.pop(key, None)
                self.states.pop(key, None)
                self.pending.pop(key, None)

    def update(self, snaps, now: float | None = None):
        now = now or time.monotonic()
        observed = {}
        for snap in snaps:
            hwnd = snap["hwnd"]
            self.window_titles[hwnd] = snap["title"]
            if not snap["ok"]:
                continue
            for tab in snap["tabs"]:
                key = (hwnd, tab["title"])
                observed[key] = tab["state"]
                self.last_seen[key] = now

        for key, state in observed.items():
            if key not in self.states:
                self.states[key] = state      # 首次见到：只做基线，不提醒
                self.log(f"基线 {key[1]!r} hwnd={key[0]} state={state}", "DEBUG")
                continue
            if state == self.states[key]:
                self.pending.pop(key, None)
                continue
            pending = self.pending.get(key)
            if pending is None or pending[0] != state:
                self.pending[key] = (state, now)
                self.log(f"待确认 {key[1]!r} {self.states[key]} -> {state}", "DEBUG")
                continue
            if now - pending[1] >= self.confirm:
                old = self.states[key]
                self.states[key] = state
                self.pending.pop(key, None)
                self.log(f"状态确认 {key[1]!r}: {old} -> {state}")
                self._fire(key, old, state)

        self._prune(now)

    def _fire(self, key, old, new):
        hwnd, tab_title = key
        if new == WAITING:
            self.notify(hwnd, "waiting", tab_title)
        elif new == NEED_INPUT:
            self.notify(hwnd, "need_input", tab_title)
        elif new == ERROR:
            self.notify(hwnd, "error", tab_title)
        elif new in DONE_STATES and old in ACTIVE_STATES:
            self.notify(hwnd, "done", tab_title)

    def describe(self):
        rows = []
        for (hwnd, title), state in sorted(self.states.items(), key=lambda x: (-x[1], x[0][1])):
            rows.append({"hwnd": hwnd, "title": title, "state": state,
                         "window": self.window_titles.get(hwnd, "")})
        return rows


# ---------------------------------------------------------------- 主循环

class App:
    def __init__(self, args, log: Logger):
        self.args = args
        self.log = log
        self.stop = threading.Event()
        self.queue: queue.Queue = queue.Queue(maxsize=4)
        self.generation = 0
        self.reader: threading.Thread | None = None
        self.tracker = Tracker(args.confirm, log, self.on_notify)
        self.stats = {"polls": 0, "max_ms": 0, "timeouts": 0}
        self.start_time = 0.0
        self.on_status = None             # callable(snaps)，供托盘刷新提示

    def request_stop(self):
        """请求退出，并唤醒阻塞在 queue.get 上的主循环。"""
        self.stop.set()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass

    # -- 读取线程 --
    def _reader_loop(self, generation: int):
        import comtypes
        import uiautomation as auto

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        except Exception:  # noqa: BLE001
            pass
        auto.SetGlobalSearchTimeout(1.0)
        self.log(f"读取线程启动 (gen={generation}) interval={self.args.interval}s")

        last_scan = 0.0
        wins = []
        while not self.stop.is_set():
            t0 = time.perf_counter()
            snaps = None
            try:
                now = time.monotonic()
                if not wins or now - last_scan >= self.args.rescan:
                    wins = scan_windows(self.log)
                    last_scan = now
                    self.log(f"扫描窗口: {len(wins)} 个 VS Code 窗口, "
                             f"有面板 {sum(1 for w in wins if w.get('container'))} 个")
                snaps = poll_cached(wins, self.log)
            except Exception as exc:  # noqa: BLE001
                self.log(f"轮询异常: {type(exc).__name__}: {exc}", "WARN")
            cost_ms = (time.perf_counter() - t0) * 1000
            if snaps is not None:
                try:
                    self.queue.put_nowait((generation, snaps, cost_ms))
                except queue.Full:
                    pass
            sleep = self.args.interval - (time.perf_counter() - t0)
            if sleep > 0:
                self.stop.wait(sleep)

    def _ensure_reader(self):
        self.generation += 1
        self.reader = threading.Thread(target=self._reader_loop, args=(self.generation,),
                                       name=f"uia-reader-{self.generation}", daemon=True)
        self.reader.start()

    # -- 通知 --
    def on_notify(self, hwnd: int, kind: str, tab_title: str):
        if self.args.no_toast:
            self.log(f"[--no-toast] 跳过通知 kind={kind} hwnd={hwnd}")
            return
        if is_foreground(hwnd):
            self.log(f"跳过通知（该窗口在前台）kind={kind} hwnd={hwnd}")
            return

        win_title = self.tracker.window_titles.get(hwnd, "")
        win_short = win_title.replace(" - Visual Studio Code", "").strip()
        titles = {
            "done": "CodeBuddy 任务完成",
            "waiting": "CodeBuddy 需要你确认",
            "need_input": "CodeBuddy 等你回答",
            "error": "CodeBuddy 任务出错",
        }
        title = titles.get(kind, "CodeBuddy 状态变化")
        body = [tab_title or "(未命名会话)", win_short or f"VS Code 窗口 {hwnd}"]
        show_toast(title, body, hwnd, self.log)

    # -- 主循环 --
    def run(self) -> int:
        ensure_registration(self.log)
        self._ensure_reader()
        stall_window = self.args.interval + max(8.0, self.args.interval * 4)
        last_report = time.time()
        failures = 0

        self.log(f"开始监视：interval={self.args.interval}s confirm={self.args.confirm}s "
                 f"duration={self.args.duration or '∞'}s")

        try:
            while not self.stop.is_set():
                if self.args.duration and time.time() - self.start_time > self.args.duration:
                    break
                try:
                    item = self.queue.get(timeout=stall_window)
                except queue.Empty:
                    if self.stop.is_set():
                        break
                    failures += 1
                    self.stats["timeouts"] += 1
                    self.log(f"读取线程 {stall_window:.1f}s 无响应，重启 (第 {failures} 次)", "WARN")
                    self._ensure_reader()
                    continue
                if item is None:
                    break
                generation, snaps, cost_ms = item
                if generation != self.generation:
                    continue
                failures = 0
                self.stats["polls"] += 1
                self.stats["max_ms"] = max(self.stats["max_ms"], cost_ms)
                self.tracker.update(snaps)
                if self.on_status:
                    self.on_status(snaps)

                if time.time() - last_report > 60 and self.args.debug:
                    self.log(f"统计: 轮询 {self.stats['polls']} 次, 单次最长 {self.stats['max_ms']:.0f}ms, "
                             f"超时 {self.stats['timeouts']} 次", "DEBUG")
                    last_report = time.time()
        except KeyboardInterrupt:
            self.log("收到 Ctrl+C，退出")
        finally:
            self.stop.set()

        self.log("监视结束")
        return 0

    def emit_status(self):
        snaps = take_snapshot(self.log)
        print(json.dumps(snaps, ensure_ascii=False, indent=2))

    start_time = 0.0


# ---------------------------------------------------------------- 托盘

STATE_LABELS = {
    RUNNING: "工作中",
    WAITING: "待确认",
    NEED_INPUT: "等你回答",
    ERROR: "出错",
    UNREAD: "未读",
    IDLE: "空闲",
}


class Tray:
    """通知区域图标：悬停显示运行状态，右键可退出或打开日志。"""

    def __init__(self, app: App, log: Logger):
        import pystray
        from PIL import Image, ImageDraw

        self.pystray = pystray
        self.app = app
        self.log = log
        self._last_title = ""

        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.ellipse((2, 2, 61, 61), fill=(30, 120, 220, 255))
        draw.rectangle((16, 22, 47, 33), fill=(255, 255, 255, 255))
        draw.rectangle((30, 36, 33, 44), fill=(255, 255, 255, 255))
        draw.rectangle((20, 44, 43, 48), fill=(255, 255, 255, 255))

        menu = pystray.Menu(
            pystray.MenuItem("打开日志", self._open_log),
            pystray.MenuItem("退出", self._quit),
        )
        self.icon = pystray.Icon("VscodeCodebuddyMonitor", image, "VscodeCodebuddyMonitor 启动中", menu)

    def start(self):
        self.icon.run_detached()

    def stop(self):
        try:
            self.icon.stop()
        except Exception:  # noqa: BLE001
            pass

    def _open_log(self, icon=None, item=None):
        try:
            os.startfile(self.app.args.log)
        except OSError as exc:
            self.log(f"打开日志失败: {exc}", "WARN")

    def _quit(self, icon=None, item=None):
        # 与 stop.vbs 终态一致：进程退出，PID 文件由 main() 的 finally 清理
        self.log("托盘菜单：退出")
        self.app.request_stop()
        self.stop()

    def update_status(self, snaps):
        windows = [s for s in snaps if s.get("ok")]
        states = [tab["state"] for s in windows for tab in s["tabs"]]
        summary = "空闲"
        for state in (ERROR, NEED_INPUT, WAITING, RUNNING, UNREAD):
            if state in states:
                summary = STATE_LABELS[state]
                break
        title = f"VscodeCodebuddyMonitor 运行中 · 面板 {len(windows)} · 任务 {len(states)} · {summary}"
        if title == self._last_title:
            return
        self._last_title = title
        try:
            self.icon.title = title
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- CLI

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="监视 VS Code CodeBuddy 任务状态并发送系统通知")
    ap.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒数（默认 2.0，最小 0.5）")
    ap.add_argument("--confirm", type=float, default=1.5, help="状态变化二次确认秒数（默认 1.5）")
    ap.add_argument("--rescan", type=float, default=30.0, help="重新枚举窗口/重找面板的间隔秒数（默认 30）")
    ap.add_argument("--duration", type=float, default=0, help="运行时长秒数，0 表示一直运行")
    ap.add_argument("--once", action="store_true", help="只读一次并打印窗口/Tab 状态后退出")
    ap.add_argument("--test-toast", action="store_true", help="发一条测试通知后退出")
    ap.add_argument("--no-toast", action="store_true", help="只记录不发通知（调试用）")
    ap.add_argument("--debug", action="store_true", help="输出每次轮询的细节")
    ap.add_argument("--log", default=LOG_PATH, help=f"日志路径（默认 {LOG_PATH}）")
    args = ap.parse_args(argv)
    args.interval = max(0.5, args.interval)
    args.confirm = max(0.0, args.confirm)
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    log = Logger(args.log, verbose=args.debug)
    app = App(args, log)
    app.start_time = time.time()

    if args.once:
        app.emit_status()
        return 0

    if args.test_toast:
        ensure_registration(log)
        windows, _ = list_code_windows()
        hwnd = windows[0]["hwnd"] if windows else 0
        ok = show_toast("CodeBuddy 任务完成（测试）",
                        ["这是一条来自 VscodeCodebuddyMonitor 的测试通知",
                         "点击可切换到对应 VS Code 窗口"], hwnd, log)
        return 0 if ok else 1

    signal.signal(signal.SIGINT, lambda *_: app.request_stop())
    try:
        signal.signal(signal.SIGTERM, lambda *_: app.request_stop())
    except (AttributeError, ValueError):
        pass

    try:
        with open(PID_PATH, "w", encoding="ascii") as fh:
            fh.write(str(os.getpid()))
        log(f"PID 文件已写入: {PID_PATH} (pid={os.getpid()})")
    except OSError as exc:
        log(f"写入 PID 文件失败: {exc}", "WARN")

    tray = None
    try:
        tray = Tray(app, log)
        tray.start()
        app.on_status = tray.update_status
        log("托盘图标已启动")
    except Exception as exc:  # noqa: BLE001
        log(f"托盘图标不可用: {type(exc).__name__}: {exc}", "WARN")

    try:
        return app.run()
    finally:
        if tray is not None:
            tray.stop()
        try:
            os.remove(PID_PATH)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
