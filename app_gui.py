# -*- coding: utf-8 -*-
"""一瑟琴音 · 桌面客户端

单进程运行：Flask 后端跑在子线程里，界面用 WebView2 原生窗口承载，
没有浏览器地址栏、没有命令行黑窗（由 pythonw.exe 启动）。

关闭窗口 = 退出程序，同时停掉本地服务，不留后台残留进程。
"""
import os
import sys
import time
import json
import socket
import threading
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
# 打包成 exe：资源在 _MEIPASS，用户数据（webview_data/图标缓存）放在 exe 旁边
if getattr(sys, 'frozen', False):
    DATA_DIR = os.path.dirname(sys.executable)
    RES_DIR = getattr(sys, '_MEIPASS', DATA_DIR)
else:
    DATA_DIR = HERE
    RES_DIR = HERE
os.chdir(DATA_DIR)
sys.path.insert(0, HERE)
if RES_DIR not in sys.path:
    sys.path.insert(0, RES_DIR)

# 允许用「基础 Python 的 pythonw.exe」直接启动（进程数从 2 降到 1）：
# 把本地虚拟环境的 site-packages 挂进搜索路径即可，无需激活 venv。
_VENV_SP = os.path.join(HERE, '.venv', 'Lib', 'site-packages')
if (not getattr(sys, 'frozen', False)) and os.path.isdir(_VENV_SP) and _VENV_SP not in sys.path:
    sys.path.insert(0, _VENV_SP)

APP_NAME = 'M-IUI'
HOST = '127.0.0.1'
PORT = int(os.environ.get('PORT', 5000))
URL = f'http://{HOST}:{PORT}/'
BASE = f'http://{HOST}:{PORT}'
_glass_env = os.environ.get('WLY_GLASS', '').strip()
if _glass_env:
    URL = f'{BASE}/?glass={_glass_env}'
ICON = os.path.join(RES_DIR, 'icon.ico')
STORAGE = os.path.join(DATA_DIR, 'webview_data')
# 窗口透明（毛玻璃）：置 False 可回落到不透明深色底
TRANSPARENT = os.environ.get('WLY_OPAQUE', '') != '1'
# 底色浓度：AABBGGRR，深色底（RGB 20,18,26），alpha 越低越透
GLASS_TINT = 0x4D1A1214
# 兼容旧参数：背板已统一成「Acrylic 模糊 + 深色底」，此项不再分支
GLASS_MAT = os.environ.get('WLY_GLASS_MAT', 'acrylic').strip().lower() or 'acrylic'

# 最小化前记下的正常窗口矩形 (x, y, w, h)：从托盘/任务栏放回来时如果被系统
# 缩成了奇怪的尺寸，就按这个摆回去
_LAST_RECT = (0, 0, 0, 0)
_LAST_RECT_TS = 0.0

_server = None
_owns_server = False
_main_win = None
_lyrics_win = None


def _hwnd_of(title):
    import ctypes
    hwnd = ctypes.windll.user32.FindWindowW(None, title)
    if hwnd and ctypes.windll.user32.IsWindowVisible(hwnd):
        return hwnd
    # FindWindow 摸到副本/旧句柄时，改用可见窗口兜底
    from ctypes import wintypes
    u = ctypes.windll.user32
    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    hits = []

    def cb(h, _):
        n = u.GetWindowTextLengthW(h)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(h, buf, n + 1)
            if buf.value == title and u.IsWindowVisible(h):
                hits.append(int(h))
        return True

    u.EnumWindows(PROC(cb), 0)
    return hits[0] if hits else hwnd


def _is_zoomed():
    import ctypes
    hwnd = _hwnd_of(APP_NAME)
    return bool(hwnd and ctypes.windll.user32.IsZoomed(hwnd))


_RZ = {'on': False}      # 无边框窗口拖边缩放的状态


def _win_rect(hwnd):
    r = wintypes.RECT()
    _U32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


