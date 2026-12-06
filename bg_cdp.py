r"""Background silent Chrome / Edge controller over Chrome DevTools Protocol (CDP).

Key guarantees:
- All local 127.0.0.1 HTTP & WebSocket calls explicitly bypass system/env proxies.
- Launches isolated profile under <project_dir>/profiles/ (or BG_CONTROL_PROFILES_DIR) without touching
  the user's daily browser, using SW_SHOWMINNOACTIVE (or headless) so focus is never stolen.
- Operates on occluded, minimized, or inactive background tabs via CDP without activating them.
- Penetrates nested same-origin, sandboxed (blob:/srcdoc), and Shadow DOM frames via CDP
  Page.getFrameTree + Runtime execution contexts + DOM.getFrameOwner.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import websockets


_BASE_DIR = Path(__file__).resolve().parent
_PROFILES_DIR = Path(os.environ.get("BG_CONTROL_PROFILES_DIR") or (_BASE_DIR / "profiles"))
_SHOTS_DIR = Path(os.environ.get("BG_CONTROL_SCREENSHOTS_DIR") or (_BASE_DIR / "screenshots"))

# Direct opener that ALWAYS bypasses HTTP_PROXY / HTTPS_PROXY / system proxy for localhost CDP.
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Cache of (port, target_id) -> {frame_index: {"kind": "frame"|"oopif", "id": str}}
_FRAME_CACHE: dict[tuple[int, str], dict[int, dict[str, str]]] = {}

_REF_RE = re.compile(r"^(?:f(\d+)_)?(e\d+)$")

_BROWSER_PATHS: dict[str, list[str]] = {
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ],
}

_KEY_DEFS: dict[str, tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"),
    "Tab": ("Tab", 9, "\t"),
    "Escape": ("Escape", 27, ""),
    "Backspace": ("Backspace", 8, ""),
    "Delete": ("Delete", 46, ""),
    "ArrowUp": ("ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", 39, ""),
    "Space": ("Space", 32, " "),
    "PageDown": ("PageDown", 34, ""),
    "PageUp": ("PageUp", 33, ""),
    "Home": ("Home", 36, ""),
    "End": ("End", 35, ""),
}


def _find_browser_exe(browser: str) -> str | None:
    key = browser.strip().lower()
    if key not in _BROWSER_PATHS:
        return None
    for candidate in _BROWSER_PATHS[key]:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def _is_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_json(port: int, path: str, method: str = "GET", timeout: float = 5.0) -> Any:
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method)
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


class _CdpSession:
    """Thin CDP JSON-RPC session over one WebSocket with flattened OOPIF & event capture."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self._next_id = 1
        self.contexts_by_frame: dict[str, int] = {}
        self.oopif_by_target: dict[str, dict[str, str]] = {}

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 20.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        msg_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        await self.ws.send(json.dumps(payload))
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP call '{method}' timed out after {timeout}s.")
            raw = await asyncio.wait_for(self.ws.recv(), timeout=rem)
            msg = json.loads(raw)
            if "method" in msg:
                self._on_event(msg)
                continue
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error in {method}: {msg['error']}")
                return msg.get("result", {})

    def _on_event(self, msg: dict[str, Any]) -> None:
        m = msg.get("method")
        if m == "Runtime.executionContextCreated" and not msg.get("sessionId"):
            ctx = msg.get("params", {}).get("context", {})
            aux = ctx.get("auxData", {}) or {}
            fid = aux.get("frameId")
            cid = ctx.get("id")
            if fid and cid is not None:
                if aux.get("isDefault") or fid not in self.contexts_by_frame:
                    self.contexts_by_frame[str(fid)] = int(cid)
        elif m == "Target.attachedToTarget":
            p = msg.get("params", {})
            ti = p.get("targetInfo", {}) or {}
            sid = p.get("sessionId")
            tid = ti.get("targetId")
            if sid and tid and ti.get("type") == "iframe":
                self.oopif_by_target[str(tid)] = {
                    "target_id": str(tid),
                    "session_id": str(sid),
                    "url": str(ti.get("url", "")),
                    "title": str(ti.get("title", "")),
                }

    async def eval_js(
        self,
        expression: str,
        context_id: int | None = None,
        session_id: str | None = None,
        timeout: float = 20.0,
    ) -> Any:
        params: dict[str, Any] = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        }
        if context_id is not None:
            params["contextId"] = context_id
        res = await self.call("Runtime.evaluate", params, timeout=timeout, session_id=session_id)
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            text = exc.get("exception", {}).get("description") or exc.get("text") or str(exc)
            raise RuntimeError(f"JS exception: {text}")
        return res.get("result", {}).get("value")

    async def collect_frames(self) -> list[dict[str, Any]]:
        """Collect in-process frames via Page.getFrameTree AND out-of-process iframes (OOPIF) via Target.setAutoAttach."""
        await self.call("Page.enable", timeout=10.0)
        await self.call("Runtime.enable", timeout=10.0)
        try:
            await self.call(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
                timeout=10.0,
            )
        except Exception:
            pass
        tree_res = await self.call("Page.getFrameTree", timeout=10.0)

        frames: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _walk(node: dict[str, Any], parent_id: str | None) -> None:
            f = node.get("frame", {})
            fid = str(f.get("id", ""))
            if fid and fid not in seen_ids:
                seen_ids.add(fid)
                frames.append(
                    {
                        "kind": "frame",
                        "frame_id": fid,
                        "parent_id": parent_id,
                        "url": str(f.get("url", "")),
                        "name": str(f.get("name", "")),
                        "session_id": None,
                    }
                )
            for child in node.get("childFrames", []) or []:
                _walk(child, fid)

        _walk(tree_res.get("frameTree", {}), None)

        # Also attach recursively to nested OOPIFs (e.g., sandboxed blob: iframe inside an iframe)
        checked_sessions: set[str] = set()
        for _ in range(3):
            new_sids = [
                info["session_id"]
                for info in list(self.oopif_by_target.values())
                if info["session_id"] not in checked_sessions
            ]
            if not new_sids:
                break
            for sid in new_sids:
                checked_sessions.add(sid)
                try:
                    await self.call(
                        "Target.setAutoAttach",
                        {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
                        timeout=5.0,
                        session_id=sid,
                    )
                except Exception:
                    pass

        for tid, info in self.oopif_by_target.items():
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            frames.append(
                {
                    "kind": "oopif",
                    "frame_id": tid,
                    "parent_id": None,
                    "url": info.get("url", ""),
                    "name": info.get("title", ""),
                    "session_id": info["session_id"],
                }
            )
        return frames

    async def get_context_id(self, frame_id: str) -> int | None:
        if frame_id in self.contexts_by_frame:
            return self.contexts_by_frame[frame_id]
        try:
            res = await self.call(
                "Page.createIsolatedWorld",
                {"frameId": frame_id, "worldName": "bg_control", "grantUniveralAccess": True},
                timeout=8.0,
            )
            cid = res.get("executionContextId")
            if cid is not None:
                self.contexts_by_frame[frame_id] = int(cid)
                return int(cid)
        except Exception:
            pass
        return None

    async def frame_viewport_offset(self, frame_id: str, frames_by_id: dict[str, dict[str, Any]]) -> tuple[float, float] | None:
        """Compute cumulative (x, y) viewport offset of a nested frame relative to top-level viewport."""
        try:
            await self.call("DOM.enable", timeout=5.0)
        except Exception:
            return None
        ox, oy = 0.0, 0.0
        cur_id: str | None = frame_id
        guard = 0
        while cur_id and guard < 10:
            guard += 1
            meta = frames_by_id.get(cur_id)
            if not meta or not meta.get("parent_id"):
                break
            try:
                owner = await self.call("DOM.getFrameOwner", {"frameId": cur_id}, timeout=5.0)
                bid = owner.get("backendNodeId")
                if not bid:
                    return None
                box = await self.call("DOM.getBoxModel", {"backendNodeId": bid}, timeout=5.0)
                content = box.get("model", {}).get("content")
                if not content or len(content) < 2:
                    return None
                ox += float(content[0])
                oy += float(content[1])
            except Exception:
                return None
            cur_id = meta.get("parent_id")
        return (ox, oy)


def _resolve_target_ws_url(port: int, target_id: str) -> tuple[str, dict[str, Any]]:
    targets = _http_json(port, "/json/list")
    for t in targets:
        if t.get("id") == target_id:
            ws_url = t.get("webSocketDebuggerUrl")
            if not ws_url:
                raise RuntimeError(f"Target {target_id} has no webSocketDebuggerUrl (maybe already attached or closed).")
            return ws_url, t
    raise RuntimeError(f"Tab target_id={target_id!r} not found on port {port}.")


def launch_or_connect(
    browser: str = "chrome",
    port: int = 9222,
    headless: bool = False,
    profile_name: str = "default",
    proxy: str | None = "auto",
    start_url: str = "about:blank",
    exe_path: str | None = None,
) -> dict[str, Any]:
    """Connect to an existing CDP port or launch Chrome/Edge/custom Electron app (e.g. TRAE) in the background."""
    try:
        ver = _http_json(port, "/json/version", timeout=1.5)
        if ver:
            return {
                "ok": True,
                "status": "connected_existing",
                "port": port,
                "browser_version": ver.get("Browser", ""),
                "ws_url": ver.get("webSocketDebuggerUrl", ""),
            }
    except Exception:
        pass

    custom_electron = bool(exe_path)
    if exe_path:
        exe = exe_path if os.path.isfile(exe_path) else None
    else:
        exe = _find_browser_exe(browser)
    if not exe:
        return {"ok": False, "error": f"Executable not found (browser={browser!r}, exe_path={exe_path!r})."}

    if custom_electron:
        args = [exe, f"--remote-debugging-port={port}"]
        profile_dir_str = "(app-default)"
        resolved_proxy = None
    else:
        safe_profile = "".join(c for c in profile_name if c.isalnum() or c in "-_") or "default"
        profile_dir = _PROFILES_DIR / f"{browser.lower()}-{safe_profile}"
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_dir_str = str(profile_dir)

        resolved_proxy = None
        if proxy == "auto":
            env_proxy = os.environ.get("BG_CONTROL_PROXY", "").strip()
            if env_proxy:
                resolved_proxy = env_proxy
            else:
                for p_port in (10808, 7890, 7897):
                    if _is_port_open(p_port):
                        resolved_proxy = f"http://127.0.0.1:{p_port}"
                        break
        elif proxy and proxy.lower() not in {"none", "direct", "off"}:
            resolved_proxy = proxy

        args = [
            exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--window-size=1280,840",
        ]
        if headless:
            args.append("--headless=new")
        if resolved_proxy:
            args.append(f"--proxy-server={resolved_proxy}")
        args.append(start_url or "about:blank")

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    # SW_SHOWMINNOACTIVE = 7: start minimized in background WITHOUT stealing foreground focus.
    si.wShowWindow = 7

    creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        args,
        startupinfo=si,
        creationflags=creationflags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )

    deadline = time.monotonic() + 18.0
    last_err = ""
    while time.monotonic() < deadline:
        try:
            ver = _http_json(port, "/json/version", timeout=1.0)
            if ver:
                return {
                    "ok": True,
                    "status": "launched_background",
                    "pid": proc.pid,
                    "browser": os.path.basename(exe) if custom_electron else browser.lower(),
                    "headless": headless if not custom_electron else False,
                    "port": port,
                    "profile_dir": profile_dir_str,
                    "proxy": resolved_proxy or ("app-default" if custom_electron else "direct"),
                    "browser_version": ver.get("Browser", ""),
                }
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.35)

    return {
        "ok": False,
        "error": f"App launched (pid={proc.pid}) but CDP port {port} did not become ready within 18s: {last_err}",
    }


