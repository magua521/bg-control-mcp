"""Windows background silent UI Automation + PrintWindow capture engine.

Operates on non-minimized Windows windows without stealing foreground focus
by setting UIA `AutoSetFocus = False` and using native UIA patterns.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime
import os
from pathlib import Path
import time
from typing import Any

import comtypes
import comtypes.client
from PIL import Image
import win32clipboard
import win32con
import win32gui
import win32ui


# Enable per-monitor DPI awareness so rects match physical pixels.
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

_PW_RENDERFULLCONTENT = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

_TOGGLE_STATES = {0: "off", 1: "on", 2: "indeterminate"}
_EXPAND_STATES = {0: "collapsed", 1: "expanded", 2: "partially_expanded", 3: "leaf"}
_SCROLL_MAP = {
    "large_dec": 0,  # ScrollAmount_LargeDecrement
    "small_dec": 1,  # ScrollAmount_SmallDecrement
    "none": 2,       # ScrollAmount_NoAmount
    "large_inc": 3,  # ScrollAmount_LargeIncrement
    "small_inc": 4,  # ScrollAmount_SmallIncrement
}


def _get_process_name(pid: int) -> str:
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return os.path.basename(buf.value)
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def _get_window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _window_info(hwnd: int) -> dict[str, Any] | None:
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None
    title = win32gui.GetWindowText(hwnd) or ""
    class_name = win32gui.GetClassName(hwnd) or ""
    pid = _get_window_pid(hwnd)
    rect = win32gui.GetWindowRect(hwnd)
    l, t, r, b = rect
    is_min = bool(win32gui.IsIconic(hwnd))
    is_vis = bool(win32gui.IsWindowVisible(hwnd))
    fg = win32gui.GetForegroundWindow()
    return {
        "hwnd": int(hwnd),
        "pid": int(pid),
        "process": _get_process_name(pid),
        "title": title,
        "class_name": class_name,
        "rect": [l, t, r, b],
        "width": max(0, r - l),
        "height": max(0, b - t),
        "is_visible": is_vis,
        "is_minimized": is_min,
        "is_foreground": int(hwnd) == int(fg),
    }


def list_windows(
    include_minimized: bool = False,
    process_filter: str | None = None,
    title_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Enumerate top-level visible Windows windows."""
    results: list[dict[str, Any]] = []
    pf = (process_filter or "").strip().lower()
    tf = (title_filter or "").strip().lower()

    def _cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        info = _window_info(hwnd)
        if not info:
            return True
        if not info["title"].strip():
            return True
        if info["is_minimized"] and not include_minimized:
            return True
        if not info["is_minimized"] and (info["width"] < 20 or info["height"] < 20):
            return True
        if pf and pf not in info["process"].lower():
            return True
        if tf and tf not in info["title"].lower():
            return True
        results.append(info)
        return True

    win32gui.EnumWindows(_cb, None)
    return results


@contextmanager
def _uia_session():
    """Initialize COM MTA and yield a CUIAutomation instance with AutoSetFocus disabled."""
    comtypes.client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as uia

    need_uninit = False
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        need_uninit = True
    except OSError:
        # Already initialized on this thread (e.g. STA/MTA); reuse current apartment.
        pass
    try:
        automation = comtypes.client.CreateObject(uia.CUIAutomation)
        # Critical for silent background operation: do NOT steal keyboard focus.
        try:
            automation.AutoSetFocus = False
        except Exception:
            pass
        yield automation, uia
    finally:
        if need_uninit:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _safe_runtime_id(elem: Any) -> list[int]:
    try:
        rid = elem.GetRuntimeId()
        return [int(x) for x in rid] if rid else []
    except Exception:
        return []


def _safe_rect(elem: Any) -> list[int]:
    try:
        rc = elem.CurrentBoundingRectangle
        return [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)]
    except Exception:
        return [0, 0, 0, 0]


