"""End-to-end silent smoke test for bg-control-mcp (UIA + CDP + MCP stdio)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

import win32con
import win32gui

import bg_cdp
import bg_uia


def test_uia_background() -> dict:
    """Create a real Win32 native window behind the foreground window and control it silently via UIA."""
    import ctypes
    from ctypes import wintypes

    state: dict = {"hwnd": None, "clicks": 0, "checked": False, "ready": threading.Event(), "stop": threading.Event()}
    btn_id, chk_id, edit_id = 1001, 1002, 1003
    edit_hwnd_holder: list[int] = []

    def _ui_thread():
        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == win32con.WM_COMMAND:
                ctrl_id = wparam & 0xFFFF
                if ctrl_id == btn_id:
                    state["clicks"] += 1
                elif ctrl_id == chk_id:
                    state["checked"] = not state["checked"]
            elif msg == win32con.WM_CLOSE:
                win32gui.DestroyWindow(hwnd)
                return 0
            elif msg == win32con.WM_DESTROY:
                win32gui.PostQuitMessage(0)
                return 0
            return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

        wc = win32gui.WNDCLASS()
        wc.hInstance = win32gui.GetModuleHandle(None)
        wc.lpszClassName = f"BgControlSmokeClass_{os.getpid()}"
        wc.lpfnWndProc = wnd_proc
        wc.hbrBackground = win32con.COLOR_WINDOW + 1
        cls_atom = win32gui.RegisterClass(wc)

        hwnd = win32gui.CreateWindowEx(
            0,
            cls_atom,
            "BG_CONTROL_SMOKE_WIN",
            win32con.WS_OVERLAPPEDWINDOW,
            120,
            120,
            440,
            240,
            0,
            0,
            wc.hInstance,
            None,
        )
        edit_hwnd = win32gui.CreateWindowEx(
            win32con.WS_EX_CLIENTEDGE,
            "EDIT",
            "",
            win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.ES_AUTOHSCROLL,
            20,
            20,
            360,
            28,
            hwnd,
            edit_id,
            wc.hInstance,
            None,
        )
        edit_hwnd_holder.append(edit_hwnd)
        win32gui.CreateWindowEx(
            0,
            "BUTTON",
            "SilentClickBtn",
            win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.BS_PUSHBUTTON,
            20,
            64,
            160,
            32,
            hwnd,
            btn_id,
            wc.hInstance,
            None,
        )
        win32gui.CreateWindowEx(
            0,
            "BUTTON",
            "SilentCheckBox",
            win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.BS_AUTOCHECKBOX,
            20,
            110,
            180,
            28,
            hwnd,
            chk_id,
            wc.hInstance,
            None,
        )

        # Show behind foreground window WITHOUT stealing focus
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_BOTTOM,
            120,
            120,
            440,
            240,
            win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW,
        )
        win32gui.UpdateWindow(hwnd)
        state["hwnd"] = int(hwnd)
        state["ready"].set()

        while not state["stop"].is_set():
            win32gui.PumpWaitingMessages()
            time.sleep(0.02)

        try:
            win32gui.DestroyWindow(hwnd)
            win32gui.PumpWaitingMessages()
        except Exception:
            pass
        try:
            win32gui.UnregisterClass(cls_atom, wc.hInstance)
        except Exception:
            pass

    t = threading.Thread(target=_ui_thread, daemon=True)
    t.start()
    assert state["ready"].wait(timeout=5.0), "Win32 test window failed to start"
    time.sleep(0.2)

    hwnd = state["hwnd"]
    fg_before = win32gui.GetForegroundWindow()
    shot_path = Path(__file__).resolve().parent / "screenshots" / "_smoke_uia.png"

    try:
        wins = bg_uia.list_windows(title_filter="BG_CONTROL_SMOKE_WIN")
        assert any(w["hwnd"] == hwnd for w in wins), f"Test window not found in list_windows: {wins}"

        insp = bg_uia.inspect_window(hwnd, max_depth=6, max_nodes=80, interactive_only=True)
        assert insp["ok"], f"inspect_window failed: {insp}"
        assert not insp["foreground_changed"], "inspect_window changed foreground!"

        # Silent button invoke
        click_res = bg_uia.perform_action(hwnd, action="invoke", name="SilentClickBtn", control_type="Button")
        assert click_res["ok"], f"invoke failed: {click_res}"
        assert not click_res["foreground_changed"], "invoke stole foreground!"
        time.sleep(0.1)
        assert state["clicks"] == 1, f"Expected clicks==1, got {state['clicks']}"

        # Silent checkbox toggle
        tog_res = bg_uia.perform_action(hwnd, action="toggle", name="SilentCheckBox", control_type="CheckBox")
        assert tog_res["ok"] and tog_res["detail"]["toggle_state"] == "on", f"toggle failed: {tog_res}"
        assert not tog_res["foreground_changed"], "toggle stole foreground!"

        # Silent edit set_value
        fill_res = bg_uia.perform_action(hwnd, action="set_value", control_type="Edit", value="silent_ok_123")
        assert fill_res["ok"], f"set_value failed: {fill_res}"
        assert not fill_res["foreground_changed"], "set_value stole foreground!"
        time.sleep(0.1)
        entry_val = win32gui.GetWindowText(edit_hwnd_holder[0])
        assert entry_val == "silent_ok_123", f"Expected entry_val=='silent_ok_123', got {entry_val!r}"

        # Silent background screenshot
        shot_res = bg_uia.capture_window_background(hwnd, save_path=str(shot_path))
        assert shot_res["ok"], f"capture_window_background failed: {shot_res}"
        assert not shot_res["maybe_blank"], "Screenshot was blank!"
        assert not shot_res["foreground_changed"], "Screenshot stole foreground!"
        assert shot_path.exists() and shot_path.stat().st_size > 500

        fg_after = win32gui.GetForegroundWindow()
        return {
            "ok": True,
            "hwnd": hwnd,
            "controls_found": insp["count"],
            "clicks_after_invoke": state["clicks"],
            "checkbox_after_toggle": tog_res["detail"]["toggle_state"],
            "entry_after_fill": entry_val,
            "screenshot_bytes": shot_path.stat().st_size,
            "foreground_preserved": fg_before == fg_after,
        }
    finally:
        state["stop"].set()
        t.join(timeout=3.0)
        if shot_path.exists():
            shot_path.unlink(missing_ok=True)


async def test_cdp_background() -> dict:
    """Launch an isolated headless Chrome on port 9229 and operate on an INACTIVE background tab."""
    port = 9229
    shot_path = Path(__file__).resolve().parent / "screenshots" / "_smoke_cdp.png"
    profile_dir = Path(__file__).resolve().parent / "profiles" / "chrome-smoke-test"

    launch = bg_cdp.launch_or_connect(
        browser="chrome",
        port=port,
        headless=True,
        profile_name="smoke-test",
        proxy="none",
        start_url="about:blank",
    )
    assert launch["ok"], f"CDP launch failed: {launch}"
    pid = launch.get("pid")

    try:
        html = (
            "<!doctype html><html><head><title>BG_CDP_TEST</title></head><body>"
            "<input id='box' placeholder='type here' />"
            "<button id='btn' onclick=\"window.__cnt=(window.__cnt||0)+1;window.__trusted=event.isTrusted;document.getElementById('out').innerText='clicked:'+window.__cnt+':'+document.getElementById('box').value\">RunAction</button>"
            "<div id='out'>idle</div>"
            "</body></html>"
        )
        data_url = "data:text/html;charset=utf-8," + urllib.parse.quote(html)

        t1 = await bg_cdp.open_tab(url=data_url, port=port, background=True, wait_ms=800)
        assert t1["ok"], f"open_tab 1 failed: {t1}"
        # Open another foreground tab so t1 is strictly an INACTIVE background tab
        t2 = await bg_cdp.open_tab(url="about:blank", port=port, background=False, wait_ms=300)
        assert t2["ok"], f"open_tab 2 failed: {t2}"

        tabs = await bg_cdp.list_tabs(port=port, probe_alive=True)
        assert tabs["ok"] and tabs["count"] >= 2, f"list_tabs failed: {tabs}"

        snap = await bg_cdp.snapshot_tab(t1["target_id"], port=port)
        assert snap["ok"], f"snapshot_tab failed: {snap}"
        refs = {e["tag"]: e["ref"] for e in snap["elements"]}
        assert "input" in refs and "button" in refs, f"Missing expected elements: {snap['elements']}"

        fill_res = await bg_cdp.act_tab(t1["target_id"], action="fill", ref=refs["input"], text="cdp_silent_ok", port=port)
        assert fill_res["ok"] and fill_res["current_value"] == "cdp_silent_ok", f"fill failed: {fill_res}"

        click_res = await bg_cdp.act_tab(t1["target_id"], action="click", ref=refs["button"], port=port)
        assert click_res["ok"], f"click failed: {click_res}"

        verify = await bg_cdp.act_tab(
            t1["target_id"],
            action="eval_js",
            js="({ out: document.getElementById('out').innerText, trusted: window.__trusted })",
            port=port,
        )
        assert verify["ok"], f"eval_js failed: {verify}"
        assert verify["value"]["out"] == "clicked:1:cdp_silent_ok", f"Unexpected DOM state: {verify}"
        assert verify["value"]["trusted"] is True, f"Click was not isTrusted: {verify}"

        shot = await bg_cdp.screenshot_tab(t1["target_id"], port=port, save_path=str(shot_path))
        assert shot["ok"] and shot["bytes"] > 500, f"screenshot_tab failed: {shot}"

        return {
            "ok": True,
            "port": port,
            "tab_count": tabs["count"],
            "elements_found": snap["element_count"],
            "dom_after_action": verify["value"],
            "screenshot_bytes": shot["bytes"],
        }
    finally:
        if pid:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.4)
        if shot_path.exists():
            shot_path.unlink(missing_ok=True)
        shutil.rmtree(profile_dir, ignore_errors=True)


async def test_mcp_stdio_handshake() -> dict:
    """Spawn server.py over stdio and verify MCP initialize + tools/list."""
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    server_py = str(Path(__file__).resolve().parent / "server.py")
    params = StdioServerParameters(command=sys.executable, args=[server_py])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools_res = await session.list_tools()
            names = [t.name for t in tools_res.tools]
            assert len(names) == 12, f"Expected 12 tools, got {len(names)}: {names}"
            assert "fg_window_input" in names
            return {"ok": True, "tool_count": len(names), "tools": names}


async def main() -> None:
    report = {
        "uia": test_uia_background(),
        "cdp": await test_cdp_background(),
        "mcp_stdio": await test_mcp_stdio_handshake(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