async def _probe_ws_alive(ws_url: str, timeout: float = 3.0) -> bool:
    try:
        async with websockets.connect(ws_url, proxy=None, open_timeout=timeout, max_size=2**23) as ws:
            sess = _CdpSession(ws)
            return (await sess.eval_js("1+1", timeout=timeout)) == 2
    except Exception:
        return False


async def list_tabs(port: int = 9222, probe_alive: bool = False) -> dict[str, Any]:
    """List open page tabs on the CDP browser (including background/inactive tabs)."""
    try:
        targets = _http_json(port, "/json/list", timeout=5.0)
    except Exception as exc:
        return {"ok": False, "error": f"Cannot reach CDP on 127.0.0.1:{port}: {exc}"}

    pages = [t for t in targets if t.get("type") == "page"]
    tabs: list[dict[str, Any]] = []
    for p in pages:
        item: dict[str, Any] = {
            "target_id": p.get("id", ""),
            "title": p.get("title", ""),
            "url": p.get("url", ""),
        }
        if probe_alive:
            ws_url = p.get("webSocketDebuggerUrl", "")
            item["alive"] = await _probe_ws_alive(ws_url) if ws_url else False
        tabs.append(item)
    return {"ok": True, "port": port, "count": len(tabs), "tabs": tabs}


