# -*- coding: utf-8 -*-
"""
Bigder影音平台下載器
- 下載 YouTube 影片（MP4，可選畫質）或只抓音訊（MP3）
- 錄製直播：可從「現在」開始錄，或「從頭」錄（不需直播開回放，實驗性功能）
- 預設存到程式所在位置的「下載影片」資料夾
- 可等待尚未開始的直播，開播後自動開錄
- 「停止」可隨時中斷；直播錄到一半停止，已錄的部分會存成 MP4

需要：pip install yt-dlp ；並安裝 ffmpeg（合併影音、轉 MP3 用）
請只下載你有權利下載的內容（自己的影片、創用CC、作者允許等）。
"""
import os
import shutil
import sys
import threading
import queue
import re
import subprocess
import time
import base64
import tempfile
import json
import zipfile
import urllib.request
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

APP_NAME = "Bigder影音平台下載器"
APP_VERSION = "1.1"

FORMATS = {
    "影片 MP4（最佳畫質）": {
        "format": "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b",
        "merge_output_format": "mp4",
    },
    "影片 MP4（最高 1080p）": {
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
    },
    "影片 MP4（最高 720p）": {
        "format": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b",
        "merge_output_format": "mp4",
    },
    "只要音訊 MP3": {
        "format": "ba/b",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    },
}

LIVE_FROM_START = "從頭錄（實驗性）"
LIVE_FROM_NOW = "從現在開始錄"
LIVE_MODES = [LIVE_FROM_START, LIVE_FROM_NOW]   # 畫面上的排列順序
PREVIEW_INTERVAL_MS = 3000   # 預覽畫面更新間隔
PREVIEW_WIDTH = 480          # 預覽畫面寬度（像素）
PREVIEW_HINT = "開始錄製後，這裡會顯示目前錄到的畫面"
DOWNLOAD_FOLDER = "下載影片"  # 程式所在位置底下的預設下載資料夾


class StopRequested(Exception):
    pass


# ---- 追蹤 yt-dlp 錄直播時開的 ffmpeg，按「停止」時請它正常收尾存檔 ----
_ACTIVE = {"procs": [], "flag": None}
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def quit_ffmpeg(proc):
    """送出 q 讓 ffmpeg 正常結束（檔案可播放）；15 秒內沒結束才強制關掉。"""
    try:
        proc.stdin.write(b"q")
        proc.stdin.flush()
    except Exception:
        pass

    def killer():
        try:
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    threading.Thread(target=killer, daemon=True).start()


def install_ffmpeg_tracker():
    try:
        from yt_dlp.downloader import external as ext
    except Exception:
        return
    base = ext.Popen
    if getattr(base, "_bigder_tracked", False):
        return

    class TrackedPopen(base):
        _bigder_tracked = True

        def __init__(self, args, *a, **kw):
            super().__init__(args, *a, **kw)
            try:
                name = os.path.basename(str(args[0])).lower()
            except Exception:
                name = ""
            if "ffmpeg" in name and kw.get("stdin") == subprocess.PIPE:
                # 最後一個參數就是 ffmpeg 正在寫入的錄影檔（可能帶 file: 前綴）
                out = str(args[-1])
                self.out_path = out[5:] if out.startswith("file:") else out
                _ACTIVE["procs"].append(self)
                flag = _ACTIVE["flag"]
                if flag is not None and flag.is_set():
                    quit_ffmpeg(self)

    ext.Popen = TrackedPopen


