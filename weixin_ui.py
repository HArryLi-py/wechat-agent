"""微信 4.x（Weixin）UI 盲操作层。

思路：微信 4.x 不暴露无障碍（AX）内容，因此用
  截图(screencapture -l，可在后台截取指定窗口) + Vision OCR + CGEvent 键盘鼠标
来读会话列表、打开聊天、读取消息、发送回复。

所有动作前都会校验微信在最前，避免把按键/点击误发给别的应用。
"""
from __future__ import annotations

import io
import os
import subprocess
import time
from typing import Any

import AppKit
import Quartz
import Vision
from Foundation import NSData
from PIL import Image
from Quartz import (
    CGEventCreateKeyboardEvent,
    CGEventCreateMouseEvent,
    CGEventCreateScrollWheelEvent,
    CGEventPost,
    CGEventSetFlags,
    CGEventSetLocation,
    CGPoint,
    CGWindowListCopyWindowInfo,
    kCGEventFlagMaskCommand,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseUp,
    kCGHIDEventTap,
    kCGNullWindowID,
    kCGScrollEventUnitLine,
    kCGWindowListOptionOnScreenOnly,
)

import core

WECHAT_BUNDLE = "com.tencent.xinWeChat"

KEYCODE = {
    "a": 0, "f": 3, "v": 9, "w": 13, "return": 36, "esc": 53, "delete": 51,
}

# 聊天窗格布局（窗口归一化坐标，Vision 约定：原点左下；已按实测校准）
TITLE_Y_MIN = 0.94
CHAT_X_MIN = 0.21
INPUT_Y_MIN, INPUT_Y_MAX = 0.12, 0.30
SEND_BUTTON = (0.953, 0.041)

INPUT_PLACEHOLDER_HINTS = ("inputbyvoice", "按住说话", "hold")


# ---------------------------------------------------------------- 窗口

def _wechat_windows() -> list[dict]:
    wins = Quartz.CGWindowListCopyWindowInfo(
        kCGWindowListOptionOnScreenOnly, kCGNullWindowID
    )
    out = []
    for w in wins:
        if w.get("kCGWindowOwnerName") != "WeChat":
            continue
        b = w.get("kCGWindowBounds") or {}
        if (b.get("Width") or 0) < 900:  # 排除对话框/小窗
            continue
        out.append(w)
    return out


def find_main_window() -> tuple[int, dict] | None:
    """返回 (window_id, bounds)；主窗口取面积最大的那个。"""
    wins = _wechat_windows()
    if not wins:
        return None
    best = max(wins, key=lambda w: (w["kCGWindowBounds"].get("Width", 0)
                                    * w["kCGWindowBounds"].get("Height", 0)))
    return int(best["kCGWindowNumber"]), dict(best["kCGWindowBounds"])


def ensure_window(timeout: float = 6.0) -> tuple[int, dict]:
    """确保微信主窗口存在；没有就 reopen。"""
    hit = find_main_window()
    if hit:
        return hit
    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(
        WECHAT_BUNDLE
    )
    if not apps:
        subprocess.run(["open", "-b", WECHAT_BUNDLE], check=False)
    else:
        subprocess.run(
            ["osascript", "-e", 'tell application "WeChat" to reopen'],
            check=False,
        )
    end = time.time() + timeout
    while time.time() < end:
        hit = find_main_window()
        if hit:
            time.sleep(0.4)
            return hit
        time.sleep(0.3)
    raise RuntimeError("找不到微信主窗口（微信可能没运行或被完全关闭）")


def window_alive(wid: int) -> bool:
    hit = find_main_window()
    return bool(hit and hit[0] == wid)


def reset_window() -> tuple[int, dict]:
    """关闭主窗口再 reopen（清除搜索/历史等临时视图）。"""
    activate()
    press("w", cmd=True)
    time.sleep(0.6)
    return ensure_window()


# ---------------------------------------------------------------- 前台校验

def frontmost_bundle() -> str | None:
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return app.bundleIdentifier() if app else None


def is_frontmost() -> bool:
    return frontmost_bundle() == WECHAT_BUNDLE


def activate(timeout: float = 2.0) -> bool:
    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(
        WECHAT_BUNDLE
    )
    if not apps:
        return False
    apps[0].activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    end = time.time() + timeout
    while time.time() < end:
        if is_frontmost():
            time.sleep(0.15)
            return True
        time.sleep(0.1)
    return is_frontmost()


