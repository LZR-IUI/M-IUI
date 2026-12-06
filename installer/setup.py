# -*- coding: utf-8 -*-
"""M-IUI 安装程序

GUI 向导：选安装目录 → 复制程序 → 建快捷方式 → 写卸载信息。
命令行：
    --silent --dir <path>   静默安装到指定目录
"""
import os
import queue
import subprocess
import sys
import threading
import winreg

APP = 'M-IUI'
APP_VER = '1.1.0'
PUBLISHER = 'M-IUI'
UNINST_KEY = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\M-IUI'
DEFAULT_DIR = r'D:\M-IUI'


def res_path(*parts):
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def payload_dir():
    return res_path('payload')


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def make_shortcut(lnk, target, workdir, icon):
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
        "$s.TargetPath='%s';$s.WorkingDirectory='%s';$s.IconLocation='%s';"
        "$s.Description='M-IUI 音乐播放器';$s.Save()" % (lnk, target, workdir, icon)
    )
    subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                   creationflags=0x08000000, capture_output=True)


def write_uninstaller(target):
    """2KB 的小卸载脚本：先删快捷方式和注册表，再延迟删除程序目录。"""
    desk = os.path.join(os.environ.get('USERPROFILE', ''), 'Desktop')
    start = os.path.join(os.environ.get('APPDATA', ''),
                         r'Microsoft\Windows\Start Menu\Programs')
    ps1 = f"""$ErrorActionPreference='SilentlyContinue'
Remove-Item -LiteralPath "{os.path.join(desk, 'M-IUI.lnk')}" -Force
Remove-Item -LiteralPath "{os.path.join(start, 'M-IUI.lnk')}" -Force
Remove-Item -LiteralPath 'HKCU:\\{UNINST_KEY}' -Recurse -Force
$dir = "{target}"
Start-Process powershell -WindowStyle Hidden -ArgumentList '-NoProfile','-Command',"Start-Sleep -Milliseconds 1200; Remove-Item -LiteralPath '$dir' -Recurse -Force"
"""
    path = os.path.join(target, 'uninstall.ps1')
    with open(path, 'w', encoding='utf-8-sig') as fp:
        fp.write(ps1)
    return path


def register_uninstall(target, unins):
    size = max(1, dir_size(target) // 1024)
    values = {
        'DisplayName': APP,
        'DisplayVersion': APP_VER,
        'Publisher': PUBLISHER,
        'DisplayIcon': os.path.join(target, 'M-IUI.exe'),
        'InstallLocation': target,
        'UninstallString': f'powershell -NoProfile -ExecutionPolicy Bypass -File "{unins}"',
        'QuietUninstallString': f'powershell -NoProfile -ExecutionPolicy Bypass -File "{unins}"',
        'EstimatedSize': size,
        'NoModify': 1,
        'NoRepair': 1,
    }
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINST_KEY) as k:
        for name, val in values.items():
            if isinstance(val, int):
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, val)
            else:
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)