def _get_patterns_and_state(elem: Any, uia: Any, is_password: bool) -> tuple[list[str], dict[str, Any]]:
    patterns: list[str] = []
    state: dict[str, Any] = {}

    pattern_specs = [
        ("invoke", uia.UIA_InvokePatternId, uia.IUIAutomationInvokePattern),
        ("toggle", uia.UIA_TogglePatternId, uia.IUIAutomationTogglePattern),
        ("value", uia.UIA_ValuePatternId, uia.IUIAutomationValuePattern),
        ("select", uia.UIA_SelectionItemPatternId, uia.IUIAutomationSelectionItemPattern),
        ("expand_collapse", uia.UIA_ExpandCollapsePatternId, uia.IUIAutomationExpandCollapsePattern),
        ("scroll", uia.UIA_ScrollPatternId, uia.IUIAutomationScrollPattern),
    ]
    for pname, pid, iface in pattern_specs:
        try:
            raw = elem.GetCurrentPattern(pid)
            if not raw:
                continue
            pat = raw.QueryInterface(iface)
            patterns.append(pname)
            if pname == "value":
                if is_password:
                    state["value"] = "<password>"
                else:
                    val = pat.CurrentValue
                    if val is not None:
                        s = str(val)
                        state["value"] = s[:200] + ("..." if len(s) > 200 else "")
                    state["is_read_only"] = bool(pat.CurrentIsReadOnly)
            elif pname == "toggle":
                state["toggle_state"] = _TOGGLE_STATES.get(int(pat.CurrentToggleState), "unknown")
            elif pname == "select":
                state["is_selected"] = bool(pat.CurrentIsSelected)
            elif pname == "expand_collapse":
                state["expand_state"] = _EXPAND_STATES.get(int(pat.CurrentExpandCollapseState), "unknown")
        except Exception:
            continue
    return patterns, state


def _describe_element(elem: Any, uia: Any, depth: int) -> dict[str, Any]:
    try:
        ctype_id = int(elem.CurrentControlType)
    except Exception:
        ctype_id = 0
    ctype = _CONTROL_TYPE_NAMES.get(ctype_id, f"Type_{ctype_id}")
    try:
        name = str(elem.CurrentName or "")
    except Exception:
        name = ""
    try:
        auto_id = str(elem.CurrentAutomationId or "")
    except Exception:
        auto_id = ""
    try:
        cls = str(elem.CurrentClassName or "")
    except Exception:
        cls = ""
    try:
        enabled = bool(elem.CurrentIsEnabled)
    except Exception:
        enabled = True
    try:
        offscreen = bool(elem.CurrentIsOffscreen)
    except Exception:
        offscreen = False
    try:
        is_password = bool(elem.CurrentIsPassword)
    except Exception:
        is_password = False

    patterns, state = _get_patterns_and_state(elem, uia, is_password)
    item: dict[str, Any] = {
        "depth": depth,
        "control_type": ctype,
        "name": name[:200],
        "automation_id": auto_id[:120],
        "runtime_id": _safe_runtime_id(elem),
        "enabled": enabled,
        "offscreen": offscreen,
        "rect": _safe_rect(elem),
        "patterns": patterns,
    }
    if cls:
        item["class_name"] = cls[:80]
    if is_password:
        item["is_password"] = True
    item.update(state)
    return item


def _walk_uia_bfs(
    automation: Any,
    root: Any,
    max_depth: int,
    max_scan: int,
    include_offscreen: bool,
):
    walker = automation.ControlViewWalker
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    scanned = 0
    while queue and scanned < max_scan:
        node, depth = queue.popleft()
        scanned += 1
        yield node, depth
        if depth >= max_depth:
            continue
        try:
            child = walker.GetFirstChildElement(node)
        except Exception:
            child = None
        while child is not None:
            try:
                offscreen = bool(child.CurrentIsOffscreen)
            except Exception:
                offscreen = False
            if include_offscreen or not offscreen:
                queue.append((child, depth + 1))
            try:
                child = walker.GetNextSiblingElement(child)
            except Exception:
                break


