#!/usr/bin/env python3
"""Local YouTube probe for the prototype servoshell: channel-first, then real clicks.

Usage: python3 -u tools/mse-smoke/yt_local_probe.py <servoshell.exe>
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

WD_PORT = 7123
WD = f"http://127.0.0.1:{WD_PORT}"


def out(*args):
    print(f"[{time.strftime('%H:%M:%S')}]", *args, flush=True)


def wd(method, path, data=None, timeout=20):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(WD + path, data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read().decode()[:800]}
    except Exception as e:
        return {"transport_error": str(e)}


def watchdog(secs):
    time.sleep(secs)
    out("WATCHDOG TIMEOUT")
    os._exit(124)


INFO_JS = """
    const v = document.querySelector('video');
    const text = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim();
    const ranges = (t) => { const out = []; if (!t) return out; for (let i = 0; i < t.length; i++) out.push([t.start(i), t.end(i)]); return out; };
    return {
      title: document.title, href: location.href,
      textSnippet: text.slice(0, 240),
      hasErrorText: /error|no puedes reproducir|not supported/i.test(text),
      video: v ? { readyState: v.readyState, networkState: v.networkState,
                   src: (v.currentSrc || v.src || '').slice(0, 110),
                   error: v.error ? { code: v.error.code, message: v.error.message } : null,
                   paused: v.paused, currentTime: v.currentTime, duration: v.duration,
                   videoWidth: v.videoWidth, videoHeight: v.videoHeight,
                   buffered: ranges(v.buffered), readyStateText: v.readyState } : null,
      mseTrace: window.__mseTrace || null,
      playTraces: window.__playTraces || null
    };
"""


def js(sid, script, timeout=20):
    r = wd("POST", f"/session/{sid}/execute/sync", {"script": script, "args": []}, timeout=timeout)
    if "http_error" in r or "transport_error" in r:
        out("js error:", json.dumps(r)[:250])
        return None
    return r.get("value", r)


def click_selector(sid, selector):
    el = wd("POST", f"/session/{sid}/element", {"using": "css selector", "value": selector}, timeout=15)
    v = el.get("value")
    eid = v.get("element-6066-11e4-a52e-4f735466cecf") if isinstance(v, dict) else None
    out(f"find {selector}:", ("found " + eid[:8]) if eid else json.dumps(el)[:200])
    if not eid:
        return False
    r = wd("POST", f"/session/{sid}/element/{eid}/click", {}, timeout=15)
    out(f"click {selector}:", json.dumps(r)[:200])
    return "value" in r and "http_error" not in r and "transport_error" not in r


def main():
    if len(sys.argv) < 2:
        print("usage: yt_local_probe.py <servoshell>")
        return 2
    exe = os.path.abspath(sys.argv[1])
    here = os.path.dirname(os.path.abspath(__file__))
    userscripts = os.path.join(here, "userscripts")
    tag = sys.argv[2] if len(sys.argv) > 2 else "last"
    log_path = rf"D:\servo-mse\docs\recon\yt-local-probe-servoshell-{tag}.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    cfg = tempfile.mkdtemp(prefix="servo-yt-probe-")
    threading.Thread(target=watchdog, args=(240,), daemon=True).start()
    proc = subprocess.Popen(
        [exe, "-z", f"--webdriver={WD_PORT}", "--enable-experimental-web-platform-features",
         "--temporary-storage", f"--config-dir={cfg}", f"--userscripts={userscripts}",
         "https://www.youtube.com/@jawed/videos"],
        cwd=os.path.dirname(exe), stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    sid = None
    try:
        up = False
        for _ in range(60):
            if wd("GET", "/status", timeout=3).get("value", {}).get("ready"):
                up = True
                break
            time.sleep(0.5)
        out("webdriver up:", up)
        if not up:
            return 1
        s = wd("POST", "/session", {"capabilities": {"alwaysMatch": {"browserName": "servo"}}})
        sid = s.get("value", {}).get("sessionId")
        out("session:", sid)
        time.sleep(8)
        out("--- channel page ---")
        out(json.dumps(js(sid, INFO_JS), indent=1, ensure_ascii=False)[:1500])
        clicked = js(sid, """const a = document.querySelector('a[href*="/watch?v="]'); if (a) { const h = a.href; a.click(); return h; } return null;""")
        out("clicked video link:", clicked)
        time.sleep(10)
        out("--- watch page before any click ---")
        state = js(sid, INFO_JS)
        out(json.dumps(state, indent=1, ensure_ascii=False))
        video = state.get("video") if isinstance(state, dict) else None
        playing = isinstance(video, dict) and video.get("paused") is False and (video.get("currentTime") or 0) > 0
        if playing:
            time.sleep(6)
            out("--- after 6s of playback (no click) ---")
            out(json.dumps(js(sid, INFO_JS), indent=1, ensure_ascii=False))
        else:
            for sel in ["button.ytp-play-button", ".ytp-large-play-button"]:
                if click_selector(sid, sel):
                    time.sleep(8)
                    out(f"--- after clicking {sel} (8s) ---")
                    out(json.dumps(js(sid, INFO_JS), indent=1, ensure_ascii=False))
                    break
    finally:
        if sid:
            wd("DELETE", f"/session/{sid}", timeout=5)
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        except Exception as e:
            out("kill error:", e)
        log.close()
        shutil.rmtree(cfg, ignore_errors=True)
        try:
            lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
            out("=== servoshell log tail ===")
            for l in lines[-25:]:
                out(l[:240])
        except Exception as e:
            out("log read error:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
