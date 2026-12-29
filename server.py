# -*- coding: utf-8 -*-
"""Synwit UICreator MCP bridge (stdio / NDJSON, Windows).

Run: python server.py

Environment variables:
    UICREATOR_EXE         Full path to UICreator.exe (needed by uicreator_launch).
    UICREATOR_SUI_PYTHON  Optional external Python with `zstandard` installed, used by
                          the .suiproj tools when the current interpreter lacks it.
"""
import sys, os, re, json, time, glob, shutil, hashlib, tempfile, ctypes, subprocess, traceback, importlib.util
from ctypes import wintypes

try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UICREATOR_EXE = os.environ.get("UICREATOR_EXE") or r"C:\Program Files\Synwit\UICreator\UICreator.exe"
PROCESS_NAMES = ("uicreator.exe", "uicreatorenu.exe")
HERE_DIR = os.path.dirname(os.path.abspath(__file__))
SHOT_DIR = os.path.join(HERE_DIR, "shots")
os.makedirs(SHOT_DIR, exist_ok=True)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
try:
    user32.SetProcessDPIAware()
except Exception:
    pass

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
user32.EnumChildWindows.argtypes = [wintypes.HWND, ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

WM_COMMAND = 0x0111
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
BM_CLICK = 0x00F5

# 相对主窗口左上角的工具栏按钮锚点（实测于 v6.3.0；每次调用动态换算，不缓存绝对坐标）
REL_ANCHORS = {
    "project_dir":      (28, 162),   # 跳转到工程的输出目录
    "create_screen":    (61, 162),   # 新增界面
    "add_filter":       (86, 162),   # 新增过滤器
    "remove":           (119, 162),  # 移除
    "rename":           (146, 162),  # 重命名
    "set_entry":        (179, 162),  # 设为入口
    "ctrl_image":       (97, 103),   # 控件工具: 图像
    "ctrl_image_btn":   (45, 103),   # 控件工具: 图像按钮
    "ctrl_label":       (71, 103),   # 控件工具: 标签
    "ctrl_progress":    (149, 103),  # 控件工具: 进度条
    "ctrl_arc":         (175, 103),  # 控件工具: 圆弧进度条
    "ctrl_graded":      (201, 103),  # 控件工具: 分级图像
    "save":             (400, 74),   # 标准: 保存 (Ctrl+S)
    "test_screen":      (19, 74),    # 窗体编辑: 测试窗体 (Ctrl+T)
}

# 主菜单命令 ID（从 UICreator.exe RT_MENU 资源 128 提取）
MENU_COMMANDS = {
    "new_open_project": 57600, "save": 57603, "export_project": 57604,
    "exit": 57665, "undo": 57643, "redo": 57644, "cut": 57635, "copy": 57634,
    "paste": 57637, "delete": 32774, "snap_grid": 32776,
    "import_font_lib": 32845, "project_font_mgr": 32814,
    "control_list": 32788, "project_manager": 33288, "property_manager": 32825,
    "serial_sim_port": 33306, "encoding_utf8": 33321, "encoding_gb2312": 33322,
    "show_ruler": 230, "show_reference": 227, "clear_reference": 229,
}

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

# ---------- Win32 helpers ----------
def _text(hwnd, fn, length_fn):
    if length_fn is None:
        buf = ctypes.create_unicode_buffer(256)
        fn(hwnd, buf, 256)
        return buf.value
    n = length_fn(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    fn(hwnd, buf, n + 2)
    return buf.value

def win_title(hwnd):
    return _text(hwnd, user32.GetWindowTextW, user32.GetWindowTextLengthW)

def win_class(hwnd):
    return _text(hwnd, user32.GetClassNameW, None)

def win_pid(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value

def win_rect(hwnd):
    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return [int(r.left), int(r.top), int(r.right), int(r.bottom)]

_PROC_MAP = None
def proc_map():
    global _PROC_MAP
    if _PROC_MAP is not None:
        return _PROC_MAP
    m = {}
    try:
        r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                           encoding="gbk", errors="replace", timeout=8)
        for line in (r.stdout or "").splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[1].isdigit():
                m[int(parts[1])] = {"name": parts[0], "mem": parts[4] if len(parts) > 4 else ""}
    except Exception:
        pass
    _PROC_MAP = m
    return m

def proc_name(pid):
    return proc_map().get(pid, {}).get("name", "")

def proc_list():
    return [{"pid": pid, "name": v["name"], "mem": v["mem"]}
            for pid, v in proc_map().items() if "UICreator" in v["name"]]

def enum_windows(top_only=True, pid=None, name_sub=None, visible_only=False):
    res = []
    def cb(hwnd, lparam):
        try:
            r = win_rect(hwnd)
            if visible_only and not user32.IsWindowVisible(hwnd):
                return True
            if r and (r[2]-r[0]) <= 0:
                return True
            p = win_pid(hwnd)
            t = win_title(hwnd)
            c = win_class(hwnd)
            if pid and p != pid:
                return True
            if name_sub and name_sub.lower() not in t.lower():
                return True
            res.append({"hwnd": int(hwnd), "name": t, "class": c, "pid": p,
                        "process": proc_name(p) if p else "", "rect": r,
                        "visible": bool(user32.IsWindowVisible(hwnd))})
        except Exception:
            pass
        return True
    if top_only:
        user32.EnumWindows(WNDENUMPROC(cb), 0)
    else:
        # all descendants of desktop
        root = user32.GetDesktopWindow()
        user32.EnumChildWindows(root, WNDENUMPROC(cb), 0)
    return res

def uicreator_wins(name_sub=None):
    # Strictly match process name: an Explorer folder titled "UICreator" is NOT the app.
    ws = [w for w in enum_windows(top_only=True, visible_only=False)
          if w["process"].lower() in PROCESS_NAMES]
    if name_sub:
        ws = [w for w in ws if name_sub.lower() in (w["name"] or "").lower()]
    return ws

def find_uicreator_main(name_sub=None):
    ws = [w for w in uicreator_wins(name_sub) if w["visible"] and w["rect"] and (w["rect"][2]-w["rect"][0]) > 300]
    if not ws:
        # 进程列表是首次 tasklist 的快照；UICreator 在 MCP 启动后才打开时刷新一次
        global _PROC_MAP
        if _PROC_MAP is not None:
            _PROC_MAP = None
            ws = [w for w in uicreator_wins(name_sub) if w["visible"] and w["rect"] and (w["rect"][2]-w["rect"][0]) > 300]
    if not ws:
        return None
    ws.sort(key=lambda w: (w["rect"][2]-w["rect"][0])*(w["rect"][3]-w["rect"][1]), reverse=True)
    return ws[0]

def child_tree(hwnd, max_depth=5, limit=500):
    """Enumerate descendant windows with depth via parent chain."""
    all_children = []
    def cb(h, lparam):
        try:
            r = win_rect(h)
            all_children.append({
                "hwnd": int(h), "name": win_title(h), "class": win_class(h),
                "ctrl_id": int(user32.GetDlgCtrlID(h)),
                "rect": r, "visible": bool(user32.IsWindowVisible(h)),
                "enabled": bool(user32.IsWindowEnabled(h)),
                "parent": int(user32.GetParent(h) or 0),
            })
        except Exception:
            pass
        return True
    user32.EnumChildWindows(hwnd, WNDENUMPROC(cb), 0)
    # compute depth relative to hwnd
    parent_map = {x["hwnd"]: x["parent"] for x in all_children}
    def depth_of(h):
        d = 0
        cur = parent_map.get(h, 0)
        while cur and cur != hwnd and d < 20:
            cur = parent_map.get(cur, 0)
            d += 1
        return d if cur == hwnd else 99
    out = []
    for x in all_children:
        d = depth_of(x["hwnd"])
        if d <= max_depth and len(out) < limit:
            x["depth"] = d
            out.append(x)
    return out

def set_clipboard(text):
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    data = (text + "\0").encode("utf-16-le")
    h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h:
        raise RuntimeError("GlobalAlloc failed")
    ptr = kernel32.GlobalLock(h)
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(h)
    for _ in range(5):
        if user32.OpenClipboard(0):
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        user32.SetClipboardData(CF_UNICODETEXT, h)
    finally:
        user32.CloseClipboard()

VK = {
    "BACK": 0x08, "TAB": 0x09, "ENTER": 0x0D, "RETURN": 0x0D, "ESC": 0x1B,
    "SPACE": 0x20, "DELETE": 0x2E, "INS": 0x2D, "HOME": 0x24, "END": 0x23,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    VK[_c] = ord(_c)

def tap_vk(vk, down=0x0008, up=0x0002):
    user32.keybd_event(vk, 0, down, 0)
    time.sleep(0.02)
    user32.keybd_event(vk, 0, up, 0)
    time.sleep(0.02)

def send_hotkey(keys):
    """Syntax: ^s, ^+s, %f, {ENTER}, {F5}, %^s  (^=Ctrl, %=Alt, +=Shift)"""
    ctrl = "^" in keys
    alt = "%" in keys
    shift = "+" in keys
    body = keys.replace("^", "").replace("%", "").replace("+", "")
    if ctrl: user32.keybd_event(0x11, 0, 0, 0)
    if alt: user32.keybd_event(0x12, 0, 0, 0)
    if shift: user32.keybd_event(0x10, 0, 0, 0)
    time.sleep(0.03)
    tok = body.strip("{}").upper() if body.startswith("{") else body.upper()
    vk = VK.get(tok, ord(tok[0]) if tok else 0)
    if vk:
        tap_vk(vk)
    if shift: user32.keybd_event(0x10, 0, 0x0002, 0)
    if alt: user32.keybd_event(0x12, 0, 0x0002, 0)
    if ctrl: user32.keybd_event(0x11, 0, 0x0002, 0)
    return {"sent": keys, "vk": vk, "ctrl": ctrl, "alt": alt, "shift": shift}

def mouse_click(x, y, button="left", double=False):
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.06)
    down, up = ((0x0002, 0x0004) if button == "left" else (0x0008, 0x0010))
    for _ in range(2 if double else 1):
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(up, 0, 0, 0, 0)
        if double:
            time.sleep(0.06)

def focus_window(hwnd):
    try:
        # 仅最小化时还原；对最大化窗口调 SW_RESTORE 会把它变成小窗，导致既有坐标全部失效
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.15)
    except Exception:
        pass

# ---------- Fast message-layer helpers ----------
def anchor_screen(key, main=None):
    """Convert a main-window-relative toolbar anchor to absolute screen coords."""
    main = main or find_uicreator_main()
    if not main or not main["rect"] or key not in REL_ANCHORS:
        return None
    dx, dy = REL_ANCHORS[key]
    return (main["rect"][0] + dx, main["rect"][1] + dy)

def find_child(hwnd, ctrl_id=None, name=None, class_name=None, visible_only=True):
    for n in child_tree(hwnd, max_depth=12, limit=3000):
        if ctrl_id is not None and n["ctrl_id"] != int(ctrl_id):
            continue
        if name and name.lower() not in (n["name"] or "").lower():
            continue
        if class_name and class_name.lower() not in (n["class"] or "").lower():
            continue
        if visible_only and not n["visible"]:
            continue
        return n
    return None

def find_window_by_title(title_sub, process_only=True):
    for w in enum_windows(top_only=True, visible_only=True):
        if process_only and w["process"].lower() not in PROCESS_NAMES:
            continue
        if title_sub.lower() in (w["name"] or "").lower():
            return w
    return None

def find_canvas(main=None):
    main = main or find_uicreator_main()
    if not main:
        return None
    for n in child_tree(main["hwnd"], max_depth=8, limit=3000):
        if n["class"] == "AfxWnd140su" and n["name"] == "WidgetCanvas" and n["rect"]:
            return n["rect"]
    return None

def msg_send(hwnd, msg, wparam=0, lparam=0, text=None):
    """SendMessageW; `text` is marshalled as a UTF-16 buffer (safe across processes)."""
    if text is not None:
        buf = ctypes.create_unicode_buffer(text + "\0")
        lparam = ctypes.addressof(buf)
    return user32.SendMessageW(hwnd, msg, int(wparam), int(lparam))

def post_command(cmd_id, hwnd=None):
    hwnd = hwnd or (find_uicreator_main() or {}).get("hwnd")
    if not hwnd:
        return False
    return bool(user32.PostMessageW(hwnd, WM_COMMAND, int(cmd_id), 0))

# ---------- Tools ----------
def t_status(args):
    global _PROC_MAP
    _PROC_MAP = None
    procs = proc_list()
    wins = uicreator_wins()
    return {"running": bool(procs or wins), "processes": procs,
            "windows": [{"name": w["name"], "pid": w["pid"], "class": w["class"],
                         "rect": w["rect"], "visible": w["visible"]} for w in wins]}

def t_launch(args):
    st = t_status({})
    if st["windows"] or st["processes"]:
        return {"launched": False, "already_running": True, **st}
    if not os.path.isfile(UICREATOR_EXE):
        return {"launched": False, "error": "UICreator.exe not found: %s (set the UICREATOR_EXE environment variable to your install path)" % UICREATOR_EXE}
    subprocess.Popen([UICREATOR_EXE], cwd=os.path.dirname(UICREATOR_EXE))
    for _ in range(30):
        time.sleep(1)
        w = find_uicreator_main()
        if w:
            return {"launched": True, "main_window": w, **t_status({})}
    return {"launched": True, "warning": "process started, main window not ready", **t_status({})}

def t_windows(args):
    ws = enum_windows(top_only=True, visible_only=bool(args.get("visible_only", True)))
    return {"count": len(ws), "windows": ws}

def t_tree(args):
    w = find_uicreator_main(args.get("window_name"))
    if not w:
        return {"error": "UICreator main window not found", "status": t_status({})}
    nodes = child_tree(w["hwnd"], max_depth=int(args.get("max_depth", 5)),
                       limit=int(args.get("limit", 500)))
    name_sub = args.get("filter")
    if name_sub:
        nodes = [n for n in nodes if name_sub.lower() in (n["name"] or "").lower()
                 or name_sub.lower() in (n["class"] or "").lower()]
    return {"window": w, "count": len(nodes), "nodes": nodes}

def t_screenshot(args):
    from PIL import ImageGrab
    path = args.get("path") or os.path.join(SHOT_DIR, "shot_%d.png" % int(time.time()*1000))
    box = args.get("bbox")
    hwnd = args.get("hwnd")
    if hwnd and not box:
        box = win_rect(int(hwnd))
    if args.get("window", True) and not box:
        w = find_uicreator_main(args.get("window_name"))
        if w:
            box = w["rect"]
    im = ImageGrab.grab(bbox=tuple(box) if box else None, all_screens=True)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    im.save(path)
    return {"path": path, "size": list(im.size), "bbox": box}

def t_click(args):
    x, y = int(args["x"]), int(args["y"])
    if args.get("focus", False):
        w = find_uicreator_main()
        if w: focus_window(w["hwnd"])
    mouse_click(x, y, args.get("button", "left"), bool(args.get("double", False)))
    return {"clicked": [x, y], "button": args.get("button", "left"),
            "double": bool(args.get("double", False))}

def t_click_element(args):
    w = find_uicreator_main(args.get("window_name"))
    if not w:
        return {"error": "UICreator main window not found"}
    nodes = child_tree(w["hwnd"], max_depth=12, limit=2000)
    hits = []
    for n in nodes:
        if args.get("name") and args["name"].lower() not in (n["name"] or "").lower():
            continue
        if args.get("class") and args["class"].lower() not in (n["class"] or "").lower():
            continue
        if args.get("ctrl_id") is not None and n["ctrl_id"] != int(args["ctrl_id"]):
            continue
        hits.append(n)
    occ = int(args.get("occurrence", 0))
    if occ >= len(hits):
        return {"error": "element not found", "matches": len(hits),
                "hint": [{"name": h["name"], "class": h["class"], "rect": h["rect"]} for h in hits[:15]]}
    n = hits[occ]
    r = n["rect"]
    if not r:
        return {"error": "element has no rect", "element": n}
    cx, cy = (r[0]+r[2])//2, (r[1]+r[3])//2
    mouse_click(cx, cy, args.get("button", "left"), bool(args.get("double", False)))
    return {"clicked": n, "at": [cx, cy], "matches": len(hits)}

def t_type(args):
    text = args.get("text", "")
    if args.get("paste", True):
        set_clipboard(text)
        send_hotkey("^v")
        return {"typed": text, "method": "clipboard"}
    # ascii fallback via keybd_event
    for ch in text:
        vk = VK.get(ch.upper(), ord(ch) if ch.isascii() else 0)
        if vk:
            tap_vk(vk)
    return {"typed": text, "method": "keybd"}

def t_hotkey(args):
    return send_hotkey(args.get("keys", ""))

def t_drag(args):
    x1, y1, x2, y2 = [int(args[k]) for k in ("x1", "y1", "x2", "y2")]
    user32.SetCursorPos(x1, y1)
    time.sleep(0.08)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.08)
    steps = max(5, int(max(abs(x2-x1), abs(y2-y1)) / 20))
    for i in range(1, steps+1):
        user32.SetCursorPos(x1 + (x2-x1)*i//steps, y1 + (y2-y1)*i//steps)
        time.sleep(0.015)
    time.sleep(0.05)
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    return {"dragged": [x1, y1, x2, y2]}

def t_wait(args):
    time.sleep(min(30, float(args.get("seconds", 1))))
    return {"waited": args.get("seconds", 1)}

def t_focus(args):
    w = find_uicreator_main(args.get("window_name"))
    if not w:
        return {"error": "UICreator main window not found"}
    focus_window(w["hwnd"])
    return {"focused": w}

def t_command(args):
    """Post WM_COMMAND directly to UICreator main window (sub-millisecond)."""
    cmd = args.get("cmd_id")
    if cmd is None:
        cmd = MENU_COMMANDS.get(args.get("cmd", ""))
    if cmd is None:
        return {"error": "unknown command", "available": MENU_COMMANDS}
    w = find_uicreator_main(args.get("window_name"))
    if not w:
        return {"error": "UICreator main window not found"}
    ok = post_command(int(cmd), w["hwnd"])
    return {"posted": ok, "cmd_id": int(cmd), "hwnd": w["hwnd"]}

def t_send_message(args):
    """Send a Win32 message directly to a control (no mouse, no focus, no coords)."""
    w = find_uicreator_main(args.get("window_name"))
    if not w:
        return {"error": "UICreator main window not found"}
    hwnd = args.get("hwnd")
    if not hwnd:
        n = find_child(w["hwnd"], ctrl_id=args.get("ctrl_id"), name=args.get("name"),
                       class_name=args.get("class"), visible_only=False)
        hwnd = n["hwnd"] if n else w["hwnd"]
    msg = args["msg"]
    if isinstance(msg, str):
        aliases = {"WM_COMMAND": WM_COMMAND, "WM_SETTEXT": WM_SETTEXT,
                   "WM_GETTEXT": WM_GETTEXT, "BM_CLICK": BM_CLICK}
        key = msg.upper()
        msg = aliases[key] if key in aliases else int(msg, 0)
    msg = int(msg)
    wparam = int(args.get("wparam", 0))
    text = args.get("text")
    if msg == WM_GETTEXT:
        buf = ctypes.create_unicode_buffer(2048)
        n = user32.SendMessageW(int(hwnd), msg, 2048, ctypes.addressof(buf))
        return {"hwnd": int(hwnd), "msg": msg, "length": n, "text": buf.value}
    r = msg_send(int(hwnd), msg, wparam, int(args.get("lparam", 0)), text)
    return {"hwnd": int(hwnd), "msg": msg, "wparam": wparam, "result": r,
            "text": text if text is not None else None}

def t_ui_tree(args):
    """Read tree-view item names of a single HWND via UIA (fast, no desktop-wide enum)."""
    import threading
    hwnd = args.get("hwnd")
    if not hwnd:
        w = find_uicreator_main(args.get("window_name"))
        if not w:
            return {"error": "UICreator main window not found"}
        n = find_child(w["hwnd"], class_name="SysTreeView32")
        hwnd = n["hwnd"] if n else w["hwnd"]
    out = {}
    def run():
        import uiautomation as auto
        c = auto.ControlFromHandle(int(hwnd))
        names = []
        def walk(node, depth=0):
            if depth > 4 or len(names) > 300:
                return
            for ch in node.GetChildren():
                if ch.Name:
                    names.append(ch.Name)
                walk(ch, depth + 1)
        walk(c)
        out["items"] = names
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout=float(args.get("timeout", 8)))
    if th.is_alive():
        return {"error": "UIA timeout", "hwnd": int(hwnd)}
    return {"hwnd": int(hwnd), "count": len(out.get("items", [])),
            "items": out.get("items", [])[:int(args.get("limit", 200))]}