class Bridge:
    """暴露给页面的窗口控制（无边框自绘标题栏用）"""

    def fix_alpha(self):
        """调试用：立刻把 WebView2 的背景复位成透明。"""
        return _reassert_webview_transparent()

    def alpha_probe(self):
        """调试用：报告 WebView2 背景相关的真实状态。"""
        return _alpha_probe()

    def alpha_hard_fix(self):
        """调试用：隐藏再显示，重建透明合成。"""
        return _alpha_repair('cycle')

    def nudge(self):
        """调试用：抖一下 WebView2 控件尺寸，强制重绘。"""
        return _nudge_webview(force=True)

    def wake(self):
        """调试用：不动尺寸把合成叫醒（还原后空白用它）。"""
        return _wake_webview()

    def offcycle(self):
        """调试用：屏幕外隐藏/显示，重建透明合成。"""
        return _alpha_repair('off')

    def dark_form(self):
        """调试用：把窗体自己那层底色换成深色。"""
        return _darken_form()

    def test_region(self, r=26):
        """调试用：按页面半径切窗口形状，并强制整窗重绘。"""
        try:
            hwnd = _hwnd_of(APP_NAME)
            if not hwnd:
                return 'no hwnd'
            _apply_window_shape(hwnd)
            _alpha_repair('soft')
            return 'region %s' % r
        except Exception as e:
            return 'ERR %r' % (e,)

    def clear_region(self):
        """调试用：撤掉窗口区域，恢复方形窗口。"""
        try:
            hwnd = _hwnd_of(APP_NAME)
            if not hwnd:
                return 'no hwnd'
            ctypes.windll.user32.SetWindowRgn(hwnd, 0, True)
            ctypes.windll.user32.InvalidateRect(hwnd, None, True)
            return 'cleared'
        except Exception as e:
            return 'ERR %r' % (e,)

    def refresh_round(self):
        """页面尺寸变了就重新切一次窗口圆角（拖动改大小用，不动窗口尺寸）。"""
        try:
            hwnd = _main_form_hwnd()
            if not hwnd:
                return False
            _apply_window_shape(hwnd)
            return True
        except Exception:
            return False

    def minimize(self):
        """最小化到任务栏。

        只走一条路径：以前 pywebview 的 minimize() 之后再补一次 SW_MINIMIZE，
        两次最小化会让窗口记录下错误的"还原尺寸/位置"，从托盘/任务栏放回来时
        页面被裁掉一块（右下角控件看不见）。现在只在第一条路径没生效时才兜底。
        """
        global _LAST_RECT, _LAST_RECT_TS
        import ctypes
        u = ctypes.windll.user32
        try:
            hwnd = _hwnd_of(APP_NAME)
            if hwnd:
                x, y, cw, ch = _win_rect(hwnd)
                if cw > 400 and ch > 300:
                    global _LAST_RECT_TS
                    _LAST_RECT = (x, y, cw, ch)
                    _LAST_RECT_TS = time.time()
        except Exception:
            pass
        done = False
        try:
            if _main_win:
                _main_win.minimize()
                done = True
        except Exception:
            done = False
        try:
            hwnd = _hwnd_of(APP_NAME)
            if hwnd and (not done or not u.IsIconic(hwnd)):
                u.ShowWindow(hwnd, 6)   # SW_MINIMIZE
        except Exception:
            pass

    def sync_window(self, w=0, h=0):
        """页面在"还原/重新可见"后报上自己的视口尺寸，宿主把窗口摆回去。

        从最小化恢复时，WebView2 偶尔还按最小化前的尺寸画，窗口却被系统
        缩成了别的尺寸——表现就是右下角被裁掉一截。这里以页面视口为准，
        把窗口外框对齐到页面尺寸，尺寸一致时只轻推一下逼它重排。
        """
        import ctypes
        u = ctypes.windll.user32
        try:
            hwnd = _hwnd_of(APP_NAME)
            if not hwnd:
                return False
            w = int(w or 0)
            h = int(h or 0)
            if w < 700 or h < 500:
                return False
            x, y, cw, ch = _win_rect(hwnd)
            if cw <= 0 or ch <= 0:
                return False
            # 刚从小化状态放回来：窗口的尺寸/位置都可能被系统挪过，直接按最小化
            # 前记下的矩形摆回去（只修一次，之后用户自己拖/改大小都不再干预）
            lx, ly, lw, lh = _LAST_RECT
            if (time.time() - _LAST_RECT_TS) < 10 and lw > 400 and lh > 300:
                globals()['_LAST_RECT_TS'] = 0.0
                if (abs(cw - lw) > 2 or abs(ch - lh) > 2
                        or abs(x - lx) > 2 or abs(y - ly) > 2):
                    u.SetWindowPos(hwnd, 0, lx, ly, lw, lh, 0x0004 | 0x0010)
                u.InvalidateRect(hwnd, None, True)
                _restore_heal(0.30)
                return True
            if abs(cw - w) <= 2 and abs(ch - h) <= 2:
                pass
            else:
                u.SetWindowPos(hwnd, 0, x, y, w, h, 0x0004 | 0x0010)
            # 这里原来会重贴一遍 DWM 背板（_apply_backdrop）。别贴了：那一组
            # DwmSetWindowAttribute 会把 WebView2 刚建好的透明合成打掉，页面
            # 立刻变成一块不画的底色板——症状和看门狗互修，画面一秒钟内来回跳。
            u.InvalidateRect(hwnd, None, True)
            _restore_heal(0.30)
            return True
        except Exception:
            return False

    def maximize(self):
        try:
            if not _main_win:
                return False
            if _is_zoomed():
                _main_win.restore()
            else:
                _main_win.maximize()
            return _is_zoomed()
        except Exception:
            return False

    def close(self):
        """关窗 = 退出进程。

        以前只 destroy 窗口，pywebview 的消息循环有时不返回，进程和 5000 端口一起
        留在后台，下次双击就被「已有实例」挡掉——表现就是「应用打不开」。
        """
        try:
            if _main_win:
                _main_win.destroy()
        except Exception:
            pass
        try:
            if _owns_server and _server is not None:
                _server.shutdown()
        except Exception:
            pass
        os._exit(0)

    def set_glass(self, material='acrylic', alpha=77):
        """设置窗口背板 + 玻璃浓度（即时生效，页面调一次就落下去）。"""
        global GLASS_MAT
        try:
            mat = str(material or 'acrylic').strip().lower()
            if mat not in ('acrylic', 'mica', 'tabbed', 'none', 'accent'):
                mat = 'acrylic'
            GLASS_MAT = mat
            return _apply_backdrop(main_hwnd(), mat, alpha)
        except Exception:
            return False

    # ---- 无边框窗口的边缘缩放 -------------------------------------------
    def resize_begin(self, direction, sx, sy):
        """记下起始窗口矩形；direction 形如 n/s/e/w/ne/sw/se/nw。"""
        try:
            hwnd = _hwnd_of(APP_NAME)
            if not hwnd:
                return False
            dpi = 96
            try:
                _U32.GetDpiForWindow.restype = ctypes.c_uint
                _U32.GetDpiForWindow.argtypes = [wintypes.HWND]
                dpi = _U32.GetDpiForWindow(hwnd) or 96
            except Exception:
                pass
            _RZ.update(on=True, dir=str(direction or ''),
                       sx=float(sx), sy=float(sy), hwnd=hwnd,
                       rect=_win_rect(hwnd), scale=max(0.5, dpi / 96.0))
            return True
        except Exception:
            return False

    def resize_move(self, sx, sy):
        if not _RZ.get('on'):
            return False
        try:
            d = _RZ
            s = d['scale']
            dx = int((float(sx) - d['sx']) * s)
            dy = int((float(sy) - d['sy']) * s)
            l, t, w, h = d['rect']
            dirs = d['dir']
            minw, minh = int(880 * s), int(600 * s)
            if 'e' in dirs:
                w = max(minw, w + dx)
            if 's' in dirs:
                h = max(minh, h + dy)
            if 'w' in dirs:
                nw = max(minw, w - dx)
                l = l + (w - nw)
                w = nw
            if 'n' in dirs:
                nh = max(minh, h - dy)
                t = t + (h - nh)
                h = nh
            sw, sh = _U32.GetSystemMetrics(0), _U32.GetSystemMetrics(1)
            l = max(-w + 120, min(sw - 120, l))
            t = max(0, min(sh - 60, t))
            _U32.SetWindowPos(d['hwnd'], 0, l, t, w, h, 0x0004 | 0x0010)
            return True
        except Exception:
            return False

    def resize_end(self):
        _RZ['on'] = False
        return True


LYR_TITLE = 'M-IUI Lyrics'
LYR_W, LYR_H = 900, 132
LYR_TINT = 0x4DFFFFFF      # AABBGGRR：白 30% 的 Acrylic


def _snapshot_windows(title):
    """枚举标题完全等于 title 的所有顶层窗口句柄。"""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    out = []

    def cb(hwnd, _):
        n = u.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value == title:
                out.append(int(hwnd))
        return True

    u.EnumWindows(PROC(cb), 0)
    return out


def _sweep_ghost_lyrics(win, title=LYR_TITLE):
    """pywebview 建透明窗时会多留一个同名副本，屏幕上就成了「两份歌词」。

    做法：把本体窗口临时改个独有标题，剩下的同名窗口全是副本，直接收起。
    返回本体窗口句柄（认不出来就退回第一个同名窗口）。
    """
    import ctypes
    u = ctypes.windll.user32
    before = _snapshot_windows(title)
    if not before:
        return 0
    if len(before) == 1:
        return before[0]
    tag = '%s#%d' % (title, int(time.time() * 1000) % 1000000)
    try:
        win.set_title(tag)
    except Exception:
        return before[0]
    time.sleep(0.32)
    rest = _snapshot_windows(title)
    try:
        win.set_title(title)
    except Exception:
        pass
    if len(rest) >= len(before):
        return before[0]          # 改名没落到窗口上，宁可不收拾也不乱收
    for h in rest:
        try:
            u.ShowWindow(h, 0)    # SW_HIDE
            WM_CLOSE = 0x0010
            u.PostMessageW(h, WM_CLOSE, 0, 0)
        except Exception:
            pass
    left = [h for h in before if h not in rest]
    return left[0] if left else before[0]