def inspect_window(
    hwnd: int,
    max_depth: int = 8,
    max_nodes: int = 120,
    filter_text: str | None = None,
    interactive_only: bool = False,
    include_offscreen: bool = False,
) -> dict[str, Any]:
    """Read UIA controls from a background window without focusing it."""
    win = _window_info(hwnd)
    if not win:
        return {"ok": False, "error": f"Window hwnd={hwnd} does not exist."}
    if win["is_minimized"]:
        return {
            "ok": False,
            "error": "Target window is minimized; Windows suspends UIA/rendering while minimized. Restore (can remain behind other windows) and retry.",
            "window": win,
        }

    ft = (filter_text or "").strip().lower()
    before_fg = win32gui.GetForegroundWindow()
    controls: list[dict[str, Any]] = []
    truncated = False
    max_scan = max(max_nodes * 6, 600)

    with _uia_session() as (automation, uia):
        root = automation.ElementFromHandle(hwnd)
        if not root:
            return {"ok": False, "error": "ElementFromHandle returned null.", "window": win}

        for elem, depth in _walk_uia_bfs(automation, root, max_depth, max_scan, include_offscreen):
            desc = _describe_element(elem, uia, depth)
            if interactive_only and not desc["patterns"] and desc["control_type"] not in {"Edit", "Document", "Button", "MenuItem", "TabItem", "CheckBox", "ComboBox", "Hyperlink", "ListItem", "TreeItem", "RadioButton"}:
                continue
            if ft:
                hay = f"{desc['name']} {desc['automation_id']} {desc['control_type']} {desc.get('value', '')}".lower()
                if ft not in hay:
                    continue
            controls.append(desc)
            if len(controls) >= max_nodes:
                truncated = True
                break

    after_fg = win32gui.GetForegroundWindow()
    return {
        "ok": True,
        "window": win,
        "count": len(controls),
        "truncated": truncated,
        "foreground_changed": int(after_fg) != int(before_fg),
        "controls": controls,
    }


def _find_target_elements(
    automation: Any,
    uia: Any,
    root: Any,
    runtime_id: list[int] | None,
    name: str | None,
    automation_id: str | None,
    control_type: str | None,
    max_depth: int = 12,
    max_scan: int = 1500,
) -> list[tuple[Any, dict[str, Any]]]:
    matches: list[tuple[Any, dict[str, Any]]] = []
    name_l = name.lower() if name is not None else None
    aid_l = automation_id.lower() if automation_id is not None else None
    ct_l = control_type.lower() if control_type is not None else None

    for elem, depth in _walk_uia_bfs(automation, root, max_depth, max_scan, include_offscreen=True):
        if runtime_id is not None:
            rid = _safe_runtime_id(elem)
            if rid == runtime_id:
                return [(elem, _describe_element(elem, uia, depth))]
            continue

        try:
            e_name = str(elem.CurrentName or "")
            e_aid = str(elem.CurrentAutomationId or "")
            e_ct = _CONTROL_TYPE_NAMES.get(int(elem.CurrentControlType), "")
        except Exception:
            continue

        if ct_l is not None and e_ct.lower() != ct_l:
            continue
        if aid_l is not None and e_aid.lower() != aid_l:
            continue
        if name_l is not None and name_l not in e_name.lower():
            continue
        matches.append((elem, _describe_element(elem, uia, depth)))
        if len(matches) >= 20:
            break
    return matches