async def open_tab(
    url: str = "about:blank",
    port: int = 9222,
    background: bool = True,
    wait_ms: int = 1200,
) -> dict[str, Any]:
    """Open a new tab silently in the background via Browser Target.createTarget."""
    try:
        ver = _http_json(port, "/json/version", timeout=5.0)
        browser_ws = ver.get("webSocketDebuggerUrl")
        if not browser_ws:
            return {"ok": False, "error": "Browser webSocketDebuggerUrl missing."}
        async with websockets.connect(browser_ws, proxy=None, open_timeout=5.0, max_size=2**23) as ws:
            sess = _CdpSession(ws)
            res = await sess.call(
                "Target.createTarget",
                {"url": url, "background": background},
                timeout=10.0,
            )
        target_id = res.get("targetId", "")
        if wait_ms > 0:
            await asyncio.sleep(min(wait_ms, 10000) / 1000.0)
        title, cur_url = "", url
        try:
            for t in _http_json(port, "/json/list", timeout=3.0):
                if t.get("id") == target_id:
                    title = t.get("title", "")
                    cur_url = t.get("url", url)
                    break
        except Exception:
            pass
        return {
            "ok": True,
            "target_id": target_id,
            "title": title,
            "url": cur_url,
            "background": background,
        }
    except Exception as exc:
        return {"ok": False, "error": f"open_tab failed: {exc}"}