import ctypes
from ctypes import wintypes

# 用独立的 DLL 句柄：ctypes.windll.user32 是进程级单例，在它上面设 argtypes 会污染
# pywebview 自己的 SetWindowPos（它把 cx/cy 传 None），导致主窗移动/缩放静默失败。
_U32 = ctypes.WinDLL('user32', use_last_error=True)
_G32 = ctypes.WinDLL('gdi32', use_last_error=True)
_U32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
_U32.SetWindowPos.restype = ctypes.c_int
_U32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_G32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
_G32.CreateRoundRectRgn.restype = ctypes.c_void_p


def _capsule(hwnd):
    """把窗口裁成左右全圆的胶囊（椭圆）形状。"""
    import ctypes
    from ctypes import wintypes
    u = _U32
    g = _G32
    # 关键：区域句柄是 64 位，必须声明 restype/argtypes，否则会被截成 32 位而失效
    g.CreateRoundRectRgn.restype = ctypes.c_void_p
    g.CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int]
    u.SetWindowRgn.restype = ctypes.c_int
    u.SetWindowRgn.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_int]
    r = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return
    rgn = g.CreateRoundRectRgn(0, 0, w + 1, h + 1, h, h)   # 半径 = 高 -> 两端半圆
    if rgn:
        u.SetWindowRgn(hwnd, rgn, 1)


def _place_lyrics(hwnd, bottom_ratio=0.70):
    """按物理像素精确摆到屏幕水平居中、靠下的位置（不走 pywebview 的缩放换算）。"""
    import ctypes
    from ctypes import wintypes
    u = _U32
    r = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    x = max(0, (sw - w) // 2)
    y = max(0, min(sh - h - 40, int(sh * bottom_ratio)))
    u.SetWindowPos(hwnd, 0, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010)


def _resize_lyrics(hwnd, w, h):
    """胶囊横向固定，只让高度跟着字号变；保持顶部不动，绝不自己漂移。"""
    if not hwnd or h <= 0:
        return
    import ctypes
    from ctypes import wintypes
    u = _U32
    r = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    cw, ch = r.right - r.left, r.bottom - r.top
    if cw <= 0:
        return
    if abs(ch - h) <= 1:
        return
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    x = max(0, min(sw - cw, r.left))
    y = r.top
    if y + h > sh - 8:            # 只有真的快出屏才往上收
        y = max(0, sh - h - 8)
    u.SetWindowPos(hwnd, 0, x, y, cw, h, 0x0004 | 0x0010)


def _decorate_lyrics(hwnd):
    """桌面歌词：真透明窗口，只有文字（没有底色、没有胶囊）。"""
    if not hwnd:
        return
    import ctypes
    try:
        _place_lyrics(hwnd)
    except Exception:
        pass
    try:
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(0)), 4)
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_uint(0xFFFFFFFE)), 4)
    except Exception:
        pass
    _no_backdrop(hwnd)


def _watch_lyrics_window(win):
    """轮询服务端开关，按需显示/隐藏桌面歌词窗口；顺带同步玻璃浓度。"""
    shown = False
    placed = False
    lyr_hwnd = 0
    url = f'http://{HOST}:{PORT}/api/desktop-lyrics'
    gurl = f'http://{HOST}:{PORT}/api/glass'
    applied = GLASS_TINT
    time.sleep(1.0)
    try:
        win.hide()          # 有些平台 hidden=True 不生效，这里再收一次
    except Exception:
        pass
    ticks = 0
    while True:
        time.sleep(0.9)
        ticks += 1
        on = False
        size_w, size_h = 0, 0
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                d = json.loads(r.read().decode('utf-8'))
            on = bool(d.get('on'))
            size_w = int(d.get('w') or 0)
            size_h = int(d.get('h') or 0)
        except Exception:
            on = False
        # 每 ~2.7 秒同步一次玻璃浓度/背板，并重新贴一次（DWM 有时会把它丢掉）
        if ticks % 3 == 0:
            try:
                with urllib.request.urlopen(gurl, timeout=2) as r:
                    g = json.loads(r.read().decode('utf-8'))
                a = int(g.get('alpha', -1))
                m = str(g.get('material') or '').strip().lower()
                if m not in ('acrylic', 'accent', 'mica', 'tabbed', 'none'):
                    m = GLASS_MAT
                if 0 < a < 256:
                    hwnd = main_hwnd()
                    if hwnd:
                        _apply_backdrop(hwnd, m, a)
                        applied = (a << 24) | 0x00FFFFFF
            except Exception:
                pass
            if shown and lyr_hwnd:
                try:
                    if size_w and size_h:
                        _resize_lyrics(lyr_hwnd, size_w, size_h)   # 只跟随字号变高度
                except Exception:
                    pass
        try:
            if on and not shown:
                if not placed:
                    import ctypes
                    u = ctypes.windll.user32
                    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
                    win.move(int((sw - LYR_W) / 2), int(sh * 0.70))
                    placed = True
                win.show()
                shown = True
                # 显示后收拾副本窗 + 摆正位置 + 上毛玻璃胶囊
                lyr_hwnd = _sweep_ghost_lyrics(win)
                _decorate_lyrics(lyr_hwnd)
            elif not on and shown:
                win.hide()
                shown = False
        except Exception:
            time.sleep(0.5)


def port_open(host, port, timeout=0.4):
    with socket.socket() as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def wait_port(host, port, seconds=40):
    end = time.time() + seconds
    while time.time() < end:
        if port_open(host, port):
            return True
        time.sleep(0.15)
    return False


def _serve():
    global _server
    from werkzeug.serving import make_server
    from app import app as flask_app
    _server = make_server(HOST, PORT, flask_app, threaded=True)
    _server.serve_forever()


def start_backend():
    """端口已在监听则复用（说明已有实例在跑），否则起一个。"""
    global _owns_server
    if port_open(HOST, PORT):
        return True
    threading.Thread(target=_serve, daemon=True, name='flask-backend').start()
    if not wait_port(HOST, PORT):
        return False
    _owns_server = True
    return True


def fatal(msg):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, APP_NAME + ' 启动失败', 0x10)
    except Exception:
        pass