def ffmpeg_exe():
    ff = find_ffmpeg()
    if ff is False:
        return None
    if ff:
        return os.path.join(ff, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return "ffmpeg"


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def find_ffmpeg():
    """依序找：exe 內建 → 程式資料夾 → 自動下載的位置 → 系統 PATH。"""
    name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    # 打包成單一 exe 時，內建檔案會解壓到暫存資料夾 sys._MEIPASS
    for d in (getattr(sys, "_MEIPASS", None), app_dir(), ffmpeg_home()):
        if d and os.path.isfile(os.path.join(d, name)):
            return d
    if shutil.which("ffmpeg"):
        return None  # yt-dlp 自己會在 PATH 找到
    return False


# =====================================================================
# 資料存放位置：%APPDATA%\BigderMediaDL（登入資料）、%LOCALAPPDATA%\BigderMediaDL（ffmpeg）
# 不放在 exe 旁邊：分享程式資料夾時不會連登入資料一起送出，也不會被 OneDrive 同步
# =====================================================================
def data_dir(local=False):
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA" if local else "APPDATA") or os.path.expanduser("~")
    else:
        home = os.path.expanduser("~")
        base = os.path.join(home, ".local", "share") if local else os.path.join(home, ".config")
    d = os.path.join(base, "BigderMediaDL")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------------
# 登入資料（cookies）
#   - 每個平台一份，用 Windows 內建的 DPAPI 加密：只有「這台電腦的這個 Windows 帳號」解得開
#   - 下載時依網址自動挑選對應平台；沒對應到的網站用「其他網站」
#   - 程式從不要求、也不保存密碼
# ---------------------------------------------------------------------
PLATFORMS = [
    # (代號, 顯示名稱, 說明, 對應的網域)
    ("bilibili", "B站", "1080p 以上畫質", ["bilibili.com", "b23.tv", "bilibili.tv"]),
    ("x", "X", "需登入的貼文、圖片", ["x.com", "twitter.com"]),
    ("facebook", "Facebook", "私人、社團影片", ["facebook.com", "fb.watch", "fb.com"]),
    ("tiktok", "TikTok", "私人、年齡限制", ["tiktok.com"]),
    ("other", "其他網站", "YouTube 等，備用", []),
]
PLATFORM_NAME = {p[0]: p[1] for p in PLATFORMS}
LOGIN_HINTS = ("login", "log in", "sign in", "cookies", "authentication", "logged-in",
               "private", "members-only", "premium member", "age-restricted", "confirm your age",
               "not a bot")


def _dpapi(data, encrypt):
    """Windows DPAPI 加解密（CryptProtectData / CryptUnprotectData）。"""
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    inp = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = BLOB()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    ok = fn(ctypes.byref(inp), None, None, None, None, 0x01, ctypes.byref(out))  # 0x01 = 不跳出任何視窗
    if not ok:
        raise OSError("DPAPI 失敗（可能是在別台電腦或別的 Windows 帳號建立的）")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(data):
    return _dpapi(data, True) if os.name == "nt" else data


def unprotect(data):
    return _dpapi(data, False) if os.name == "nt" else data


def platform_for_url(url):
    from urllib.parse import urlparse
    host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower()
    for pid, _n, _d, domains in PLATFORMS:
        if any(host == d or host.endswith("." + d) for d in domains):
            return pid
    return "other"


def parse_cookies_txt(text):
    """檢查是否為 Netscape cookies.txt 格式，回傳 [(網域, 名稱)]。"""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            rows.append((parts[0].lstrip(".").lower(), parts[5]))
    return rows


class CookieStore:
    def __init__(self):
        self.dir = os.path.join(data_dir(), "cookies")
        os.makedirs(self.dir, exist_ok=True)
        self.cfg_path = os.path.join(data_dir(), "login.json")
        try:
            with open(self.cfg_path, encoding="utf-8") as f:
                self.cfg = json.load(f)
        except (OSError, ValueError):
            self.cfg = {}

    def save_cfg(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=1)

    def path(self, pid):
        return os.path.join(self.dir, pid + ".dat")

    def get(self, pid):
        return self.cfg.get(pid)

    def count(self):
        return sum(1 for p in PLATFORMS if self.cfg.get(p[0]))

    def import_file(self, pid, src):
        """匯入 cookies.txt：檢查格式 → 加密存檔。回傳 (總筆數, 屬於這個平台的筆數)。"""
        with open(src, "rb") as f:
            raw = f.read()
        text = raw.decode("utf-8", "replace")
        rows = parse_cookies_txt(text)
        if not rows:
            raise ValueError("這不是 cookies.txt 格式（Netscape 格式）的檔案")
        domains = dict((p[0], p[3]) for p in PLATFORMS).get(pid) or []
        match = sum(1 for d, _ in rows if any(d == x or d.endswith("." + x) for x in domains))
        if not text.lstrip().startswith("# "):
            text = "# Netscape HTTP Cookie File\n" + text   # yt-dlp 需要這行標頭
        with open(self.path(pid), "wb") as f:
            f.write(protect(text.encode("utf-8")))
        self.cfg[pid] = {"mode": "file", "date": time.strftime("%m/%d"), "expired": False}
        self.save_cfg()
        return len(rows), match

    def use_firefox(self, pid):
        if os.path.exists(self.path(pid)):
            os.remove(self.path(pid))
        self.cfg[pid] = {"mode": "firefox", "date": time.strftime("%m/%d"), "expired": False}
        self.save_cfg()

    def clear(self, pid):
        if os.path.exists(self.path(pid)):
            os.remove(self.path(pid))
        self.cfg.pop(pid, None)
        self.save_cfg()

    def mark(self, pid, expired):
        if pid in self.cfg and self.cfg[pid].get("expired") != expired:
            self.cfg[pid]["expired"] = expired
            self.save_cfg()

    def choose(self, url):
        """依網址挑登入資料：先找對應平台，沒有就用「其他網站」。"""
        pid = platform_for_url(url)
        if self.cfg.get(pid):
            return pid
        if self.cfg.get("other"):
            return "other"
        return None

    def apply(self, pid, ydl, opts):
        """把登入資料交給 yt-dlp。檔案只在記憶體裡解密，用完即刪暫存，不寫回硬碟。"""
        info = self.cfg.get(pid) or {}
        if info.get("mode") == "firefox":
            return  # Firefox 模式在建立 YoutubeDL 前已寫進 opts
        from yt_dlp.cookies import YoutubeDLCookieJar
        with open(self.path(pid), "rb") as f:
            text = unprotect(f.read())
        fd, tmp = tempfile.mkstemp(suffix=".txt", dir=self.dir)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(text)
            jar = YoutubeDLCookieJar()
            jar.load(tmp)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        ydl.cookiejar = jar   # 直接放進記憶體，不設定 cookiefile，所以 yt-dlp 不會把它寫回硬碟


def firefox_installed():
    if os.name == "nt":
        root = os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")
    else:
        root = os.path.join(os.path.expanduser("~"), ".mozilla", "firefox")
    return os.path.isdir(root)


COOKIE_HELP = """用 Chrome／Edge 取得 cookies.txt：

1. 在瀏覽器安裝擴充功能「Get cookies.txt LOCALLY」
   （請選名稱有 LOCALLY 的：只在你的電腦處理，不會上傳）
2. 打開要下載的網站（例如 x.com），確認已經登入
3. 點擴充功能圖示 → Export，存成 cookies.txt
4. 回到這裡，在對應平台按「匯入 cookies.txt」
5. 匯入後程式會問你要不要刪掉原本的檔案，建議刪掉

用 Firefox：
直接按「從 Firefox 讀取」，不用匯出。
下載時會直接讀 Firefox 當下的登入狀態，比較不會過期。

安全提醒：
• cookies 等於「已登入的通行證」，不要傳給別人
• 不放心時，到該網站「登出所有裝置」，舊的 cookies 就會全部失效
• 程式不會要你輸入密碼"""


# ---------------------------------------------------------------------
# ffmpeg：exe 不再內建，第一次開啟時自動下載（約 80MB）到 %LOCALAPPDATA%\BigderMediaDL\ffmpeg
# ---------------------------------------------------------------------
FFMPEG_URL = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
              "ffmpeg-master-latest-win64-lgpl-shared.zip")


def ffmpeg_home():
    return os.path.join(data_dir(local=True), "ffmpeg")


