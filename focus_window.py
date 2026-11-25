"""vscodecodebuddymonitor:// 协议处理器：把指定窗口切换到前台。

由系统 toast 的点击触发，命令行形如:
    pythonw focus_window.py "vscodecodebuddymonitor://focus/123456"
"""
import ctypes
import re
import sys
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SW_RESTORE = 9
SW_SHOW = 5
GA_ROOT = 2


def parse_hwnd(arg: str):
    m = re.search(r"(\d+)\s*$", arg or "")
    return int(m.group(1)) if m else 0


def focus(hwnd: int) -> bool:
    if not hwnd or not user32.IsWindow(hwnd):
        return False

    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    user32.ShowWindow(root, SW_RESTORE if user32.IsIconic(root) else SW_SHOW)

    fg = user32.GetForegroundWindow()
    if fg != root:
        tid_fg = user32.GetWindowThreadProcessId(fg, None)
        tid_self = kernel32.GetCurrentThreadId()
        attached = False
        if tid_fg and tid_fg != tid_self:
            attached = bool(user32.AttachThreadInput(tid_fg, tid_self, True))
        user32.BringWindowToTop(root)
        user32.SetForegroundWindow(root)
        if attached:
            user32.AttachThreadInput(tid_fg, tid_self, False)

    return user32.GetForegroundWindow() == root


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    hwnd = parse_hwnd(arg)
    ok = focus(hwnd)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