def t_command_reference(args):
    return {"menu_commands": MENU_COMMANDS, "relative_anchors": REL_ANCHORS,
            "dialogs": {
                "界面名称": {"Edit_name": 1000, "Edit_desc": 1076, "OK": 1, "Cancel": 2},
                "打开/新建工程向导": {"new_blank": 1085, "open_project": 1084,
                                     "open_last": 1087, "finish": 12325, "cancel": 2},
            },
            "canvas": "WidgetCanvas (AfxWnd140su, ctrl_id=777), 1:1 mapping at 100% zoom"}

def t_create_screen(args):
    """Create a new screen: click '新增界面' via dynamic anchor, set name via WM_SETTEXT, confirm via BM_CLICK."""
    name = args.get("name", "")
    desc = args.get("desc", "")
    if not name:
        return {"error": "name is required"}
    main = find_uicreator_main()
    if not main:
        return {"error": "UICreator main window not found"}
    pt = anchor_screen("create_screen", main)
    if not pt:
        return {"error": "create_screen anchor missing"}
    focus_window(main["hwnd"])
    mouse_click(*pt)
    dlg = None
    for _ in range(30):
        time.sleep(0.1)
        dlg = find_window_by_title("界面名称")
        if dlg:
            break
    if not dlg:
        return {"error": "界面名称 dialog did not appear", "clicked": pt}
    edit_name = find_child(dlg["hwnd"], ctrl_id=1000, class_name="Edit")
    edit_desc = find_child(dlg["hwnd"], ctrl_id=1076, class_name="Edit")
    ok_btn = find_child(dlg["hwnd"], ctrl_id=1, class_name="Button")
    if not edit_name:
        return {"error": "name Edit(1000) not found",
                "nodes": child_tree(dlg["hwnd"], max_depth=4, limit=50)}
    msg_send(edit_name["hwnd"], WM_SETTEXT, 0, text=name)
    if desc and edit_desc:
        msg_send(edit_desc["hwnd"], WM_SETTEXT, 0, text=desc)
    if args.get("dry_run"):
        return {"dry_run": True, "dialog": dlg["name"], "name": name, "desc": desc,
                "name_hwnd": edit_name["hwnd"]}
    if ok_btn:
        user32.SendMessageW(ok_btn["hwnd"], BM_CLICK, 0, 0)
    else:
        post_command(1, dlg["hwnd"])
    time.sleep(0.3)
    return {"created": name, "desc": desc,
            "dialog_closed": find_window_by_title("界面名称") is None}