def _win_rect(hwnd):
    """返回窗口的 (left, top, width, height)。"""
    import ctypes

    class RECT(ctypes.Structure):
        _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                    ('right', ctypes.c_long), ('bottom', ctypes.c_long)]
    r = RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def _clamp_window(hwnd, w=1180, h=880):
    """窗口跑到屏幕外（或缩成一团）时把它拉回工作区并恢复尺寸。

    换过显示器、分辨率、或者上一轮异常退出，窗口坐标都可能留在屏幕外，
    表现就是"双击没反应"——进程在跑，但窗口看不见。
    """
    import ctypes

    class RECT(ctypes.Structure):
        _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                    ('right', ctypes.c_long), ('bottom', ctypes.c_long)]
    u = ctypes.windll.user32
    wa = RECT()
    u.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0)   # SPI_GETWORKAREA
    x, y, cw, ch = _win_rect(hwnd)
    tiny = cw < 600 or ch < 450
    off = (x < wa.left - 200 or y < wa.top - 200
           or x + max(cw, 0) > wa.right + 200 or y + max(ch, 0) > wa.bottom + 200)
    if not (tiny or off):
        return False
    nw = w if tiny else cw
    nh = h if tiny else ch
    nx = wa.left + max(0, ((wa.right - wa.left) - nw) // 2)
    ny = wa.top + max(0, ((wa.bottom - wa.top) - nh) // 3)
    u.SetWindowPos(hwnd, 0, nx, ny, nw, nh, 0x0004 | 0x0010)   # NOZORDER|NOACTIVATE
    return True


def focus_existing_window():
    """已有实例在跑时，把它的窗口提到前台，而不是再开一个。

    只认**可见**的主窗口：只剩后台进程、窗口早就没了的情况下硬顶着「已有实例」
    返回 True，就会变成双击毫无反应。
    """
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = _find_main_hwnd()
        if not hwnd:
            return False
        _clamp_window(hwnd)
        u.ShowWindow(hwnd, 9)          # SW_RESTORE
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        pass
    return False


def _kill_stale_backend():
    """端口有人监听但没有可见窗口 —— 上一次没退干净的残留，结束掉再重开。"""
    import ctypes
    import subprocess
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'TCP'],
                             capture_output=True, text=True, timeout=8).stdout
    except Exception:
        return
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == 'TCP' and parts[1].endswith(':%d' % PORT) \
                and parts[3] == 'LISTENING':
            try:
                pids.add(int(parts[4]))
            except Exception:
                pass
    for pid in pids:
        if pid in (os.getpid(),):
            continue
        try:
            subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                           capture_output=True, timeout=8)
        except Exception:
            pass
    for _ in range(30):
        if not port_open(HOST, PORT):
            return
        time.sleep(0.2)


def _watch_main_window(win):
    """看门狗：主窗口一旦消失，把进程一起收掉。

    否则会留下「有进程、有端口、没窗口」的僵尸：下次双击被单实例逻辑挡掉，
    用户看到的就是「应用打不开」。
    """
    time.sleep(2.5)
    gone = 0
    started = False
    while True:
        time.sleep(1.5)
        try:
            hwnd = _find_main_hwnd()
        except Exception:
            hwnd = 0
        if hwnd:
            started = True
            gone = 0
            # 顺手把主窗口句柄交给 Flask 那边（/api/tone 采样要用，避免自己
            # 再去 EnumWindows 摸窗口——那是跨线程同步调用，会把自己锁死）
            try:
                import app as _appmod
                _appmod.MAIN_HWND = int(hwnd)
            except Exception:
                pass
            continue
        if started:
            gone += 1
            if gone >= 2:          # 连续两拍都没有可见窗口 = 真的关了
                try:
                    if _owns_server and _server is not None:
                        _server.shutdown()
                except Exception:
                    pass
                os._exit(0)


def _apply_shell_style():
    """窗口创建后：挂图标 + 圆角 + Win11 深色/Acrylic 背景（透明模式下跳过 Acrylic）。"""
    import ctypes
    u = ctypes.windll.user32
    hwnd = 0
    for _ in range(60):
        hwnd = main_hwnd()
        if hwnd:
            break
        time.sleep(0.1)
    if not hwnd:
        return

    # 图标
    if os.path.exists(ICON):
        IMAGE_ICON, LR_LOADFROMFILE, WM_SETICON = 1, 0x0010, 0x0080
        for size, kind in ((32, 1), (16, 0)):
            h = u.LoadImageW(None, ICON, IMAGE_ICON, size, size, LR_LOADFROMFILE)
            if h:
                u.SendMessageW(hwnd, WM_SETICON, kind, h)

    # 无边框窗口补上「最小化到任务栏」所需的样式位，否则任务栏没有还原入口
    try:
        GWL_STYLE, WS_MINIMIZEBOX = -16, 0x00020000
        style = u.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
        if not style & WS_MINIMIZEBOX:
            u.SetWindowLongW(hwnd, GWL_STYLE, style | WS_MINIMIZEBOX)
            u.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)   # FRAMECHANGED|NOSIZE|NOMOVE|NOZORDER
    except Exception:
        pass

    # 万一窗口落在屏幕外 / 尺寸异常（换显示器、异常退出后常见），拉回工作区
    try:
        _clamp_window(hwnd)
    except Exception:
        pass

    # 圆角 + 浅色标题栏 + Acrylic（Win11 22H2+ 生效，旧系统自动忽略）
    try:
        dwm = ctypes.windll.dwmapi
        # 系统那圈固定约 8px 的圆角跟页面的 26px 对不上，两个弧一叠就在角上
        # 露出一小片亮边。窗口形状完全交给页面，系统这层不裁。
        CORNER_ROUND = 1
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(CORNER_ROUND)), 4)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(0)), 4)   # 0 = 浅色标题栏
        # 去掉窗口最外圈那条深色 1px 边线（这是「右侧黑边」的直接来源）
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_uint(0xFFFFFFFE)), 4)

        # 注意：不要再调用 DwmExtendFrameIntoClientArea，它会让 SWCA 的 Acrylic 失效
        # （窗口只剩「全透明」，看不到模糊）
        if os.environ.get('WLY_EXTEND_FRAME', '') == '1':
            class MARGINS(ctypes.Structure):
                _fields_ = [('cxLeftWidth', ctypes.c_int), ('cxRightWidth', ctypes.c_int),
                            ('cyTopHeight', ctypes.c_int), ('cyBottomHeight', ctypes.c_int)]
            m = MARGINS(-1, -1, -1, -1)
            dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(m))
    except Exception:
        pass

    _apply_backdrop(hwnd, GLASS_MAT)
    # 窗体自己的底色换成深色：透不过来的那一两帧露出来的就是它，浅灰会看成
    # "白闪"，深色只是暗一下。
    _darken_form()
    # 形状不再切（见 _apply_window_shape 的说明），四角全靠页面自己裁。
    # 冷启动时窗口可能一起手就落在"合成丢了"的状态（页面正常、就是不透），
    # 所以起来 1.6 秒后无条件复位一次；之后交给看门狗盯着。
    _restore_heal(1.2)
    try:
        if not globals().get('_ALPHA_WATCH_ON'):
            globals()['_ALPHA_WATCH_ON'] = True
            threading.Thread(target=_transparency_watch, daemon=True).start()
    except Exception:
        pass

    # 主窗口绝不该压在其他程序上面：清掉可能被带上的置顶位
    try:
        HWND_NOTOPMOST = -2
        # 不能带 SWP_NOZORDER，否则根本不改 Z 序
        u.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002)
    except Exception:
        pass