def perform_action(
    hwnd: int,
    action: str,
    runtime_id: list[int] | None = None,
    name: str | None = None,
    automation_id: str | None = None,
    control_type: str | None = None,
    index: int | None = None,
    value: str | None = None,
    scroll_vertical: str = "none",
    scroll_horizontal: str = "none",
) -> dict[str, Any]:
    """Perform a silent background UIA action on a control inside hwnd."""
    valid_actions = {"invoke", "set_value", "toggle", "select", "expand", "collapse", "scroll", "get_value"}
    if action not in valid_actions:
        return {"ok": False, "error": f"Unsupported action '{action}'. Must be one of {sorted(valid_actions)}."}

    win = _window_info(hwnd)
    if not win:
        return {"ok": False, "error": f"Window hwnd={hwnd} does not exist."}
    if win["is_minimized"]:
        return {"ok": False, "error": "Target window is minimized; cannot perform background UIA action.", "window": win}

    if runtime_id is None and name is None and automation_id is None and control_type is None:
        return {"ok": False, "error": "Provide runtime_id, or at least one of name / automation_id / control_type."}

    before_fg = win32gui.GetForegroundWindow()
    with _uia_session() as (automation, uia):
        root = automation.ElementFromHandle(hwnd)
        if not root:
            return {"ok": False, "error": "ElementFromHandle returned null.", "window": win}

        matches = _find_target_elements(automation, uia, root, runtime_id, name, automation_id, control_type)
        if not matches:
            return {"ok": False, "error": "No matching UIA control found.", "window": win}

        if len(matches) > 1:
            if index is None:
                return {
                    "ok": False,
                    "error": f"Ambiguous selector: matched {len(matches)} controls. Pass runtime_id or index.",
                    "candidates": [m[1] for m in matches],
                }
            if not (0 <= index < len(matches)):
                return {"ok": False, "error": f"index={index} out of range (0..{len(matches)-1})."}
            elem, desc = matches[index]
        else:
            elem, desc = matches[0]

        result_detail: dict[str, Any] = {}
        try:
            if action == "invoke":
                raw = elem.GetCurrentPattern(uia.UIA_InvokePatternId)
                if raw:
                    raw.QueryInterface(uia.IUIAutomationInvokePattern).Invoke()
                    result_detail["used_pattern"] = "invoke"
                else:
                    # Graceful fallback to Select / Toggle / ExpandCollapse
                    raw_sel = elem.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
                    raw_tog = elem.GetCurrentPattern(uia.UIA_TogglePatternId)
                    raw_exp = elem.GetCurrentPattern(uia.UIA_ExpandCollapsePatternId)
                    if raw_sel:
                        raw_sel.QueryInterface(uia.IUIAutomationSelectionItemPattern).Select()
                        result_detail["used_pattern"] = "select"
                    elif raw_tog:
                        pat = raw_tog.QueryInterface(uia.IUIAutomationTogglePattern)
                        pat.Toggle()
                        result_detail["used_pattern"] = "toggle"
                        result_detail["toggle_state"] = _TOGGLE_STATES.get(int(pat.CurrentToggleState), "unknown")
                    elif raw_exp:
                        pat = raw_exp.QueryInterface(uia.IUIAutomationExpandCollapsePattern)
                        if int(pat.CurrentExpandCollapseState) == 0:
                            pat.Expand()
                        else:
                            pat.Collapse()
                        result_detail["used_pattern"] = "expand_collapse"
                        result_detail["expand_state"] = _EXPAND_STATES.get(int(pat.CurrentExpandCollapseState), "unknown")
                    else:
                        return {
                            "ok": False,
                            "error": "Control does not expose Invoke/SelectionItem/Toggle/ExpandCollapse UIA patterns.",
                            "control": desc,
                        }

            elif action == "set_value":
                if value is None:
                    return {"ok": False, "error": "value is required for set_value."}
                raw = elem.GetCurrentPattern(uia.UIA_ValuePatternId)
                if not raw:
                    return {"ok": False, "error": "Control does not expose ValuePattern.", "control": desc}
                pat = raw.QueryInterface(uia.IUIAutomationValuePattern)
                pat.SetValue(str(value))
                result_detail["new_value"] = str(pat.CurrentValue or "")[:200]

            elif action == "get_value":
                raw = elem.GetCurrentPattern(uia.UIA_ValuePatternId)
                if raw:
                    pat = raw.QueryInterface(uia.IUIAutomationValuePattern)
                    result_detail["value"] = str(pat.CurrentValue or "")
                else:
                    raw_txt = elem.GetCurrentPattern(uia.UIA_TextPatternId)
                    if raw_txt:
                        tp = raw_txt.QueryInterface(uia.IUIAutomationTextPattern)
                        result_detail["value"] = str(tp.DocumentRange.GetText(-1) or "")
                    else:
                        result_detail["value"] = desc["name"]

            elif action == "toggle":
                raw = elem.GetCurrentPattern(uia.UIA_TogglePatternId)
                if not raw:
                    return {"ok": False, "error": "Control does not expose TogglePattern.", "control": desc}
                pat = raw.QueryInterface(uia.IUIAutomationTogglePattern)
                pat.Toggle()
                time.sleep(0.08)
                result_detail["toggle_state"] = _TOGGLE_STATES.get(int(pat.CurrentToggleState), "unknown")

            elif action == "select":
                raw = elem.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
                if not raw:
                    return {"ok": False, "error": "Control does not expose SelectionItemPattern.", "control": desc}
                pat = raw.QueryInterface(uia.IUIAutomationSelectionItemPattern)
                pat.Select()
                time.sleep(0.08)
                result_detail["is_selected"] = bool(pat.CurrentIsSelected)

            elif action in {"expand", "collapse"}:
                raw = elem.GetCurrentPattern(uia.UIA_ExpandCollapsePatternId)
                if not raw:
                    return {"ok": False, "error": "Control does not expose ExpandCollapsePattern.", "control": desc}
                pat = raw.QueryInterface(uia.IUIAutomationExpandCollapsePattern)
                if action == "expand":
                    pat.Expand()
                else:
                    pat.Collapse()
                time.sleep(0.08)
                result_detail["expand_state"] = _EXPAND_STATES.get(int(pat.CurrentExpandCollapseState), "unknown")

            elif action == "scroll":
                raw = elem.GetCurrentPattern(uia.UIA_ScrollPatternId)
                if not raw:
                    return {"ok": False, "error": "Control does not expose ScrollPattern.", "control": desc}
                pat = raw.QueryInterface(uia.IUIAutomationScrollPattern)
                h_amt = _SCROLL_MAP.get(scroll_horizontal, 2)
                v_amt = _SCROLL_MAP.get(scroll_vertical, 2)
                pat.Scroll(h_amt, v_amt)
                result_detail["horizontal_percent"] = round(float(pat.CurrentHorizontalScrollPercent), 2)
                result_detail["vertical_percent"] = round(float(pat.CurrentVerticalScrollPercent), 2)

        except Exception as exc:
            after_fg = win32gui.GetForegroundWindow()
            return {
                "ok": False,
                "error": f"UIA action '{action}' failed: {exc}",
                "control": desc,
                "foreground_changed": int(after_fg) != int(before_fg),
            }

    time.sleep(0.05)
    after_fg = win32gui.GetForegroundWindow()
    return {
        "ok": True,
        "action": action,
        "control": desc,
        "detail": result_detail,
        "foreground_changed": int(after_fg) != int(before_fg),
    }