def t_add_picture_at(args):
    """Place an '图像' picture control at (x,y) on the canvas."""
    main = find_uicreator_main()
    canvas = find_canvas(main)
    if not main or not canvas:
        return {"error": "WidgetCanvas not found"}
    x, y = int(args["x"]), int(args["y"])
    w, h = int(args.get("w", 0)), int(args.get("h", 0))
    cw, ch = canvas[2] - canvas[0], canvas[3] - canvas[1]
    if not (0 <= x < cw and 0 <= y < ch):
        return {"error": "coordinates outside %dx%d canvas" % (cw, ch), "x": x, "y": y}
    pt = anchor_screen("ctrl_image", main)
    focus_window(main["hwnd"])
    mouse_click(*pt)
    time.sleep(0.15)
    sx, sy = canvas[0] + x, canvas[1] + y
    if w > 0 and h > 0:
        t_drag({"x1": sx, "y1": sy, "x2": sx + w, "y2": sy + h})
    else:
        mouse_click(sx, sy)
    return {"placed_at": [x, y], "size": [w, h], "screen": [sx, sy],
            "anchor": pt, "canvas": canvas,
            "note": "picture resource binding is set via property view; not modified"}

# ---------- Property grid (Afx:PropList, self-drawn) ----------
PROP_ROW_H = 23
PROP_ROWS_PICTURE = {
    "名称": 1, "有效性": 2, "可见性": 3, "允许聚焦": 4,
    "位置": 5, "左位置": 6, "上位置": 7, "右位置": 8, "下位置": 9,
    "尺寸": 10, "宽度": 11, "高度": 12, "控件ID": 13, "消除水波纹": 14,
    "图片路径": 15, "图像缩放": 16, "图像数据压缩": 17, "色彩格式": 18,
    "图像重着色": 19, "图像对齐": 20,
}