def _no_accent(hwnd):
    """关掉 AccentPolicy（AccentState = 0）。"""
    import ctypes
    try:
        class ACCENTPOLICY(ctypes.Structure):
            _fields_ = [('AccentState', ctypes.c_int), ('AccentFlags', ctypes.c_int),
                        ('GradientColor', ctypes.c_uint), ('AnimationId', ctypes.c_int)]

        class WINCOMPATTRDATA(ctypes.Structure):
            _fields_ = [('Attribute', ctypes.c_int), ('Data', ctypes.c_void_p),
                        ('SizeOfData', ctypes.c_size_t)]

        accent = ACCENTPOLICY(0, 0, 0, 0)
        data = WINCOMPATTRDATA(19, ctypes.cast(ctypes.byref(accent), ctypes.c_void_p),
                               ctypes.sizeof(accent))
        ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))
    except Exception:
        pass


def _find_main_hwnd():
    """按标题找不到时，用 EnumWindows 兜底（标题偶发带不可见字符）。"""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    hits = []

    def cb(hwnd, _):
        n = u.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value == APP_NAME and u.IsWindowVisible(hwnd):
                hits.append(int(hwnd))
        return True

    u.EnumWindows(PROC(cb), 0)
    return hits[0] if hits else 0


def main_hwnd():
    """主窗口句柄。

    注意：pywebview 建透明窗时会额外留一个同名副本，FindWindowW 有时先摸到那个
    副本（甚至是已经销毁的旧句柄），对着它做 ShowWindow/贴材质全都没反应。
    所以优先走 EnumWindows 找**可见**的那个，再退回 FindWindowW。
    """
    import ctypes
    return _find_main_hwnd() or ctypes.windll.user32.FindWindowW(None, APP_NAME)


def _apply_backdrop(hwnd, mat='acrylic', alpha=77):
    """窗口背板：不再叠任何系统模糊/染色，窗口就是纯透明。

    为什么不叠：这版机器上的 Acrylic（ACCENT_ENABLE_ACRYLICBLURBEHIND）已经
    不再采样窗口后面的实时画面了，它只会铺一块固定的深灰底板（实测 #46444A）
    再叠染色——看起来就是"整窗发灰、字糊在灰里"，而且染色 alpha 从 8 拉到
    220 画面一点都不变（实测亮度 0.257→0.260）。所以它不但帮不上忙，反而
    把"透出后面画面"这件事彻底盖住了。
    现在改成：只把窗口做成纯透明（背板 None + AccentPolicy 关闭），深浅全靠
    页面那层深色底纱（`--veil`）来给，这才真的看得到后面开着什么。

    mat / alpha 只为兼容旧调用保留，传什么都不再影响外观。
    """
    import ctypes
    if not hwnd:
        return False
    try:
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 38, ctypes.byref(ctypes.c_int(1)), 4)   # DWMSBT_NONE
    except Exception:
        pass
    try:
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33 → DWMWCP_DONOTROUND(1)：
        # 系统的圆角半径是固定的（约 8px），跟页面想要的 26px 对不上——两个弧
        # 一叠，角上就会露出一小块"舌头"似的亮边。所以系统这层不裁，改由下面
        # SetWindowRgn 按和页面完全一致的半径把窗口形状切出来。
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 33, ctypes.byref(ctypes.c_int(1)), 4)
    except Exception:
        pass
    _no_accent(hwnd)                                      # AccentState = 0
    return True

def _alpha_targets():
    """取到真实的对象链：Window → BrowserForm（WinForms 窗体）→ WebView2 控件。

    注意：win.gui 拿到的是 pywebview 的 backend 模块，不是窗体实例，
    之前那次修复就是卡在这里（ctl 永远取不到，函数直接返回 False）。
    窗体实例在 BrowserView.instances[window.uid] 里。
    """
    import webview
    from webview.platforms.winforms import BrowserView

    wins = getattr(webview, 'windows', None) or []
    win = wins[0] if wins else _main_win
    form = None
    if win is not None:
        try:
            form = BrowserView.instances.get(win.uid)
        except Exception:
            form = None
    ctl = getattr(form, 'webview', None) if form is not None else None
    return win, form, ctl


def _main_form_hwnd():
    """主窗口的真实句柄：优先用 pywebview 的窗体对象，退回到按标题找。"""
    try:
        win, form, ctl = _alpha_targets()
        if form is not None:
            return int(form.Handle.ToInt64())
    except Exception:
        pass
    return _hwnd_of(APP_NAME)


def _alpha_probe():
    """报告透明相关的真实状态（必须在 UI 线程读，跨线程读控件属性会卡死进程）。"""
    try:
        import clr  # noqa: F401
        from System import Action

        win, form, ctl = _alpha_targets()
        if form is None:
            return 'no form'
        box = {}

        def _do():
            out = []
            try:
                out.append('form=%s' % type(form).__name__)
                out.append('formBg=%s' % form.BackColor.ToString())
                out.append('opacity=%s' % form.Opacity)
                if ctl is not None:
                    out.append('ctl=%s' % type(ctl).__name__)
                    out.append('bg=%s' % ctl.DefaultBackgroundColor.ToString())
                    out.append('ctlBg=%s' % ctl.BackColor.ToString())
                    out.append('vis=%s' % ctl.Visible)
                    out.append('size=%dx%d' % (ctl.Width, ctl.Height))
                    out.append('core=%s' % ('ok' if ctl.CoreWebView2 is not None else 'none'))
            except Exception as e:
                out.append('ERR %r' % (e,))
            return ' | '.join(out)

        form.BeginInvoke(Action(lambda: box.update(r=_do())))
        time.sleep(0.9)
        return box.get('r', 'timeout')
    except Exception as e:
        return 'ERR %r' % (e,)


def _alpha_repair(mode='soft'):
    """把 WebView2 的透明背景复位。

    最小化→还原之后，WebView2 有几率把自己的 DefaultBackgroundColor 从
    透明退回不透明的浅灰：整窗像罩了层雾，四个角圆弧外面还会露出一小片
    浅灰楔形（用户说的"小尖角"）。soft = 重设颜色 + 重绘；
    cycle = 隐藏再显示（pywebview 初始化时正是靠"先 Show 再 Hide"才让透明
    生效的，所以这条路对丢失合成的情况最稳）。
    """
    try:
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color

        win, form, ctl = _alpha_targets()
        if form is None:
            return 'no form'
        box = {}

        def _soft():
            n = []
            try:
                if ctl is not None:
                    n.append('old=%s' % ctl.DefaultBackgroundColor.ToString())
                    ctl.DefaultBackgroundColor = Color.Transparent
                    ctl.Invalidate()
                    n.append('new=%s' % ctl.DefaultBackgroundColor.ToString())
                form.Invalidate()
            except Exception as e:
                n.append('ERR %r' % (e,))
            return n

        def _cycle():
            n = []
            try:
                form.Hide()
                form.Show()
                n.append('cycled')
                if ctl is not None:
                    ctl.DefaultBackgroundColor = Color.Transparent
                    n.append('bg=tr')
            except Exception as e:
                n.append('ERR %r' % (e,))
            return n

        def _cycle_off():
            """先挪到屏幕外再隐藏/显示，用户看不到那一下闪。"""
            n = []
            hwnd = 0
            l = t = w = h = 0
            try:
                hwnd = int(_main_form_hwnd() or form.Handle.ToInt64())
                u = ctypes.windll.user32
                l, t, w, h = _win_rect(hwnd)
                u.SetWindowPos(hwnd, 0, -30000, t, w, h, 0x0004 | 0x0010)
                n.append('off')
            except Exception as e:
                n.append('off ERR %r' % (e,))
            try:
                form.Hide()
                form.Show()
                n.append('cycled')
                if ctl is not None:
                    ctl.DefaultBackgroundColor = Color.Transparent
            except Exception as e:
                n.append('ERR %r' % (e,))
            try:
                if hwnd and w:
                    ctypes.windll.user32.SetWindowPos(
                        hwnd, 0, l, t, w, h, 0x0004 | 0x0010)
                    n.append('back')
            except Exception as e:
                n.append('back ERR %r' % (e,))
            return n

        fn = {'cycle': _cycle, 'off': _cycle_off}.get(mode, _soft)
        target = form
        target.BeginInvoke(Action(lambda: box.update(r=fn())))
        time.sleep(0.45)
        return ' '.join(box.get('r') or ['timeout'])
    except Exception as e:
        return 'ERR %r' % (e,)


