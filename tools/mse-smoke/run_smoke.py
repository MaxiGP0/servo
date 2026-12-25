#!/usr/bin/env python3
"""MSE + YouTube smoke test for the prototype servoshell (run under xvfb-run in CI).

Each probe starts a fresh `servoshell` with the target URL on the command line and
talks to it over WebDriver using execute/sync only (no WebDriver navigate, because a
pending navigate waits for the document load event and blocks all other commands).

Usage: python3 -u tools/mse-smoke/run_smoke.py <path-to-servoshell> [--skip-youtube] [--userscripts]
"""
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
CURRENT_LOG = None


def out(*args):
    print(f"[{time.strftime('%H:%M:%S')}]", *args, flush=True)


def set_stage(s):
    global STAGE
    STAGE = s
    out("STAGE:", s)


def wd_req(method, path, data=None, timeout=20):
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
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def watchdog():
    time.sleep(WATCHDOG_SECONDS)
    out(f"WATCHDOG TIMEOUT after {WATCHDOG_SECONDS}s in stage: {STAGE}")
    if CURRENT_LOG and os.path.exists(CURRENT_LOG):
        try:
            lines = open(CURRENT_LOG, encoding="utf-8", errors="replace").read().splitlines()
            out("=== servoshell log tail (watchdog) ===")
            for l in lines[-60:]:
                out(l[:240])
        except Exception as e:
            out("watchdog could not read log:", e)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(124)