def capture_window_background(
    hwnd: int,
    save_path: str | None = None,
    max_edge: int = 1280,
) -> dict[str, Any]:
    """Capture a window bitmap in the background via PrintWindow without focusing it."""
    win = _window_info(hwnd)
    if not win:
        return {"ok": False, "error": f"Window hwnd={hwnd} does not exist."}
    if win["is_minimized"]:
        return {"ok": False, "error": "Target window is minimized; PrintWindow cannot render minimized windows.", "window": win}

    width, height = win["width"], win["height"]
    if width <= 0 or height <= 0:
        return {"ok": False, "error": "Window has zero size.", "window": win}

    before_fg = win32gui.GetForegroundWindow()
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = None
    save_dc = None
    bitmap = None
    try:
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(bitmap)

        res = _user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), _PW_RENDERFULLCONTENT)
        if not res:
            res = _user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)
        if not res:
            return {"ok": False, "error": "PrintWindow failed for this window.", "window": win}

        bmpinfo = bitmap.GetInfo()
        bmpstr = bitmap.GetBitmapBits(True)
        img = Image.frombuffer(
            "RGB",
            (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
            bmpstr,
            "raw",
            "BGRX",
            0,
            1,
        )
    finally:
        if bitmap is not None:
            try:
                win32gui.DeleteObject(bitmap.GetHandle())
            except Exception:
                pass
        if save_dc is not None:
            try:
                save_dc.DeleteDC()
            except Exception:
                pass
        if mfc_dc is not None:
            try:
                mfc_dc.DeleteDC()
            except Exception:
                pass
        if hwnd_dc:
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass

    # Detect blank/black frames (e.g. DRM or GPU-protected surfaces)
    extrema = img.getextrema()
    maybe_blank = all(lo == hi for (lo, hi) in extrema)

    orig_w, orig_h = img.size
    if max_edge > 0 and max(orig_w, orig_h) > max_edge:
        scale = max_edge / max(orig_w, orig_h)
        img = img.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.LANCZOS)

    if save_path:
        out_path = Path(save_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        shots_dir = Path(os.environ.get("BG_CONTROL_SCREENSHOTS_DIR") or (Path(__file__).resolve().parent / "screenshots"))
        shots_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        out_path = shots_dir / f"uia_{hwnd}_{ts}.png"

    img.save(out_path, format="PNG", optimize=True)
    after_fg = win32gui.GetForegroundWindow()
    return {
        "ok": True,
        "path": str(out_path),
        "orig_size": [orig_w, orig_h],
        "saved_size": list(img.size),
        "maybe_blank": maybe_blank,
        "foreground_changed": int(after_fg) != int(before_fg),
        "window": win,
    }


# =============================================================================
# Fast Targeted Foreground Input (Win32 SendInput + Safe Clipboard Paste)
# For rich-text editors (QQ / WeChat / Electron) and custom-drawn UIs.
# =============================================================================

_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_EXTENDEDKEY = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010

_VK_MAP: dict[str, int] = {
    "backspace": 0x08, "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "lwin": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}
_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


def _send_inputs(items: list[_INPUT]) -> None:
    if not items:
        return
    arr = (_INPUT * len(items))(*items)
    _user32.SendInput(len(items), ctypes.byref(arr), ctypes.sizeof(_INPUT))


def _vk_for_token(tok: str) -> int:
    k = tok.strip().lower()
    if k in _VK_MAP:
        return _VK_MAP[k]
    if len(k) == 1 and ("a" <= k <= "z" or "0" <= k <= "9"):
        return ord(k.upper())
    raise ValueError(f"Unsupported key token: {tok!r}")


def _send_key_combo(combo: str) -> None:
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    vks = [_vk_for_token(p) for p in parts]
    downs: list[_INPUT] = []
    ups: list[_INPUT] = []
    for vk in vks:
        ext = _KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
        downs.append(_INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=ext))))
    for vk in reversed(vks):
        ext = _KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
        ups.append(
            _INPUT(
                type=_INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=ext | _KEYEVENTF_KEYUP)),
            )
        )
    _send_inputs(downs)
    time.sleep(0.02)
    _send_inputs(ups)