def find_prop_list():
    main = find_uicreator_main()
    if not main:
        return None
    nodes = child_tree(main["hwnd"], max_depth=8, limit=2000)
    for n in nodes:
        if "Afx:PropList" in (n["class"] or "") and n["visible"] and n["rect"]:
            return n
    return None

def prop_row_y(prop, row_index):
    return prop["rect"][1] + 11 + PROP_ROW_H * int(row_index)

def in_place_edit(prop):
    for n in child_tree(prop["hwnd"], max_depth=3, limit=200):
        if n["class"] == "Edit" and n["visible"] and n["parent"] == prop["hwnd"]:
            return n
    return None

def t_property_row(args):
    """Read or write a property row of the currently selected control by name/row index."""
    prop = find_prop_list()
    if not prop:
        return {"error": "property view (Afx:PropList) not found"}
    label = args.get("label")
    idx = args.get("row_index")
    if idx is None:
        idx = PROP_ROWS_PICTURE.get(label)
    if idx is None:
        return {"error": "unknown property label", "known": PROP_ROWS_PICTURE}
    y = prop_row_y(prop, idx)
    x = prop["rect"][0] + 250
    ed = None
    for _ in range(4):
        mouse_click(x, y)
        time.sleep(0.16)
        ed = in_place_edit(prop)
        if ed:
            break
    if not ed:
        return {"error": "no in-place editor", "label": label, "row_index": idx, "at": [x, y]}
    buf = ctypes.create_unicode_buffer(2048)
    user32.SendMessageW(ed["hwnd"], WM_GETTEXT, 2048, ctypes.addressof(buf))
    old = buf.value
    value = args.get("value")
    if value is None or args.get("dry_run"):
        return {"label": label, "row_index": idx, "at": [x, y], "hwnd": ed["hwnd"], "value": old}
    msg_send(ed["hwnd"], WM_SETTEXT, 0, 0, str(value))
    send_hotkey("{ENTER}")
    time.sleep(0.1)
    return {"label": label, "row_index": idx, "old": old, "value": str(value), "hwnd": ed["hwnd"]}

def t_bind_picture(args):
    """Bind an image file to the currently selected picture control via the '...' file dialog."""
    path = args.get("path")
    if not path:
        return {"error": "path required"}
    if args.get("dry_run"):
        return {"dry_run": True, "path": path}
    prop = find_prop_list()
    if not prop:
        return {"error": "property view (Afx:PropList) not found"}
    y = prop_row_y(prop, PROP_ROWS_PICTURE["图片路径"])
    ed0 = None
    for _ in range(4):
        mouse_click(prop["rect"][0] + 250, y)
        time.sleep(0.16)
        ed0 = in_place_edit(prop)
        if ed0:
            break
    if not ed0:
        return {"error": "picture-path row did not activate", "row_y": y}
    mouse_click(prop["rect"][2] - 14, y)
    time.sleep(0.1)
    dlg = None
    for _ in range(30):
        for w in uicreator_wins():
            if w["name"] == "打开" and w["class"] == "#32770":
                dlg = w
                break
        if dlg:
            break
        time.sleep(0.1)
    if not dlg:
        return {"error": "file open dialog did not appear", "row_y": y}
    time.sleep(0.7)  # let the shell file dialog finish initialising
    closed = False
    for _attempt in range(3):
        nodes = child_tree(dlg["hwnd"], max_depth=8, limit=500)
        edit = next((n for n in nodes if n["ctrl_id"] == 1148 and n["class"] == "Edit"), None)
        btn = next((n for n in nodes if n["ctrl_id"] == 1 and n["class"] == "Button"), None)
        if not edit or not btn:
            time.sleep(0.4)
            continue
        msg_send(edit["hwnd"], WM_SETTEXT, 0, 0, str(path))
        time.sleep(0.25)
        buf = ctypes.create_unicode_buffer(2048)
        user32.SendMessageW(edit["hwnd"], WM_GETTEXT, 2048, ctypes.addressof(buf))
        if buf.value != str(path):
            time.sleep(0.3)
            continue
        msg_send(btn["hwnd"], BM_CLICK)
        for _ in range(15):
            if not any(w["hwnd"] == dlg["hwnd"] for w in uicreator_wins()):
                closed = True
                break
            time.sleep(0.1)
        if closed:
            break
        time.sleep(0.3)
    if not closed:
        return {"error": "open dialog did not close", "dlg": dlg["hwnd"]}
    time.sleep(0.35)
    bound = None
    for _ in range(4):
        mouse_click(prop["rect"][0] + 250, y)
        time.sleep(0.16)
        ed = in_place_edit(prop)
        if ed:
            buf = ctypes.create_unicode_buffer(2048)
            user32.SendMessageW(ed["hwnd"], WM_GETTEXT, 2048, ctypes.addressof(buf))
            bound = buf.value
            if bound:
                break
    return {"bound": bound, "requested": path, "dialog_hwnd": dlg["hwnd"], "closed": closed}

# ---------- .suiproj direct editing (免鼠标，直接改工程容器) ----------
_SUI_PY = None

def _sui_inproc():
    """当前解释器能否直接 import suiproj_tool（需要 zstandard）。"""
    return importlib.util.find_spec("zstandard") is not None

