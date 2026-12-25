#!/usr/bin/env python3
"""MSE + YouTube smoke test for the prototype servoshell (run under xvfb-run in CI).

Usage: python3 -u tools/mse-smoke/run_smoke.py <path-to-servoshell> [--skip-youtube] [--no-userscripts]
"""
import functools
import http.server
import json
import os
import shutil
import signal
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
WATCHDOG_SECONDS = int(os.environ.get("SMOKE_WATCHDOG", "600"))
STAGE = "startup"


def out(*args):
    print(f"[{time.strftime('%H:%M:%S')}]", *args, flush=True)


def set_stage(s):
    global STAGE
    STAGE = s
    out("STAGE:", s)


def wd_req(method, path, data=None, timeout=45):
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
    class LoggingHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=directory, **kw)

        def log_message(self, fmt, *args):
            out("HTTP:", fmt % args)

    class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    httpd = Server(("127.0.0.1", HTTP_PORT), LoggingHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def watchdog(log_path):
    time.sleep(WATCHDOG_SECONDS)
    out(f"WATCHDOG TIMEOUT after {WATCHDOG_SECONDS}s in stage: {STAGE}")
    try:
        lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
        out("=== servoshell log tail (watchdog) ===")
        for l in lines[-60:]:
            out(l[:240])
    except Exception as e:
        out("watchdog could not read servoshell log:", e)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(124)


def main():
    if len(sys.argv) < 2:
        print("usage: run_smoke.py <servoshell> [--skip-youtube] [--no-userscripts]")
        return 2
    exe = os.path.abspath(sys.argv[1])
    skip_youtube = "--skip-youtube" in sys.argv
    use_userscripts = "--userscripts" in sys.argv
    here = os.path.dirname(os.path.abspath(__file__))
    log_path = os.environ.get("SMOKE_LOG", os.path.join(tempfile.gettempdir(), "mse-smoke-servoshell.log"))
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    httpd = start_http_server(here)
    cfg = tempfile.mkdtemp(prefix="servo-mse-smoke-")
    args = [exe, "-z", f"--webdriver={WD_PORT}", "--enable-experimental-web-platform-features",
            "--temporary-storage", f"--config-dir={cfg}"]
    if use_userscripts:
        args.append(f"--userscripts={os.path.join(here, 'userscripts')}")
    proc = subprocess.Popen(args, cwd=os.path.dirname(exe), stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    threading.Thread(target=watchdog, args=(log_path,), daemon=True).start()
    rc = 0
    try:
        set_stage("waiting for webdriver")
        up = False
        for _ in range(90):
            if wd_req("GET", "/status", timeout=3).get("value", {}).get("ready"):
                up = True
                break
            if proc.poll() is not None:
                out("servoshell exited early with code", proc.returncode)
                break
            time.sleep(0.5)
        out("webdriver up:", up)
        if not up:
            return 1
        s = wd_req("POST", "/session", {"capabilities": {"alwaysMatch": {"browserName": "servo"}}})
        sid = s.get("value", {}).get("sessionId")
        out("session:", sid)
        if not sid:
            out("session error:", s)
            return 1
        # Do not call POST /session/{sid}/timeouts: the default timeouts already match
        # the desired values (script=30000, pageLoad=300000, implicit=0) and calling it
        # made the MSE local page navigate hang in this prototype Servo build.

        def js(script, timeout=20):
            r = wd_req("POST", f"/session/{sid}/execute/sync", {"script": script, "args": []}, timeout=timeout)
            if "transport_error" in r or "http_error" in r:
                out("js error:", json.dumps(r)[:300])
                return None
            return r.get("value", r)

        # 1) MSE API probe on about:blank
        set_stage("mse api probe")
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
        out("=== MSE API probe ===")
        out(json.dumps(api, indent=2, ensure_ascii=False))

        # 2) Local MSE page with real segments
        set_stage("local mse page")
        out("=== MSE local page ===")
        t0 = time.time()
        nav = wd_req("POST", f"/session/{sid}/url", {"url": f"http://127.0.0.1:{HTTP_PORT}/index.html"}, timeout=20)
        out(f"navigate ({time.time()-t0:.1f}s):", json.dumps(nav)[:200])
        result = None
        deadline = time.time() + 40
        while time.time() < deadline:
            time.sleep(0.5)
            result = js("return window.__result || null;", timeout=20)
            if isinstance(result, dict) and result.get("done"):
                break
        out(json.dumps(result, indent=2, ensure_ascii=False))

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
                set_stage(f"youtube {name}")
                out(f"=== YouTube probe: {name} ({url}) ===")
                t0 = time.time()
                nav = wd_req("POST", f"/session/{sid}/url", {"url": url}, timeout=45)
                out(f"navigate ({time.time()-t0:.1f}s):", json.dumps(nav)[:200])
                time.sleep(8)
                before = js(info_js)
                out("--- before play ---")
                out(json.dumps(before, indent=2, ensure_ascii=False))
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
                out("--- after 8s of play() ---")
                out(json.dumps(after, indent=2, ensure_ascii=False))

            # Channel-first path: open a channel page, then click the first video link.
            set_stage("youtube channel-first")
            out("=== YouTube probe: channel-first (@jawed/videos) ===")
            nav = wd_req("POST", f"/session/{sid}/url", {"url": "https://www.youtube.com/@jawed/videos"}, timeout=45)
            out("navigate:", json.dumps(nav)[:200])
            time.sleep(8)
            clicked = js("""
                const a = document.querySelector('a[href*="/watch?v="]');
                if (a) { const href = a.href; a.click(); return href; }
                return null;
            """)
            out("clicked link:", clicked)
            time.sleep(10)
            after = js(info_js)
            out(json.dumps(after, indent=2, ensure_ascii=False))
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
            out("--- channel-first after 8s of play() ---")
            out(json.dumps(after2, indent=2, ensure_ascii=False))

        set_stage("closing session")
        wd_req("DELETE", f"/session/{sid}", timeout=20)
        return rc
    finally:
        set_stage("cleanup")
        try:
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception as e:
            out("cleanup kill error:", e)
        log.close()
        try:
            httpd.shutdown()
        except Exception:
            pass
        shutil.rmtree(cfg, ignore_errors=True)
        try:
            lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
            out("=== servoshell log tail ===")
            for l in lines[-40:]:
                out(l[:240])
        except Exception as e:
            out("could not read servoshell log:", e)
        out("SMOKE SCRIPT DONE rc=", rc)


if __name__ == "__main__":
    sys.exit(main())
