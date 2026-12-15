import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import xbmc

from resources.lib import api


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            src = q["url"][0]
            if not api.is_apple_url(src):
                raise ValueError("dirección no permitida: %s" % src[:60])
            if u.path == "/master":
                body = ('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=256000,CODECS="mp4a.40.2"\n'
                        "http://127.0.0.1:%d/media?%s\n" % (api.PORT, urlencode({"url": src}))).encode()
            elif u.path == "/media":
                body = api.rewrite_manifest(src).encode()
            elif u.path == "/dash":
                body = api.build_mpd(src).encode()
            else:
                raise ValueError("ruta desconocida " + u.path)
            code = 200
        except Exception as e:
            api.log("error de manifiesto: %s" % e)
            body, code = b"", 500
        self.send_response(code)
        self.send_header("Content-Type", "application/dash+xml" if u.path == "/dash"
                         else "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        q = parse_qs(urlparse(self.path).query)
        n = int(self.headers.get("Content-Length", 0))
        challenge = self.rfile.read(n)
        body, code = b"", 500
        for uri in q.get("uri", []):
            try:
                body = api.license_for(q["adam"][0], uri, challenge)
                code = 200
                api.log("licencia obtenida con uri %s..." % uri[:40])
                break
            except Exception as e:
                api.log("licencia fallida con uri %s...: %s" % (uri[:40], e))
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass



class Tracker(xbmc.Player):
    """Si el usuario lo activa, avisa a Apple al empezar y al terminar, saltar o parar una pista."""

    def __init__(self):
        super().__init__()
        self.cur = None
        self.last_end = 0.0

    @staticmethod
    def _enabled():
        try:
            return api.addon().getSettingBool("report_plays")
        except Exception:
            return False

    def onAVStarted(self):
        self._finish(2)  # si la anterior no avisó de que paró, es que se saltó
        try:
            f = self.getPlayingFile()
        except Exception:
            return
        if "127.0.0.1:%d/" % api.PORT not in f:
            return
        q = parse_qs(urlparse(f).query)
        g = lambda k: q.get(k, [""])[0]
        ms = float(g("ms")) if g("ms").isdigit() else 0.0
        self.cur = {"adam": g("adam"), "lib": g("lib"), "ctx": g("ctx"), "fixed": ms, "dur": ms, "pos": 0.0}
        if not ms:
            try:
                self.cur["dur"] = self.getTotalTime() * 1000
            except Exception:
                pass
        if self._enabled() and self.cur["adam"]:
            hint = 0 if time.time() - self.last_end < 5 else 1  # 1: la eligió el usuario; 0: siguiente de la cola
            self._send(dict(self.cur), 1, 0, 0, hint=hint)

    def poll(self):
        if self.cur and self.isPlaying():
            try:
                self.cur["pos"] = self.getTime() * 1000
                if not self.cur["fixed"]:
                    self.cur["dur"] = self.getTotalTime() * 1000
            except Exception:
                pass

    def _finish(self, reason):
        """reason: 1 fin natural, 2 salto a otra pista, 3 parada."""
        c, self.cur = self.cur, None
        if not c or not c["adam"]:
            return
        self.last_end = time.time()
        if not self._enabled():
            return
        end = c["dur"] if reason == 1 and c["dur"] else c["pos"]
        if end < 3000:
            return
        self._send(c, 0, 0, end, reason=reason)

    @staticmethod
    def _send(c, event, start, end, reason=0, hint=0):
        def run():
            try:
                api.report_play(c["adam"], c["lib"], event, start, end, c["dur"],
                                reason=reason, hint=hint, ctx=c["ctx"])
            except Exception as e:
                api.log("fallo al informar de la reproducción: %s" % e)
        threading.Thread(target=run, daemon=True).start()

    def onPlayBackEnded(self):
        self._finish(1)

    def onPlayBackStopped(self):
        self._finish(3)

    def onPlayBackError(self):
        self.cur = None


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", api.PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    api.log("proxy de licencias en 127.0.0.1:%d" % api.PORT)
    monitor = xbmc.Monitor()
    tracker = Tracker()
    while not monitor.abortRequested():
        if monitor.waitForAbort(1):
            break
        tracker.poll()
    server.shutdown()