def download_ffmpeg(progress=None, dest=None):
    """下載並解壓 ffmpeg（只留 ffmpeg.exe、ffprobe.exe 和需要的 dll）。progress(已下載, 總大小)。"""
    dest = dest or ffmpeg_home()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp_zip = dest + ".download.zip"
    req = urllib.request.Request(FFMPEG_URL, headers={"User-Agent": f"BigderMediaDL/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp_zip, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    staging = dest + ".new"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    with zipfile.ZipFile(tmp_zip) as z:
        for m in z.namelist():
            name = os.path.basename(m)
            if "/bin/" in m and name and name.lower() != "ffplay.exe":
                with z.open(m) as src, open(os.path.join(staging, name), "wb") as out:
                    shutil.copyfileobj(src, out)
            elif name.upper() == "LICENSE.TXT":
                with z.open(m) as src, open(os.path.join(staging, "FFMPEG_LICENSE.txt"), "wb") as out:
                    shutil.copyfileobj(src, out)
    os.remove(tmp_zip)
    exe = os.path.join(staging, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not os.path.isfile(exe):
        raise OSError("下載的壓縮檔裡找不到 ffmpeg.exe")
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(staging, dest)
    return dest


class QueueLogger:
    def __init__(self, q):
        self.q = q

    def debug(self, msg):
        if msg.startswith("[debug]"):
            return
        self.info(msg)

    def info(self, msg):
        self.q.put(("log", msg))

    def warning(self, msg):
        self.q.put(("log", "⚠ " + msg))

    def error(self, msg):
        self.q.put(("log", "✖ " + msg))


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("680x520")
        root.minsize(560, 440)

        self.q = queue.Queue()
        self.worker = None
        self.stop_flag = threading.Event()
        self.part_files = set()
        self.run_id = 0
        self.out_dir = ""
        self.last_size_check = 0
        self.media = {}          # 影片資訊：is_live / duration / start / n_parts
        self.rec_start = None    # 開始錄製的時間
        self.part_order = []     # 下載中各段（影像、聲音）的暫存檔順序
        self.cookies = CookieStore()
        self.cookie_win = None
        self.ff_downloading = False

        pad = {"padx": 8, "pady": 4}
        frm = ttk.Frame(root, padding=10)
        frm.pack(fill="both", expand=True)

        # 網址
        ttk.Label(frm, text="影片／直播網址：").grid(row=0, column=0, sticky="w", **pad)
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(frm, textvariable=self.url_var)
        url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Button(frm, text="貼上", command=self.paste_url).grid(row=0, column=3, **pad)

        # 格式
        ttk.Label(frm, text="格式：").grid(row=1, column=0, sticky="w", **pad)
        self.fmt_var = tk.StringVar(value=list(FORMATS)[0])
        ttk.Combobox(frm, textvariable=self.fmt_var, values=list(FORMATS),
                     state="readonly").grid(row=1, column=1, columnspan=2, sticky="ew", **pad)
        self.compat_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm, text="相容性優先（H.264）", variable=self.compat_var).grid(row=1, column=3, sticky="w", **pad)

        # 儲存位置
        ttk.Label(frm, text="儲存到：").grid(row=2, column=0, sticky="w", **pad)
        self.default_dir = os.path.join(app_dir(), DOWNLOAD_FOLDER)
        try:
            os.makedirs(self.default_dir, exist_ok=True)
        except OSError:
            pass
        self.dir_var = tk.StringVar(value=self.default_dir)
        ttk.Entry(frm, textvariable=self.dir_var).grid(row=2, column=1, columnspan=2, sticky="ew", **pad)
        dbtn = ttk.Frame(frm)
        dbtn.grid(row=2, column=3, **pad)
        ttk.Button(dbtn, text="選擇…", width=6, command=self.pick_dir).pack(side="left")
        ttk.Button(dbtn, text="預設", width=5, command=lambda: self.dir_var.set(self.default_dir)).pack(side="left", padx=(4, 0))

        # 直播選項
        live = ttk.LabelFrame(frm, text="直播選項（一般影片會自動忽略）", padding=6)
        live.grid(row=3, column=0, columnspan=4, sticky="ew", **pad)
        self.live_var = tk.StringVar(value=LIVE_FROM_START)   # 預設：從頭錄
        for i, m in enumerate(LIVE_MODES):
            ttk.Radiobutton(live, text=m, value=m, variable=self.live_var).grid(row=0, column=i, sticky="w", padx=6)
        self.wait_var = tk.BooleanVar(value=False)   # 預設不勾（功能保留）
        ttk.Checkbutton(live, text="直播還沒開始時，等待開播後自動錄",
                        variable=self.wait_var).grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 0))

        # 按鈕
        btns = ttk.Frame(frm)
        btns.grid(row=4, column=0, columnspan=4, sticky="ew", **pad)
        self.start_btn = ttk.Button(btns, text="開始下載", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        ttk.Button(btns, text="開啟資料夾", command=self.open_dir).pack(side="left")
        self.login_btn = ttk.Button(btns, command=self.open_login)
        self.login_btn.pack(side="left", padx=8)
        self.update_login_btn()
        self.preview_btn = ttk.Button(btns, text="▶ 顯示錄製畫面", command=self.toggle_preview)
        self.preview_btn.pack(side="right")

        # 進度
        self.prog = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.prog.grid(row=5, column=0, columnspan=4, sticky="ew", **pad)
        self.status_var = tk.StringVar(value="就緒")
        info = ttk.Frame(frm)
        info.grid(row=6, column=0, columnspan=4, sticky="ew", **pad)
        self.metric_vars = []
        for i in range(3):
            box = ttk.Frame(info, padding=(0, 0, 18, 0))
            box.grid(row=0, column=i, sticky="w")
            t, v = tk.StringVar(value=""), tk.StringVar(value="")
            ttk.Label(box, textvariable=t, foreground="gray").pack(anchor="w")
            ttk.Label(box, textvariable=v, font=("Segoe UI", 13, "bold")).pack(anchor="w")
            self.metric_vars.append((t, v))
        ttk.Label(info, textvariable=self.status_var).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # 錄製畫面預覽（可收合）
        self.preview_frame = ttk.LabelFrame(frm, text="錄製畫面（每 3 秒更新・無聲音）", padding=6)
        self.preview_frame.grid(row=7, column=0, columnspan=4, sticky="ew", **pad)
        self.preview_img = None
        self.preview_label = ttk.Label(self.preview_frame, anchor="center", justify="center",
                                       text=PREVIEW_HINT)
        self.preview_label.pack(fill="both", expand=True)
        self.preview_time = tk.StringVar(value="")
        ttk.Label(self.preview_frame, textvariable=self.preview_time,
                  foreground="gray").pack(anchor="e")
        self.preview_frame.grid_remove()
        self.preview_on = False
        self.preview_busy = False

        # 紀錄
        self.log = tk.Text(frm, height=10, wrap="word", state="disabled")
        self.log.grid(row=8, column=0, columnspan=4, sticky="nsew", **pad)
        sb = ttk.Scrollbar(frm, command=self.log.yview)
        sb.grid(row=8, column=4, sticky="ns")
        self.log["yscrollcommand"] = sb.set

        ttk.Label(frm, text="made by Bigder ・ 請只下載你有權利下載的內容",
                  foreground="gray").grid(row=9, column=0, columnspan=4, sticky="e", padx=8)

        frm.columnconfigure(1, weight=1)
        frm.rowconfigure(8, weight=1)

        url_entry.focus_set()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.poll)
        self.root.after(PREVIEW_INTERVAL_MS, self.preview_tick)

        if yt_dlp is None:
            self.start_btn["state"] = "disabled"
            self.write_log("✖ 這個 Python 還沒安裝 yt-dlp：\n  " + sys.executable)
            if getattr(sys, "frozen", False):
                self.write_log("  （exe 版請重新執行 build_exe.bat 打包）")
            elif messagebox.askyesno(APP_NAME, "還沒安裝下載核心 yt-dlp，要現在自動安裝嗎？（約 10~30 秒）"):
                self.install_ytdlp()
        else:
            install_ffmpeg_tracker()
        self.check_ffmpeg()

    def check_ffmpeg(self, asking=True):
        """沒有 ffmpeg 就問要不要自動下載。回傳 True 表示已經有 ffmpeg。"""
        if find_ffmpeg() is not False:
            return True
        if self.ff_downloading:
            return False
        self.write_log("⚠ 還沒有 ffmpeg：高畫質影片需要它合併影音，轉 MP3、錄直播、預覽畫面也都要用到。")
        if asking and messagebox.askyesno(
                APP_NAME, "第一次使用需要下載 ffmpeg（影音處理工具，約 80MB，只要下載一次）。\n\n"
                          "要現在下載嗎？"):
            self.start_ffmpeg_download()
        else:
            self.write_log("  之後按「開始下載」時會再問一次；也可以把 ffmpeg.exe 放到本程式同一個資料夾。")
        return False

    def start_ffmpeg_download(self):
        self.ff_downloading = True
        self.start_btn["state"] = "disabled"
        self.status_var.set("正在下載 ffmpeg…")
        self.write_log("— 開始下載 ffmpeg（來源：github.com/BtbN/FFmpeg-Builds）")
        self.prog.config(mode="determinate", value=0)

        def worker():
            last = [0]

            def prog(done, total):
                now = time.time()
                if now - last[0] > 0.3:
                    last[0] = now
                    self.q.put(("ffprog", (done, total)))
            try:
                d = download_ffmpeg(prog)
                self.q.put(("ffdone", (True, d)))
            except Exception as e:
                self.q.put(("ffdone", (False, str(e))))
        threading.Thread(target=worker, daemon=True).start()

    # ---------- 登入資料 ----------
    def update_login_btn(self):
        n = self.cookies.count()
        self.login_btn["text"] = f"🔑 登入資料（{n}）" if n else "🔑 登入資料"

    def open_login(self):
        if self.cookie_win and self.cookie_win.winfo_exists():
            self.cookie_win.lift()
            return
        w = tk.Toplevel(self.root)
        self.cookie_win = w
        w.title("登入資料（cookies）")
        w.transient(self.root)
        w.resizable(False, False)
        f = ttk.Frame(w, padding=14)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="只用來下載「要登入才看得到」的內容。程式不會要你輸入密碼，"
                          "資料加密後只存在這台電腦。", foreground="gray",
                  wraplength=680).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self.login_rows = {}
        for i, (pid, name, desc, _d) in enumerate(PLATFORMS, start=1):
            ttk.Separator(f).grid(row=i * 2 - 1, column=0, columnspan=3, sticky="ew", pady=2)
            left = ttk.Frame(f)
            left.grid(row=i * 2, column=0, sticky="w", pady=4)
            ttk.Label(left, text=name, font=("Segoe UI", 10, "bold")).pack(anchor="w")
            ttk.Label(left, text=desc, foreground="gray").pack(anchor="w")
            st = ttk.Label(f, width=26)
            st.grid(row=i * 2, column=1, sticky="w", padx=12)
            bf = ttk.Frame(f)
            bf.grid(row=i * 2, column=2, sticky="e")
            ttk.Button(bf, text="匯入 cookies.txt", command=lambda p=pid: self.login_import(p)).pack(side="left")
            ttk.Button(bf, text="從 Firefox 讀取", command=lambda p=pid: self.login_firefox(p)).pack(side="left", padx=4)
            ttk.Button(bf, text="清除", width=5, command=lambda p=pid: self.login_clear(p)).pack(side="left")
            self.login_rows[pid] = st
        bottom = ttk.Frame(f)
        bottom.grid(row=len(PLATFORMS) * 2 + 1, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        ttk.Button(bottom, text="❓ 怎麼取得 cookies.txt",
                   command=lambda: messagebox.showinfo("怎麼取得 cookies.txt", COOKIE_HELP, parent=w)).pack(side="left")
        ttk.Button(bottom, text="關閉", command=w.destroy).pack(side="right")
        self.refresh_login()

    def refresh_login(self):
        for pid, st in getattr(self, "login_rows", {}).items():
            info = self.cookies.get(pid)
            try:
                if not info:
                    st.config(text="未設定", foreground="gray")
                elif info.get("expired"):
                    st.config(text="⚠ 可能已過期，請重新匯入", foreground="#b26a00")
                elif info.get("mode") == "firefox":
                    st.config(text="✔ 已設定・Firefox（下載時讀取）", foreground="#1a7f37")
                else:
                    st.config(text=f"✔ 已設定・cookies.txt（{info.get('date', '')} 匯入）", foreground="#1a7f37")
            except tk.TclError:
                pass
        self.update_login_btn()

    def login_import(self, pid):
        w = self.cookie_win
        src = filedialog.askopenfilename(parent=w, title=f"選擇 {PLATFORM_NAME[pid]} 的 cookies.txt",
                                         filetypes=[("cookies.txt", "*.txt"), ("所有檔案", "*.*")])
        if not src:
            return
        try:
            total, match = self.cookies.import_file(pid, src)
        except Exception as e:
            messagebox.showerror("匯入失敗", str(e), parent=w)
            return
        msg = f"已加密儲存 {PLATFORM_NAME[pid]} 的登入資料（共 {total} 筆）。"
        if pid != "other" and match == 0:
            msg += (f"\n\n⚠ 這個檔案裡沒有 {PLATFORM_NAME[pid]} 網站的登入資料，"
                    "可能匯出成別的網站了。請確認是在該網站頁面上匯出的。")
        msg += "\n\n原本匯出的 cookies.txt 沒有加密，建議刪掉。要現在刪除嗎？"
        if messagebox.askyesno("匯入完成", msg, parent=w):
            try:
                os.remove(src)
            except OSError as e:
                messagebox.showwarning("刪除失敗", f"請手動刪除：\n{src}\n\n{e}", parent=w)
        self.write_log(f"🔑 已設定 {PLATFORM_NAME[pid]} 的登入資料（cookies.txt）")
        self.refresh_login()

    def login_firefox(self, pid):
        w = self.cookie_win
        if not firefox_installed():
            messagebox.showwarning("找不到 Firefox", "這台電腦好像沒有安裝 Firefox（或還沒開過）。\n"
                                   "用 Chrome／Edge 的話，請改用「匯入 cookies.txt」。", parent=w)
            return
        self.cookies.use_firefox(pid)
        messagebox.showinfo("已設定", f"下載 {PLATFORM_NAME[pid]} 時會讀取 Firefox 的登入狀態。\n"
                            "請確認已在 Firefox 登入該網站。", parent=w)
        self.write_log(f"🔑 已設定 {PLATFORM_NAME[pid]} 的登入資料（Firefox）")
        self.refresh_login()

    def login_clear(self, pid):
        if not self.cookies.get(pid):
            return
        if messagebox.askyesno("清除登入資料", f"要刪除 {PLATFORM_NAME[pid]} 的登入資料嗎？",
                               parent=self.cookie_win):
            self.cookies.clear(pid)
            self.write_log(f"🔑 已清除 {PLATFORM_NAME[pid]} 的登入資料")
            self.refresh_login()

    # ---------- 自動安裝 yt-dlp ----------
    def install_ytdlp(self):
        self.status_var.set("正在安裝 yt-dlp…")
        self.prog.config(mode="indeterminate")
        self.prog.start(15)
        threading.Thread(target=self._install_worker, daemon=True).start()

    def _install_worker(self):
        import subprocess
        import importlib
        py = sys.executable
        # pythonw.exe 也能跑 pip，但改用同資料夾的 python.exe 比較穩
        cand = os.path.join(os.path.dirname(py), "python.exe")
        if os.name == "nt" and os.path.basename(py).lower() == "pythonw.exe" and os.path.isfile(cand):
            py = cand
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW：不跳黑色視窗
        try:
            r = subprocess.run([py, "-m", "pip", "install", "--upgrade", "yt-dlp"],
                               capture_output=True, text=True, creationflags=flags)
            out = (r.stdout or "")[-800:] + (r.stderr or "")[-800:]
            if r.returncode != 0:
                self.q.put(("install", (False, out)))
                return
            importlib.invalidate_caches()
            global yt_dlp
            yt_dlp = importlib.import_module("yt_dlp")
            install_ffmpeg_tracker()
            self.q.put(("install", (True, yt_dlp.version.__version__)))
        except Exception as e:
            self.q.put(("install", (False, str(e))))

    # ---------- 錄製畫面預覽 ----------
    def toggle_preview(self):
        self.preview_on = not self.preview_on
        if self.preview_on:
            self.preview_frame.grid()
            self.preview_btn["text"] = "▼ 隱藏錄製畫面"
            # 視窗太矮就自動拉高，讓預覽放得下
            self.root.update_idletasks()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            need = self.root.winfo_reqheight()
            if h < need:
                self.root.geometry(f"{w}x{need}")
            self.preview_tick(reschedule=False)
        else:
            self.preview_frame.grid_remove()
            self.preview_btn["text"] = "▶ 顯示錄製畫面"

    def recording_file(self):
        """找出目前正在寫入的錄影暫存檔。"""
        # 1. ffmpeg 錄直播：直接用它的輸出檔
        for p in _ACTIVE["procs"]:
            path = getattr(p, "out_path", None)
            if p.poll() is None and path and os.path.isfile(path):
                return path
        # 2. 其他情況：找資料夾裡最近有更新、最大的 .part
        #    注意：Windows 上 os.scandir 給的大小／時間，對「別的程式正在寫入」的檔案
        #    可能一直停在 0，所以要用 os.stat 重新讀取
        if not self.out_dir or not os.path.isdir(self.out_dir):
            return None
        now = time.time()
        best, best_size = None, 0
        try:
            for e in os.scandir(self.out_dir):
                if e.name.endswith(".part"):
                    try:
                        st = os.stat(e.path)
                    except OSError:
                        continue
                    if now - st.st_mtime < 30 and st.st_size > best_size:
                        best, best_size = e.path, st.st_size
        except OSError:
            return None
        return best

    def preview_tick(self, reschedule=True):
        if reschedule:
            self.root.after(PREVIEW_INTERVAL_MS, self.preview_tick)
        downloading = self.worker is not None and self.worker.is_alive() and not self.stop_flag.is_set()
        if not (self.preview_on and downloading) or self.preview_busy:
            return
        src = self.recording_file()
        ff = ffmpeg_exe()
        if not src or not ff:
            return
        self.preview_busy = True
        threading.Thread(target=self._grab_frame, args=(src, ff, self.run_id), daemon=True).start()

    def _grab_frame(self, src, ff, rid):
        """從錄影檔最後一小段解出最新一張畫面（PNG）。"""
        png = None
        tmpdir = tempfile.gettempdir()
        tail = os.path.join(tmpdir, "bigder_yt_tail.ts")
        out = os.path.join(tmpdir, "bigder_yt_preview.png")
        try:
            with open(src, "rb") as f:
                is_ts = f.read(1) == b"\x47"   # MPEG-TS 檔案以 0x47 開頭
                if is_ts:
                    size = os.fstat(f.fileno()).st_size
                    f.seek(max(0, size - 6 * 1024 * 1024))   # 取最後約 6MB（含關鍵影格）
                    data = f.read()
            if is_ts:
                with open(tail, "wb") as t:
                    t.write(data)
                inp = ["-i", tail]
            else:
                inp = ["-sseof", "-3", "-i", src]   # 其他格式：試著跳到結尾前 3 秒
            if os.path.exists(out):
                os.remove(out)
            cmd = [ff, "-y", "-loglevel", "error", *inp, "-an",
                   "-vf", f"scale={PREVIEW_WIDTH}:-2", "-update", "1", "-f", "image2", out]
            subprocess.run(cmd, capture_output=True, timeout=15, creationflags=_NO_WINDOW)
            if os.path.isfile(out) and os.path.getsize(out) > 0:
                with open(out, "rb") as f:
                    png = f.read()
        except Exception:
            png = None
        self.q.put(("preview", (rid, png)))

    def show_preview(self, rid, png):
        self.preview_busy = False
        if rid != self.run_id or not png:
            return
        try:
            img = tk.PhotoImage(data=base64.b64encode(png).decode("ascii"))
        except tk.TclError:
            return
        self.preview_img = img   # 要留住參照，不然圖片會被回收
        self.preview_label.config(image=img, text="")
        self.preview_time.set("更新於 " + time.strftime("%H:%M:%S"))

    def clear_preview(self):
        self.preview_img = None
        self.preview_label.config(image="", text=PREVIEW_HINT)
        self.preview_time.set("")

    # ---------- UI 小功能 ----------
    def paste_url(self):
        try:
            self.url_var.set(self.root.clipboard_get().strip())
        except tk.TclError:
            pass

    def pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get())
        if d:
            self.dir_var.set(d)

    def open_dir(self):
        d = self.dir_var.get()
        if os.path.normcase(os.path.abspath(d)) == os.path.normcase(self.default_dir):
            os.makedirs(d, exist_ok=True)
        if os.path.isdir(d):
            if os.name == "nt":
                os.startfile(d)
            else:
                import subprocess
                subprocess.Popen(["xdg-open", d])

    def write_log(self, msg):
        self.log["state"] = "normal"
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log["state"] = "disabled"

    # ---------- 下載 ----------
    def start(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning(APP_NAME, "請先貼上影片或直播網址")
            return
        out_dir = self.dir_var.get().strip()
        if os.path.normcase(os.path.abspath(out_dir)) == os.path.normcase(self.default_dir):
            try:
                os.makedirs(out_dir, exist_ok=True)  # 預設資料夾被刪掉時自動重建
            except OSError:
                pass
        if not os.path.isdir(out_dir):
            messagebox.showwarning(APP_NAME, "儲存資料夾不存在")
            return
        if self.ff_downloading:
            messagebox.showinfo(APP_NAME, "ffmpeg 還在下載中，請等它完成。")
            return
        if find_ffmpeg() is False:
            want_ff = messagebox.askyesno(
                APP_NAME, "還沒有 ffmpeg，高畫質影片可能會沒有聲音，MP3 和直播錄影也無法使用。\n\n"
                          "按「是」先下載 ffmpeg（約 80MB，完成後再按一次開始下載）；\n"
                          "按「否」不管它，直接下載影片。")
            if want_ff:
                self.start_ffmpeg_download()
                return

        self.stop_flag = threading.Event()  # 每次下載用新的旗標，避免舊執行緒干擾
        self.part_files = set()
        self.run_id += 1
        self.out_dir = out_dir
        _ACTIVE["procs"] = []
        _ACTIVE["flag"] = self.stop_flag
        self.clear_preview()
        self.media = {}
        self.rec_start = None
        self.part_order = []
        self.set_metrics()
        self.prog.config(mode="determinate", value=0)
        self.start_btn["state"] = "disabled"
        self.stop_btn["state"] = "normal"
        self.status_var.set("準備中…")
        self.write_log(f"— 開始：{url}")

        opts = self.build_opts(out_dir)
        login = self.cookies.choose(url)
        if login:
            info = self.cookies.get(login)
            how = "Firefox" if info.get("mode") == "firefox" else "cookies.txt"
            self.write_log(f"🔑 使用登入資料：{PLATFORM_NAME[login]}（{how}）")
            if info.get("mode") == "firefox":
                opts["cookiesfrombrowser"] = ("firefox",)
        self.worker = threading.Thread(target=self.run, args=(url, opts, self.run_id, self.stop_flag, login),
                                       daemon=True)
        self.worker.start()

    def build_opts(self, out_dir):
        opts = {
            "outtmpl": os.path.join(out_dir, "%(title).150B [%(id)s].%(ext)s"),
            "noplaylist": True,
            "logger": QueueLogger(self.q),
            "postprocessor_hooks": [self.pp_hook],
            "windowsfilenames": True,
            "retries": 3,                 # 同一個連結失敗 3 次就重新取得新連結（見 run）
            # 被拒絕時不要馬上重試：等 3、6、12 秒（有些網站短時間連續要求會被擋）
            "retry_sleep_functions": {"http": lambda n: min(3 * 2 ** n, 20),
                                      "fragment": lambda n: min(2 * 2 ** n, 15)},
            "fragment_retries": 10,
        }
        opts.update(FORMATS[self.fmt_var.get()])
        if self.compat_var.get():
            # 優先選 H.264 影像＋AAC 聲音：Windows 內建播放器、手機、剪輯軟體都能直接開
            # （AV1／HEVC 雖然檔案較小，但很多播放器要另外裝擴充元件才能播）
            opts["format_sort"] = ["vcodec:h264", "res", "fps", "acodec:aac"]

        if self.live_var.get() == LIVE_FROM_START:
            opts["live_from_start"] = True
        if self.wait_var.get():
            opts["wait_for_video"] = (15, 60)  # 每 15~60 秒檢查一次是否開播

        ff = find_ffmpeg()
        if ff:
            opts["ffmpeg_location"] = ff
        return opts

    def pp_hook(self, d):
        if d.get("status") == "started":
            self.q.put(("status", f"後製中（{d.get('postprocessor')}）…"))

    def run(self, url, opts, rid, flag, login=None):
        def hook(d):
            if flag.is_set():
                raise StopRequested()
            if rid != self.run_id:
                return
            tmp = d.get("tmpfilename")
            if tmp:
                self.part_files.add(tmp)
            self.q.put(("progress", d))
        opts["progress_hooks"] = [hook]
        parts = self.part_files
        stopped = False
        result = ("done", rid)
        from yt_dlp.postprocessor.common import PostProcessor
        app = self

        class InfoPP(PostProcessor):
            """下載開始前取得影片資訊（是否直播、長度、開播時間）。"""
            def run(self, info):
                fmts = info.get("requested_formats") or [info]
                app.q.put(("media", (rid, {
                    "is_live": bool(info.get("is_live")),
                    "from_start": bool(opts.get("live_from_start")),
                    "duration": info.get("duration"),
                    "start": info.get("release_timestamp") or info.get("timestamp"),
                    "n_parts": len(fmts),
                })))
                return [], info

        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    if login:
                        self.cookies.apply(login, ydl, opts)
                    ydl.add_post_processor(InfoPP(ydl), when="before_dl")
                    ydl.download([url])
                stopped = flag.is_set()
                result = ("done", rid)
                if login:
                    self.cookies.mark(login, False)
                break
            except StopRequested:
                stopped = True
                break
            except Exception as e:  # yt_dlp.utils.DownloadError 等
                if flag.is_set() or "StopRequested" in repr(e):
                    stopped = True
                    break
                msg = str(e)
                result = ("error", (rid, msg))
                if any(k in msg.lower() for k in LOGIN_HINTS):
                    self.q.put(("needlogin", (login, platform_for_url(url))))
                    break
                # 下載連結被伺服器拒絕／過期：重新跟網站要一組新連結再試（已下載的部分會保留）
                retryable = any(k in msg for k in ("HTTP Error 5", "HTTP Error 403", "HTTP Error 404",
                                                   "timed out", "Connection"))
                if not retryable or attempt == max_attempts:
                    break
                wait = 5 * attempt   # 每次多等一點：5、10、15、20 秒
                self.q.put(("log", f"↻ 連結被拒絕，{wait} 秒後重新取得連結（第 {attempt + 1}/{max_attempts} 次）…"))
                for _ in range(wait * 10):
                    if flag.is_set():
                        break
                    time.sleep(0.1)
                if flag.is_set():
                    stopped = True
                    break
        if stopped:
            used_ffmpeg = bool(_ACTIVE["procs"]) and _ACTIVE["flag"] is flag
            saved = self.salvage_parts(parts, opts.get("live_from_start"))
            result = ("stopped", (rid, saved, used_ffmpeg))
        self.q.put(result)

    def stop(self):
        self.stop_flag.set()
        self.stop_btn["state"] = "disabled"
        alive = [p for p in _ACTIVE["procs"] if p.poll() is None]
        if alive:
            # 「從現在開始錄」是由 ffmpeg 在錄：請它正常收尾，已錄的部分會存成影片
            for p in alive:
                quit_ffmpeg(p)
            self.status_var.set("正在結束錄製並存檔…")
            return
        if not self.part_files:
            # 還沒開始下載（例如在等待開播）：直接結束，背景執行緒之後會自行中止
            self.run_id += 1
            self.finish("■ 已取消")
            return
        self.status_var.set("正在停止…（直播可能要等幾秒）")

    def salvage_parts(self, parts, live_from_start):
        """「從頭錄」中途停止時，影像和聲音是分開的 .part：用 ffmpeg 合併成一個 MP4。"""
        files = [p for p in parts if p.endswith(".part") and os.path.isfile(p) and os.path.getsize(p) > 0]
        if not files:
            return []
        if not live_from_start:
            self.q.put(("log", "未完成的 .part 檔已保留；之後用同一個網址再下載一次，會從中斷的地方接續。"))
            return []
        groups = {}
        for f in files:
            key = re.sub(r"\.f[\w-]+\.\w+\.part$", "", f)
            if key == f:
                key = os.path.splitext(f[:-5])[0]
            groups.setdefault(key, []).append(f)

        saved = []
        ff = ffmpeg_exe()
        for key, fs in groups.items():
            out = key + ".mp4"
            i = 1
            while os.path.exists(out):
                out = f"{key} ({i}).mp4"
                i += 1
            if ff:
                self.q.put(("status", "正在合併已錄的影像和聲音…"))
                cmd = [ff, "-y", "-loglevel", "error"]
                for f in fs:
                    cmd += ["-i", f]
                for n in range(len(fs)):
                    cmd += ["-map", str(n)]
                cmd += ["-c", "copy", out]
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=_NO_WINDOW)
                    if r.returncode == 0 and os.path.isfile(out):
                        for f in fs:
                            try:
                                os.remove(f)
                            except OSError:
                                pass
                        saved.append(out)
                        continue
                    self.q.put(("log", "⚠ 合併失敗：" + (r.stderr or "")[-300:]))
                except Exception as e:
                    self.q.put(("log", f"⚠ 合併失敗：{e}"))
            elif len(fs) == 1:
                try:
                    os.replace(fs[0], out)
                    saved.append(out)
                except OSError:
                    pass
        return saved

    # ---------- 主執行緒輪詢 ----------
    def poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "log":
                    self.write_log(data)
                elif kind == "install":
                    ok, info = data
                    self.prog.stop()
                    self.prog.config(mode="determinate", value=0)
                    if ok:
                        self.write_log(f"✔ yt-dlp 安裝完成（版本 {info}），可以開始下載了")
                        self.status_var.set("就緒")
                        self.start_btn["state"] = "normal"
                    else:
                        self.write_log("✖ 自動安裝失敗：\n" + info.strip())
                        self.status_var.set("安裝失敗，請看下方紀錄")
                elif kind == "ffprog":
                    done, total = data
                    if total:
                        self.prog["value"] = done * 100 / total
                        self.status_var.set(f"正在下載 ffmpeg… {done / 1048576:.0f} / {total / 1048576:.0f} MB")
                    else:
                        self.status_var.set(f"正在下載 ffmpeg… {done / 1048576:.0f} MB")
                elif kind == "ffdone":
                    ok, info = data
                    self.ff_downloading = False
                    self.start_btn["state"] = "normal"
                    if ok:
                        self.prog["value"] = 100
                        self.write_log(f"✔ ffmpeg 下載完成，存放在：{info}")
                        self.status_var.set("ffmpeg 已就緒，可以開始下載了")
                    else:
                        self.prog["value"] = 0
                        self.write_log("✖ ffmpeg 下載失敗：" + info + "\n"
                                       "  可以稍後重新開啟程式再試，或手動把 ffmpeg.exe 放到本程式同一個資料夾。")
                        self.status_var.set("ffmpeg 下載失敗，請看下方紀錄")
                elif kind == "needlogin":
                    login, pid = data
                    if login:
                        self.cookies.mark(login, True)
                        self.refresh_login()
                        self.write_log(f"🔑 網站要求登入：{PLATFORM_NAME[login]} 的登入資料可能已過期，"
                                       "請到「🔑 登入資料」重新匯入。")
                    else:
                        self.write_log(f"🔑 這個內容可能要登入才能下載：請到「🔑 登入資料」設定"
                                       f"「{PLATFORM_NAME[pid]}」，再試一次。")
                elif kind == "media":
                    rid, m = data
                    if rid == self.run_id:
                        self.media = m
                        self.rec_start = time.time()
                elif kind == "preview":
                    self.show_preview(*data)
                elif kind == "status":
                    self.status_var.set(data)
                elif kind == "progress":
                    self.show_progress(data)
                elif kind == "done":
                    if data == self.run_id:
                        self.finish("✔ 完成！")
                elif kind == "stopped":
                    rid, saved, used_ffmpeg = data
                    if rid != self.run_id:
                        continue
                    for f in saved:
                        self.write_log(f"已保留錄到的部分：{f}")
                    if used_ffmpeg or saved:
                        self.finish("■ 已停止，錄到的部分已存成影片")
                    else:
                        self.finish("■ 已停止")
                elif kind == "error":
                    rid, msg = data
                    if rid != self.run_id:
                        continue
                    self.write_log("✖ 失敗：" + msg)
                    self.finish("✖ 下載失敗，請看下方紀錄")
        except queue.Empty:
            pass
        self.update_ffmpeg_status()
        self.root.after(150, self.poll)

    # ---------- 時間／進度顯示 ----------
    @staticmethod
    def fmt_time(sec):
        if sec is None or sec < 0:
            return "—"
        sec = int(sec)
        h, rem = divmod(sec, 3600)
        m, s_ = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s_:02d}" if h else f"{m:02d}:{s_:02d}"

    def set_metrics(self, *pairs):
        for i, (t, v) in enumerate(self.metric_vars):
            if i < len(pairs):
                t.set(pairs[i][0])
                v.set(pairs[i][1])
            else:
                t.set("")
                v.set("")

    def update_ffmpeg_status(self):
        """直播（從現在開始錄）由 ffmpeg 錄，不會回報進度：每秒更新一次時間和檔案大小。"""
        now = time.time()
        if now - self.last_size_check < 1 or self.stop_flag.is_set():
            return
        self.last_size_check = now
        if not any(p.poll() is None for p in _ACTIVE["procs"]):
            return
        src = self.recording_file()
        try:
            size = os.stat(src).st_size if src else 0
        except OSError:
            size = 0
        start = self.media.get("start")
        self.set_metrics(
            ("直播已進行", self.fmt_time(now - start) if start else "—"),
            ("已錄製", self.fmt_time(now - self.rec_start) if self.rec_start else "—"),
            ("檔案大小", self.fmt_size(size)),
        )
        if str(self.prog["mode"]) != "indeterminate":
            self.prog.config(mode="indeterminate")
            self.prog.start(15)
        self.status_var.set("● 錄製中…（按「停止」結束錄製並存檔）")

    @staticmethod
    def fmt_size(b):
        if b >= 1024 ** 3:
            return f"{b / 1024 ** 3:.2f} GB"
        return f"{b / 1024 ** 2:.1f} MB"

    def show_progress(self, d):
        st = d.get("status")
        if st != "downloading":
            if st == "finished":
                self.status_var.set("這一段下載完成，處理中…")
            return
        tmp = d.get("tmpfilename") or d.get("filename") or ""
        if tmp and tmp not in self.part_order:
            self.part_order.append(tmp)
        idx = self.part_order.index(tmp) if tmp in self.part_order else 0
        n = max(self.media.get("n_parts") or 1, idx + 1)
        fi = d.get("info_dict") or {}
        kind = "聲音" if fi.get("vcodec") == "none" else ("影像" if fi.get("acodec") == "none" else "影音")
        part_s = f"（{idx + 1}/{n} {kind}）" if n > 1 else ""
        speed = d.get("speed")
        spd = f"{speed / 1024 / 1024:.2f} MB/s" if speed else ""
        done = d.get("downloaded_bytes") or 0

        if self.media.get("is_live"):
            # 從頭錄：用已下載片段數表示追趕進度
            fx, fn = d.get("fragment_index"), d.get("fragment_count")
            start = self.media.get("start")
            now = time.time()
            self.set_metrics(
                ("直播已進行", self.fmt_time(now - start) if start else "—"),
                ("已錄製", self.fmt_time(now - self.rec_start) if self.rec_start else "—"),
                ("已下載片段" if fx else "檔案大小", f"{fx}/{fn}" if fx and fn else (str(fx) if fx else self.fmt_size(done))),
            )
            if fx and fn:
                self.prog.stop()
                self.prog.config(mode="determinate", value=fx * 100 / fn)
            elif str(self.prog["mode"]) != "indeterminate":
                self.prog.config(mode="indeterminate")
                self.prog.start(15)
            self.status_var.set(f"● 錄製中{part_s}　{spd}（按「停止」結束錄製）")
            return

        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if not total:
            self.status_var.set(f"下載中{part_s} 已下載 {self.fmt_size(done)}  {spd}")
            return
        frac = min(done / total, 1.0)   # 影像、聲音各自涵蓋整部影片長度，所以用這一段的比例換算時間
        self.prog.stop()
        self.prog.config(mode="determinate", value=frac * 100)
        dur = self.media.get("duration")
        eta = d.get("eta")
        self.set_metrics(
            ("影片長度", self.fmt_time(dur) if dur else "—"),
            ("已下載", (f"{self.fmt_time(dur * frac)}（{frac * 100:.0f}%）" if dur
                       else f"{frac * 100:.0f}%")),
            ("這一段剩餘" if n > 1 else "剩餘時間", f"約 {self.fmt_time(eta)}" if eta is not None else "—"),
        )
        self.status_var.set(f"下載中{part_s}　{spd}")

    def finish(self, msg):
        self.prog.stop()
        self.prog.config(mode="determinate", value=100 if msg.startswith("✔") else 0)
        self.status_var.set(msg)
        self.write_log(msg)
        self.start_btn["state"] = "normal"
        self.stop_btn["state"] = "disabled"

    def on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_NAME, "還在下載中，確定要關閉嗎？\n（直播錄影會先存檔再關閉）"):
                return
            self.stop_flag.set()
            for p in _ACTIVE["procs"]:
                if p.poll() is None:
                    quit_ffmpeg(p)
                    try:
                        p.wait(timeout=15)
                    except Exception:
                        pass
        self.root.destroy()