def do_install(target, desktop=True, startmenu=True, progress=None):
    """复制文件 + 建快捷方式 + 注册卸载。progress(percent, text) 可为空。"""
    target = os.path.abspath(target)
    src = payload_dir()
    files = []
    for root, _dirs, fs in os.walk(src):
        for f in fs:
            files.append(os.path.join(root, f))
    total = max(1, len(files))

    for i, f in enumerate(files):
        rel = os.path.relpath(f, src)
        dst = os.path.join(target, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(f, 'rb') as r, open(dst, 'wb') as w:
            while True:
                chunk = r.read(1024 * 256)
                if not chunk:
                    break
                w.write(chunk)
        if progress:
            progress(int(i * 80 / total), f'正在释放 {rel}')

    exe = os.path.join(target, 'M-IUI.exe')
    icon = os.path.join(target, 'icon.ico')
    if not os.path.exists(icon):
        icon = exe

    if progress:
        progress(84, '正在创建快捷方式')
    if desktop:
        make_shortcut(os.path.join(os.environ.get('USERPROFILE', ''), 'Desktop', 'M-IUI.lnk'),
                      exe, target, icon)
    if startmenu:
        sm = os.path.join(os.environ.get('APPDATA', ''),
                          r'Microsoft\Windows\Start Menu\Programs')
        os.makedirs(sm, exist_ok=True)
        make_shortcut(os.path.join(sm, 'M-IUI.lnk'), exe, target, icon)

    if progress:
        progress(92, '正在登记卸载信息')
    unins = write_uninstaller(target)
    try:
        register_uninstall(target, unins)
    except Exception:
        pass
    if progress:
        progress(100, '安装完成')
    return exe


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    BG = '#ffffff'
    FG = '#2a2440'
    SUB = '#8a86a0'
    ACC = '#9A6CF0'
    LINE = '#e8e4f2'

    root = tk.Tk()
    root.title('M-IUI 安装程序')
    root.configure(bg=BG)
    root.resizable(False, False)
    W, H = 620, 470
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f'{W}x{H}+{(sw - W) // 2}+{(sh - H) // 3}')

    try:
        root.iconbitmap(res_path('icon.ico'))
    except Exception:
        pass

    head = tk.Frame(root, bg=BG)
    head.pack(fill='x', padx=34, pady=(30, 0))
    tk.Label(head, text='M-IUI', bg=BG, fg=FG, font=('Microsoft YaHei UI', 26, 'bold')).pack(anchor='w')
    tk.Label(head, text='桌面音乐播放器 · 安装到本机', bg=BG, fg=SUB,
             font=('Microsoft YaHei UI', 10)).pack(anchor='w', pady=(2, 0))

    tk.Frame(root, bg=LINE, height=1).pack(fill='x', padx=34, pady=(18, 0))

    body = tk.Frame(root, bg=BG)
    body.pack(fill='both', expand=True, padx=34, pady=(18, 0))

    tk.Label(body, text='安装位置', bg=BG, fg=FG,
             font=('Microsoft YaHei UI', 10, 'bold')).pack(anchor='w')
    row = tk.Frame(body, bg=BG)
    row.pack(fill='x', pady=(6, 0))
    path_var = tk.StringVar(value=DEFAULT_DIR)
    entry = tk.Entry(row, textvariable=path_var, bg='#f7f5fc', fg=FG, relief='flat',
                     font=('Microsoft YaHei UI', 10), insertbackground=FG,
                     highlightthickness=1, highlightbackground=LINE, highlightcolor=ACC)
    entry.pack(side='left', fill='x', expand=True, ipady=7)

    def browse():
        d = filedialog.askdirectory(initialdir=os.path.dirname(path_var.get()) or 'D:\\')
        if d:
            path_var.set(os.path.join(d.replace('/', '\\'), 'M-IUI'))

    tk.Button(row, text='浏览', command=browse, bg='#f2eefc', fg=ACC, relief='flat',
              font=('Microsoft YaHei UI', 9), activebackground='#e6dffa',
              cursor='hand2', padx=14, pady=5).pack(side='left', padx=(8, 0))

    tk.Label(body, text='这是一个全新安装：不含任何歌单、收藏歌曲与自定义背景。',
             bg=BG, fg='#b98a2a', font=('Microsoft YaHei UI', 9),
             wraplength=520, justify='left').pack(anchor='w', pady=(10, 0))

    desk_var = tk.BooleanVar(value=True)
    menu_var = tk.BooleanVar(value=True)
    run_var = tk.BooleanVar(value=True)
    for text, var in (('创建桌面快捷方式', desk_var),
                      ('添加到开始菜单', menu_var),
                      ('安装完成后立即启动', run_var)):
        cb = tk.Checkbutton(body, text=text, variable=var, bg=BG, fg=FG,
                            activebackground=BG, activeforeground=FG, selectcolor=BG,
                            font=('Microsoft YaHei UI', 9), bd=0, highlightthickness=0,
                            cursor='hand2')
        cb.pack(anchor='w', pady=(8, 0))

    bar = ttk.Style()
    try:
        bar.theme_use('clam')
    except Exception:
        pass
    bar.configure('M.Horizontal.TProgressbar', troughcolor='#f0ecfa', background=ACC,
                  bordercolor='#f0ecfa', lightcolor=ACC, darkcolor=ACC, thickness=6)
    prog = ttk.Progressbar(body, style='M.Horizontal.TProgressbar',
                           orient='horizontal', mode='determinate', maximum=100)
    prog.pack(fill='x', pady=(20, 0))

    status = tk.Label(body, text='准备就绪', bg=BG, fg=SUB,
                      font=('Microsoft YaHei UI', 9), anchor='w')
    status.pack(fill='x', pady=(8, 0))

    foot = tk.Frame(root, bg=BG)
    foot.pack(fill='x', padx=34, pady=(14, 24))
    btn = tk.Button(foot, text='开始安装', bg=ACC, fg='#ffffff', relief='flat',
                    font=('Microsoft YaHei UI', 11, 'bold'), activebackground='#8158d8',
                    activeforeground='#ffffff', cursor='hand2', padx=30, pady=9, bd=0)
    btn.pack(side='right')
    tip = tk.Label(foot, text='安装到 D 盘，不写系统目录', bg=BG, fg=SUB,
                   font=('Microsoft YaHei UI', 8))
    tip.pack(side='left')

    q = queue.Queue()
    state = {'busy': False}

    def ui_progress(p, text):
        q.put((p, text))

    def pump():
        try:
            while True:
                p, text = q.get_nowait()
                prog['value'] = p
                status.config(text=text)
        except queue.Empty:
            pass
        root.after(80, pump)

    def worker(target, desk, menu, run):
        try:
            exe = do_install(target, desk, menu, ui_progress)
            q.put((100, '安装完成'))
            root.after(400, lambda: finish(exe))
        except Exception as e:
            q.put((0, '安装失败'))
            root.after(200, lambda: fail(e))

    def finish(exe):
        state['busy'] = False
        btn.config(state='normal', text='完成', command=root.destroy, bg='#3fb27f')
        if run_var.get():
            try:
                subprocess.Popen([exe], cwd=os.path.dirname(exe), close_fds=True)
            except Exception:
                pass
        messagebox.showinfo('安装完成',
                            f'M-IUI 已安装到：\n{os.path.dirname(exe)}\n\n'
                            '桌面快捷方式已创建，可以直接开始听歌了。')

    def fail(e):
        state['busy'] = False
        btn.config(state='normal', text='重试')
        messagebox.showerror('安装失败', f'写入文件时出错：\n{e}\n\n'
                                       '可以换一个安装目录再试。')

    def start():
        if state['busy']:
            return
        target = path_var.get().strip().strip('"')
        if not target:
            messagebox.showwarning('请填写目录', '安装位置不能为空。')
            return
        abs_target = os.path.abspath(target)
        if os.path.exists(abs_target):
            has = os.path.exists(os.path.join(abs_target, 'favorites.json'))
            msg = (f'目录已存在：\n{abs_target}\n\n继续安装会用新版程序覆盖，'
                   + ('但不会删除里面已有的歌单与背景。' if has else '里面没有歌单数据。'))
            if not messagebox.askyesno('目录已存在', msg):
                return
        try:
            os.makedirs(abs_target, exist_ok=True)
            test = os.path.join(abs_target, '.w')
            with open(test, 'w') as fp:
                fp.write('1')
            os.remove(test)
        except Exception as e:
            messagebox.showerror('无法写入', f'{abs_target}\n\n{e}')
            return
        state['busy'] = True
        btn.config(state='disabled', text='安装中…')
        prog['value'] = 0
        threading.Thread(target=worker,
                         args=(abs_target, desk_var.get(), menu_var.get(), run_var.get()),
                         daemon=True).start()

    btn.config(command=start)
    pump()
    root.mainloop()


def run_silent(argv):
    target = DEFAULT_DIR
    if '--dir' in argv:
        target = argv[argv.index('--dir') + 1]
    exe = do_install(target, desktop=True, startmenu=True)
    print('installed', exe)


def main():
    argv = sys.argv[1:]
    if '--uninstall' in argv:
        d = os.path.dirname(os.path.abspath(sys.argv[0]))
        subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                        '-File', os.path.join(d, 'uninstall.ps1')])
        return 0
    if '--silent' in argv:
        run_silent(argv)
        return 0
    try:
        run_gui()
    except Exception as e:
        import tkinter.messagebox as mb
        mb.showerror('安装程序异常', str(e))
    return 0


if __name__ == '__main__':
    sys.exit(main())