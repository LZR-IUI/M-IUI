# M-IUI 电脑版

一个本地运行的桌面音乐播放器：Python(Flask) 做本地服务与接口，WebView2 外壳套一层前端，PyInstaller 打成单文件 exe。

界面走的是暗色毛玻璃 + 渐变霓虹那一路，主页面只留一个大歌词，其余都收进浮层里。

![界面预览](docs/界面预览.png)

## 功能

- **搜索与播放**：多音乐源聚合搜索，点歌即放；点歌手名直接搜该歌手的歌。
- **主页鱼眼歌词**：当前行加粗放大、临近行按距离缩放，手动滚动后 0.5 秒自动回位。
- **播放列表 / 预取**：控制栏「≡▶」面板显示「上一首 / 正在播放 / 接下来三首」，后三首提前解析并探活，切歌基本无等待。
- **收藏与歌单**：本地收藏、自建歌单、批量导入导出。
- **外观材质**：设置里可在「玻璃（液态玻璃：壁纸在玻璃内轻微折射变形 + 镜面高光 + 扫光）」与「毛玻璃（磨砂虚化）」之间切换；所有按键是透明玻璃片（14px 磨砂 + 亮边 + 落影，按键不带任何主题色），图标与文字只有黑白两色、按壁纸明暗自动切并带一圈光边（光边颜色可调），深色壁纸下玻璃自动转烟熏；开关 / 滑块 / 进度条 / 律动带 / 徽标也统一黑白灰，界面不再吃主题色。播放条右侧有 ♥ 收藏当前歌曲。
- **播放控制**：进度、音量、倍速、循环/单曲/随机、桌面歌词。
- **数据同步**：把收藏与歌单同步到自己的 GitHub 私有/公开仓库（可选）。
- **自动更新**：启动后静默检查 GitHub Releases，设置面板（点左上角 logo）里一键下载并自动替换重启。

## 目录结构

```
app.py                Flask 服务：搜索/播放/歌单/收藏/同步/更新等接口
app_gui.py            WebView2 外壳入口（打包入口）
static/               前端：index.html / app.js / style.css
icon.ico              应用图标
M-IUI.spec            PyInstaller 打包配置
installer/            安装包脚本（setup.py / M-IUI-Setup.spec）
docs/                 截图
使用说明.md            面向使用者的说明
```

## 从源码运行

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py          # 只起本地服务，浏览器开 http://127.0.0.1:5000
.venv\Scripts\python app_gui.py      # 起桌面窗口
```

## 打包

```powershell
.venv\Scripts\pyinstaller --noconfirm M-IUI.spec
```

产物为 `dist/M-IUI.exe`（单文件，约 43 MB）。

## 发布与自动更新

应用内更新走 GitHub Releases，公开仓库免密钥：

1. 改 `app.py` 里的 `APP_VERSION`。
2. 打包出新的 `M-IUI.exe`。
3. 打 tag 并建 Release，把 `M-IUI.exe` 作为附件上传，tag 名用 `v1.1.0` 这种形式。

用户端启动 3.5 秒后静默请求 `GET /api/update/check`，比对版本号；发现新版本时设置面板里的按钮变成「更新到 vX.Y.Z」，点一下即：

`POST /api/update/download` 下载到临时目录 → `POST /api/update/apply` 生成批处理，等主进程退出后备份旧文件、覆盖、重启（失败自动回滚）。

## 数据与隐私

收藏、歌单、背景图、下载缓存、同步凭证都存在本机用户数据目录，不进仓库、不上传。仓库里只有代码与静态资源。

## 说明

搜索与解析依赖 [musicdl](https://github.com/CharlesPikachu/musicdl)，仅供个人学习使用，请支持正版。

