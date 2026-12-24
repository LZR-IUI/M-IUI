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

_LOG_PATH = os.path.join(DATA_DIR, 'm-iui-window.log')


def _log(msg):
    """窗口层的动作流水（排查"打开就跳""还原闪"用）。只保留最近 400 行。"""
    try:
        line = '%s %s' % (time.strftime('%H:%M:%S'), msg)
        with open(_LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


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

    def blink(self):
        """调试用：只把 WebView2 控件藏一下再显示（不动窗口）。"""
        return _blink_webview()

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
                    # 最小化前先冻一帧：还原时先用它盖住，再等真画面
                    _grab_snapshot()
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

    def page_ready(self):
        if not _PAGE_READY[0]:
            _PAGE_READY[0] = time.time()
            _log('page_ready: %.1fs' % (_PAGE_READY[0] - _T0[0]))
        return True

    def layout_probe(self):
        """调试用：报告窗体与 WebView2 的真实尺寸关系。"""
        box = {}

        def _go():
            try:
                win, form, ctl = _alpha_targets()
                n = []
                if form is not None:
                    n.append('form.cli=%sx%s' % (form.ClientSize.Width, form.ClientSize.Height))
                if ctl is not None:
                    b = ctl.Bounds
                    n.append('ctl=%s,%s %sx%s' % (b.X, b.Y, b.Width, b.Height))
                    n.append('ctl.dock=%s' % (getattr(ctl, 'Dock', '?')))
                    try:
                        n.append('ctl.dpi=%s' % ctl.DeviceDpi)
                    except Exception:
                        pass
                    p = getattr(ctl, 'Parent', None)
                    if p is not None:
                        n.append('parent.cli=%sx%s' % (p.ClientSize.Width, p.ClientSize.Height))
                return ' '.join(n)
            except Exception as e:
                return 'ERR %r' % (e,)
        try:
            from System import Action
            win, form, ctl = _alpha_targets()
            form.BeginInvoke(Action(lambda: box.update(r=_go())))
            time.sleep(0.25)
            return box.get('r') or 'timeout'
        except Exception as e:
            return 'ERR %r' % (e,)

    def sync_window(self, w=0, h=0):
        """页面在"还原/重新可见"后报上自己的视口尺寸，宿主把窗口摆回去。

        从最小化恢复时，WebView2 偶尔还按最小化前的尺寸画，窗口却被系统
        缩成了别的尺寸——表现就是右下角被裁掉一截。这里以页面视口为准，
        把窗口外框对齐到页面尺寸，尺寸一致时只轻推一下逼它重排。
        """
        import ctypes
        u = ctypes.windll.user32
        try:
            hwnd = _main_form_hwnd()
            if not hwnd:
                return False
            w = int(w or 0)
            h = int(h or 0)
            if w < 700 or h < 500:
                return False
            x, y, cw, ch = _win_rect(hwnd)
            if cw <= 0 or ch <= 0:
                return False
            # 只记录 + 重绘，绝不摆窗口。页面每次 focus/可见性变化都会报一次视口
            # 尺寸，而 innerWidth 和窗口客户区在缩放/DPI 下常差几个像素——以前这里
            # 按页面尺寸 SetWindowPos，结果每点一下就挪一下窗口，用户感受就是
            # "应用一直在跳""下面控制栏点不了"。摆位只在启动时做一次。
            lx, ly, lw, lh = _LAST_RECT
            if (time.time() - _LAST_RECT_TS) < 10 and lw > 400 and lh > 300:
                globals()['_LAST_RECT_TS'] = 0.0
                _log('sync(restore): page=%sx%s rect=%s last=%s'
                     % (w, h, (x, y, cw, ch), (lx, ly, lw, lh)))
            else:
                _log('sync: page=%sx%s rect=%s (no move)' % (w, h, (x, y, cw, ch)))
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
    _log('clamp: called')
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
    _log('clamp: move %s -> %s,%s %sx%s' % ((x, y, cw, ch), nx, ny, nw, nh))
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

    # 启动这段用户是"看不见"的，全靠下面这个顺序：pywebview 建窗后还会在页面
    # 加载完那一刻自己把窗口搬一次（用户看到的"打开就跳"），而任何 move/resize
    # 都会把 WebView2 刚建好的透明合成打掉（用户看到的"透明背景没了"）。
    # 所以：先把窗口藏起来 → 等页面就绪、等位置不再被动 → 摆到位 → 显形并
    # 复位 → 确认没再被搬动。全程只显形一次，没有跳，也没有闪。
    try:
        import ctypes.wintypes as wt
        wa = wt.RECT()
        u.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0)
        u.ShowWindow(hwnd, 0)                      # SW_HIDE：把这一串动作藏起来

        def _target_rect():
            x, y, w, h = _win_rect(hwnd)
            nw, nh = (w, h) if (w > 900 and h > 700) else (1180, 880)
            return (wa.left + max(0, ((wa.right - wa.left) - nw) // 2),
                    wa.top + max(0, ((wa.bottom - wa.top) - nh) // 3), nw, nh)

        def _settle(sec):
            """等到窗口矩形连续 0.8 秒不再变化（pywebview 那次搬家结束）。"""
            t_end = time.time() + sec
            last, stable = _win_rect(hwnd), 0
            while time.time() < t_end:
                time.sleep(0.2)
                cur = _win_rect(hwnd)
                stable = stable + 1 if cur == last else 0
                last = cur
                if stable >= 4:
                    break
            return last

        # 1) 页面就绪（它自己那次 sync_window 也在其中）
        t_end = time.time() + 8.0
        while time.time() < t_end and not _PAGE_READY[0]:
            time.sleep(0.15)
        # 2) 启动那一刻 main_hwnd() 只能摸到还停在 -32000 的"占位副本"，页面就绪后
        #    重新认一次真正给用户看的那个窗口。
        for _ in range(30):
            h2 = main_hwnd()
            if h2 and u.IsWindowVisible(h2) and _win_rect(h2)[2] > 700:
                if int(h2) != int(hwnd):
                    _log('boot: hwnd %s -> %s' % (hwnd, h2))
                    hwnd = h2
                    u.ShowWindow(hwnd, 0)
                    if os.path.exists(ICON):       # 图标也补到真窗口上
                        IMAGE_ICON, LR_LOADFROMFILE, WM_SETICON = 1, 0x0010, 0x0080
                        for size, kind in ((32, 1), (16, 0)):
                            hh = u.LoadImageW(None, ICON, IMAGE_ICON, size, size, LR_LOADFROMFILE)
                            if hh:
                                u.SendMessageW(hwnd, WM_SETICON, kind, hh)
                break
            time.sleep(0.1)
        _settle(3.0)                               # 3) 等它搬完
        _MAIN_HWND[0] = int(hwnd)                  # 记住这个真窗口，之后别再认错
        nx, ny, nw, nh = _target_rect()
        if _win_rect(hwnd) != (nx, ny, nw, nh):
            u.SetWindowPos(hwnd, 0, nx, ny, nw, nh, 0x0004 | 0x0010)
            time.sleep(0.3)
        u.ShowWindow(hwnd, 5)                      # SW_SHOW：第一次也是唯一一次显形
        time.sleep(0.25)
        # 启动这一次不要 cycle：刚显形的窗口本来就是透明的，再 Hide 0.3 秒反而多一次闪。
        _alpha_repair('soft')
        # 4) 显形后如果又被搬动，重摆一次（这次不再藏，只挪 0 尺寸）
        for _ in range(2):
            time.sleep(0.45)
            if _win_rect(hwnd) == (nx, ny, nw, nh):
                break
            _log('boot: moved after show -> %s' % (_win_rect(hwnd),))
            u.SetWindowPos(hwnd, 0, nx, ny, nw, nh, 0x0004 | 0x0010)
            time.sleep(0.2)
            _alpha_repair('soft')
        _QUIET_UNTIL[0] = time.time() + 3.0
        _log('boot: done %s' % (_win_rect(hwnd),))
    except Exception as e:
        _log('boot ERR %r' % (e,))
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
    # 冷启动的透明复位已经在搬到用户眼前之前做过了（见上面的 _alpha_repair），
    # 这里不再补刀：那时候补一刀，窗口就会在打开几秒后跳一下。
    try:
        if not globals().get('_ALPHA_WATCH_ON'):
            globals()['_ALPHA_WATCH_ON'] = True
            threading.Thread(target=_transparency_watch, daemon=True).start()
    except Exception:
        pass
    # 还原遮盖的探针线程：一发现"图标态→正常态"就立刻盖冻结帧
    try:
        if not globals().get('_RESTORE_POLL_ON'):
            globals()['_RESTORE_POLL_ON'] = True
            threading.Thread(target=_restore_poll, daemon=True,
                             name='restore-poll').start()
            _log('shell: restore-poll started')
    except Exception as e:
        _log('shell: poll ERR %r' % (e,))
    # 遮罩窗体提前建好 + 每秒刷一次"最后一帧"，还原时才能做到零延迟盖上去
    try:
        if not globals().get('_SNAP_KEEP_ON'):
            globals()['_SNAP_KEEP_ON'] = True
            threading.Thread(target=_snap_keepalive, daemon=True,
                             name='snap-keepalive').start()
            _overlay_prewarm()
    except Exception as e:
        _log('snap keepalive ERR %r' % (e,))

    # 主窗口绝不该压在其他程序上面：清掉可能被带上的置顶位
    try:
        HWND_NOTOPMOST = -2
        # 不能带 SWP_NOZORDER，否则根本不改 Z 序
        u.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002)
    except Exception:
        pass

    # 全部弄完再让它出现（创建时是 hidden 的）
    try:
        if False and _main_win is not None:
            _main_win.show()
            _log('shell: shown')
    except Exception as e:
        _log('shell: show ERR %r' % (e,))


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


_MAIN_HWND = [0]


def _main_form_hwnd():
    """主窗口的真实句柄。

    pywebview 会额外留一个同名、停在 -32000、尺寸 160x28 的隐藏副本，FindWindowW
    经常先摸到它；而按标题找又要求窗口可见（最小化那一瞬间不可见）。所以这里
    用"尺寸够大"来认人，并且把认准的那个缓存下来。
    """
    import ctypes
    u = ctypes.windll.user32
    c = _MAIN_HWND[0]
    if c:
        # 注意不能再用尺寸校验：窗口最小化后 GetWindowRect 会变成 -32000/160x28，
        # 跟那个占位副本长得一模一样，用它判断会把真窗口判成假的。
        if u.IsWindow(c):
            return c
        _MAIN_HWND[0] = 0
    h = _find_main_hwnd()
    if h:
        _MAIN_HWND[0] = int(h)
        return h
    try:
        win, form, ctl = _alpha_targets()
        if form is not None:
            fh = int(form.Handle.ToInt64())
            x, y, w, h = _win_rect(fh)
            if w > 500 and h > 400:
                _MAIN_HWND[0] = fh
                return fh
    except Exception:
        pass
    return 0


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
                # Hide 和 Show 之间不要留空档：留了（哪怕 0.3 秒）WebView2 就当成
                # "真的被隐藏"处理，把内容层卸掉，再显示时中间整块空白；
                # 紧挨着调用才是 pywebview 初始化时那种"同一帧里换个可见性"，
                # 只重建合成，不动内容层。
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
                # 停在屏幕外等合成重建完再搬回来：搬回来那一刻如果页面还没出图，
                # 用户看到的是一块深色底板（0.4~0.5 秒）。等多久由 MIUI_DWELL 调。
                time.sleep(max(0.0, float(os.environ.get('MIUI_DWELL', '0.0'))))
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
        res = ' '.join(box.get('r') or ['timeout'])
        _log('repair[%s]: %s' % (mode, res))
        return res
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


# ---------------- 还原遮盖：最后一帧冻结帧（1.2.23） ----------------
# 最小化还原那一瞬间 WebView2 的合成还在重建，窗口里先只有窗体底色，之后才是
# 真画面——看起来就是"闪一下 + 一块深色板"。这一层在还原的瞬间把最小化前的
# 最后一帧盖上去，等页面真的画出来了再淡出：用户看到的是画面原样接续，没有
# 闪、没有底色板，也不用把窗口推迟出现。
_SNAP = {'bmp': None, 'rect': None}
_OVER = {'form': None, 'shown': False, 'hwnd': 0}
_QUIET_UNTIL = [0.0]
# Hide/Show 之间留给 DWM 撤窗口的时间（秒）。太小等于没隐藏，透明回不来。
_CYCLE_GAP = float(os.environ.get('MIUI_CYCLE_GAP', '0.30'))
_RESTORE_LOCK = threading.Lock()
_PAGE_READY = [0.0]
_T0 = [time.time()]


def _page_ready():
    """页面自己报过"已经跑起来"。

    没报之前一律不做复位：那时页面本来就还在加载，任何"是不是透了/是不是在
    画"的判断都会得到"不正常"，于是窗口被搬来搬去——用户说的"每次打开之后
    应用都会在跳"就是这么来的。
    """
    if _PAGE_READY[0]:
        return True
    return (time.time() - _T0[0]) > 15.0    # 兜底：页面一直没吭声也别永远不修


def _ui(fn, wait=0.0):
    """把动作丢到 WinForms 的 UI 线程执行（建/显示窗体只能在那个线程）。"""
    try:
        win, form, ctl = _alpha_targets()
        if form is None:
            return False
        from System import Action
        form.BeginInvoke(Action(fn))
        if wait:
            time.sleep(wait)
        return True
    except Exception as e:
        _log('ui ERR %r' % (e,))
        return False


def _grab_snapshot(quiet=False):
    """把窗口此刻在屏幕上的样子抓成一张位图（还原时当遮盖用）。"""
    try:
        import clr  # noqa: F401
        from System.Drawing import Bitmap, Graphics, Size

        hwnd = int(_main_form_hwnd() or 0)
        if not hwnd:
            return None
        u = ctypes.windll.user32
        if u.IsIconic(hwnd) or not u.IsWindowVisible(hwnd):
            return None                      # 已经最小化/看不见了，抓到的不是自己
        x, y, w, h = _win_rect(hwnd)
        if w < 200 or h < 200 or x < -10000 or y < -10000:
            return None
        bmp = Bitmap(w, h)
        g = Graphics.FromImage(bmp)
        g.CopyFromScreen(x, y, 0, 0, Size(w, h))
        g.Dispose()
        if _SNAP['rect'] != (x, y, w, h):
            _log('snap: %sx%s @%s,%s' % (w, h, x, y))
        _SNAP['bmp'] = bmp
        _SNAP['rect'] = (x, y, w, h)
        return bmp
    except Exception as e:
        if not quiet:
            _log('snap ERR %r' % (e,))
        return None


def _snap_keepalive():
    """后台每秒刷新一次"最后一帧"，这样不管用户是点按钮最小化还是从任务栏
    最小化，还原时手里都有一张刚刚的画面可以盖上去。"""
    while True:
        try:
            time.sleep(1.0)
            if _QUIET_UNTIL[0] > time.time():
                continue
            if not _page_ready() or _OVER['shown']:
                continue
            _grab_snapshot(quiet=True)
        except Exception:
            time.sleep(1.0)


def _overlay_prewarm():
    """提前把遮罩窗体建好（首次建 Form 要上百毫秒，还原时才建就来不及了）。"""
    def _mk():
        try:
            import clr  # noqa: F401
            from System.Windows.Forms import (Form, FormBorderStyle,
                                              FormStartPosition, ImageLayout)
            from System.Drawing import Color
            f = _OVER['form']
            if f is not None and not getattr(f, 'IsDisposed', False):
                return 'exists'
            f = Form()
            f.FormBorderStyle = getattr(FormBorderStyle, 'None')
            f.ShowInTaskbar = False
            f.StartPosition = FormStartPosition.Manual
            f.MinimizeBox = False
            f.MaximizeBox = False
            f.TopMost = True
            f.Text = 'M-IUI-SNAP'
            f.BackColor = Color.Black
            f.BackgroundImageLayout = getattr(ImageLayout, 'None')
            f.Opacity = 0.0
            f.Show()
            f.Hide()
            hwnd = int(f.Handle.ToInt64())
            u = ctypes.windll.user32
            GWL_EXSTYLE = -20
            st = u.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            u.SetWindowLongW(hwnd, GWL_EXSTYLE, st | 0x08000000 | 0x00000080)
            _OVER['form'] = f
            _OVER['hwnd'] = hwnd
            return 'ready'
        except Exception as e:
            _log('overlay prewarm ERR %r' % (e,))
            return 'ERR'
    try:
        _ui(_mk, wait=1.0)
        _log('overlay: prewarmed')
    except Exception:
        pass


def _overlay_show():
    """显示冻结帧遮罩（UI 线程）。"""
    try:
        import clr  # noqa: F401
        from System.Windows.Forms import (Form, FormBorderStyle,
                                          FormStartPosition, ImageLayout)
        from System.Drawing import Color

        bmp = _SNAP['bmp']
        rect = _SNAP['rect']
        if bmp is None or not rect:
            return 'no snap'
        f = _OVER['form']
        if f is None or getattr(f, 'IsDisposed', False):
            f = Form()
            f.FormBorderStyle = getattr(FormBorderStyle, 'None')
            f.ShowInTaskbar = False
            f.StartPosition = FormStartPosition.Manual
            f.MinimizeBox = False
            f.MaximizeBox = False
            f.TopMost = True
            f.Text = 'M-IUI-SNAP'
            f.BackColor = Color.Black
            f.BackgroundImageLayout = getattr(ImageLayout, 'None')
            _OVER['form'] = f
        f.BackgroundImage = bmp
        f.Opacity = 1.0
        f.Show()
        f.Opacity = 1.0
        # 位置用物理像素摆，绕开 WinForms 的 DPI 换算；顺便禁掉激活/任务栏
        u = ctypes.windll.user32
        hwnd = int(f.Handle.ToInt64())
        GWL_EXSTYLE = -20
        st = u.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        u.SetWindowLongW(hwnd, GWL_EXSTYLE, st | 0x08000000 | 0x00000080)  # NOACTIVATE|TOOLWINDOW
        u.SetWindowPos(hwnd, -1, rect[0], rect[1], rect[2], rect[3], 0x0010 | 0x0040)
        _OVER['hwnd'] = hwnd
        _OVER['shown'] = True
        return 'shown'
    except Exception as e:
        _log('overlay show ERR %r' % (e,))
        return 'ERR'


def _overlay_hide():
    """淡出并收掉遮罩（UI 线程）。"""
    try:
        f = _OVER['form']
        if f is None or not _OVER['shown']:
            return 'no overlay'
        for i in range(5):
            f.Opacity = 1.0 - (i + 1) / 5.0
            time.sleep(0.022)
        f.Hide()
        f.Opacity = 1.0
        f.BackgroundImage = None
        _OVER['shown'] = False
        return 'hidden'
    except Exception as e:
        _log('overlay hide ERR %r' % (e,))
        _OVER['shown'] = False
        return 'ERR'


_PROBE = {'bmp': None, 'w': 0, 'h': 0}


def _nudge_webview():
    """逼 WebView2 重新按窗口算一次自己的尺寸/合成。

    还原之后常见的不是"没画面"，而是"只画了一部分"：窗口 1148 宽，画面只铺到
    中间就断了，右边露出桌面。根因是 WebView2 的 Bounds 还停在最小化前/旧值上。
    这里把它抖 1px 再抖回来，强制它重排一次（比整页 reload 轻得多）。
    """
    def _go():
        try:
            import clr  # noqa: F401
            from System.Drawing import Rectangle
            win, form, ctl = _alpha_targets()
            if ctl is None:
                return 'no ctl'
            b = ctl.Bounds
            ctl.Bounds = Rectangle(b.X, b.Y, max(1, b.Width - 1), b.Height)
            ctl.Bounds = b
            return 'nudged %sx%s' % (b.Width, b.Height)
        except Exception as e:
            return 'ERR %r' % (e,)
    box = {}
    try:
        win, form, ctl = _alpha_targets()
        if form is None:
            return 'no form'
        from System import Action
        form.BeginInvoke(Action(lambda: box.update(r=_go())))
        time.sleep(0.12)
        res = box.get('r') or 'timeout'
        _log('nudge: %s' % res)
        return res
    except Exception as e:
        _log('nudge ERR %r' % (e,))
        return 'ERR'


def _paint_alive(hwnd):
    """窗口里到底还有没有"画面"。

    这个界面上永远有亮东西（标题字、歌词、按钮、进度条），而"没画面"就是窗体
    自己的深色底色（17,16,22），整窗一个亮像素都没有。所以判据用"亮像素个数"，
    不用"整窗颜色是否均匀"——深色界面配深色桌面时，颜色本来就是均匀的。

    取像素必须"一次抓整块再点数"：逐点 GetDC/GetPixel 要几秒，还原时根本来不及。
    """
    try:
        import clr  # noqa: F401
        from System.Drawing import Bitmap, Graphics, Size

        x, y, w, h = _win_rect(hwnd)
        if w < 200 or h < 200 or x < -10000 or y < -10000:
            return True          # 窗口在屏幕外/尺寸异常：不判，别乱修
        bmp = Bitmap(w, h)
        g = Graphics.FromImage(bmp)
        g.CopyFromScreen(x, y, 0, 0, Size(w, h))
        g.Dispose()
        n = 0
        for gy in range(1, 15):
            for gx in range(1, 29):
                c = bmp.GetPixel(int(w * gx / 30.0), int(h * gy / 16.0))
                if c.R > 80 or c.G > 80 or c.B > 80:
                    n += 1
        bmp.Dispose()
        if n < 8:
            _log('probe: bright=%d (dead)' % n)
            return False
        return True
    except Exception as e:
        _log('probe ERR %r' % (e,))
        return True


def _restore_seq():
    """还原时序：先盖冻结帧 → 底下做复位 → 页面真画出来了再淡出遮罩。"""
    if not _RESTORE_LOCK.acquire(False):
        return
    try:
        if os.environ.get('MIUI_SEQ', '') == '0':
            _log('restore: seq skipped (MIUI_SEQ=0)')
            return
        t0 = time.time()
        hwnd = int(_main_form_hwnd() or 0)
        # 实测记录（同一台机器、同一版本，每种组合各跑 3~4 轮）：
        #   · 原地 Hide/Show、只闪 WebView2 控件、抖 1px 尺寸、在窗口上盖冻结帧
        #     遮罩 —— 都有三到五成概率把 WebView2 的内容层弄没：中间整块空白
        #     （只剩固定的标题栏）、只画左半、或画面放大错位；坏掉之后重载页面
        #     也救不回来，只能重启应用。
        #   · 挪到屏幕外 → Hide/Show → 挪回来（_alpha_repair('off')）—— 1.2.22 用的
        #     就是这一招，用户实际用下来只有"闪一下"，没出现过内容坏掉。
        # 所以还原阶段只保留这一招，其余一律不动。
        if os.environ.get('MIUI_MASK', '0') == '1' and _SNAP['bmp'] is not None:
            _ui(_overlay_show, wait=0.1)
            time.sleep(0.35)
            _ui(_overlay_hide, wait=0.2)
        # 挪到屏幕外 Hide/Show 一次。挪出去是为了让那一下闪看不见。
        time.sleep(0.35)
        try:
            _alpha_repair('off')
        except Exception:
            pass
        _log('restore: seq %.2fs %s' % (time.time() - t0,
                                        _win_rect(hwnd) if hwnd else '?'))
    except Exception as e:
        _log('restore ERR %r' % (e,))
    finally:
        _RESTORE_LOCK.release()


def _restore_poll():
    """25ms 一拍盯着"图标态→正常态"，一还原就立刻走遮盖时序。

    不用页面的 visibilitychange：那条路要等 200~300ms，那时候深色板早就露了。
    """
    try:
        u = ctypes.windll.user32
    except Exception:
        return
    down = False
    while True:
        try:
            time.sleep(0.012)
            if not _page_ready() or (time.time() - _T0[0]) < 6.0:
                # 启动阶段窗口会短暂不可见，那不是"还原"，别在这里抢着修
                down = False
                continue
            hwnd = _main_form_hwnd()
            if not hwnd:
                continue
            ic = u.IsIconic(hwnd) or not u.IsWindowVisible(hwnd)
            if ic:
                down = True
                continue
            if down:
                down = False
                threading.Thread(target=_restore_seq, daemon=True).start()
        except Exception:
            pass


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
            if not _page_ready() or _OVER['shown'] or _RESTORE_LOCK.locked():
                continue          # 页面还在起 / 正在还原复位，别插手
            if time.time() < _QUIET_UNTIL[0]:
                continue          # 刚复位过，给它 3 秒稳定，别来回搬
            if _is_zoomed():
                # 最大化时四角是直角，没有角点可看，跳过
                continue
            x, y, w, h = _win_rect(hwnd)
            if w < 200 or h < 200:
                continue
            # 只看"窗口自己还在不在画"。以前还拿角上那一点跟窗口外比，判断"透不
            # 透"——界面现在的边缘本来就有一圈深色光边，那个点永远比窗外深，
            # 于是每次采样都判成"丢了透明"，窗口被反复搬到屏幕外再搬回来：
            # 表现就是"应用一直在跳""控制栏点不动"。这条判据已删除。
            if _paint_alive(hwnd):
                fails = 0
                continue
            # 只记录，不再自动复位。
            # 判"透没透/画没画"在这个界面上没有可靠判据：界面是深色半透的，透
            # 出深色桌面时整窗看起来就是一片匀色，跟"真的停在窗体底色"在像素上
            # 分不开。误判一次就把窗口搬到屏幕外再搬回来——用户看到的是"应用
            # 一直在跳"和"控制栏点不动"。复位改成只在两个确定会出问题的时刻
            # 做：启动（窗口还藏着的时候）和最小化还原（遮罩盖着的时候）。
            _log('watch: looks blank (log only)')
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
    mode = os.environ.get('MIUI_HEAL', 'off')

    def _run():
        try:
            time.sleep(max(0.0, float(delay)))
            _darken_form()
            if not _page_ready():
                _log('heal: skip (page not ready)')
                return
            if _OVER['shown'] or _RESTORE_LOCK.locked() or time.time() < _QUIET_UNTIL[0]:
                _log('heal: skip (busy)')
                return
            # 这里不再自动复位。真正的复位只有两处：启动（窗口还藏着）和最小化
            # 还原（遮罩盖着）。原先这里按像素判断"是不是没画"，判据在深色半透
            # 界面上不成立，误判就把窗口搬走一次，用户看到的就是"一直在跳"。
            _log('heal: watch only (no repair)')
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


def _blink_webview(dark=0.18):
    """只把 WebView2 控件本身藏一下再显示，窗口不动。

    还原之后透明合成会丢（整窗变成不透明的深色），而窗口级 Hide/Show 虽然能
    把透明救回来，却会把内容层一起弄没。这里只动控件：窗口始终在屏上、位置和
    尺寸都不变，WebView2 会重新走一遍"上屏时读 DefaultBackgroundColor"的流程，
    透明回来、页面还留在原地。
    """
    try:
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Color

        win, form, ctl = _alpha_targets()
        if ctl is None or form is None:
            return 'no ctl'
        box = {}

        def _do():
            n = []
            try:
                ctl.DefaultBackgroundColor = Color.Transparent
                ctl.Visible = False
                time.sleep(dark)
                ctl.Visible = True
                ctl.Invalidate()
                n.append('blink %.2f' % dark)
            except Exception as e:
                n.append('ERR %r' % (e,))
            return n

        form.BeginInvoke(Action(lambda: box.update(r=_do())))
        time.sleep(dark + 0.25)
        return ' '.join(box.get('r', ['timeout']))
    except Exception as e:
        return 'ERR %r' % (e,)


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
        open(_LOG_PATH, 'w', encoding='utf-8').close()
    except Exception:
        pass
    _log('=== start pid=%s ===' % os.getpid())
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
    # WebView2 默认把"被遮挡/最小化"的窗口当成后台页：渲染进程降频、合成停摆，
    # 还原那一下要重新出图，看起来就是闪一下 + 半秒底片。这几个开关让它别停。
    # 试验开关（默认关）：让 WebView2 别把最小化的窗口当后台页。实测对"还原后
    # 出图"帮助不明显，反而会抬高最小化时的占用，所以默认不启用。
    if os.environ.get('MIUI_W2ARGS', '0') == '1':
        os.environ.setdefault(
            'WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS',
            '--disable-features=CalculateNativeWinOcclusion '
            '--disable-background-timer-throttling --disable-renderer-backgrounding '
            '--disable-backgrounding-occluded-windows')
    bridge = Bridge()
    _main_win = webview.create_window(
        APP_NAME,
        URL,
        width=1164,
        height=841,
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