def _send_mouse_click(x: int, y: int, right: bool = False, double: bool = False) -> None:
    _user32.SetCursorPos(int(x), int(y))
    time.sleep(0.02)
    down_f = _MOUSEEVENTF_RIGHTDOWN if right else _MOUSEEVENTF_LEFTDOWN
    up_f = _MOUSEEVENTF_RIGHTUP if right else _MOUSEEVENTF_LEFTUP
    clicks = 2 if double else 1
    for i in range(clicks):
        _send_inputs(
            [
                _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=down_f))),
                _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=up_f))),
            ]
        )
        if i == 0 and clicks == 2:
            time.sleep(0.05)


def _clipboard_get_text() -> tuple[bool, str]:
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return True, str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
                return False, ""
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.03)
    return False, ""


def _clipboard_set_text(text: str) -> None:
    last_err: Exception | None = None
    for _ in range(8):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, str(text))
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception as exc:
            last_err = exc
            time.sleep(0.03)
    raise RuntimeError(f"Failed to set clipboard text: {last_err}")


def _bring_window_foreground(hwnd: int) -> bool:
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        time.sleep(0.08)
    if int(win32gui.GetForegroundWindow()) == int(hwnd):
        return True
    # AttachThreadInput workaround so SetForegroundWindow succeeds reliably on Windows
    fg = win32gui.GetForegroundWindow()
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(wintypes.HWND(fg), None) if fg else 0
    tgt_tid = _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid:
            attached_tgt = bool(_user32.AttachThreadInput(cur_tid, tgt_tid, True))
        win32gui.BringWindowToTop(hwnd)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
    finally:
        if attached_tgt:
            _user32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.06)
    return int(win32gui.GetForegroundWindow()) == int(hwnd)