def _reassert_webview_transparent(mode='soft'):
    res = _alpha_repair(mode)
    return not str(res).startswith(('no ', 'ERR', 'timeout'))


def _screen_px(x, y):
    """读屏幕上一个点的颜色（R, G, B）；失败返回 None。"""
    try:
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        hdc = u.GetDC(0)
        try:
            c = int(g.GetPixel(hdc, int(x), int(y)))
        finally:
            u.ReleaseDC(0, hdc)
        if c < 0:
            return None
        return (c & 0xFF, (c >> 8) & 0xFF, (c >> 16) & 0xFF)
    except Exception:
        return None


def _window_looks_opaque(hwnd):
    """窗口是不是退成了"不透"（角上那一点变成窗体的浅灰底色）。

    圆角是页面裁的，正常情况下窗口左上角往里 2px 就应该直接是桌面画面；一旦
    WebView2 丢掉透明合成，那里就变成窗体 BackColor（Control ≈ 240,240,240），
    跟紧挨着窗口外的那一点对不上。只有"角上恰好是 240 上下"才判为异常，
    误报概率很低。
    """
    try:
        x, y, w, h = _win_rect(hwnd)
        if w < 200 or h < 200:
            return False
        a = _screen_px(x + 2, y + 2)
        b = _screen_px(x - 10, y + 2)
        if a is None:
            return False
        if abs(a[0] - 240) > 4 or abs(a[1] - 240) > 4 or abs(a[2] - 240) > 4:
            return False
        if b is None:
            return True
        return (abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])) > 12
    except Exception:
        return False


