# -*- coding: utf-8 -*-
"""PTA C 极简透明设置窗（全透明无边框 + 普通窗口层级 + F8 必触发）。

特点：
- 超小悬浮设置窗口，无任何边框与白底方块，默认全界面真·全透明；
- 普通窗口层级（不强制置顶）；
- 复制 PTA 题目到剪贴板，把光标放进答题区按 F8 即可自动识别（函数题 / 完整程序题）、
  调用 DeepSeek 生成、gcc 编译验证并在当前光标位置逐字输入答案；
- F8 支持 RegisterHotKey + GetAsyncKeyState 双重监听，即使被其他程序占用也能正常触发；
- 底部明显透明调节条：最左侧 0 = 全透明，最右侧 100 = 正常纯白显示。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Callable, Tuple

try:
    import winsound
except ImportError:
    winsound = None

from pta_cdp_engine import (
    TYPE_LABELS,
    launch_pta_browser,
    run_pta_cdp_task,
)
from pta_code_engine import (
    MOD_NOREPEAT,
    VK_F8,
    WM_HOTKEY,
    get_foreground_window_info,
    solve_unified_problem,
    type_code_at_cursor,
)

WINDOW_TITLE = "PTA 助手设置"
TRANSPARENT_KEY = "#010203"
PID_FILE = Path(__file__).resolve().parent / ".pta_ui.pid"

MODE_CYCLE = [
    ("auto", "编程/函数(自动)"),
    ("function", "函数题"),
    ("program", "完整程序"),
    ("cdp_auto", "PTA判/选/填(自动)"),
    ("judge", "PTA 判断题"),
    ("choice", "PTA 选择题"),
    ("fill", "PTA 程序填空"),
]
CDP_MODES = {"cdp_auto", "judge", "choice", "fill"}

LANG_CYCLE = [
    ("c", "C"),
    ("cpp", "C++"),
    ("python", "Python"),
    ("java", "Java"),
]


_MUTEX_HANDLE = None


def ensure_single_instance() -> None:
    """结束旧实例并获取命名互斥锁，彻底杜绝多实例同时打字导致乱码。"""
    global _MUTEX_HANDLE
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cur_pid = os.getpid()
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid and old_pid != cur_pid:
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(old_pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=no_win,
                    timeout=3,
                )
                time.sleep(0.2)
        except Exception:
            pass

    # 获取 Windows 命名互斥锁，确保任何情况下都不可能并发运行两个实例
    kernel32 = ctypes.windll.kernel32
    ERROR_ALREADY_EXISTS = 183
    _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, "Local\\PTA_Floating_Settings_UI_Mutex_v1")
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        # 若仍存在旧实例未退出，则主动退出当前重复实例
        raise SystemExit(0)

    try:
        PID_FILE.write_text(str(cur_pid), encoding="utf-8")
    except Exception:
        pass


def beep(freq: int, dur_ms: int) -> None:
    if winsound is None:
        return
    try:
        winsound.Beep(freq, dur_ms)
    except Exception:
        pass


def compute_appearance(pos: int) -> Tuple[bool, str, str, str, float, str]:
    """根据调节条位置 (0~100) 计算外观参数。

    - pos == 0: 全界面（含文字）高度透明 + 背景真·镂空无白底（仅滑块隐约可见便于拖动）
    - pos == 1..99: 文字与纯白背景随滑块向右同步慢慢显现
    - pos == 100: 正常纯白不透明显示
    """
    p = max(0, min(100, int(pos)))
    if p == 0:
        return True, TRANSPARENT_KEY, "#3b82f6", "#60a5fa", 0.08, "全透明"
    if p == 100:
        return False, "#ffffff", "#0f172a", "#475569", 1.0, "纯白"
    alpha = round(0.08 + (p / 100.0) * 0.92, 2)
    return False, "#ffffff", "#0f172a", "#475569", alpha, f"白 {p}%"


class ProminentSlider(tk.Canvas):
    """底部高辨识度自定义透明度调节条：不穿透、不卡顿、滑块大且明显。"""

    def __init__(self, master, initial: int, on_change: Callable[[int], None], **kwargs):
        super().__init__(master, height=26, highlightthickness=0, bd=0, cursor="hand2", **kwargs)
        self._value = max(0, min(100, int(initial)))
        self._on_change = on_change
        self._pad_x = 12
        self._dragging = False

        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    def get(self) -> int:
        return self._value

    def set(self, val: int, notify: bool = False) -> None:
        v = max(0, min(100, int(val)))
        if v != self._value:
            self._value = v
            self._redraw()
            if notify:
                self._on_change(self._value)
        else:
            self._redraw()

    def _x_to_val(self, x: float) -> int:
        w = max(1, self.winfo_width())
        usable = max(1, w - 2 * self._pad_x)
        ratio = (x - self._pad_x) / usable
        return max(0, min(100, int(round(ratio * 100))))

    def _on_press(self, event) -> None:
        self._dragging = True
        self.grab_set()
        self.set(self._x_to_val(event.x), notify=True)

    def _on_drag(self, event) -> None:
        if not self._dragging:
            return
        self.set(self._x_to_val(event.x), notify=True)

    def _on_release(self, _event) -> None:
        if self._dragging:
            self._dragging = False
            try:
                self.grab_release()
            except Exception:
                pass

    def _redraw(self) -> None:
        self.delete("all")
        w = max(60, self.winfo_width())
        h = max(22, self.winfo_height())
        cy = h / 2.0
        x0 = self._pad_x
        x1 = w - self._pad_x
        usable = max(1.0, x1 - x0)
        kx = x0 + (self._value / 100.0) * usable

        track_h = 7
        y0 = cy - track_h / 2.0
        y1 = cy + track_h / 2.0
        self.create_rectangle(x0, y0, x1, y1, fill="#94a3b8", outline="", width=0)

        if kx > x0 + 1:
            self.create_rectangle(x0, y0, kx, y1, fill="#2563eb", outline="", width=0)

        r = 8
        self.create_oval(kx - r, cy - r, kx + r, cy + r, fill="#2563eb", outline="#ffffff", width=2)


class TransparentToggle(tk.Label):
    """无白框、无边框的全透明开关选项。"""

    def __init__(self, master, label_text: str, variable: tk.BooleanVar, **kwargs):
        self._label_text = label_text
        self._var = variable
        super().__init__(master, anchor="w", cursor="hand2", bd=0, highlightthickness=0, **kwargs)
        self._refresh()
        self.bind("<Button-1>", self._toggle)

    def _toggle(self, _event=None) -> None:
        self._var.set(not self._var.get())
        self._refresh()

    def _refresh(self) -> None:
        mark = "☑" if self._var.get() else "☐"
        self.configure(text=f"{mark}  {self._label_text}")


class FloatingSettingsApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(WINDOW_TITLE)
        self.root.geometry("268x264+36+60")
        self.root.resizable(False, False)

        # 无边框、不强制置顶（普通窗口层级）
        self.root.overrideredirect(True)

        self.lock = threading.Lock()
        self.busy = False
        self.cancel_event = threading.Event()
        self.stop_listener_event = threading.Event()
        self.cached_problem = ""
        self.cached_code = ""
        self.hotkey_mode = ""

        # 设置项
        self._mode_index = 0  # 0=auto, 1=function, 2=program
        self._lang_index = 0  # 0=c, 1=cpp, 2=python, 3=java
        self.verify_var = tk.BooleanVar(value=True)
        self.trailing_var = tk.BooleanVar(value=True)
        self.only_pta_var = tk.BooleanVar(value=False)
        self.silent_var = tk.BooleanVar(value=False)

        self._is_transparent_mode: bool | None = None
        self._last_alpha: float = -1.0
        self._last_fg: str = "#0f172a"
        self._topmost: bool = False
        self._drag_origin = (0, 0)

        self._bg_widgets = []
        self._fg_widgets = []
        self._muted_widgets = []

        self._build_ui()
        self._apply_color(100)
        self._start_hotkey_listener()

        self.root.bind("<Map>", self._on_restore_from_minimize)
        self.root.protocol("WM_DELETE_WINDOW", self._close_app)

    def _close_app(self) -> None:
        self.stop_listener_event.set()
        self.cancel_event.set()
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _on_restore_from_minimize(self, _event=None) -> None:
        try:
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", self._topmost)
        except Exception:
            pass

    def _toggle_topmost(self) -> None:
        self._topmost = not self._topmost
        try:
            self.root.attributes("-topmost", self._topmost)
        except Exception:
            pass
        self._refresh_pin_style()
        self.set_status("已置顶窗口" if self._topmost else "已取消置顶")

    def _refresh_pin_style(self) -> None:
        if not hasattr(self, "btn_pin"):
            return
        if self._topmost:
            self.btn_pin.configure(text="已置顶", fg="#2563eb")
        else:
            self.btn_pin.configure(text="置顶", fg=self._last_fg)

    def _minimize_window(self) -> None:
        self.root.overrideredirect(False)
        self.root.iconify()

    def _start_move(self, event) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _do_move(self, event) -> None:
        x = event.x_root - self._drag_origin[0]
        y = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{x}+{y}")

    def _build_ui(self) -> None:
        font_ui = ("Microsoft YaHei UI", 9)
        font_bold = ("Microsoft YaHei UI", 9, "bold")
        font_small = ("Microsoft YaHei UI", 8)

        # 完全无边框容器
        self.main_frame = tk.Frame(self.root, padx=10, pady=6, bd=0, highlightthickness=0)
        self.main_frame.pack(fill=tk.BOTH, expand=True)
        self._bg_widgets.append(self.main_frame)

        # 1. 顶部无边框拖动栏
        top_bar = tk.Frame(self.main_frame, bd=0, highlightthickness=0)
        top_bar.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        self._bg_widgets.append(top_bar)

        title_lbl = tk.Label(
            top_bar, text="☰ PTA 设置 (F8输出)", font=font_bold, anchor="w", cursor="fleur", bd=0
        )
        title_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        title_lbl.bind("<Button-1>", self._start_move)
        title_lbl.bind("<B1-Motion>", self._do_move)
        self._bg_widgets.append(title_lbl)
        self._fg_widgets.append(title_lbl)

        self.btn_close = tk.Label(top_bar, text="✕", padx=4, font=font_bold, cursor="hand2", bd=0)
        self.btn_close.pack(side=tk.RIGHT, padx=(4, 0))
        self.btn_close.bind("<Button-1>", lambda _e: self._close_app())
        self._bg_widgets.append(self.btn_close)
        self._fg_widgets.append(self.btn_close)

        self.btn_min = tk.Label(top_bar, text="—", padx=4, font=font_bold, cursor="hand2", bd=0)
        self.btn_min.pack(side=tk.RIGHT)
        self.btn_min.bind("<Button-1>", lambda _e: self._minimize_window())
        self._bg_widgets.append(self.btn_min)
        self._fg_widgets.append(self.btn_min)

        self.btn_pin = tk.Label(top_bar, text="置顶", padx=4, font=font_bold, cursor="hand2", bd=0)
        self.btn_pin.pack(side=tk.RIGHT, padx=(0, 2))
        self.btn_pin.bind("<Button-1>", lambda _e: self._toggle_topmost())
        self._bg_widgets.append(self.btn_pin)

        # 2. 最底部：明显透明调节条
        slider_bar = tk.Frame(self.main_frame, bd=0, highlightthickness=0)
        slider_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        self._bg_widgets.append(slider_bar)

        lbl_left = tk.Label(slider_bar, text="透明", font=font_bold, bd=0)
        lbl_left.pack(side=tk.LEFT)
        self._bg_widgets.append(lbl_left)
        self._fg_widgets.append(lbl_left)

        self.color_name_label = tk.Label(slider_bar, text="纯白", font=font_bold, width=5, anchor="e", bd=0)
        self.color_name_label.pack(side=tk.RIGHT)
        self._bg_widgets.append(self.color_name_label)
        self._fg_widgets.append(self.color_name_label)

        self.slider = ProminentSlider(slider_bar, initial=100, on_change=self._apply_color)
        self.slider.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        self._bg_widgets.append(self.slider)

        # 3. 倒数第二行：紧凑状态栏 + 无边框中止按钮
        status_bar = tk.Frame(self.main_frame, bd=0, highlightthickness=0)
        status_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        self._bg_widgets.append(status_bar)

        self.btn_stop = tk.Label(status_bar, text="[中止]", padx=4, font=font_small, cursor="hand2", bd=0)
        self.btn_stop.bind("<Button-1>", lambda _e: self._request_stop())
        self._bg_widgets.append(self.btn_stop)
        self._fg_widgets.append(self.btn_stop)

        self.status_label = tk.Label(
            status_bar, text="就绪：复制题目，光标放好按 F8", font=font_small, anchor="w", bd=0
        )
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._bg_widgets.append(self.status_label)
        self._muted_widgets.append(self.status_label)

        # 4. 中间核心设置选项区（全透明、无边框、无白方块）
        opts = tk.Frame(self.main_frame, bd=0, highlightthickness=0)
        opts.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self._bg_widgets.append(opts)

        mode_row = tk.Frame(opts, bd=0, highlightthickness=0)
        mode_row.pack(fill=tk.X, pady=(0, 3))
        self._bg_widgets.append(mode_row)

        lbl_mode = tk.Label(mode_row, text="题型模式：", font=font_ui, bd=0)
        lbl_mode.pack(side=tk.LEFT)
        self._bg_widgets.append(lbl_mode)
        self._fg_widgets.append(lbl_mode)

        self.btn_mode = tk.Label(mode_row, text="编程/函数(自动) ↻", font=font_bold, cursor="hand2", bd=0)
        self.btn_mode.pack(side=tk.LEFT)
        self.btn_mode.bind("<Button-1>", lambda _e: self._cycle_mode())
        self._bg_widgets.append(self.btn_mode)
        self._fg_widgets.append(self.btn_mode)

        lang_row = tk.Frame(opts, bd=0, highlightthickness=0)
        lang_row.pack(fill=tk.X, pady=(0, 3))
        self._bg_widgets.append(lang_row)

        lbl_lang = tk.Label(lang_row, text="编程语言：", font=font_ui, bd=0)
        lbl_lang.pack(side=tk.LEFT)
        self._bg_widgets.append(lbl_lang)
        self._fg_widgets.append(lbl_lang)

        self.btn_lang = tk.Label(lang_row, text="C ↻", font=font_bold, cursor="hand2", bd=0)
        self.btn_lang.pack(side=tk.LEFT)
        self.btn_lang.bind("<Button-1>", lambda _e: self._cycle_lang())
        self._bg_widgets.append(self.btn_lang)
        self._fg_widgets.append(self.btn_lang)

        cdp_row = tk.Frame(opts, bd=0, highlightthickness=0)
        cdp_row.pack(fill=tk.X, pady=(2, 4))
        self._bg_widgets.append(cdp_row)

        self.btn_cdp_run = tk.Label(
            cdp_row, text="[▶ PTA判/选/填答题]", font=font_bold, fg="#2563eb", cursor="hand2", bd=0
        )
        self.btn_cdp_run.pack(side=tk.LEFT)
        self.btn_cdp_run.bind("<Button-1>", lambda _e: self._on_click_cdp_run())
        self._bg_widgets.append(self.btn_cdp_run)

        self.btn_open_browser = tk.Label(
            cdp_row, text="[开PTA浏览器]", font=font_ui, cursor="hand2", bd=0
        )
        self.btn_open_browser.pack(side=tk.RIGHT)
        self.btn_open_browser.bind("<Button-1>", lambda _e: self._on_click_open_browser())
        self._bg_widgets.append(self.btn_open_browser)
        self._fg_widgets.append(self.btn_open_browser)

        self.chk_verify = TransparentToggle(opts, "本地编译与样例验证", self.verify_var, font=font_ui)
        self.chk_verify.pack(fill=tk.X, pady=2)
        self._bg_widgets.append(self.chk_verify)
        self._fg_widgets.append(self.chk_verify)

        self.chk_trailing = TransparentToggle(opts, "防括号补全与缩进错乱", self.trailing_var, font=font_ui)
        self.chk_trailing.pack(fill=tk.X, pady=2)
        self._bg_widgets.append(self.chk_trailing)
        self._fg_widgets.append(self.chk_trailing)

        self.chk_only_pta = TransparentToggle(opts, "仅限 PTA 浏览器窗口输出", self.only_pta_var, font=font_ui)
        self.chk_only_pta.pack(fill=tk.X, pady=2)
        self._bg_widgets.append(self.chk_only_pta)
        self._fg_widgets.append(self.chk_only_pta)

        self.chk_silent = TransparentToggle(opts, "静默模式（按 F8 静音）", self.silent_var, font=font_ui)
        self.chk_silent.pack(fill=tk.X, pady=2)
        self._bg_widgets.append(self.chk_silent)
        self._fg_widgets.append(self.chk_silent)

    # ------------------------------------------------------------------
    # 全界面透明 / 纯白调节
    # ------------------------------------------------------------------

    def _apply_color(self, pos: int) -> None:
        is_full_trans, bg, fg, muted, alpha, label = compute_appearance(pos)
        self.color_name_label.configure(text=label)

        if self._is_transparent_mode is not is_full_trans:
            self._is_transparent_mode = is_full_trans
            self._last_fg = fg
            self.root.configure(bg=bg)
            for w in self._bg_widgets:
                try:
                    w.configure(bg=bg)
                except Exception:
                    pass
            for w in self._fg_widgets:
                try:
                    w.configure(fg=fg)
                except Exception:
                    pass
            for w in self._muted_widgets:
                try:
                    w.configure(fg=muted)
                except Exception:
                    pass
            self._refresh_pin_style()
            self.root.attributes("-transparentcolor", TRANSPARENT_KEY if is_full_trans else "")

        if abs(alpha - self._last_alpha) >= 0.005:
            self._last_alpha = alpha
            self.root.attributes("-alpha", alpha)

    # ------------------------------------------------------------------
    # 选项交互与状态控制
    # ------------------------------------------------------------------

    def _cycle_mode(self) -> None:
        self._mode_index = (self._mode_index + 1) % len(MODE_CYCLE)
        _, name = MODE_CYCLE[self._mode_index]
        self.btn_mode.configure(text=f"{name} ↻")
        self.cached_code = ""
        self.set_status(f"模式：{name}")

    def _current_mode_code(self) -> str:
        return MODE_CYCLE[self._mode_index][0]

    def _cycle_lang(self) -> None:
        self._lang_index = (self._lang_index + 1) % len(LANG_CYCLE)
        _, name = LANG_CYCLE[self._lang_index]
        self.btn_lang.configure(text=f"{name} ↻")
        self.cached_code = ""
        self.set_status(f"语言：{name}")

    def _current_lang_code(self) -> str:
        return LANG_CYCLE[self._lang_index][0]

    def set_status(self, msg: str) -> None:
        try:
            self.root.after(0, lambda: self.status_label.configure(text=msg[:34]))
        except Exception:
            pass

    def _set_busy(self, busy: bool) -> None:
        with self.lock:
            self.busy = busy

        def _update():
            if busy:
                self.btn_stop.pack(side=tk.RIGHT, padx=(4, 0))
            else:
                self.btn_stop.pack_forget()

        try:
            self.root.after(0, _update)
        except Exception:
            pass

    def _request_stop(self) -> None:
        self.cancel_event.set()
        self.set_status("正在中止...")

    # ------------------------------------------------------------------
    # F8 触发：从剪贴板读取题目 -> 自动识别并验证 -> 在光标位置逐字输入
    # ------------------------------------------------------------------

    def _maybe_beep(self, freq: int, dur_ms: int) -> None:
        if not self.silent_var.get():
            beep(freq, dur_ms)

    def _on_click_open_browser(self) -> None:
        try:
            launch_pta_browser()
            self.set_status("正在打开 PTA 调试浏览器 (9222)...")
        except Exception as exc:
            self.set_status(f"启动浏览器失败：{exc}")

    def _on_click_cdp_run(self) -> None:
        mode = self._current_mode_code()
        target = mode if mode in CDP_MODES else "cdp_auto"
        self._start_cdp_task(target)

    def _start_cdp_task(self, target_type: str) -> None:
        with self.lock:
            if self.busy:
                return
        lang = self._current_lang_code()
        threading.Thread(
            target=self._worker_run_cdp,
            args=(target_type, lang),
            daemon=True,
        ).start()

    def _worker_run_cdp(self, target_type: str, lang: str) -> None:
        self.cancel_event.clear()
        self._set_busy(True)
        try:
            self._maybe_beep(850, 80)
            res = run_pta_cdp_task(
                target_type=target_type,
                language=lang,
                auto_save=True,
                cancel_event=self.cancel_event,
                status_cb=self.set_status,
            )
            label = TYPE_LABELS.get(res.question_type, res.question_type)
            if res.cancelled:
                self._maybe_beep(500, 150)
                self.set_status(f"{label}已中止（已答 {res.succeeded}/{res.total}）")
            else:
                self._maybe_beep(1250, 120)
                save_tag = "已保存" if res.saved else "未保存"
                self.set_status(f"{label}完成 {res.succeeded}/{res.total}（{save_tag}）")
        except Exception as exc:
            self._maybe_beep(350, 220)
            self.set_status(f"提示：{exc}")
        finally:
            self._set_busy(False)

    def _handle_f8_on_main_thread(self) -> None:
        with self.lock:
            if self.busy:
                return

        mode = self._current_mode_code()
        if mode in CDP_MODES:
            self._start_cdp_task(mode)
            return

        _, fg_title = get_foreground_window_info()
        if WINDOW_TITLE in fg_title:
            self.set_status("请先把光标点进答题区再按 F8")
            self._maybe_beep(400, 180)
            return

        try:
            problem = self.root.clipboard_get().strip()
        except Exception:
            problem = ""

        if len(problem) < 15:
            self.set_status("剪贴板无有效题目，请先复制题目")
            self._maybe_beep(400, 180)
            return

        lang = self._current_lang_code()
        do_verify = bool(self.verify_var.get())
        trailing = bool(self.trailing_var.get())
        only_pta = bool(self.only_pta_var.get())

        threading.Thread(
            target=self._worker_solve_and_type,
            args=(problem, mode, lang, do_verify, trailing, only_pta),
            daemon=True,
        ).start()

    def _worker_solve_and_type(
        self,
        problem: str,
        mode: str,
        lang: str,
        do_verify: bool,
        trailing: bool,
        only_pta: bool,
    ) -> None:
        self.cancel_event.clear()
        self._set_busy(True)
        try:
            cache_key = f"{lang}|{mode}|{problem}"
            if cache_key == self.cached_problem and self.cached_code:
                code = self.cached_code
                self.set_status("命中缓存，正在输出到光标...")
            else:
                self._maybe_beep(800, 80)
                self.set_status(f"识别题型并生成 {lang.upper()} 代码...")
                res = solve_unified_problem(
                    problem_text=problem,
                    mode=mode,
                    do_verify=do_verify,
                    language=lang,
                    log_cb=lambda _lvl, m: self.set_status(m),
                )
                if self.cancel_event.is_set():
                    raise RuntimeError("已中止")
                code = res.code
                self.cached_problem = cache_key
                self.cached_code = code

            self.set_status("正在向光标位置逐字输入...")
            self._maybe_beep(1000, 70)
            time.sleep(0.18)

            type_code_at_cursor(
                code=code,
                trailing_comment=trailing,
                char_delay_ms=8,
                only_pta_window=only_pta,
                language=lang,
                cancel_event=self.cancel_event,
            )
            self._maybe_beep(1250, 120)
            self.set_status("输出完成！可继续复制下一题")
        except Exception as exc:
            self._maybe_beep(350, 220)
            self.set_status(f"提示：{exc}")
        finally:
            self._set_busy(False)

    # ------------------------------------------------------------------
    # 全局 F8 双重监听（优先 RegisterHotKey，被占用时自动降级为 GetAsyncKeyState 轮询）
    # ------------------------------------------------------------------

    def _start_hotkey_listener(self) -> None:
        def _loop() -> None:
            user32 = ctypes.windll.user32
            user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
            user32.GetAsyncKeyState.restype = ctypes.c_short

            ok = user32.RegisterHotKey(None, 1, MOD_NOREPEAT, VK_F8)
            if not ok:
                ok = user32.RegisterHotKey(None, 1, 0, VK_F8)

            if ok:
                self.hotkey_mode = "hotkey"
                self.set_status("就绪：复制题目，光标放好按 F8")
                msg = wintypes.MSG()
                last_ts = 0.0
                try:
                    while not self.stop_listener_event.is_set():
                        r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                        if r <= 0:
                            break
                        if msg.message == WM_HOTKEY and msg.wParam == 1:
                            now = time.time()
                            if now - last_ts >= 1.5:
                                last_ts = now
                                self.root.after(0, self._handle_f8_on_main_thread)
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))
                finally:
                    user32.UnregisterHotKey(None, 1)
                return

            # 降级方案：即使 F8 被其他程序或旧进程占用，也通过 GetAsyncKeyState 检测物理按键
            self.hotkey_mode = "poll"
            self.set_status("就绪：复制题目，光标放好按 F8")
            was_down = False
            last_ts = 0.0
            while not self.stop_listener_event.is_set():
                is_down = bool(user32.GetAsyncKeyState(VK_F8) & 0x8000)
                if is_down and not was_down:
                    now = time.time()
                    if now - last_ts >= 1.5:
                        last_ts = now
                        try:
                            self.root.after(0, self._handle_f8_on_main_thread)
                        except Exception:
                            break
                was_down = is_down
                time.sleep(0.03)

        threading.Thread(target=_loop, daemon=True).start()


def main() -> None:
    ensure_single_instance()
    root = tk.Tk()
    FloatingSettingsApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