def require_frontmost() -> None:
    """任何会发按键/点击的动作前必须调用。必要时主动激活微信。"""
    if is_frontmost():
        return
    if not activate(timeout=1.5):
        raise RuntimeError("微信不在最前，操作已中止")


# ---------------------------------------------------------------- 截图 / OCR

def capture(wid: int) -> Image.Image:
    # 注意：screencapture 不能写隐藏文件（以 . 开头），否则静默失败
    path = f"/tmp/wechat_agent_cap_{wid}.png"
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    r = subprocess.run(
        ["screencapture", "-x", "-o", "-l", str(wid), path],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not os.path.exists(path):
        raise RuntimeError(f"screencapture 失败: rc={r.returncode} {r.stderr.strip()}")
    return Image.open(path).convert("RGB")


def ocr_image(img: Image.Image) -> list[core.OcrLine]:
    """返回 [(text, cx, cy, left, right)]，归一化，原点左下。"""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
    src = Quartz.CGImageSourceCreateWithData(data, None)
    cg = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if cg is None:
        return []
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg, None)
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(0)  # accurate
    req.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
    req.setUsesLanguageCorrection_(True)
    ok, _err = handler.performRequests_error_([req], None)
    if not ok:
        return []
    lines: list[core.OcrLine] = []
    for r in req.results() or []:
        cands = r.topCandidates_(1)
        if not cands:
            continue
        box = r.boundingBox()
        left = float(box.origin.x)
        right = float(box.origin.x + box.size.width)
        cy = float(box.origin.y + box.size.height / 2)
        lines.append((cands[0].string(), (left + right) / 2, cy, left, right))
    return lines


def ocr_window(wid: int) -> tuple[Image.Image, list[core.OcrLine]]:
    img = capture(wid)
    return img, ocr_image(img)


# ---------------------------------------------------------------- 鼠标/键盘

def _to_screen(bounds: dict, cx: float, cy: float) -> tuple[float, float]:
    return (
        bounds["X"] + cx * bounds["Width"],
        bounds["Y"] + (1 - cy) * bounds["Height"],
    )


def click_norm(bounds: dict, cx: float, cy: float) -> None:
    require_frontmost()
    x, y = _to_screen(bounds, cx, cy)
    for etype in (kCGEventLeftMouseDown, kCGEventLeftMouseUp):
        CGEventPost(kCGHIDEventTap, CGEventCreateMouseEvent(None, etype, CGPoint(x, y), 0))
    time.sleep(0.25)


def press(key: str, cmd: bool = False) -> None:
    require_frontmost()
    code = KEYCODE[key]
    flags = kCGEventFlagMaskCommand if cmd else 0
    for is_down in (True, False):
        ev = CGEventCreateKeyboardEvent(None, code, is_down)
        if flags:
            CGEventSetFlags(ev, flags)
        CGEventPost(kCGHIDEventTap, ev)
    time.sleep(0.12)


def _read_clipboard_text() -> str | None:
    pb = AppKit.NSPasteboard.generalPasteboard()
    try:
        s = pb.stringForType_(AppKit.NSPasteboardTypeString)
        return str(s) if s is not None else None
    except Exception:
        return None


def paste_text(text: str) -> None:
    """粘贴文本；尽量恢复用户原剪贴板。"""
    require_frontmost()
    old = _read_clipboard_text()
    pb = AppKit.NSPasteboard.generalPasteboard()
    pb.clearContents()
    pb.setString_forType_(text, AppKit.NSPasteboardTypeString)
    time.sleep(0.1)
    press("v", cmd=True)
    time.sleep(0.15)
    if old is not None:
        try:
            pb.clearContents()
            pb.setString_forType_(old, AppKit.NSPasteboardTypeString)
        except Exception:
            pass


# ---------------------------------------------------------------- 读界面

def read_sidebar(wid: int) -> list[dict]:
    _, lines = ocr_window(wid)
    return core.preview_rows(lines)


def read_title(wid: int) -> str:
    _, lines = ocr_window(wid)
    texts = [
        t[0] for t in lines
        if t[2] > TITLE_Y_MIN and t[3] >= CHAT_X_MIN and t[4] < 0.93
    ]
    return " ".join(texts)


def read_messages(wid: int) -> list[dict]:
    _, lines = ocr_window(wid)
    return core.parse_messages(lines)


