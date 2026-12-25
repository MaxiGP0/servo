#!/usr/bin/env python3
"""MSE + YouTube smoke test for the prototype servoshell (run under xvfb-run in CI).

Usage: python3 tools/mse-smoke/run_smoke.py <path-to-servoshell> [--skip-youtube]
"""
import functools
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

WD_PORT = 7123
HTTP_PORT = 8765
WD = f"http://127.0.0.1:{WD_PORT}"


def wd_req(method, path, data=None, timeout=90):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(WD + path, data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read().decode()[:1000]}
    except Exception as e:
        return {"transport_error": str(e)}


def start_http_server(directory):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=directory, **kw)

        def log_message(self, fmt, *args):
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", HTTP_PORT), QuietHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def main():
    if len(sys.argv) < 2:
        print("usage: run_smoke.py <servoshell> [--skip-youtube]")
        return 2
    exe = os.path.abspath(sys.argv[1])
    skip_youtube = "--skip-youtube" in sys.argv
    here = os.path.dirname(os.path.abspath(__file__))
    log_path = os.environ.get("SMOKE_LOG", os.path.join(tempfile.gettempdir(), "mse-smoke-servoshell.log"))
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    httpd = start_http_server(here)
    cfg = tempfile.mkdtemp(prefix="servo-mse-smoke-")
    userscripts = os.path.join(here, "userscripts")
    proc = subprocess.Popen(
        [exe, "-z", f"--webdriver={WD_PORT}", "--enable-experimental-web-platform-features",
         "--temporary-storage", f"--config-dir={cfg}", f"--userscripts={userscripts}"],
        cwd=os.path.dirname(exe), stdout=log, stderr=subprocess.STDOUT,
    )
    rc = 0
    try:
        up = False
        for _ in range(90):
            if wd_req("GET", "/status", timeout=3).get("value", {}).get("ready"):
                up = True
                break
            if proc.poll() is not None:
                print("servoshell exited early with code", proc.returncode)
                break
            time.sleep(0.5)
        print("webdriver up:", up)
        if not up:
            rc = 1
            return rc
        s = wd_req("POST", "/session", {"capabilities": {"alwaysMatch": {"browserName": "servo"}}})
        sid = s.get("value", {}).get("sessionId")
        print("session:", sid)
        if not sid:
            print("session error:", s)
            rc = 1
            return rc

        def js(script, timeout=90):
            r = wd_req("POST", f"/session/{sid}/execute/sync", {"script": script, "args": []}, timeout=timeout)
            return r.get("value", r)

        # 1) MSE API probe on about:blank
        api = js("""
            const types = [
              'video/mp4; codecs="avc1.42E01E"',
              'audio/mp4; codecs="mp4a.40.2"',
              'video/webm; codecs="vp8,vorbis"',
              'video/webm; codecs="vp9,opus"',
              'audio/webm; codecs="opus"',
              'video/mp4', 'audio/mp4', 'video/webm', 'audio/webm'
            ];
            const supported = {};
            for (const t of types) {
              try { supported[t] = typeof MediaSource !== 'undefined' && MediaSource.isTypeSupported(t); }
              catch (e) { supported[t] = 'ERR: ' + e; }
            }
            return { typeofMediaSource: typeof MediaSource, supported };
        """)
        print("=== MSE API probe ===")
        print(json.dumps(api, indent=2, ensure_ascii=False))

        # 2) Local MSE page with real segments
        print("=== MSE local page ===")
        nav = wd_req("POST", f"/session/{sid}/url", {"url": f"http://127.0.0.1:{HTTP_PORT}/index.html"}, timeout=90)
        print("navigate:", json.dumps(nav)[:200])
        result = None
        for _ in range(80):
            time.sleep(0.5)
            result = js("return window.__result || null;")
            if isinstance(result, dict) and result.get("done"):
                break
        print(json.dumps(result, indent=2, ensure_ascii=False))

        # 3) YouTube probes
        if not skip_youtube:
            info_js = """
                const v = document.querySelector('video');
                const text = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim();
                const ranges = (t) => { const out = []; if (!t) return out; for (let i = 0; i < t.length; i++) out.push([t.start(i), t.end(i)]); return out; };
                const frames = Array.from(document.querySelectorAll('iframe')).map(f => String(f.src || '').slice(0, 120));
                return {
                  title: document.title, href: location.href, mse: typeof MediaSource,
                  video: v ? { readyState: v.readyState, networkState: v.networkState,
                               src: (v.currentSrc || v.src || '').slice(0, 100),
                               error: v.error ? { code: v.error.code, message: v.error.message } : null,
                               paused: v.paused, currentTime: v.currentTime, duration: v.duration,
                               videoWidth: v.videoWidth, videoHeight: v.videoHeight,
                               buffered: ranges(v.buffered) } : null,
                  hasUnsupportedText: /no puedes reproducir|not supported|update your browser|actualiza tu navegador/i.test(text),
                  hasBotCheckText: /not a bot|no eres un bot|confirm you|confirma que no eres/i.test(text),
                  textSnippet: text.slice(0, 220),
                  iframes: frames,
                  playState: window.__playState || null,
                  mseTrace: (window.__mseTrace || []).slice(-30)
                };
            """
            probes = [
                ("watch", "https://www.youtube.com/watch?v=jNQXAC9IVRw"),
                ("embed", "https://www.youtube.com/embed/jNQXAC9IVRw"),
                ("nocookie-embed", "https://www.youtube-nocookie.com/embed/jNQXAC9IVRw"),
            ]
            for name, url in probes:
                print(f"=== YouTube probe: {name} ({url}) ===")
                js("window.__playState = null; window.__mseTrace = [];")
                t0 = time.time()
                nav = wd_req("POST", f"/session/{sid}/url", {"url": url}, timeout=120)
                print(f"navigate ({time.time()-t0:.1f}s):", json.dumps(nav)[:200])
                time.sleep(8)
                before = js(info_js)
                print("--- before play ---")
                print(json.dumps(before, indent=2, ensure_ascii=False))
                js("""
                    const v = document.querySelector('video');
                    if (v) {
                      v.muted = true;
                      const p = v.play();
                      window.__playState = 'pending';
                      if (p && p.then) { p.then(() => { window.__playState = 'resolved'; }).catch(e => { window.__playState = 'rejected: ' + e; }); }
                    }
                    return window.__playState;
                """)
                time.sleep(8)
                after = js(info_js)
                print("--- after 8s of play() ---")
                print(json.dumps(after, indent=2, ensure_ascii=False))

            # Channel-first path: open a channel page, then click the first video link.
            print("=== YouTube probe: channel-first (@jawed/videos) ===")
            js("window.__playState = null; window.__mseTrace = [];")
            nav = wd_req("POST", f"/session/{sid}/url", {"url": "https://www.youtube.com/@jawed/videos"}, timeout=120)
            print("navigate:", json.dumps(nav)[:200])
            time.sleep(8)
            clicked = js("""
                const a = document.querySelector('a[href*="/watch?v="]');
                if (a) { const href = a.href; a.click(); return href; }
                return null;
            """)
            print("clicked link:", clicked)
            time.sleep(10)
            after = js(info_js)
            print(json.dumps(after, indent=2, ensure_ascii=False))
            js("""
                const v = document.querySelector('video');
                if (v) {
                  v.muted = true;
                  const p = v.play();
                  window.__playState = 'pending';
                  if (p && p.then) { p.then(() => { window.__playState = 'resolved'; }).catch(e => { window.__playState = 'rejected: ' + e; }); }
                }
                return window.__playState;
            """)
            time.sleep(8)
            after2 = js(info_js)
            print("--- channel-first after 8s of play() ---")
            print(json.dumps(after2, indent=2, ensure_ascii=False))

        wd_req("DELETE", f"/session/{sid}")
        return rc
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log.close()
        httpd.shutdown()
        shutil.rmtree(cfg, ignore_errors=True)
        try:
            lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
            print("=== servoshell log tail ===")
            for l in lines[-40:]:
                print(l[:240])
        except Exception as e:
            print("could not read servoshell log:", e)


if __name__ == "__main__":
    sys.exit(main())