class Browser:
    def __init__(self, exe, url, exe_args, log_dir, name):
        global CURRENT_LOG
        self.log_path = os.path.join(log_dir, f"servoshell-{name}.log")
        CURRENT_LOG = self.log_path
        self.log = open(self.log_path, "w", encoding="utf-8", errors="replace")
        cfg = tempfile.mkdtemp(prefix="servo-mse-smoke-")
        self.cfg = cfg
        args = [exe, "-z", f"--webdriver={WD_PORT}", "--enable-experimental-web-platform-features",
                "--temporary-storage", f"--config-dir={cfg}"] + list(exe_args)
        if url:
            args.append(url)
        out(f"[{name}] launching: {' '.join(args[-2:])}")
        self.proc = subprocess.Popen(args, cwd=os.path.dirname(exe), stdout=self.log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        self.sid = None

    def wait_ready(self, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if wd_req("GET", "/status", timeout=3).get("value", {}).get("ready"):
                return True
            if self.proc.poll() is not None:
                out("servoshell exited early with code", self.proc.returncode)
                return False
            time.sleep(0.25)
        return False

    def new_session(self):
        s = wd_req("POST", "/session", {"capabilities": {"alwaysMatch": {"browserName": "servo"}}}, timeout=20)
        self.sid = s.get("value", {}).get("sessionId")
        if not self.sid:
            out("session error:", s)
        return self.sid

    def js(self, script, timeout=15):
        r = wd_req("POST", f"/session/{self.sid}/execute/sync", {"script": script, "args": []}, timeout=timeout)
        if "transport_error" in r or "http_error" in r:
            out("js error:", json.dumps(r)[:300])
            return None
        v = r.get("value", r)
        if isinstance(v, dict) and v.get("error"):
            out("js exception:", json.dumps(v)[:300])
            return None
        return v

    def close(self):
        global CURRENT_LOG
        if self.sid:
            wd_req("DELETE", f"/session/{self.sid}", timeout=5)
        try:
            if self.proc.poll() is None:
                if os.name == "nt":
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=5)
                    except Exception:
                        self.proc.kill()
                        self.proc.wait(timeout=5)
                else:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                    try:
                        self.proc.wait(timeout=4)
                    except Exception:
                        os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                        self.proc.wait(timeout=4)
        except Exception as e:
            out("cleanup kill error:", e)
        self.log.close()
        shutil.rmtree(self.cfg, ignore_errors=True)
        CURRENT_LOG = None


def print_log_tail(log_path, n=25):
    try:
        lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
        out(f"=== log tail {os.path.basename(log_path)} ({len(lines)} lines) ===")
        for l in lines[-n:]:
            out(l[:240])
    except Exception as e:
        out("could not read log:", e)


API_PROBE_JS = """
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
"""


def main():
    global CURRENT_LOG
    if len(sys.argv) < 2:
        print("usage: run_smoke.py <servoshell> [--skip-youtube] [--userscripts]")
        return 2
    exe = os.path.abspath(sys.argv[1])
    skip_youtube = "--skip-youtube" in sys.argv
    use_userscripts = "--userscripts" in sys.argv
    here = os.path.dirname(os.path.abspath(__file__))
    log_dir = os.environ.get("SMOKE_LOG_DIR", tempfile.mkdtemp(prefix="mse-smoke-logs-"))
    os.makedirs(log_dir, exist_ok=True)
    exe_args = [f"--userscripts={os.path.join(here, 'userscripts')}"] if use_userscripts else []
    httpd = start_http_server(here)
    threading.Thread(target=watchdog, daemon=True).start()
    rc = 0
    try:
        # 1) MSE API probe on about:blank
        set_stage("mse api probe")
        out("=== MSE API probe ===")
        b = Browser(exe, None, exe_args, log_dir, "api")
        try:
            if b.wait_ready() and b.new_session():
                out(json.dumps(b.js(API_PROBE_JS), indent=2, ensure_ascii=False))
        finally:
            b.close()

        # 2) Local MSE page with real segments
        set_stage("local mse page")
        out("=== MSE local page ===")
        b = Browser(exe, f"http://127.0.0.1:{HTTP_PORT}/index.html", exe_args, log_dir, "local")
        try:
            if b.wait_ready() and b.new_session():
                result = None
                deadline = time.time() + 25
                ready = False
                while time.time() < deadline:
                    time.sleep(0.5)
                    state = b.js("return { readyForPlay: !!(window.__result && window.__result.readyForPlay), done: !!(window.__result && window.__result.done) };", timeout=10)
                    if isinstance(state, dict) and state.get("readyForPlay"):
                        ready = True
                        break
                out("readyForPlay:", ready)
                if ready:
                    el = wd_req("POST", f"/session/{b.sid}/element", {"using": "css selector", "value": "#playBtn"}, timeout=15)
                    out("element:", json.dumps(el)[:200])
                    eid = None
                    if isinstance(el.get("value"), dict):
                        eid = el["value"].get("element-6066-11e4-a52e-4f735466cecf")
                    if eid:
                        click = wd_req("POST", f"/session/{b.sid}/element/{eid}/click", {}, timeout=15)
                        out("click:", json.dumps(click)[:200])
                    deadline = time.time() + 15
                    while time.time() < deadline:
                        time.sleep(0.5)
                        result = b.js("return window.__result || null;", timeout=10)
                        if isinstance(result, dict) and result.get("done"):
                            break
                else:
                    result = b.js("return window.__result || null;", timeout=10)
                out(json.dumps(result, indent=2, ensure_ascii=False))
                if not (isinstance(result, dict) and result.get("done")):
                    print_log_tail(b.log_path, 30)
        finally:
            b.close()

        # 2b) YouTube embed inside a local page (proper referer/origin, iframe API postMessage)
        if not skip_youtube:
            set_stage("youtube embed-page (iframe api)")
            out("=== YouTube embed via iframe API (local page) ===")
            b = Browser(exe, f"http://127.0.0.1:{HTTP_PORT}/embed.html", exe_args, log_dir, "embed-page")
            try:
                if b.wait_ready() and b.new_session():
                    time.sleep(10)
                    out("--- before play ---")
                    out(json.dumps(b.js("return window.__yt || null;"), indent=2, ensure_ascii=False))
                    out("cmd:", b.js("window.__ytCmd('mute'); window.__ytCmd('playVideo'); return 'sent';"))
                    time.sleep(10)
                    out("--- after 10s of playVideo ---")
                    out(json.dumps(b.js("return window.__yt || null;"), indent=2, ensure_ascii=False))
                    print_log_tail(b.log_path, 15)
            finally:
                b.close()

        # 3) YouTube probes
        if not skip_youtube:
            info_js = """
                const v = document.querySelector('video');
                const text = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim();
                const ranges = (t) => { const out = []; if (!t) return out; for (let i = 0; i < t.length; i++) out.push([t.start(i), t.end(i)]); return out; };
                const frames = Array.from(document.querySelectorAll('iframe')).map(f => String(f.src || '').slice(0, 120));
                return {
                  readyState: document.readyState,
                  title: document.title, href: location.href, mse: typeof MediaSource,
                  video: v ? { readyState: v.readyState, networkState: v.networkState,
                               src: (v.currentSrc || v.src || '').slice(0, 100),
                               error: v.error ? { code: v.error.code, message: v.error.message } : null,
                               paused: v.paused, currentTime: v.currentTime, duration: v.duration,
                               videoWidth: v.videoWidth, videoHeight: v.videoHeight,
                               buffered: ranges(v.buffered) } : null,
                  hasUnsupportedText: /no puedes reproducir|not supported|update your browser|actualiza tu navegador/i.test(text),
                  hasBotCheckText: /not a bot|no eres un bot|confirm you|confirma que no eres/i.test(text),
                  textSnippet: text.slice(0, 200),
                  iframes: frames,
                  playState: window.__playState || null,
                  mseTrace: (window.__mseTrace || []).slice(-30)
                };
            """
            play_js = """
                const v = document.querySelector('video');
                if (v) {
                  v.muted = true;
                  const p = v.play();
                  window.__playState = 'pending';
                  if (p && p.then) { p.then(() => { window.__playState = 'resolved'; }).catch(e => { window.__playState = 'rejected: ' + e; }); }
                  return 'called play()';
                }
                return 'no video element';
            """
            probes = [
                ("watch", "https://www.youtube.com/watch?v=jNQXAC9IVRw", None),
                ("embed", "https://www.youtube.com/embed/jNQXAC9IVRw", None),
                ("nocookie-embed", "https://www.youtube-nocookie.com/embed/jNQXAC9IVRw", None),
                ("channel-first", "https://www.youtube.com/@jawed/videos",
                 """const a = document.querySelector('a[href*="/watch?v="]'); if (a) { const href = a.href; a.click(); return href; } return null;"""),
            ]
            for name, url, click_js in probes:
                set_stage(f"youtube {name}")
                out(f"=== YouTube probe: {name} ({url}) ===")
                b = Browser(exe, url, exe_args, log_dir, f"yt-{name}")
                try:
                    if not (b.wait_ready() and b.new_session()):
                        continue
                    log_path = b.log_path
                    time.sleep(8)
                    if click_js:
                        clicked = b.js(click_js)
                        out("clicked link:", clicked)
                        time.sleep(10)
                    out("--- before play ---")
                    out(json.dumps(b.js(info_js), indent=2, ensure_ascii=False))
                    out("play():", b.js(play_js))
                    time.sleep(8)
                    out("--- after 8s of play() ---")
                    out(json.dumps(b.js(info_js), indent=2, ensure_ascii=False))
                    print_log_tail(log_path, 15)
                finally:
                    b.close()
        set_stage("done")
        return rc
    finally:
        set_stage("cleanup")
        try:
            httpd.shutdown()
        except Exception:
            pass
        out("SMOKE SCRIPT DONE rc=", rc)


if __name__ == "__main__":
    sys.exit(main())