def read_input_text(wid: int) -> str:
    _, lines = ocr_window(wid)
    parts = [
        t[0] for t in lines
        if t[2] < INPUT_Y_MAX and t[2] > INPUT_Y_MIN and t[3] > CHAT_X_MIN
    ]
    text = " ".join(parts)
    norm = core.norm_text(text)
    if any(h in norm for h in INPUT_PLACEHOLDER_HINTS) and len(norm) < 30:
        return ""
    return text


def has_chat_history_view(wid: int) -> bool:
    _, lines = ocr_window(wid)
    return any("chat history" in core.norm_text(t[0]) and t[2] > 0.7 for t in lines)


# ---------------------------------------------------------------- 会话操作

def open_chat(wid: int, bounds: dict, chat_name: str, rows: list[dict] | None = None) -> bool:
    """在左侧列表点击会话打开，校验标题。返回是否成功。"""
    rows = rows if rows is not None else read_sidebar(wid)
    row = core.find_row(rows, chat_name)
    if not row:
        return False
    require_frontmost()
    click_norm(bounds, 0.22, row["y"])
    time.sleep(0.7)
    if not window_alive(wid):
        return False
    title = read_title(wid)
    if core.norm_name(chat_name) in core.norm_name(title) or core.fuzzy_same(chat_name, title, 0.6):
        return True
    # 标题 OCR 抖动时兜底再点一次
    click_norm(bounds, 0.22, row["y"])
    time.sleep(0.7)
    title = read_title(wid)
    return core.norm_name(chat_name) in core.norm_name(title)


def clear_input() -> None:
    press("a", cmd=True)
    press("delete")


def send_text(wid: int, bounds: dict, text: str) -> tuple[bool, str]:
    """在当前打开的聊天中发送文本。带输入校验与发送后校验。

    流程：清空输入框 → 粘贴 → OCR 校验内容 → 点 Send → 校验输入框已清空。
    """
    text = (text or "").strip()
    if not text:
        return (False, "空消息，不发送")

    require_frontmost()
    click_norm(bounds, 0.6, 0.22)  # 输入框
    time.sleep(0.2)
    clear_input()
    paste_text(text)
    time.sleep(0.45)

    got = read_input_text(wid)
    want_norm = core.norm_text(text)
    got_norm = core.norm_text(got)
    head = want_norm[:8]
    if not got_norm or (head not in got_norm and not core.fuzzy_same(got, text, 0.5)):
        clear_input()
        return (False, f"输入框校验失败（期望「{text[:20]}」，读到「{got[:20]}」），已中止")

    require_frontmost()
    click_norm(bounds, SEND_BUTTON[0], SEND_BUTTON[1])
    time.sleep(0.9)
    left = core.norm_text(read_input_text(wid))
    if left:
        require_frontmost()
        click_norm(bounds, SEND_BUTTON[0], SEND_BUTTON[1])
        time.sleep(0.8)
        left = core.norm_text(read_input_text(wid))
    if left:
        return (False, "发送后输入框未清空，可能未发送成功")
    return (True, "已发送")


# ---------------------------------------------------------------- 列表维护

def sidebar_scroll_top(wid: int, bounds: dict, max_rounds: int = 6) -> bool:
    """把左侧会话列表滚回顶部（需要微信在前台）。"""
    x, y = _to_screen(bounds, 0.16, 0.5)
    prev = None
    for _ in range(max_rounds):
        for _ in range(6):
            ev = Quartz.CGEventCreateScrollWheelEvent(
                None, kCGScrollEventUnitLine, 1, 80
            )
            Quartz.CGEventSetLocation(ev, CGPoint(x, y))
            CGEventPost(kCGHIDEventTap, ev)
            time.sleep(0.03)
        time.sleep(0.3)
        rows = read_sidebar(wid)
        top = rows[0]["all_text"] if rows else ""
        if top and top == prev:
            return True
        prev = top
    return False


def restore_frontmost(bundle_id: str | None) -> None:
    """把焦点还给之前的应用（尽力而为）。"""
    if not bundle_id or bundle_id == WECHAT_BUNDLE:
        return
    apps = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
    if apps:
        apps[0].activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        time.sleep(0.2)


# ---------------------------------------------------------------- 杂项

def idle_seconds() -> float:
    try:
        return float(
            Quartz.CGEventSourceSecondsSinceLastEventType(
                0, 0xFFFFFFFF  # kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
            )
        )
    except Exception:
        return 0.0


def window_rect(wid: int) -> dict | None:
    for w in _wechat_windows():
        if int(w["kCGWindowNumber"]) == wid:
            return dict(w["kCGWindowBounds"])
    return None