def _find_sui_python():
    global _SUI_PY
    if _SUI_PY:
        return _SUI_PY
    cands = [os.environ.get("UICREATOR_SUI_PYTHON"), shutil.which("python"),
             shutil.which("python3"),
             os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python313\python.exe"),
             os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python312\python.exe"),
             os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python311\python.exe")]
    for c in cands:
        if not c or not os.path.exists(c):
            continue
        if os.path.abspath(c).lower() == os.path.abspath(sys.executable).lower():
            continue
        try:
            r = subprocess.run([c, "-c", "import zstandard"], capture_output=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0:
                _SUI_PY = c
                return c
        except Exception:
            pass
    return None

def sui_call(op, payload):
    """执行 suiproj_mcp 操作：优先进程内；当前 Python 缺 zstandard 时用外部 Python 子进程。"""
    if _sui_inproc():
        if HERE_DIR not in sys.path:
            sys.path.insert(0, HERE_DIR)
        import suiproj_mcp
        return suiproj_mcp.OPS[op](payload)
    py = _find_sui_python()
    if not py:
        raise RuntimeError("当前 MCP Python 缺少 zstandard，且找不到可用的外部 Python（可 pip install zstandard 或设置环境变量 UICREATOR_SUI_PYTHON）")
    fd, pj = tempfile.mkstemp(suffix=".json", prefix="sui_")
    os.close(fd)
    try:
        with open(pj, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        r = subprocess.run([py, os.path.join(HERE_DIR, "suiproj_mcp.py"), op, pj],
                           capture_output=True, timeout=300,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = r.stdout.decode("utf-8", "replace").strip()
        if not out:
            raise RuntimeError("suiproj_mcp 无输出: " + r.stderr.decode("utf-8", "replace")[-500:])
        data = json.loads(out)
        if not data.get("ok"):
            raise ValueError(data.get("error", "unknown error"))
        return data["result"]
    finally:
        try:
            os.remove(pj)
        except Exception:
            pass

def t_suiproj_info(args):
    """读取 .suiproj：面板尺寸、图片资源、页面/控件(含 id 与 gb_id)、下一个可用 ID。"""
    if not args.get("project"):
        return {"error": "project is required (.suiproj 路径)"}
    return sui_call("info", {"project": args["project"]})

def t_svg2png(args):
    """SVG -> PNG（Edge headless 按 dpr 渲染，再 LANCZOS 缩到 out_width/out_height）。"""
    if not args.get("svg") or not args.get("png"):
        return {"error": "svg and png are required"}
    return sui_call("svg2png", dict(args))

def t_suiproj_apply(args):
    """按 spec JSON（images + stages + widgets）批量写 .suiproj。"""
    if not args.get("project") or args.get("spec") is None:
        return {"error": "project and spec are required"}
    payload = {"project": args["project"], "spec": args["spec"],
               "base_dir": args.get("base_dir"), "backup": bool(args.get("backup", False)),
               "dry_run": bool(args.get("dry_run", False))}
    return sui_call("apply", payload)

def t_suiproj_add_widget(args):
    if not args.get("project") or not args.get("stage") or not args.get("widget"):
        return {"error": "project, stage and widget are required"}
    return sui_call("add_widget", {"project": args["project"], "stage": args["stage"],
                                   "widget": args["widget"], "before": args.get("before"),
                                   "backup": bool(args.get("backup", False))})

def t_suiproj_update_widget(args):
    if not args.get("project") or not args.get("stage") or not args.get("name") or not args.get("widget"):
        return {"error": "project, stage, name and widget are required"}
    return sui_call("update_widget", {"project": args["project"], "stage": args["stage"],
                                      "name": args["name"], "widget": args["widget"],
                                      "backup": bool(args.get("backup", False))})

# ---------- 测试窗体 代码生成 + 同步到固件工程 ----------
def resolve_proj_dir(args):
    """生成输出目录：<suiproj 所在目录>/<工程名>/ （传 project / proj_dir，或从主窗口标题推默认 Documents/Synwit 路径）。"""
    if args.get("proj_dir"):
        return os.path.abspath(args["proj_dir"])
    if args.get("project"):
        pj = os.path.abspath(args["project"])
        return os.path.join(os.path.dirname(pj), os.path.splitext(os.path.basename(pj))[0])
    main = find_uicreator_main(args.get("window_name"))
    title = (main or {}).get("name") or ""
    if ".suiproj" in title:
        stem = title.split(".suiproj")[0].strip()
        cand = os.path.join(os.path.expanduser("~"), "Documents", "Synwit", stem, stem)
        if os.path.isdir(cand):
            return cand
    return None

def _find_by_uia(hwnd, name, timeout=4.0, max_depth=16):
    """在 hwnd 的 UIA 树里找精确 Name 的控件，返回 (type, l, t, r, b)。"""
    import threading
    out = {}
    def run():
        import uiautomation as auto
        root = auto.ControlFromHandle(int(hwnd))
        res = []
        def walk(node, depth=0):
            if depth > max_depth or res:
                return
            for ch in node.GetChildren():
                try:
                    if (ch.Name or "") == name:
                        b = ch.BoundingRectangle
                        res.append((ch.ControlTypeName, int(b.left), int(b.top), int(b.right), int(b.bottom)))
                        return
                except Exception:
                    pass
                walk(ch, depth + 1)
                if res:
                    return
        walk(root)
        out["hit"] = res[0] if res else None
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    return out.get("hit")

def _processing_dialog():
    for w in uicreator_wins():
        nm = w["name"] or ""
        if w["visible"] and ("请等待" in nm or "正在处理" in nm or "处理中" in nm):
            return w
    return None

def _fmt_mtime(p):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(p)))

def scan_generated_dir(proj_dir, since=None):
    """扫描代码生成目录：ui.bin、ui_src 根部 .c、appkit 头文件宏、app.c 注册表、data 大小。"""
    ui_src = os.path.join(proj_dir, "ui_src")
    appkit = os.path.join(ui_src, "appkit")
    out = {"ui_bin": None, "ui_src_root_c": [], "refreshed": [], "screens": {},
           "registered_callbacks": [], "data": []}
    ub = os.path.join(proj_dir, "ui.bin")
    if os.path.exists(ub):
        out["ui_bin"] = {"size": os.path.getsize(ub), "mtime": _fmt_mtime(ub)}
    if os.path.isdir(ui_src):
        out["ui_src_root_c"] = sorted(f for f in os.listdir(ui_src)
                                      if f.endswith(".c") and os.path.isfile(os.path.join(ui_src, f)))
    if since:
        cand = [ub] + glob.glob(os.path.join(ui_src, "*.c")) + glob.glob(os.path.join(appkit, "*.c")) \
            + glob.glob(os.path.join(appkit, "*.h")) + glob.glob(os.path.join(appkit, "screens", "*.h")) \
            + glob.glob(os.path.join(appkit, "data", "*.c"))
        for fp in cand:
            if os.path.exists(fp) and os.path.getmtime(fp) >= since:
                out["refreshed"].append(os.path.relpath(fp, proj_dir).replace("\\", "/"))
    sid_p = os.path.join(appkit, "screen_id.h")
    if os.path.exists(sid_p):
        txt = open(sid_p, encoding="utf-8", errors="replace").read()
        for m in re.finditer(r'#define\s+(\w+)\s+(\d+)\s*/\*\s*name:\s*([^\s*]+)', txt):
            out["screens"].setdefault(m.group(3), {"macro": m.group(1), "screen_id": int(m.group(2)),
                                                   "widgets": {}})
    scr_dir = os.path.join(appkit, "screens")
    if os.path.isdir(scr_dir):
        for f in sorted(os.listdir(scr_dir)):
            if not f.endswith(".h"):
                continue
            txt = open(os.path.join(scr_dir, f), encoding="utf-8", errors="replace").read()
            ws = {}
            for m in re.finditer(r'#define\s+(\w+)\s+(\d+)\s*/\*\s*(.*?)\s*\(TYPE:(\w+)\)', txt):
                ws[m.group(1)] = {"id": int(m.group(2)), "widget": m.group(3), "type": m.group(4)}
            out["screens"].setdefault(f[:-2], {})["widgets"] = ws
    appc = os.path.join(appkit, "app.c")
    if os.path.exists(appc):
        txt = open(appc, encoding="utf-8", errors="replace").read()
        out["registered_callbacks"] = [list(x) for x in
                                       re.findall(r'SCREEN_BIND\(\s*(\w+)\s*,\s*(\w+)\s*\)', txt)]
    data_dir = os.path.join(appkit, "data")
    if os.path.isdir(data_dir):
        out["data"] = [{"file": f, "size": os.path.getsize(os.path.join(data_dir, f))}
                       for f in sorted(os.listdir(data_dir)) if f.endswith(".c")]
    return out

def t_generate_code(args):
    """点击「测试窗体」(Ctrl+T) 触发生成：<proj_dir>/ui.bin + ui_src/*.c + ui_src/appkit/*。"""
    main = find_uicreator_main(args.get("window_name"))
    if not main:
        return {"error": "UICreator main window not found"}
    proj_dir = resolve_proj_dir(args)
    wait_s = min(180.0, float(args.get("wait", 90)))
    focus_window(main["hwnd"])
    time.sleep(0.3)
    hit = _find_by_uia(main["hwnd"], "测试窗体")
    used = "uia"
    if hit and hit[3] > hit[1] and hit[4] > hit[2]:
        cx, cy = (hit[1] + hit[3]) // 2, (hit[2] + hit[4]) // 2
    else:
        pt = anchor_screen("test_screen", main)
        if not pt:
            return {"error": "测试窗体按钮未找到（UIA 与工具栏锚点均失败）"}
        cx, cy = pt
        used = "anchor"
    t0 = time.time()
    mouse_click(cx, cy)
    dialog_seen = False
    dialog_title = None
    completed = False
    deadline = t0 + wait_s
    while time.time() < deadline:
        time.sleep(0.12)
        dlg = _processing_dialog()
        if dlg:
            dialog_seen = True
            dialog_title = dlg["name"]
            continue
        if dialog_seen:
            completed = True
            break
        if proj_dir and time.time() - t0 > 1.5:
            ub = os.path.join(proj_dir, "ui.bin")
            if os.path.exists(ub) and os.path.getmtime(ub) >= t0 - 1:
                completed = True
                break
    if completed:
        time.sleep(0.5)
    rep = {"clicked_at": [cx, cy], "click_method": used, "dialog_seen": dialog_seen,
           "dialog_title": dialog_title, "completed": completed,
           "elapsed": round(time.time() - t0, 2), "proj_dir": proj_dir}
    if proj_dir and os.path.isdir(proj_dir):
        rep.update(scan_generated_dir(proj_dir, since=t0 - 1))
    else:
        rep["note"] = "未定位到生成目录；传 project=...suiproj 或 proj_dir=... 可返回文件清单"
    return rep

def _sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def t_sync_to_firmware(args):
    """把生成目录的 ui_src/appkit 同步到固件工程 ui_src/appkit：
    备份 → 覆盖(appkit) → 检查目标 ui_src 根部现有 .c（只新增缺失的，已存在的一律不覆盖）→ 检查 eide.yml/*.uvprojx 是否列了各根 .c。"""
    target = args.get("target_ui_src")
    if not target:
        return {"error": "target_ui_src is required（固件工程 src/apps/ui_src 路径）"}
    target = os.path.abspath(target)
    proj_dir = resolve_proj_dir(args)
    if not proj_dir:
        return {"error": "无法确定生成目录：请传 project=...suiproj 或 proj_dir=..."}
    gen_ui = os.path.join(proj_dir, "ui_src")
    gen_kit = os.path.join(gen_ui, "appkit")
    if not os.path.isfile(os.path.join(gen_kit, "app.c")):
        return {"error": "生成目录不存在或尚未生成：%s（先运行 uicreator_generate_code）" % gen_ui}
    dst_kit = os.path.join(target, "appkit")
    if not os.path.isdir(dst_kit):
        return {"error": "目标 appkit 目录不存在: %s" % dst_kit}
    dry = bool(args.get("dry_run", False))
    do_backup = bool(args.get("backup", True))
    copy_new = bool(args.get("copy_new_root_c", True))
    rep = {"proj_dir": proj_dir, "target_ui_src": target, "dry_run": dry, "backup_dir": None,
           "appkit": {"updated": [], "new": [], "same": 0},
           "root_c": {"existing_checked": [], "new_detected": [], "new_copied": [],
                      "customized_preserved": [], "overwritten": []},
           "build_config_checked": [], "build_config_missing": [], "warnings": []}
    if do_backup and not dry and os.path.isdir(dst_kit):
        bdir = args.get("backup_dir")
        if not bdir:
            bdir = os.path.join(HERE_DIR, "backups", "appkit_" + time.strftime("%Y%m%d_%H%M%S"))
        if os.path.exists(bdir):
            n = 1
            while os.path.exists("%s_%d" % (bdir, n)):
                n += 1
            bdir = "%s_%d" % (bdir, n)
        os.makedirs(os.path.dirname(os.path.abspath(bdir)), exist_ok=True)
        shutil.copytree(dst_kit, bdir)
        rep["backup_dir"] = bdir
    for root, dirs, files in os.walk(gen_kit):
        for f in sorted(files):
            sp = os.path.join(root, f)
            rel = os.path.relpath(sp, gen_kit)
            dp = os.path.join(dst_kit, rel)
            if os.path.exists(dp):
                if _sha256(sp) == _sha256(dp):
                    rep["appkit"]["same"] += 1
                else:
                    rep["appkit"]["updated"].append(rel.replace("\\", "/"))
                    if not dry:
                        shutil.copy2(sp, dp)
            else:
                rep["appkit"]["new"].append(rel.replace("\\", "/"))
                if not dry:
                    os.makedirs(os.path.dirname(dp), exist_ok=True)
                    shutil.copy2(sp, dp)
    gen_root_c = sorted(f for f in os.listdir(gen_ui)
                        if f.endswith(".c") and os.path.isfile(os.path.join(gen_ui, f)))
    # 硬约束：固件 apps\ui_src 根部已有的 .c 一律不覆盖（生成目录根部是空回调桩），只新增目标缺失的 .c
    rep["root_c"]["existing_checked"] = sorted(
        f for f in os.listdir(target) if f.endswith(".c") and os.path.isfile(os.path.join(target, f)))
    for f in gen_root_c:
        sp = os.path.join(gen_ui, f)
        dp = os.path.join(target, f)
        if not os.path.exists(dp):
            rep["root_c"]["new_detected"].append(f)
            if copy_new:
                if not dry:
                    shutil.copy2(sp, dp)
                rep["root_c"]["new_copied"].append(f)
        elif _sha256(sp) != _sha256(dp):
            rep["root_c"]["customized_preserved"].append(f)
    app_root = os.path.abspath(os.path.join(target, "..", "..", ".."))
    cfgs = []
    ey = os.path.join(app_root, ".eide", "eide.yml")
    if os.path.exists(ey):
        cfgs.append(ey)
    if os.path.isdir(app_root):
        for f in sorted(os.listdir(app_root)):
            if f.lower().endswith(".uvprojx"):
                cfgs.append(os.path.join(app_root, f))
    present_cs = [f for f in gen_root_c if os.path.exists(os.path.join(target, f))]
    for cfg in cfgs:
        rep["build_config_checked"].append(cfg)
        txt = open(cfg, encoding="utf-8", errors="replace").read()
        miss = [f for f in present_cs if f not in txt]
        if miss:
            rep["build_config_missing"].append({"file": cfg, "missing": miss})
    if rep["build_config_missing"]:
        rep["warnings"].append("有 .c 未列入构建配置（EIDE 的 ui_src 组 / Keil 工程 Sources 组）：需加入后重新编译")
    return rep

WORKFLOW_GUIDE = {
    "steps": [
        "1) 改 .suiproj 前先在 UICreator 里关闭该工程（或别在 UICreator 中保存），否则 UICreator 保存时会覆盖外部修改；改完再重新打开工程。",
        "2) uicreator_suiproj_info 查看现有页面/控件 id 与 gb_id、图片资源、面板尺寸。固件宏用的就是 gb_id：screen_id.h 的 SCREEN_X = stage gb_id，screens/X.h 的 WIDGET_Y = widget gb_id。改已有页面必须保留 gb_id。",
        "3) 画稿用 SVG 写：uicreator_svg2png 转 PNG（dpr=2 渲染后 LANCZOS 缩到目标输出尺寸）；PNG 文件名就是资源名（img 控件的 image 字段按资源名引用）。",
        "4) 新增页面/整图背景/控件：uicreator_suiproj_apply 传 spec（images + stages[widgets]），或 uicreator_suiproj_add_widget 逐个加。背景整图用 img 控件(scale=1, 0,0,面板宽高)；动态文字用 label 控件（text 可留空，固件里用 WIDGET_* 宏 set text）。",
        "5) 只改已有页面样式：uicreator_suiproj_update_widget 按 stage+控件名重建控件（id/gb_id 不变）；传完整属性字段（缺失字段回落默认值）。",
        "6) 字体：自定义 HarmonyOS Sans SC Regular 可用 12/16/20/28/32/40；系统字体 思源黑体 / 思源黑体(粗) 等可用 48。label 框要留足宽高（超出会被裁剪）。",
        "7) 重新打开 UICreator 让工程可见（启动很慢，几分钟），确认渲染；也可直接进下一步。",
        "8) uicreator_generate_code 点击工具栏「测试窗体」(等价 Ctrl+T)：输出 <suiproj 目录>/<工程名>/ui.bin 与 ui_src/*.c(每页回调桩)、ui_src/appkit/{app.c,app.h,screen_id.h,screens/*.h,data/ui_data*.c}，并备份 backup/*.dat。注意：每次生成都会重写 ui_src 根部 .c 空桩，业务逻辑别写在这些桩里（或拷回时只取 appkit）。",
        "9) uicreator_sync_to_firmware 传 target_ui_src=固件 src/apps/ui_src：自动备份旧 appkit → 用生成的 appkit 覆盖 → 检查目标 ui_src 现有 .c 后只新增目标缺失的 .c；绝对禁止用生成的 ui_src 根部 .c 覆盖固件 apps\\ui_src 已有 .c（生成的是空桩，固件里是业务代码，existing_checked / customized_preserved 可核对）→ 检查 EIDE .eide/eide.yml 与 *.uvprojx 是否列了新增 .c（build_config_missing 给出手动要加的项）。",
        "10) 固件里实现页面回调（如 <页>_start 等）时，用 appkit/screens/<页>.h 的 WIDGET_* 宏做控件 id，appkit/screen_id.h 的 SCREEN_* 做切屏 id。",
    ],
    "gotchas": [
        "硬约束：禁止用 UI 编辑器生成的 <工程>\\ui_src\\*.c 覆盖固件 apps\\ui_src 下的 .c（生成的根部 .c 是空回调桩）；必须先检查目标 apps\\ui_src 现有 .c，只做新增文件，已存在的一律保留。appkit 目录可以覆盖。",
        "UICreator 启动/加载大工程非常慢（几分钟）；生成代码只需点「测试窗体」，不依赖选中左侧页面树。",
        "生成目录根部 <页>.c 是空回调桩且每次生成都会被重写；固件 ui_src 根部的同名文件通常是含业务逻辑的定制版本（体积远大于生成的桩），只拷 appkit 与目标里真正缺失的 .c。",
        "UIA 找 测试窗体 按钮：ButtonControl Name='测试窗体'，rect 约 (10,54,35,78)（150% 缩放下逻辑坐标），点击其中心即可。",
        "统计生成文件大小/哈希时请用 Python os.stat / hashlib 核对（部分挂载盘下 ls 显示的大小可能有偏差）。",
        "EIDE 的 .eide/eide.yml 与 Keil *.uvprojx 的 ui_src 源码列表是显式枚举，不自动 glob；新增页面的 .c 必须手动加入。",
    ],
    "tools": {
        "uicreator_suiproj_info": "读工程结构与 ID",
        "uicreator_svg2png": "SVG 画稿转 PNG",
        "uicreator_suiproj_apply": "按 spec 批量加图片/页面/控件",
        "uicreator_suiproj_add_widget": "给已有页面加控件",
        "uicreator_suiproj_update_widget": "改已有控件(保留id/gb_id)",
        "uicreator_generate_code": "点测试窗体生成 ui.bin + ui_src",
        "uicreator_sync_to_firmware": "备份+覆盖 appkit+补拷新增 .c+检查构建配置",
    },
}

def t_workflow_guide(args):
    """返回整套操作步骤与踩坑记录（.suiproj 直接编辑 → 测试窗体生成 → 同步固件工程）。"""
    return WORKFLOW_GUIDE

TOOLS = {
    "uicreator_status": {"description": "检查 UICreator 进程与主窗口状态",
        "inputSchema": {"type": "object", "properties": {}}, "fn": t_status},
    "uicreator_launch": {"description": "启动 Synwit UICreator（已运行则不重复启动）",
        "inputSchema": {"type": "object", "properties": {}}, "fn": t_launch},
    "uicreator_windows": {"description": "列出桌面顶层窗口（含 hwnd/标题/类名/PID/矩形）",
        "inputSchema": {"type": "object", "properties": {
            "visible_only": {"type": "boolean", "default": True}}}, "fn": t_windows},
    "uicreator_tree": {"description": "枚举 UICreator 窗口内的子控件（名称/类名/控件ID/矩形）",
        "inputSchema": {"type": "object", "properties": {
            "window_name": {"type": "string"}, "max_depth": {"type": "integer", "default": 5},
            "limit": {"type": "integer", "default": 500}, "filter": {"type": "string"}}}, "fn": t_tree},
    "uicreator_screenshot": {"description": "截图保存 PNG，默认只截 UICreator 主窗口，返回路径与尺寸",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string"}, "window": {"type": "boolean", "default": True},
            "window_name": {"type": "string"}, "hwnd": {"type": "integer"},
            "bbox": {"type": "array", "items": {"type": "integer"}}}}, "fn": t_screenshot},
    "uicreator_click": {"description": "按屏幕坐标点击鼠标",
        "inputSchema": {"type": "object", "properties": {
            "x": {"type": "integer"}, "y": {"type": "integer"},
            "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
            "double": {"type": "boolean", "default": False},
            "focus": {"type": "boolean", "default": False}}, "required": ["x", "y"]}, "fn": t_click},
    "uicreator_click_element": {"description": "按名称/类名/控件ID查找并点击 UICreator 子控件",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string"}, "class": {"type": "string"}, "ctrl_id": {"type": "integer"},
            "window_name": {"type": "string"}, "occurrence": {"type": "integer", "default": 0},
            "button": {"type": "string", "default": "left"}, "double": {"type": "boolean", "default": False}}},
        "fn": t_click_element},
    "uicreator_type": {"description": "输入文本（默认剪贴板粘贴，支持中文）",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string"}, "paste": {"type": "boolean", "default": True}},
            "required": ["text"]}, "fn": t_type},
    "uicreator_hotkey": {"description": "发送快捷键，如 ^s、^o、%f、{ENTER}、{F5}",
        "inputSchema": {"type": "object", "properties": {"keys": {"type": "string"}},
            "required": ["keys"]}, "fn": t_hotkey},
    "uicreator_drag": {"description": "按屏幕坐标拖拽鼠标",
        "inputSchema": {"type": "object", "properties": {
            "x1": {"type": "integer"}, "y1": {"type": "integer"},
            "x2": {"type": "integer"}, "y2": {"type": "integer"}},
            "required": ["x1", "y1", "x2", "y2"]}, "fn": t_drag},
    "uicreator_focus": {"description": "激活 UICreator 主窗口到前台",
        "inputSchema": {"type": "object", "properties": {"window_name": {"type": "string"}}}, "fn": t_focus},
    "uicreator_wait": {"description": "等待若干秒",
        "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number", "default": 1}}},
        "fn": t_wait},
    "uicreator_command": {"description": "毫秒级直发 WM_COMMAND 执行菜单命令（cmd 名称或 cmd_id 数字）",
        "inputSchema": {"type": "object", "properties": {
            "cmd": {"type": "string"}, "cmd_id": {"type": "integer"},
            "window_name": {"type": "string"}}}, "fn": t_command},
    "uicreator_send_message": {"description": "毫秒级直发任意 Win32 消息到控件（WM_SETTEXT/WM_GETTEXT/BM_CLICK 等），无需焦点与坐标",
        "inputSchema": {"type": "object", "properties": {
            "hwnd": {"type": "integer"}, "ctrl_id": {"type": "integer"},
            "name": {"type": "string"}, "class": {"type": "string"},
            "window_name": {"type": "string"},
            "msg": {"type": ["string", "integer"]}, "wparam": {"type": "integer", "default": 0},
            "lparam": {"type": "integer", "default": 0}, "text": {"type": "string"}},
            "required": ["msg"]}, "fn": t_send_message},
    "uicreator_ui_tree": {"description": "用 UIA 单 HWND 极速读取工程树节点名（不枚举全桌面）",
        "inputSchema": {"type": "object", "properties": {
            "hwnd": {"type": "integer"}, "window_name": {"type": "string"},
            "limit": {"type": "integer", "default": 200}, "timeout": {"type": "number", "default": 8}}},
        "fn": t_ui_tree},
    "uicreator_command_reference": {"description": "返回已提取的菜单命令ID、工具栏相对锚点与对话框控件ID",
        "inputSchema": {"type": "object", "properties": {}}, "fn": t_command_reference},
    "uicreator_create_screen": {"description": "新建界面：动态锚点触发新增界面，WM_SETTEXT 直写名称/描述，BM_CLICK 确定（dry_run 可仅试填不确认）",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string"}, "desc": {"type": "string"},
            "dry_run": {"type": "boolean", "default": False}},
            "required": ["name"]}, "fn": t_create_screen},
    "uicreator_add_picture_at": {"description": "在画布坐标 (x,y) 添加图像控件，可选 w/h 拖框（坐标 1:1 映射，动态锚点）",
        "inputSchema": {"type": "object", "properties": {
            "x": {"type": "integer"}, "y": {"type": "integer"},
            "w": {"type": "integer", "default": 0}, "h": {"type": "integer", "default": 0}},
            "required": ["x", "y"]}, "fn": t_add_picture_at},
    "uicreator_property_row": {"description": "按属性名或行号读写当前选中控件的属性字段（Afx:PropList 自绘网格）",
        "inputSchema": {"type": "object", "properties": {
            "label": {"type": "string"}, "row_index": {"type": "integer"},
            "value": {"type": "string"}, "dry_run": {"type": "boolean", "default": False}}},
        "fn": t_property_row},
    "uicreator_bind_picture": {"description": "通过 '...' 文件对话框把图片绑定到当前选中的图像控件（支持中文路径）",
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string"}, "dry_run": {"type": "boolean", "default": False}},
            "required": ["path"]}, "fn": t_bind_picture},
    "uicreator_suiproj_info": {"description": "读取 .suiproj 工程：面板尺寸、图片资源、页面/控件 id 与 gb_id、下一个可用 ID（免鼠标）",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string", "description": ".suiproj 文件路径"}},
            "required": ["project"]}, "fn": t_suiproj_info},
    "uicreator_svg2png": {"description": "SVG 画稿转 PNG（Edge headless 按 dpr 渲染后 LANCZOS 缩到输出尺寸），用于生成界面背景图",
        "inputSchema": {"type": "object", "properties": {
            "svg": {"type": "string"}, "png": {"type": "string"},
            "width": {"type": "integer"}, "height": {"type": "integer"},
            "dpr": {"type": "number", "default": 2},
            "out_width": {"type": "integer"}, "out_height": {"type": "integer"},
            "transparent": {"type": "boolean", "default": False}},
            "required": ["svg", "png"]}, "fn": t_svg2png},
    "uicreator_suiproj_apply": {"description": "按 spec JSON（images + stages[widgets]）批量添加图片资源/页面/控件并保存 .suiproj；改前须在 UICreator 关闭该工程",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string"},
            "spec": {"type": ["object", "string"], "description": "spec 对象，或 spec.json 文件路径"},
            "base_dir": {"type": "string", "description": "内联 spec 时 images[].path 的相对基准目录"},
            "backup": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False}},
            "required": ["project", "spec"]}, "fn": t_suiproj_apply},
    "uicreator_suiproj_add_widget": {"description": "给已有页面追加控件（img/label，自动分配 id/gb_id），可 before 指定插到某控件前",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string"}, "stage": {"type": "string"},
            "widget": {"type": "object", "description": "{type,name,left,top,width,height,...}"},
            "before": {"type": "string"}, "backup": {"type": "boolean", "default": False}},
            "required": ["project", "stage", "widget"]}, "fn": t_suiproj_add_widget},
    "uicreator_suiproj_update_widget": {"description": "重建已有页面中的同名控件（保留原 id/gb_id，固件宏不变）；widget 需给完整属性",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string"}, "stage": {"type": "string"},
            "name": {"type": "string", "description": "要修改的控件名"},
            "widget": {"type": "object"}, "backup": {"type": "boolean", "default": False}},
            "required": ["project", "stage", "name", "widget"]}, "fn": t_suiproj_update_widget},
    "uicreator_generate_code": {"description": "点击工具栏「测试窗体」(Ctrl+T) 生成可烧录代码，并返回 ui.bin / ui_src/*.c / appkit 头文件宏与生成目录清单",
        "inputSchema": {"type": "object", "properties": {
            "project": {"type": "string", "description": ".suiproj 路径（用于推算输出目录，可省略）"},
            "proj_dir": {"type": "string", "description": "生成输出目录（<suiproj目录>/<工程名>）"},
            "window_name": {"type": "string"}, "wait": {"type": "number", "default": 90}},
            }, "fn": t_generate_code},
    "uicreator_sync_to_firmware": {"description": "把生成的 ui_src/appkit 同步到固件工程 ui_src/appkit：备份→覆盖 appkit→检查目标 ui_src 现有 .c 后只新增缺失的根部 .c（绝不覆盖已有 .c）→检查 eide.yml/*.uvprojx 是否列出",
        "inputSchema": {"type": "object", "properties": {
            "target_ui_src": {"type": "string", "description": "固件 src/apps/ui_src 路径"},
            "project": {"type": "string"}, "proj_dir": {"type": "string"},
            "backup": {"type": "boolean", "default": True},
            "backup_dir": {"type": "string"},
            "copy_new_root_c": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False}},
            "required": ["target_ui_src"]}, "fn": t_sync_to_firmware},
    "uicreator_workflow_guide": {"description": "返回 .suiproj 直接编辑 → 测试窗体生成 → 同步固件工程 的完整操作步骤与踩坑记录",
        "inputSchema": {"type": "object", "properties": {}}, "fn": t_workflow_guide},
}

def respond(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            respond(None, error={"code": -32700, "message": str(e)})
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        if method == "initialize":
            respond(rid, {"protocolVersion": "2024-11-05",
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "uicreator-bridge", "version": "0.1.0"}})
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            respond(rid, {})
        elif method == "tools/list":
            respond(rid, {"tools": [{"name": k, "description": v["description"],
                                     "inputSchema": v["inputSchema"]} for k, v in TOOLS.items()]})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            tool = TOOLS.get(name)
            if not tool:
                respond(rid, error={"code": -32602, "message": "unknown tool: " + str(name)})
                continue
            try:
                out = tool["fn"](args)
                respond(rid, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]})
            except Exception as e:
                respond(rid, {"content": [{"type": "text", "text": json.dumps(
                    {"error": str(e), "trace": traceback.format_exc()[-800:]}, ensure_ascii=False)}],
                    "isError": True})
        else:
            respond(rid, error={"code": -32601, "message": "method not found: " + method})

if __name__ == "__main__":
    main()
