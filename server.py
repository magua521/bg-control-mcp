"""bg-control-mcp: Lightweight silent background Windows UIA + Chrome/Edge CDP MCP server."""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

import bg_cdp
import bg_uia


mcp = MCPServer(
    name="bg-control",
    instructions=(
        "Token-efficient silent background automation for Windows desktop apps (UIA + PrintWindow, "
        "never steals foreground focus) and Chrome/Edge web pages (CDP over isolated profile, "
        "works on background/inactive/minimized tabs without stealing mouse or focus). "
        "Prefer text/DOM tools over screenshots unless visual inspection is specifically needed."
    ),
)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _format_uia_compact(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return _dump(res)
    w = res.get("window", {})
    lines = [
        f'WIN hwnd={w.get("hwnd")} proc={w.get("process")} title={w.get("title", "")!r} '
        f'count={res.get("count", 0)} trunc={res.get("truncated", False)} fg_changed={res.get("foreground_changed", False)}'
    ]
    for c in res.get("controls", []):
        rid = ",".join(str(x) for x in c.get("runtime_id", []))
        parts = [f"[{rid}]", c.get("control_type", "")]
        if c.get("name"):
            parts.append(json.dumps(c["name"], ensure_ascii=False))
        if c.get("automation_id"):
            parts.append(f'id={c["automation_id"]}')
        if c.get("patterns"):
            parts.append("(" + ",".join(c["patterns"]) + ")")
        if "value" in c and c["value"] != "":
            parts.append(f'val={json.dumps(c["value"], ensure_ascii=False)}')
        if "toggle_state" in c:
            parts.append(f'tog={c["toggle_state"]}')
        if "is_selected" in c:
            parts.append(f'sel={int(bool(c["is_selected"]))}')
        if "expand_state" in c:
            parts.append(f'exp={c["expand_state"]}')
        if not c.get("enabled", True):
            parts.append("disabled")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def _format_cdp_compact(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return _dump(res)
    scope = "viewport" if res.get("viewport_only", True) else "fullpage"
    lines = [
        f'TAB id={res.get("target_id")} title={res.get("title", "")!r} url={res.get("url", "")} '
        f'items={res.get("element_count", 0)} ({scope})'
    ]
    if res.get("frames"):
        finfo = " ".join(f'f{f["frame"]}({f["elements"]})={f["url"][:50]}' for f in res["frames"])
        lines.append(f"FRAMES: {finfo}")
    for e in res.get("elements", []):
        tag = e.get("tag", "")
        if e.get("role"):
            tag = f"{tag}[{e['role']}]"
        if e.get("type"):
            tag = f"{tag}:{e['type']}"
        parts = [e.get("ref", ""), tag]
        if e.get("text"):
            parts.append(json.dumps(e["text"], ensure_ascii=False))
        if "value" in e and e["value"] != "":
            parts.append(f'val={json.dumps(e["value"], ensure_ascii=False)}')
        if e.get("placeholder") and e.get("placeholder") != e.get("text"):
            parts.append(f'ph={json.dumps(e["placeholder"], ensure_ascii=False)}')
        if e.get("href"):
            parts.append(f'href={e["href"]}')
        if e.get("disabled"):
            parts.append("disabled")
        if e.get("pressed"):
            parts.append(f'pressed={e["pressed"]}')
        if e.get("selected"):
            parts.append(f'selected={e["selected"]}')
        lines.append(" ".join(parts))
    txt = (res.get("text_preview") or "").strip()
    if txt:
        lines.append("--- TEXT ---")
        lines.append(txt)
    return "\n".join(lines)


# =============================================================================
# 1. Windows Silent Background UIA Tools
# =============================================================================


@mcp.tool()
def bg_list_windows(
    include_minimized: bool = False,
    process_filter: str | None = None,
    title_filter: str | None = None,
) -> str:
    """List top-level Windows windows with hwnd, pid, process, title, rect, and foreground/minimized state."""
    wins = bg_uia.list_windows(include_minimized, process_filter, title_filter)
    lines = [f"WINDOWS count={len(wins)}"]
    for w in wins:
        flags = []
        if w.get("is_foreground"):
            flags.append("FG")
        if w.get("is_minimized"):
            flags.append("MIN")
        flag_str = f' [{",".join(flags)}]' if flags else ""
        lines.append(
            f'hwnd={w["hwnd"]} pid={w["pid"]} proc={w["process"]} '
            f'size={w["width"]}x{w["height"]}{flag_str} title={json.dumps(w["title"], ensure_ascii=False)}'
        )
    return "\n".join(lines)


@mcp.tool()
def bg_uia_inspect(
    hwnd: int,
    max_depth: int = 8,
    max_nodes: int = 80,
    filter_text: str | None = None,
    interactive_only: bool = True,
    include_offscreen: bool = False,
    compact: bool = True,
) -> str:
    """Inspect UI Automation controls of a background (non-minimized) window without focusing it."""
    res = bg_uia.inspect_window(
        hwnd=hwnd,
        max_depth=max_depth,
        max_nodes=max_nodes,
        filter_text=filter_text,
        interactive_only=interactive_only,
        include_offscreen=include_offscreen,
    )
    return _format_uia_compact(res) if compact else _dump(res)


@mcp.tool()
def bg_uia_action(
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
) -> str:
    """Execute a silent background UIA action without stealing focus.

    action: invoke | set_value | get_value | toggle | select | expand | collapse | scroll
    scroll_vertical / scroll_horizontal: large_dec | small_dec | none | small_inc | large_inc
    Target the control via runtime_id (from bg_uia_inspect) or name / automation_id / control_type.
    """
    return _dump(
        bg_uia.perform_action(
            hwnd=hwnd,
            action=action,
            runtime_id=runtime_id,
            name=name,
            automation_id=automation_id,
            control_type=control_type,
            index=index,
            value=value,
            scroll_vertical=scroll_vertical,
            scroll_horizontal=scroll_horizontal,
        )
    )


@mcp.tool()
def bg_window_screenshot(
    hwnd: int,
    save_path: str | None = None,
    max_edge: int = 1280,
) -> str:
    """Capture a screenshot of an occluded background window via PrintWindow without focusing it."""
    return _dump(bg_uia.capture_window_background(hwnd=hwnd, save_path=save_path, max_edge=max_edge))


@mcp.tool()
def fg_window_input(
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
) -> str:
    """Fast one-shot targeted foreground input on a single window (replaces slow full-desktop windows-mcp for typing/keys).

    Focuses hwnd -> optionally clicks [x, y] -> pastes Unicode text (preserving clipboard) -> sends keys (e.g. ['ctrl+s']) -> optional Enter -> restores cursor/previous window.
    """
    return _dump(
        bg_uia.foreground_input(
            hwnd=hwnd,
            click_xy=click_xy,
            right_click=right_click,
            double_click=double_click,
            text=text,
            select_all_first=select_all_first,
            keys=keys,
            press_enter=press_enter,
            bring_to_front=bring_to_front,
            restore_cursor=restore_cursor,
            restore_previous_window=restore_previous_window,
            preserve_clipboard=preserve_clipboard,
        )
    )


# =============================================================================
# 2. Chrome / Edge Silent Background CDP Tools
# =============================================================================


@mcp.tool()
def cdp_launch_or_connect(
    browser: str = "chrome",
    port: int = 9222,
    headless: bool = False,
    profile_name: str = "default",
    proxy: str | None = "auto",
    start_url: str = "about:blank",
    exe_path: str | None = None,
) -> str:
    """Connect to an existing CDP port or silently launch Chrome/Edge or an Electron app in the background.

    browser: 'chrome' or 'edge' (ignored if exe_path is set).
    exe_path: optional absolute path to an Electron app such as 'C:\\Path\\To\\YourElectronApp.exe'.
    proxy: 'auto' (uses BG_CONTROL_PROXY or probes local proxy ports 10808/7890/7897), 'none' for direct, or explicit 'http://host:port'.
    profile_name: persistent isolated user-data-dir name under <project_dir>/profiles/ (or BG_CONTROL_PROFILES_DIR).
    """
    return _dump(
        bg_cdp.launch_or_connect(
            browser=browser,
            port=port,
            headless=headless,
            profile_name=profile_name,
            proxy=proxy,
            start_url=start_url,
            exe_path=exe_path,
        )
    )


@mcp.tool()
async def cdp_list_tabs(port: int = 9222, probe_alive: bool = False) -> str:
    """List all page tabs (including inactive/background tabs) on the CDP browser."""
    res = await bg_cdp.list_tabs(port=port, probe_alive=probe_alive)
    if not res.get("ok"):
        return _dump(res)
    lines = [f'TABS port={port} count={res.get("count", 0)}']
    for t in res.get("tabs", []):
        alive = f' alive={t["alive"]}' if "alive" in t else ""
        lines.append(f'{t["target_id"]}{alive} {json.dumps(t["title"], ensure_ascii=False)} {t["url"]}')
    return "\n".join(lines)


@mcp.tool()
async def cdp_open_tab(
    url: str = "about:blank",
    port: int = 9222,
    background: bool = True,
    wait_ms: int = 1200,
) -> str:
    """Open a new tab silently in the background without activating it or stealing focus."""
    return _dump(await bg_cdp.open_tab(url=url, port=port, background=background, wait_ms=wait_ms))


@mcp.tool()
def cdp_close_tab(target_id: str, port: int = 9222) -> str:
    """Close a tab by target_id."""
    return _dump(bg_cdp.close_tab(target_id=target_id, port=port))


@mcp.tool()
async def cdp_snapshot(
    target_id: str,
    port: int = 9222,
    interactive_only: bool = True,
    viewport_only: bool = True,
    filter_text: str | None = None,
    max_items: int = 100,
    text_chars: int = 800,
    include_frames: bool = True,
    compact: bool = True,
) -> str:
    """Read clickable element refs (e1, f2_e1, ...) across main page, nested/sandboxed iframes, and Shadow DOM.

    Defaults to viewport_only=True, include_frames=True, and compact=True to keep output minimal and token-efficient.
    """
    res = await bg_cdp.snapshot_tab(
        target_id=target_id,
        port=port,
        interactive_only=interactive_only,
        viewport_only=viewport_only,
        filter_text=filter_text,
        max_items=max_items,
        text_chars=text_chars,
        include_frames=include_frames,
    )
    return _format_cdp_compact(res) if compact else _dump(res)


@mcp.tool()
async def cdp_action(
    target_id: str,
    action: str,
    ref: str | None = None,
    selector: str | None = None,
    text: str | None = None,
    submit: bool = False,
    key: str | None = None,
    url: str | None = None,
    js: str | None = None,
    x: float | None = None,
    y: float | None = None,
    delta_y: int = 500,
    use_mouse_event: bool = True,
    frame_index: int | None = None,
    port: int = 9222,
) -> str:
    """Perform a silent background action on a Chrome/Edge tab (including nested/sandboxed iframes).

    action: click | fill | press | scroll | navigate | eval_js
    For ref from nested frame (e.g. 'f2_e5'), frame routing is automatic.
    For action='fill', pass submit=True to press Enter in the same call and save a round-trip.
    """
    return _dump(
        await bg_cdp.act_tab(
            target_id=target_id,
            action=action,
            ref=ref,
            selector=selector,
            text=text,
            submit=submit,
            key=key,
            url=url,
            js=js,
            x=x,
            y=y,
            delta_y=delta_y,
            use_mouse_event=use_mouse_event,
            frame_index=frame_index,
            port=port,
        )
    )


@mcp.tool()
async def cdp_screenshot(
    target_id: str,
    port: int = 9222,
    save_path: str | None = None,
    full_page: bool = False,
) -> str:
    """Capture a screenshot of a background/occluded/minimized Chrome tab via CDP."""
    return _dump(await bg_cdp.screenshot_tab(target_id=target_id, port=port, save_path=save_path, full_page=full_page))


if __name__ == "__main__":
    mcp.run(transport="stdio")