def close_tab(target_id: str, port: int = 9222) -> dict[str, Any]:
    """Close a tab by target_id without disturbing other tabs or foreground focus."""
    try:
        url = f"http://127.0.0.1:{port}/json/close/{urllib.parse.quote(target_id, safe='')}"
        req = urllib.request.Request(url, method="GET")
        with _DIRECT_OPENER.open(req, timeout=5.0) as resp:
            text = resp.read().decode("utf-8", errors="replace").strip()
        _FRAME_CACHE.pop((port, target_id), None)
        return {"ok": True, "target_id": target_id, "response": text}
    except Exception as exc:
        return {"ok": False, "error": f"close_tab failed: {exc}"}


_FRAME_SNAPSHOT_JS = r"""
(() => {
  const MAX_ITEMS = __MAX_ITEMS__;
  const TEXT_CHARS = __TEXT_CHARS__;
  const INTERACTIVE_ONLY = __INTERACTIVE_ONLY__;
  const VIEWPORT_ONLY = __VIEWPORT_ONLY__;
  const FILTER_TEXT = __FILTER_TEXT__;
  const REF_PREFIX = __REF_PREFIX__;

  const interactiveSel = [
    'a[href]', 'button', 'input', 'textarea', 'select', 'summary',
    '[role="button"]', '[role="link"]', '[role="tab"]', '[role="menuitem"]',
    '[role="checkbox"]', '[role="radio"]', '[role="switch"]', '[role="combobox"]',
    '[role="textbox"]', '[role="spinbutton"]', '[onclick]', '[contenteditable="true"]'
  ].join(',');

  // Traverse Document + open ShadowRoots recursively
  const collectRoots = (root) => {
    const roots = [root];
    const stack = [root];
    while (stack.length) {
      const cur = stack.pop();
      const all = cur.querySelectorAll ? cur.querySelectorAll('*') : [];
      for (const el of all) {
        if (el.shadowRoot) {
          roots.push(el.shadowRoot);
          stack.push(el.shadowRoot);
        }
      }
    }
    return roots;
  };

  const roots = collectRoots(document);
  for (const r of roots) {
    r.querySelectorAll('[data-bg-ref]').forEach(el => el.removeAttribute('data-bg-ref'));
  }

  const isVisible = (el) => {
    try {
      const style = window.getComputedStyle(el);
      if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
      const rc = el.getBoundingClientRect();
      if (rc.width <= 1 || rc.height <= 1) return false;
      if (VIEWPORT_ONLY) {
        const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
        const vh = window.innerHeight || document.documentElement.clientHeight || 840;
        if (rc.bottom < 0 || rc.top > vh || rc.right < 0 || rc.left > vw) return false;
      }
      return true;
    } catch (_) {
      return false;
    }
  };

  const items = [];
  let counter = 0;
  const sel = INTERACTIVE_ONLY ? interactiveSel : (interactiveSel + ',h1,h2,h3,label');

  for (const r of roots) {
    const nodes = r.querySelectorAll(sel);
    for (const el of nodes) {
      if (items.length >= MAX_ITEMS) break;
      if (!isVisible(el)) continue;
      const rc = el.getBoundingClientRect();
      const tag = (el.tagName || '').toLowerCase();
      const role = el.getAttribute('role') || '';
      const type = el.getAttribute('type') || '';
      const rawText = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || el.value || '').replace(/\s+/g, ' ').trim();
      if (FILTER_TEXT) {
        const hay = (rawText + ' ' + tag + ' ' + role + ' ' + (el.id || '') + ' ' + (el.placeholder || '')).toLowerCase();
        if (!hay.includes(FILTER_TEXT)) continue;
      }
      counter += 1;
      const localRef = 'e' + counter;
      const fullRef = REF_PREFIX ? (REF_PREFIX + localRef) : localRef;
      el.setAttribute('data-bg-ref', localRef);
      const item = {
        ref: fullRef,
        tag,
        text: rawText.slice(0, 100),
        rect: [Math.round(rc.left), Math.round(rc.top), Math.round(rc.width), Math.round(rc.height)],
      };
      if (role) item.role = role;
      if (type) item.type = type;
      if (el.id) item.id = el.id.slice(0, 60);
      if (tag === 'a' && el.href) item.href = String(el.href).slice(0, 140);
      if (tag === 'input' || tag === 'textarea' || tag === 'select') {
        item.value = (type === 'password') ? '<password>' : String(el.value || '').slice(0, 100);
        if (el.placeholder) item.placeholder = el.placeholder.slice(0, 60);
      }
      if (el.disabled) item.disabled = true;
      const ariaPressed = el.getAttribute('aria-pressed');
      if (ariaPressed === 'true' || ariaPressed === 'false') item.pressed = ariaPressed;
      const ariaSelected = el.getAttribute('aria-selected');
      if (ariaSelected === 'true' || ariaSelected === 'false') item.selected = ariaSelected;
      items.push(item);
    }
  }

  let bodyText = '';
  if (TEXT_CHARS > 0) {
    try {
      bodyText = (document.body ? document.body.innerText : '').replace(/\s+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim().slice(0, TEXT_CHARS);
    } catch (_) {}
  }

  return {
    title: document.title || '',
    url: location.href || '',
    readyState: document.readyState || '',
    element_count: items.length,
    elements: items,
    text_preview: bodyText,
  };
})()
"""