def selftest(path, get_ffmpeg=False):
    """給自動打包流程檢查用：確認 exe 裡各項功能都能用，結果寫到檔案。"""
    lines = [f"app={APP_NAME} {APP_VERSION}"]
    try:
        import yt_dlp as y
        lines.append(f"yt_dlp={y.version.__version__}")
    except Exception as e:
        lines.append(f"yt_dlp=ERROR {e}")
    # 登入資料：加密 → 解密 → 交給 yt-dlp
    try:
        secret = "Bigder 測試 cookies".encode("utf-8")
        enc = protect(secret)
        assert unprotect(enc) == secret and (os.name != "nt" or enc != secret)
        lines.append("dpapi=OK")
        store = CookieStore()
        src = os.path.join(tempfile.gettempdir(), "bigder_selftest_cookies.txt")
        with open(src, "w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n"
                    ".x.com\tTRUE\t/\tTRUE\t2000000000\tauth_token\tselftest\n")
        total, match = store.import_file("x", src)
        os.remove(src)
        assert (total, match) == (1, 1) and store.choose("https://x.com/a/status/1") == "x"
        with y.YoutubeDL({"quiet": True}) as ydl:
            store.apply("x", ydl, {})
            names = [c.name for c in ydl.cookiejar]
        assert names == ["auth_token"]
        store.clear("x")
        lines.append("cookies=OK")
    except Exception as e:
        lines.append(f"cookies=ERROR {e!r}")
    if get_ffmpeg:
        try:
            download_ffmpeg()
            lines.append("ffmpeg_download=OK")
        except Exception as e:
            lines.append(f"ffmpeg_download=ERROR {e}")
    ff = ffmpeg_exe()
    lines.append(f"ffmpeg_path={ff}")
    try:
        out = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True,
                             creationflags=_NO_WINDOW, timeout=60).stdout
        lines.append("ffmpeg=OK")
        lines.append("mp3=" + ("OK" if "libmp3lame" in out else "MISSING"))
    except Exception as e:
        lines.append(f"ffmpeg=ERROR {e}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    if "--selftest" in sys.argv:
        selftest(sys.argv[sys.argv.index("--selftest") + 1], "--download-ffmpeg" in sys.argv)
        return
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if os.name == "nt" else "clam")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
