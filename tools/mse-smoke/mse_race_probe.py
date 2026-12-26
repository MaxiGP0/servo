#!/usr/bin/env python3
"""Local repro for the GStreamer MSE multi-SourceBuffer init race.

Usage: python3 -u mse_race_probe.py <servoshell.exe> <mode> [extra query] [--gst-debug=...]
Modes: concurrent | seq | audio-first | video-first
"""
import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def out(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def wd(port, method, path, data=None, timeout=20):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read().decode()[:500]}
    except Exception as e:
        return {"transport_error": str(e)}


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    opts = [a for a in sys.argv[1:] if a.startswith("--")]
    if len(args) < 2:
        print(__doc__)
        return 2
    exe = os.path.abspath(args[0])
    mode = args[1]
    extra = args[2] if len(args) > 2 else ""
    gst_debug = None
    for o in opts:
        if o.startswith("--gst-debug="):
            gst_debug = o.split("=", 1)[1]

    handler = functools.partial(Quiet, directory=HERE)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    wd_port = 7131
    tag = f"{mode}{('-'+extra.replace('&','_').replace('=','')) if extra else ''}"
    log_path = rf"D:\servo-mse\docs\recon\race-servoshell-{tag}.log"
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    cfg = tempfile.mkdtemp(prefix="servo-race-")
    env = os.environ.copy()
    if gst_debug:
        env["GST_DEBUG"] = gst_debug
        env["GST_DEBUG_NO_COLOR"] = "1"
    url = f"http://127.0.0.1:{port}/race.html?mode={mode}" + ("&" + extra if extra else "")
    proc = subprocess.Popen(
        [exe, "-z", f"--webdriver={wd_port}", "--enable-experimental-web-platform-features",
         "--temporary-storage", f"--config-dir={cfg}", url],
        cwd=os.path.dirname(exe), stdout=log, stderr=subprocess.STDOUT, env=env,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    sid = None
    try:
        up = False
        for _ in range(80):
            if wd(wd_port, "GET", "/status", timeout=3).get("value", {}).get("ready"):
                up = True
                break
            time.sleep(0.25)
        out("webdriver up:", up, "url:", url)
        if not up:
            return 1
        s = wd(wd_port, "POST", "/session", {"capabilities": {"alwaysMatch": {"browserName": "servo"}}})
        sid = s.get("value", {}).get("sessionId")
        res = None
        for _ in range(240):
            r = wd(wd_port, "POST", f"/session/{sid}/execute/sync",
                   {"script": "return window.__result ? {done: window.__result.done, mode: window.__result.mode, log: window.__result.log} : null;", "args": []})
            v = r.get("value")
            if isinstance(v, dict) and v.get("done"):
                res = wd(wd_port, "POST", f"/session/{sid}/execute/sync",
                         {"script": "const r = window.__result; return JSON.parse(JSON.stringify(r));", "args": []})
                break
            time.sleep(0.5)
        if res is None:
            out("TIMEOUT waiting result")
        else:
            val = res.get("value", res)
            out("SUMMARY", json.dumps({k: val.get(k) for k in ["mode", "error", "supported", "play", "duration", "video", "activeAtStart", "activeAfter", "endOfStream", "waitAll", "updatingAfter"]}, ensure_ascii=False))
            out("TRACE")
            for t in val.get("trace", []):
                out("  ", t)
    finally:
        if sid:
            wd(wd_port, "DELETE", f"/session/{sid}", timeout=5)
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        except Exception:
            pass
        log.close()
        srv.shutdown()
        shutil.rmtree(cfg, ignore_errors=True)
        try:
            lines = open(log_path, encoding="utf-8", errors="replace").read().splitlines()
            out("servoshell log lines:", len(lines), "->", log_path)
            for l in lines[-8:]:
                out("  LOG", l[:200])
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