async def snapshot_tab(
    target_id: str,
    port: int = 9222,
    interactive_only: bool = True,
    viewport_only: bool = True,
    filter_text: str | None = None,
    max_items: int = 100,
    text_chars: int = 800,
    include_frames: bool = True,
) -> dict[str, Any]:
    """Extract clickable element refs across top-level + nested/sandboxed frames & Shadow DOM."""
    try:
        ws_url, meta = _resolve_target_ws_url(port, target_id)
        async with websockets.connect(ws_url, proxy=None, open_timeout=5.0, max_size=2**24) as ws:
            sess = _CdpSession(ws)
            alive = await sess.eval_js("1+1", timeout=4.0)
            if alive != 2:
                return {"ok": False, "error": "Tab renderer did not respond to alive probe (1+1)."}

            frames = await sess.collect_frames() if include_frames else []
            if not frames:
                frames = [{"frame_id": "", "parent_id": None, "url": meta.get("url", ""), "name": ""}]

            ft = (filter_text or "").strip().lower()
            frame_cache: dict[int, dict[str, str]] = {}
            frame_summaries: list[dict[str, Any]] = []
            all_elements: list[dict[str, Any]] = []
            text_parts: list[str] = []
            top_title = meta.get("title", "")
            top_url = meta.get("url", "")
            remaining_items = max(1, min(max_items, 400))
            per_frame_text = max(0, min(text_chars, 20000))

            for idx, f in enumerate(frames):
                fid = f["frame_id"]
                kind = f.get("kind", "frame")
                sid = f.get("session_id")
                if fid:
                    frame_cache[idx] = {"kind": kind, "id": fid}
                ctx_id: int | None = None
                if kind == "frame" and fid:
                    ctx_id = await sess.get_context_id(fid)
                    if ctx_id is None:
                        continue
                if remaining_items <= 0:
                    break
                prefix = "" if idx == 0 else f"f{idx}_"
                js = (
                    _FRAME_SNAPSHOT_JS
                    .replace("__MAX_ITEMS__", str(remaining_items))
                    .replace("__TEXT_CHARS__", str(per_frame_text if (idx == 0 or len(text_parts) < 3) else 0))
                    .replace("__INTERACTIVE_ONLY__", "true" if interactive_only else "false")
                    .replace("__VIEWPORT_ONLY__", "true" if viewport_only else "false")
                    .replace("__FILTER_TEXT__", json.dumps(ft))
                    .replace("__REF_PREFIX__", json.dumps(prefix))
                )
                try:
                    data = await sess.eval_js(js, context_id=ctx_id, session_id=sid, timeout=10.0)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                if idx == 0:
                    top_title = data.get("title") or top_title
                    top_url = data.get("url") or top_url
                elems = data.get("elements") or []
                for e in elems:
                    if idx > 0:
                        e["frame"] = idx
                    all_elements.append(e)
                remaining_items -= len(elems)

                txt = (data.get("text_preview") or "").strip()
                if txt:
                    if idx == 0:
                        text_parts.append(txt)
                    else:
                        text_parts.append(f"[f{idx}] {txt}")

                if idx > 0 and (elems or txt):
                    frame_summaries.append(
                        {
                            "frame": idx,
                            "url": (f.get("url") or data.get("url") or "")[:100],
                            "elements": len(elems),
                        }
                    )

            _FRAME_CACHE[(port, target_id)] = frame_cache
            merged_text = "\n".join(text_parts)[: max(0, min(text_chars, 20000))]
            return {
                "ok": True,
                "target_id": target_id,
                "title": top_title,
                "url": top_url,
                "viewport_only": viewport_only,
                "frames": frame_summaries,
                "element_count": len(all_elements),
                "elements": all_elements,
                "text_preview": merged_text,
            }
    except Exception as exc:
        return {"ok": False, "error": f"snapshot_tab failed: {exc}"}