def foreground_input(
    hwnd: int,
    click_xy: list[int] | None = None,
    right_click: bool = False,
    double_click: bool = False,
    text: str | None = None,
    select_all_first: bool = False,
    keys: list[str] | None = None,
    press_enter: bool = False,
    bring_to_front: bool = True,
    restore_cursor: bool = True,
    restore_previous_window: bool = False,
    preserve_clipboard: bool = True,
) -> dict[str, Any]:
    """Fast one-shot targeted foreground input on a single window (focus -> click -> paste -> keys -> restore)."""
    win = _window_info(hwnd)
    if not win:
        return {"ok": False, "error": f"Window hwnd={hwnd} does not exist."}

    prev_fg = int(win32gui.GetForegroundWindow() or 0)
    prev_cursor = win32gui.GetCursorPos() if restore_cursor else None
    saved_clip: tuple[bool, str] = (False, "")
    steps_done: list[str] = []

    try:
        if bring_to_front:
            focused = _bring_window_foreground(hwnd)
            steps_done.append(f"focus:{focused}")

        if click_xy is not None:
            if len(click_xy) != 2:
                return {"ok": False, "error": "click_xy must be [x, y]."}
            _send_mouse_click(int(click_xy[0]), int(click_xy[1]), right=right_click, double=double_click)
            steps_done.append(f"click:{click_xy}")
            time.sleep(0.05)

        if select_all_first:
            _send_key_combo("ctrl+a")
            steps_done.append("ctrl+a")
            time.sleep(0.03)

        if text is not None:
            if preserve_clipboard:
                saved_clip = _clipboard_get_text()
            _clipboard_set_text(text)
            time.sleep(0.03)
            _send_key_combo("ctrl+v")
            steps_done.append(f"paste:{len(text)}chars")
            time.sleep(0.08)

        if keys:
            for combo in keys:
                _send_key_combo(combo)
                steps_done.append(f"key:{combo}")
                time.sleep(0.04)

        if press_enter:
            _send_key_combo("enter")
            steps_done.append("key:enter")
            time.sleep(0.05)

        return {
            "ok": True,
            "hwnd": hwnd,
            "steps": steps_done,
        }
    except Exception as exc:
        return {"ok": False, "error": f"foreground_input failed: {exc}", "steps": steps_done}
    finally:
        if text is not None and preserve_clipboard and saved_clip[0]:
            try:
                _clipboard_set_text(saved_clip[1])
            except Exception:
                pass
        if prev_cursor is not None:
            try:
                _user32.SetCursorPos(int(prev_cursor[0]), int(prev_cursor[1]))
            except Exception:
                pass
        if restore_previous_window and prev_fg and prev_fg != int(hwnd) and win32gui.IsWindow(prev_fg):
            try:
                _bring_window_foreground(prev_fg)
            except Exception:
                pass