def _transparency_watch():
    """盯着窗口的透明度，掉了就自己救回来。

    为什么要有这个循环：丢透明合成不是某一次操作导致的，冷启动、页面起来后
    按视口尺寸对窗口做的那一次 resize、最小化还原……都会把它踢掉，而且概率
    不定——只在"这些路径上补一刀"永远会漏，1.2.19/1.2.20 都是这么被用户抓到
    的。改成"每 1.5 秒看两个像素"：角落那点该是桌面画面，画面中间那几点该是
    页面内容；哪个不对就当场复位。

    修的顺序不能反：先 1px 抖动（救"页面不重绘"），再 Hide/Show（救"不透"）。
    抖动会把透明合成再踢掉一次，所以只有画面确实死了才抖动。
    """
    fails = 0

    def _flat(c):
        """是不是窗体自己那层底色（"页面没画"或"不透"时露出来的就是这个）。"""
        if c is None:
            return False
        for base in ((17, 16, 22), (240, 240, 240)):
            if all(abs(a - b) <= 4 for a, b in zip(c, base)):
                return True
        return False

    while True:
        try:
            time.sleep(1.5)
            hwnd = _main_form_hwnd()
            if not hwnd:
                continue
            u = ctypes.windll.user32
            if u.IsIconic(hwnd) or not u.IsWindowVisible(hwnd):
                continue
            if _is_zoomed():
                # 最大化时四角是直角，没有角点可看，跳过
                continue
            x, y, w, h = _win_rect(hwnd)
            if w < 200 or h < 200:
                continue
            tl = _screen_px(x + 2, y + 2)
            if tl is None:
                continue
            mid1 = _screen_px(x + w // 2, y + h // 2)
            mid2 = _screen_px(x + w // 4, y + h // 3)
            mid3 = _screen_px(x + (w * 3) // 4, y + (h * 2) // 3)
            out = _screen_px(x - 10, y + 2)
            dead_paint = _flat(mid1) and _flat(mid2) and _flat(mid3)
            lost_alpha = _flat(tl) and (
                out is None or sum(abs(a - b) for a, b in zip(tl, out)) > 12)
            if not (dead_paint or lost_alpha):
                fails = 0
                continue
            fails += 1
            if fails > 6:
                continue
            _darken_form()
            _alpha_repair('off')
        except Exception:
            pass


def _heal_transparency(delay=0.4):
    """把窗口恢复成"透 + 有画面"，过 delay 秒执行。

    1.2.20/1.2.21 实测的两个独立故障，顺序不能反：
    · 页面不再重绘 —— 整窗停在窗体底色上（浅灰 240）。用 1px 抖动把 WebView2
      的合成层踢一下就能救回来。
    · 透明合成丢了 —— 页面画得好好的，但本该透出去的区域退化成窗体浅灰，桌面
      一点都透不出来（用户报的"透明背景没有了""背景发白"）。只能像 pywebview
      初始化时那样把窗口 Hide 再 Show（_alpha_repair('cycle')）。
    抖动本身会让透明合成再丢一次，所以必须"先抖动、后循环"：先抖动把画面救活，
    再循环把透明救回来，两步都做完才是又透又有画面。
    """
    def _run():
        try:
            time.sleep(max(0.0, float(delay)))
            _nudge_webview(force=True)
            time.sleep(0.45)
            _alpha_repair('cycle')
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
        return True
    except Exception:
        return False



def _apply_window_shape(hwnd=None, hard=False):
    """已停用：探索过程保留下来，供以后再试。

    用 SetWindowRgn 按页面半径切窗口形状确实能彻底消掉角上的浅色楔形，代价是
    会把透明窗的合成吃掉——窗口变成一块不透明的浅灰（实测"透明背景没有了"）。
    透明才是这个窗口的根本，所以形状这一层不再动，改由页面用普通元素
    （#winVeil）来涂底色，让圆角裁剪真的生效。
    """
    return False


def _region_shape(hwnd):
    """窗口当前区域类型：0=没有区域，1=简单区域，2=复杂区域，3=空区域。"""
    try:
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        hdc = u.GetDC(hwnd)
        rgn = g.CreateRectRgn(0, 0, 1, 1)
        try:
            t = u.GetWindowRgn(hwnd, rgn)
        finally:
            g.DeleteObject(rgn)
            u.ReleaseDC(hwnd, hdc)
        return int(t)
    except Exception:
        return 0


def _watch_window_shape():
    """盯着窗口矩形：尺寸变了或区域被系统丢掉，就重新切一次。

    系统在最小化→还原、最大化、换显示器时都会把 SetWindowRgn 设的区域丢掉，
    靠页面事件去补容易抢不过还原动画，这里用 250ms 轮询兜底（开销可忽略）。
    """
    last = None
    while True:
        time.sleep(0.25)
        try:
            hwnd = _hwnd_of(APP_NAME)
            if not hwnd:
                continue
            x, y, w, h = _win_rect(hwnd)
            if w <= 40 or h <= 40:
                continue
            sig = (x, y, w, h)
            if sig != last or _region_shape(hwnd) == 0:
                last = sig
                _apply_window_shape(hwnd)
        except Exception:
            pass


def _schedule_shape(delays=(0.10, 0.35, 0.9, 2.0)):
    """最小化→还原时系统会把窗口区域（SetWindowRgn）丢掉，靠一次性调用抢不过
    还原动画，这里在还原后的几个时间点各补一次。"""
    def _run():
        for d in delays:
            time.sleep(d)
            try:
                _apply_window_shape()
            except Exception:
                pass

    try:
        threading.Thread(target=_run, daemon=True).start()
        return True
    except Exception:
        return False


_NUDGE = {'ts': 0.0}


def _wake_webview():
    """不动窗口尺寸，只把 WebView2 的合成叫醒。

    还原之后那段空白(~0.9 秒)是因为 WebView2 的合成停了：窗口还在，控件也在，
    就是不出图，于是露出窗体底色。之前靠"抖 1px 尺寸"能救，但那一下会顺带
    把透明合成踢掉，得再补一次隐藏/显示——一隐一现就是一整块白闪。

    这里换成不动尺寸的三招：告诉控件父窗口位置变了、把缩放轻轻拨一下、重绘。
    都不改窗口几何，所以不会把透明合成弄丢。
    """
    try:
        import clr  # noqa: F401
        from System import Action

        win, form, ctl = _alpha_targets()
        if ctl is None:
            return 'no ctl'
        box = {}

        def _do():
            n = []
            try:
                core = getattr(ctl, 'CoreWebView2Controller', None)
                if core is not None and hasattr(core, 'NotifyParentWindowPositionChanged'):
                    core.NotifyParentWindowPositionChanged()
                    n.append('pos')
            except Exception as e:
                n.append('pos ERR %r' % (e,))
            try:
                z = float(ctl.ZoomFactor)
                ctl.ZoomFactor = z * 1.0008
                ctl.ZoomFactor = z
                n.append('zoom')
            except Exception as e:
                n.append('zoom ERR %r' % (e,))
            try:
                ctl.Invalidate()
                n.append('inv')
            except Exception:
                pass
            return ' '.join(n) or 'none'

        ctl.BeginInvoke(Action(lambda: box.update(r=_do())))
        time.sleep(0.35)
        return box.get('r', 'timeout')
    except Exception as e:
        return 'ERR %r' % (e,)


def _restore_heal(delay=0.05):
    """还原（或首次显示）之后的修复。

    还原那一瞬间 WebView2 的合成会停掉，整窗露出窗体底色压在桌面上——这就是
    用户说的"背景闪一下"（底色浅灰时整窗一白，现在底色压成深色了）。
    实测唯一稳、且不会二次伤害的做法只有一招：把窗口挪到屏幕外，Hide/Show
    一次，再挪回来（`_alpha_repair('off')`）。挪到屏幕外是为了让那一下闪
    看不见。别在这里额外做什么"1px 抖动"或"改缩放"——实测这两样都会把刚
    建好的透明合成再打掉，画面会一秒内来回跳。
    """
    def _run():
        try:
            time.sleep(max(0.0, float(delay)))
            _darken_form()
            _alpha_repair('off')
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
        return True
    except Exception:
        return False


def _wake_soon(delay=0.12):
    """还原后尽快把合成叫醒（不等看门狗的那 1.5 秒）。"""
    def _run():
        try:
            time.sleep(max(0.0, float(delay)))
            _wake_webview()
            time.sleep(0.35)
            _wake_webview()
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True).start()
        return True
    except Exception:
        return False


def _darken_form(rgb=(17, 16, 22)):
    """把窗体自己的底色从系统默认的浅灰(240)换成深色。

    窗口透不过来的那一两帧，露出来的就是这个颜色。浅灰一露就是"整窗白闪"，
    换成跟界面同色系的深色，就算材质还没上来，看着也只是暗了一下。
    """
    try:
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color

        win, form, ctl = _alpha_targets()
        if form is None:
            return 'no form'
        box = {}

        def _do():
            try:
                form.BackColor = Color.FromArgb(rgb[0], rgb[1], rgb[2])
                form.Invalidate()
                return 'bg=%s' % form.BackColor.ToString()
            except Exception as e:
                return 'ERR %r' % (e,)

        form.BeginInvoke(Action(lambda: box.update(r=_do())))
        time.sleep(0.06)
        return box.get('r', 'timeout')
    except Exception as e:
        return 'ERR %r' % (e,)


def _nudge_webview(force=False):
    """把 WebView2 控件尺寸抖 1px，逼它重建合成。

    最小化→还原之后 WebView2 常常不再出图，窗口停在窗体底色上——用户看到
    的就是"最小化出来之后背景变白"。实测改一次控件尺寸能立刻把画面救回来，
    且这个动作对页面是透明的（抖完马上复原）。

    2 秒内只做一次：抖动本身会触发页面的 resize 事件，页面回头又会调
    sync_window，不加节流会来回抖个不停。
    """
    now = time.time()
    if not force and (now - _NUDGE['ts']) < 2.0:
        return 'skip'
    _NUDGE['ts'] = now
    try:
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Size

        win, form, ctl = _alpha_targets()
        if ctl is None:
            return 'no ctl'
        box = {}

        def _do():
            try:
                s = ctl.Size
                ctl.Size = Size(s.Width, max(1, s.Height - 1))
                ctl.Size = s
                ctl.Invalidate()
                return 'ok %dx%d' % (s.Width, s.Height)
            except Exception as e:
                return 'ERR %r' % (e,)

        ctl.BeginInvoke(Action(lambda: box.update(r=_do())))
        time.sleep(0.45)
        return box.get('r', 'timeout')
    except Exception as e:
        return 'ERR %r' % (e,)


def _schedule_nudge(delays=(0.9, 2.0)):
    """还原之后再补抖两次：还原动画没结束时抖的那一下可能落在合成就绪之前，
    单次抖动会有时救不回来（实测 5 次里有 1 次残留半窗空白）。"""
    def _run():
        for d in delays:
            time.sleep(d)
            try:
                _nudge_webview(force=True)
            except Exception:
                pass

    try:
        threading.Thread(target=_run, daemon=True).start()
        return True
    except Exception:
        return False


def _apply_round_region(hwnd, css_radius=26):
    """按页面的圆角半径给窗口本身切形状（SetWindowRgn）。

    透明无边框窗如果只靠页面裁圆角，窗口矩形还是方的：角上那一小块既不属于
    页面的圆角，又还在窗口里，系统圆角和页面圆角半径不等时就露出一截"突出"。
    这里用和 CSS 同样的半径切窗口区域，两者完全重合，角上就是干净的一条弧。
    """
    try:
        import ctypes
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        x, y, w, h = _win_rect(hwnd)
        if w <= 0 or h <= 0:
            return False
        try:
            dpi = u.GetDpiForWindow(hwnd) or 96
        except Exception:
            dpi = 96
        r = max(2, int(round(float(css_radius) * dpi / 96.0)))
        rgn = g.CreateRoundRectRgn(0, 0, w + 1, h + 1, r * 2, r * 2)
        if not rgn:
            return False
        u.SetWindowRgn(hwnd, rgn, True)   # 成功后 rgn 归系统管，不要再删
        return True
    except Exception:
        return False


def _acrylic(hwnd, tint=0x8CFFFFFF, state=4):
    """系统级模糊：state=4 是 Acrylic（模糊 + 染色），state=3 是只模糊不染色。"""
    import ctypes
    try:
        class ACCENTPOLICY(ctypes.Structure):
            _fields_ = [('AccentState', ctypes.c_int), ('AccentFlags', ctypes.c_int),
                        ('GradientColor', ctypes.c_uint), ('AnimationId', ctypes.c_int)]

        class WINCOMPATTRDATA(ctypes.Structure):
            _fields_ = [('Attribute', ctypes.c_int), ('Data', ctypes.c_void_p),
                        ('SizeOfData', ctypes.c_size_t)]

        accent = ACCENTPOLICY()
        accent.AccentState = int(state)  # 4=ACRYLICBLURBEHIND  3=BLURBEHIND
        accent.AccentFlags = 2
        accent.GradientColor = tint     # AABBGGRR
        data = WINCOMPATTRDATA(19, ctypes.cast(ctypes.byref(accent), ctypes.c_void_p),
                               ctypes.sizeof(accent))
        ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))
    except Exception:
        pass