def _parse_ref(ref: str | None, explicit_frame: int | None) -> tuple[int, str | None]:
    """Parse 'f2_e5' -> (2, 'e5'), 'e5' -> (explicit_frame or 0, 'e5')."""
    if not ref:
        return (explicit_frame or 0, None)
    m = _REF_RE.match(ref.strip())
    if not m:
        return (explicit_frame or 0, ref.strip())
    f_idx = int(m.group(1)) if m.group(1) is not None else (explicit_frame or 0)
    return (f_idx, m.group(2))


def _locate_in_doc_js(local_ref: str | None, selector: str | None) -> str:
    sel_expr = json.dumps(f'[data-bg-ref="{local_ref}"]') if local_ref else json.dumps(selector or "")
    return f"""
    const _findEl = () => {{
      const sel = {sel_expr};
      const stack = [document];
      while (stack.length) {{
        const root = stack.pop();
        let el = null;
        try {{ el = root.querySelector(sel); }} catch (_) {{}}
        if (el) return el;
        const all = root.querySelectorAll ? root.querySelectorAll('*') : [];
        for (const node of all) {{
          if (node.shadowRoot) stack.push(node.shadowRoot);
        }}
      }}
      return null;
    }};
    """


async def act_tab(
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
) -> dict[str, Any]:
    """Perform a silent background action on a Chrome/Edge tab (including nested/sandboxed frames)."""
    valid = {"click", "fill", "press", "scroll", "navigate", "eval_js"}
    if action not in valid:
        return {"ok": False, "error": f"Unsupported action '{action}'. Must be one of {sorted(valid)}."}

    target_frame_idx, local_ref = _parse_ref(ref, frame_index)

    try:
        ws_url, _ = _resolve_target_ws_url(port, target_id)
        async with websockets.connect(ws_url, proxy=None, open_timeout=5.0, max_size=2**24) as ws:
            sess = _CdpSession(ws)
            if (await sess.eval_js("1+1", timeout=4.0)) != 2:
                return {"ok": False, "error": "Tab renderer did not respond to alive probe."}

            ctx_id: int | None = None
            target_sid: str | None = None
            target_fid: str | None = None
            target_kind = "frame"
            frames_by_id: dict[str, dict[str, Any]] = {}
            if target_frame_idx > 0:
                frames = await sess.collect_frames()
                frames_by_id = {f["frame_id"]: f for f in frames}
                cached = _FRAME_CACHE.get((port, target_id), {})
                chosen: dict[str, Any] | None = None
                if target_frame_idx in cached and cached[target_frame_idx]["id"] in frames_by_id:
                    chosen = frames_by_id[cached[target_frame_idx]["id"]]
                elif target_frame_idx < len(frames):
                    chosen = frames[target_frame_idx]
                if not chosen:
                    return {
                        "ok": False,
                        "error": f"Frame index f{target_frame_idx} not found (only {len(frames)} frames). Re-run cdp_snapshot.",
                    }
                target_fid = chosen["frame_id"]
                target_kind = chosen.get("kind", "frame")
                target_sid = chosen.get("session_id")
                if target_kind == "frame" and target_fid:
                    ctx_id = await sess.get_context_id(target_fid)
                    if ctx_id is None:
                        return {"ok": False, "error": f"Could not acquire execution context for frame f{target_frame_idx}."}

            if action == "navigate":
                if not url:
                    return {"ok": False, "error": "url is required for navigate."}
                res = await sess.call("Page.navigate", {"url": url}, timeout=20.0)
                await asyncio.sleep(0.8)
                return {"ok": True, "action": "navigate", "url": url, "frameId": res.get("frameId", "")}

            if action == "eval_js":
                if not js:
                    return {"ok": False, "error": "js is required for eval_js."}
                val = await sess.eval_js(js, context_id=ctx_id, session_id=target_sid, timeout=30.0)
                return {"ok": True, "action": "eval_js", "frame": target_frame_idx, "value": val}

            if action == "scroll":
                val = await sess.eval_js(
                    f"(() => {{ window.scrollBy(0, {int(delta_y)}); return {{ scrollY: Math.round(window.scrollY), innerHeight: window.innerHeight, scrollHeight: document.documentElement.scrollHeight }}; }})()",
                    context_id=ctx_id,
                    session_id=target_sid,
                )
                return {"ok": True, "action": "scroll", "frame": target_frame_idx, "scroll": val}

            if action == "press":
                if not key:
                    return {"ok": False, "error": "key is required for press (e.g. 'Enter', 'Tab', 'Escape')."}
                k_code, vk, txt = _KEY_DEFS.get(key, (key, ord(key[0]) if len(key) == 1 else 0, key if len(key) == 1 else ""))
                await sess.call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "key": key, "code": k_code, "windowsVirtualKeyCode": vk, "text": txt},
                    session_id=target_sid,
                )
                await sess.call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": key, "code": k_code, "windowsVirtualKeyCode": vk},
                    session_id=target_sid,
                )
                return {"ok": True, "action": "press", "key": key}

            if action == "click":
                if x is not None and y is not None:
                    cx, cy = float(x), float(y)
                    for ev_type in ("mouseMoved", "mousePressed", "mouseReleased"):
                        params: dict[str, Any] = {"type": ev_type, "x": cx, "y": cy}
                        if ev_type != "mouseMoved":
                            params.update({"button": "left", "clickCount": 1})
                        await sess.call("Input.dispatchMouseEvent", params, session_id=target_sid)
                    return {"ok": True, "action": "click", "method": "cdp_xy", "point": [cx, cy]}

                if not local_ref and not selector:
                    return {"ok": False, "error": "click requires ref, selector, or (x, y)."}

                frame_offset: tuple[float, float] | None = (0.0, 0.0)
                if target_frame_idx > 0 and target_kind == "frame" and target_fid:
                    frame_offset = await sess.frame_viewport_offset(target_fid, frames_by_id)
                # For OOPIF, dispatching Input.dispatchMouseEvent directly on target_sid uses OOPIF-local coords (offset 0,0).
                can_use_mouse = bool(use_mouse_event and frame_offset is not None)
                prep_js = f"""
                (() => {{
                  {_locate_in_doc_js(local_ref, selector)}
                  const el = _findEl();
                  if (!el) return {{ found: false }};
                  try {{ el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }}); }} catch (_) {{}}
                  const rc = el.getBoundingClientRect();
                  const cx = rc.left + rc.width / 2;
                  const cy = rc.top + rc.height / 2;
                  const tag = (el.tagName || '').toLowerCase();
                  const label = (el.innerText || el.getAttribute('aria-label') || el.value || '').trim().slice(0, 80);
                  if ({'false' if can_use_mouse else 'true'} || rc.width < 1 || rc.height < 1) {{
                    el.click();
                    return {{ found: true, method: 'dom_click', tag, label, point: [Math.round(cx), Math.round(cy)] }};
                  }}
                  return {{ found: true, method: 'cdp_mouse', tag, label, point: [cx, cy] }};
                }})()
                """
                info = await sess.eval_js(prep_js, context_id=ctx_id, session_id=target_sid)
                if not info or not info.get("found"):
                    return {"ok": False, "error": f"Element not found (ref={ref!r}, selector={selector!r}, frame=f{target_frame_idx}). Run cdp_snapshot first."}
                if info.get("method") == "cdp_mouse" and frame_offset is not None:
                    cx = float(info["point"][0]) + frame_offset[0]
                    cy = float(info["point"][1]) + frame_offset[1]
                    for ev_type in ("mouseMoved", "mousePressed", "mouseReleased"):
                        params = {"type": ev_type, "x": cx, "y": cy}
                        if ev_type != "mouseMoved":
                            params.update({"button": "left", "clickCount": 1})
                        await sess.call("Input.dispatchMouseEvent", params, session_id=target_sid)
                    info["point"] = [round(cx, 1), round(cy, 1)]
                return {"ok": True, "action": "click", "frame": target_frame_idx, "kind": target_kind, **info}

            if action == "fill":
                if text is None:
                    return {"ok": False, "error": "text is required for fill."}
                if not local_ref and not selector:
                    return {"ok": False, "error": "fill requires ref or selector."}
                fill_js = f"""
                (() => {{
                  {_locate_in_doc_js(local_ref, selector)}
                  const el = _findEl();
                  if (!el) return {{ found: false }};
                  const val = {json.dumps(str(text))};
                  try {{ el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }}); }} catch (_) {{}}
                  el.focus({{ preventScroll: true }});
                  if (el.isContentEditable) {{
                    const rc = el.getBoundingClientRect();
                    return {{
                      found: true,
                      is_ce: true,
                      tag: (el.tagName || '').toLowerCase(),
                      point: [rc.left + rc.width / 2, rc.top + rc.height / 2],
                    }};
                  }}
                  const proto = el.tagName === 'TEXTAREA'
                    ? window.HTMLTextAreaElement.prototype
                    : (el.tagName === 'SELECT' ? window.HTMLSelectElement.prototype : window.HTMLInputElement.prototype);
                  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                  if (desc && desc.set) desc.set.call(el, val);
                  else el.value = val;
                  el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                  el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                  return {{
                    found: true,
                    is_ce: false,
                    tag: (el.tagName || '').toLowerCase(),
                    current_value: String(el.value || '').slice(0, 120),
                  }};
                }})()
                """
                info = await sess.eval_js(fill_js, context_id=ctx_id, session_id=target_sid)
                if not info or not info.get("found"):
                    return {"ok": False, "error": f"Input element not found (ref={ref!r}, selector={selector!r}, frame=f{target_frame_idx})."}
                if info.get("is_ce"):
                    # Rich-text contenteditable (e.g. TRAE / ProseMirror / Lexical): click + CDP Input.insertText
                    frame_offset_ce: tuple[float, float] = (0.0, 0.0)
                    if target_frame_idx > 0 and target_kind == "frame" and target_fid:
                        fo = await sess.frame_viewport_offset(target_fid, frames_by_id)
                        if fo is not None:
                            frame_offset_ce = fo
                    cx = float(info["point"][0]) + frame_offset_ce[0]
                    cy = float(info["point"][1]) + frame_offset_ce[1]
                    for ev_type in ("mouseMoved", "mousePressed", "mouseReleased"):
                        mp: dict[str, Any] = {"type": ev_type, "x": cx, "y": cy}
                        if ev_type != "mouseMoved":
                            mp.update({"button": "left", "clickCount": 1})
                        await sess.call("Input.dispatchMouseEvent", mp, session_id=target_sid)
                    await asyncio.sleep(0.05)
                    await sess.call("Input.insertText", {"text": str(text)}, session_id=target_sid)
                    info["current_value"] = str(text)[:120]
                    info["method"] = "cdp_insertText"
                if submit:
                    await asyncio.sleep(0.05)
                    await sess.call(
                        "Input.dispatchKeyEvent",
                        {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
                        session_id=target_sid,
                    )
                    await sess.call(
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                        session_id=target_sid,
                    )
                    info["submitted"] = True
                return {"ok": True, "action": "fill", "frame": target_frame_idx, "kind": target_kind, **info}

            return {"ok": False, "error": "Unhandled action."}
    except Exception as exc:
        return {"ok": False, "error": f"act_tab({action}) failed: {exc}"}


async def screenshot_tab(
    target_id: str,
    port: int = 9222,
    save_path: str | None = None,
    full_page: bool = False,
) -> dict[str, Any]:
    """Capture a background screenshot of a specific tab via CDP Page.captureScreenshot."""
    try:
        ws_url, meta = _resolve_target_ws_url(port, target_id)
        async with websockets.connect(ws_url, proxy=None, open_timeout=5.0, max_size=2**25) as ws:
            sess = _CdpSession(ws)
            params: dict[str, Any] = {"format": "png", "fromSurface": True}
            if full_page:
                params["captureBeyondViewport"] = True
            res = await sess.call("Page.captureScreenshot", params, timeout=20.0)
        b64 = res.get("data", "")
        if not b64:
            return {"ok": False, "error": "CDP returned empty screenshot data."}
        raw = base64.b64decode(b64)
        if save_path:
            out_path = Path(save_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            _SHOTS_DIR.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            out_path = _SHOTS_DIR / f"cdp_{target_id[:8]}_{ts}.png"
        out_path.write_bytes(raw)
        return {
            "ok": True,
            "path": str(out_path),
            "bytes": len(raw),
            "title": meta.get("title", ""),
            "url": meta.get("url", ""),
        }
    except Exception as exc:
        return {"ok": False, "error": f"screenshot_tab failed: {exc}"}