def _no_backdrop(hwnd):
    """把窗口的系统背板关掉（DWM_SYSTEMBACKDROP_TYPE = None）+ 取消 Acrylic，
    这样窗口背景是完全透明的，桌面歌词只剩文字。"""
    import ctypes
    try:
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 38, ctypes.byref(ctypes.c_int(1)), 4)
    except Exception:
        pass
    try:
        class ACCENTPOLICY(ctypes.Structure):
            _fields_ = [('AccentState', ctypes.c_int), ('AccentFlags', ctypes.c_int),
                        ('GradientColor', ctypes.c_uint), ('AnimationId', ctypes.c_int)]

        class WINCOMPATTRDATA(ctypes.Structure):
            _fields_ = [('Attribute', ctypes.c_int), ('Data', ctypes.c_void_p),
                        ('SizeOfData', ctypes.c_size_t)]

        accent = ACCENTPOLICY(0, 0, 0, 0)   # ACCENT_DISABLED
        data = WINCOMPATTRDATA(19, ctypes.cast(ctypes.byref(accent), ctypes.c_void_p),
                               ctypes.sizeof(accent))
        ctypes.windll.user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))
    except Exception:
        pass


def _bare_transparent(title):
    """桌面歌词窗口：彻底透明，只有字（QQ 音乐那种效果）。"""
    import ctypes
    u = ctypes.windll.user32
    hwnd = 0
    for _ in range(40):
        hwnd = u.FindWindowW(None, title)
        if hwnd:
            break
        time.sleep(0.1)
    if not hwnd:
        return
    _no_backdrop(hwnd)


def _glass_extra(title, tint=0x8CFFFFFF):
    """给附带窗口（桌面歌词）补齐玻璃背景，否则会是黑底。"""
    import ctypes
    u = ctypes.windll.user32
    hwnd = 0
    for _ in range(40):
        hwnd = u.FindWindowW(None, title)
        if hwnd:
            break
        time.sleep(0.1)
    if not hwnd:
        return
    try:
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_uint(0xFFFFFFFE)), 4)

        class MARGINS(ctypes.Structure):
            _fields_ = [('cxLeftWidth', ctypes.c_int), ('cxRightWidth', ctypes.c_int),
                        ('cyTopHeight', ctypes.c_int), ('cyBottomHeight', ctypes.c_int)]
        dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(MARGINS(-1, -1, -1, -1)))
    except Exception:
        pass
    _acrylic(hwnd, tint)


def main():
    global _main_win, _lyrics_win
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('MIUI.Musicdl.Desktop')
    except Exception:
        pass

    # 单实例：已有**可见窗口** -> 聚焦后直接退出（不再起第二个后端）
    if port_open(HOST, PORT):
        if focus_existing_window():
            return 0
        # 端口占着却没有窗口 = 上次的残留进程，清掉再开，否则双击永远没反应
        _kill_stale_backend()

    if not start_backend():
        fatal('本地服务未能在 %s 上启动。\n请检查端口是否被占用，或查看 server.log。' % URL)
        return 1

    import webview
    bridge = Bridge()
    _main_win = webview.create_window(
        APP_NAME,
        URL,
        width=1180,
        height=880,
        background_color='#000000' if TRANSPARENT else '#120c18',
        transparent=TRANSPARENT,
        shadow=not TRANSPARENT,
        frameless=True,          # 自绘标题栏：客户端铺满整窗，右侧不再露残影
        easy_drag=False,
        js_api=bridge,
        text_select=False,
        confirm_close=False,
    )
    _lyrics_win = webview.create_window(
        LYR_TITLE,
        BASE + '/lyrics',
        width=LYR_W,
        height=LYR_H,
        frameless=True,
        easy_drag=True,
        on_top=True,
        transparent=TRANSPARENT,
        background_color='#000000',
        shadow=False,
        resizable=False,
        min_size=(120, 40),   # 默认最小 200x100 会把歌词窗高度钳在 100，导致反复重设 y 而一直下移
        x=0,
        y=-1200,          # 先放到屏幕外，拿到透明表面后再由看门狗收起
        hidden=True,      # 必须一开始就隐藏，否则 pywebview 会额外再建一个可见副本
    )
    threading.Thread(target=_watch_lyrics_window, args=(_lyrics_win,), daemon=True,
                     name='lyrics-window').start()
    threading.Thread(target=_watch_main_window, args=(_main_win,), daemon=True,
                     name='main-window-guard').start()
    try:
        webview.start(
            func=_apply_shell_style,
            icon=ICON if os.path.exists(ICON) else None,
            gui='edgechromium',
            private_mode=False,
            storage_path=STORAGE,
            debug=False,
        )
    finally:
        try:
            if _owns_server and _server is not None:
                _server.shutdown()
        except Exception:
            pass
        os._exit(0)


if __name__ == '__main__':
    try:
        code = main()
        os._exit(code or 0)
    except Exception:
        fatal('启动异常：\n\n' + traceback.format_exc()[-1200:])
        os._exit(1)


