import base64
import json
import os
import re
import secrets
import struct
import time
import uuid
from xml.sax.saxutils import quoteattr
from urllib.parse import urljoin, urlparse

import requests
import xbmc
import xbmcaddon
import xbmcvfs

PORT = 52786  # puerto del proxy de licencias local (service.py)
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")
WEB = "https://music.apple.com"
API = "https://amp-api.music.apple.com"
WEBPLAYBACK = "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/webPlayback"
LICENSE = "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/acquireWebPlaybackLicense"
WV_UUID = "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"


def is_apple_url(url):
    """El proxy local solo trabaja con direcciones https de Apple."""
    u = urlparse(url)
    host = u.hostname or ""
    return u.scheme == "https" and (host == "apple.com" or host.endswith(".apple.com"))


def log(msg):
    xbmc.log("[applemusic] %s" % msg, xbmc.LOGINFO)


def addon():
    return xbmcaddon.Addon()


def profile_dir():
    p = xbmcvfs.translatePath(addon().getAddonInfo("profile"))
    os.makedirs(p, exist_ok=True)
    return p


# ---------------------------------------------------------------- tokens
def _jwt_payload(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        d = json.loads(base64.urlsafe_b64decode(payload))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _jwt_exp(token):
    return _jwt_payload(token).get("exp", 0)


def _valid_jwt(token):
    d = _jwt_payload(token)
    return "iss" in d and d.get("exp", 0) > time.time()


def _scan(s, url, seen):
    """Descarga un JS, devuelve (token|None, lista de chunks referenciados)."""
    seen.add(url)
    try:
        r = s.get(url, timeout=30)
        js = r.text
    except Exception as e:
        log("no pude bajar %s: %s" % (url, e))
        return None, []
    cands = re.findall(r"eyJ[\w\-]+\.eyJ[\w\-]+\.[\w\-]+", js)
    log("JS %s -> HTTP %s, %d bytes, %d candidatos JWT" % (url, r.status_code, len(js), len(cands)))
    for c in cands:
        if _valid_jwt(c):
            return c, []
    chunks = re.findall(r"[\"'](/assets/[\w\-~\.]+\.js)[\"']", js)
    chunks += [urljoin(url, c) for c in re.findall(r"[\"'](\./[\w\-~\.]+\.js)[\"']", js)]
    return None, chunks


def developer_token(force=False):
    manual = addon().getSetting("developer_token").strip()
    if manual:
        return manual.replace("Bearer ", "").strip()
    path = os.path.join(profile_dir(), "devtoken.txt")
    if not force and os.path.exists(path):
        tok = open(path).read().strip()
        if _valid_jwt(tok) and _jwt_exp(tok) - time.time() > 3600:
            return tok
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    r = s.get(WEB + "/", timeout=20)
    log("página principal HTTP %s, %d bytes" % (r.status_code, len(r.text)))
    srcs = [urljoin(WEB + "/", x) for x in re.findall(r'(?:src|href)="([^"]+\.js)"', r.text)]
    srcs.sort(key=lambda x: "index" not in x)
    log("scripts encontrados: %d" % len(srcs))
    seen, queue = set(), list(srcs)
    n = 0
    while queue and n < 25:
        u = queue.pop(0)
        if u in seen:
            continue
        n += 1
        tok, chunks = _scan(s, u, seen)
        if tok:
            with open(path, "w") as f:
                f.write(tok)
            log("developer token renovado")
            return tok
        queue += [urljoin(WEB + "/", c) for c in chunks if urljoin(WEB + "/", c) not in seen]
    raise RuntimeError("No se encontró el developer token (mira kodi.log o pégalo en los ajustes)")


def _headers(token=None):
    return {
        "Authorization": "Bearer " + developer_token(),
        "Media-User-Token": token or addon().getSetting("media_user_token").strip(),
        "Origin": WEB,
        "Referer": WEB + "/",
        "User-Agent": UA,
    }


def storefront():
    return addon().getSetting("storefront").strip() or "es"


# ---------------------------------------------------------------- catálogo
def call(path, params=None, _retry=True):
    url = path if path.startswith("http") else API + path
    r = requests.get(url, params=params, headers=_headers(), timeout=20)
    if r.status_code in (401, 403) and _retry:
        developer_token(force=True)
        return call(path, params, _retry=False)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- reproducción (HLS reescrito: modo compatible)
def _find_key_uris(m3u8_url):
    """Recorre el manifiesto (y sus listas hijas) y devuelve las URIs de clave candidatas."""
    skd, wv = [], []
    queue, seen, n = [m3u8_url], set(), 0
    while queue and n < 5:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        n += 1
        text = requests.get(url, headers={"User-Agent": UA}, timeout=20).text
        lines = text.splitlines()
        log("manifiesto %s... %d lineas" % (url[:70], len(lines)))
        for l in lines:
            if l.startswith(("#EXT-X-KEY", "#EXT-X-SESSION-KEY")):
                log("KEY: " + l[:230])
                m = re.search(r'URI="([^"]+)"', l)
                if not m:
                    continue
                u = m.group(1)
                if u.startswith("skd://"):
                    skd.append(u)
                elif WV_UUID in l.lower() or u.startswith("data:"):
                    wv.append(u)
        if skd or wv:
            break
        subs = [urljoin(url, x) for x in lines if x and not x.startswith("#")]
        subs += [urljoin(url, x) for x in re.findall(r'#EXT-X-MEDIA:[^\n]*URI="([^"]+)"', text)]
        queue += subs[:3]
    return skd + wv


def playback(adam_id):
    """Devuelve (url_hls, [uris de clave candidatas]) para un ID de catálogo."""
    r = requests.post(
        WEBPLAYBACK,
        json={"salableAdamId": str(adam_id), "language": addon().getSetting("language") or "es-ES"},
        headers=_headers(), timeout=20,
    )
    data = r.json()
    if not data.get("songList"):
        raise RuntimeError("webPlayback sin resultados: %s" % json.dumps(data)[:300])
    assets = {a["flavor"]: a["URL"] for a in data["songList"][0]["assets"]}
    log("flavors disponibles: %s" % ", ".join(assets))
    url = assets.get("28:ctrp256") or next(iter(assets.values()))
    uris = _find_key_uris(url)
    if not uris:
        raise RuntimeError("No encuentro ninguna clave en el manifiesto HLS (revisa kodi.log)")
    return url, uris


WV_SYSID = bytes.fromhex("edef8ba979d64acea3c827dcd51d21ed")


def _pssh_b64(kid):
    """PSSH de Widevine con un key id, para que el CDM de Kodi genere el desafío."""
    data = b"\x08\x01" + b"\x12" + bytes([len(kid)]) + kid
    box = (struct.pack(">I", 32 + len(data)) + b"pssh" + b"\x00\x00\x00\x00"
           + WV_SYSID + struct.pack(">I", len(data)) + data)
    return base64.b64encode(box).decode()


def rewrite_manifest(url):
    """Descarga la lista de reproducción de Apple y la adapta para inputstream.adaptive."""
    text = requests.get(url, headers={"User-Agent": UA}, timeout=20).text
    shown = 0
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if shown < 14 and line.startswith("#") and not line.startswith("#EXT-X-KEY"):
            log("M3U8: " + line[:160])
            shown += 1
        if line.startswith(("#EXT-X-KEY", "#EXT-X-SESSION-KEY")):
            m = re.search(r'URI="data:;base64,([^"]+)"', line)
            if m and "KEYFORMAT" not in line:
                kid = base64.b64decode(m.group(1))
                line = ('#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,%s",'
                        'KEYFORMAT="urn:uuid:%s",KEYFORMATVERSIONS="1"' % (_pssh_b64(kid), WV_UUID))
        elif line.startswith("#"):
            line = re.sub(r'URI="([^"]+)"',
                          lambda m: m.group(0) if m.group(1).startswith("data:")
                          else 'URI="%s"' % urljoin(url, m.group(1)), line)
        else:
            line = urljoin(url, line)
        out.append(line)
    if "#EXT-X-PLAYLIST-TYPE" not in text:
        out.insert(1, "#EXT-X-PLAYLIST-TYPE:VOD")
    if "#EXT-X-ENDLIST" not in text:
        out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"


def license_for(adam_id, key_uri, challenge):
    body = {
        "challenge": base64.b64encode(challenge).decode(),
        "key-system": "com.widevine.alpha",
        "uri": key_uri,
        "adamId": str(adam_id),
        "isLibrary": False,
        "user-initiated": True,
    }
    r = requests.post(LICENSE, json=body, headers=_headers(), timeout=20)
    j = r.json()
    if "license" not in j:
        raise RuntimeError("Licencia rechazada: %s" % json.dumps(j)[:300])
    return base64.b64decode(j["license"])


def check_token(token):
    """Storefront si el Media-User-Token sirve; "" si Apple lo rechaza; None si no se pudo comprobar."""
    try:
        h = _headers(token)
        r = requests.get(API + "/v1/me/storefront", headers=h, timeout=20)
    except Exception as e:
        log("no pude comprobar el token: %s" % e)
        return None
    if r.status_code == 200:
        try:
            return r.json()["data"][0]["id"]
        except Exception:
            return None
    return ""


# ---------------------------------------------------------------- reproducción nativa: HLS de Apple -> DASH
def _parse_playlist(url):
    text = requests.get(url, headers={"User-Agent": UA}, timeout=20).text
    init, kid, segs = None, None, []
    nxt, pending, dur = 0, None, None
    for line in (l.strip() for l in text.splitlines()):
        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            br = re.search(r'BYTERANGE="(\d+)(?:@(\d+))?"', line)
            rng = None
            if br:
                off = int(br.group(2) or 0)
                rng = (off, off + int(br.group(1)) - 1)
            init = {"url": urljoin(url, m.group(1)), "range": rng}
        elif line.startswith("#EXT-X-KEY"):
            m = re.search(r'URI="data:;base64,([^"]+)"', line)
            if m:
                kid = base64.b64decode(m.group(1))
        elif line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line.startswith("#EXT-X-BYTERANGE:"):
            m = re.match(r"#EXT-X-BYTERANGE:(\d+)(?:@(\d+))?", line)
            off = int(m.group(2)) if m.group(2) else nxt
            pending = (off, off + int(m.group(1)) - 1)
            nxt = pending[1] + 1
        elif line and not line.startswith("#"):
            segs.append({"url": urljoin(url, line), "dur": dur or 0.0, "range": pending})
            pending, dur = None, None
    return {"init": init, "kid": kid, "segs": segs}


def _audio_params(pl):
    """Frecuencia y canales leídos del segmento de inicialización (por defecto 44100 Hz, estéreo)."""
    try:
        init = pl["init"]
        h = {"User-Agent": UA}
        if init["range"]:
            h["Range"] = "bytes=%d-%d" % init["range"]
        data = requests.get(init["url"], headers=h, timeout=20).content
        for tag in (b"enca", b"mp4a"):
            i = data.find(tag)
            if i >= 0 and len(data) >= i + 4 + 26:
                c = i + 4
                ch = struct.unpack(">H", data[c + 16:c + 18])[0]
                sr = struct.unpack(">H", data[c + 24:c + 26])[0]
                if ch and sr:
                    return sr, ch
    except Exception as e:
        log("no pude leer los parámetros de audio: %s" % e)
    return 44100, 2


def build_mpd(url):
    """Convierte la lista HLS de Apple en un MPD con Widevine, para el reproductor de música nativo."""
    pl = _parse_playlist(url)
    if not pl["segs"] or not pl["init"] or not pl["kid"]:
        raise RuntimeError("lista HLS sin segmentos, inicio o clave")
    sr, ch = _audio_params(pl)
    segs = pl["segs"]
    total = sum(sg["dur"] for sg in segs)
    seg_ms = int(round(segs[0]["dur"] * 1000)) or 10000
    rng = lambda r: ' range="%d-%d"' % r if r else ""
    mrng = lambda r: ' mediaRange="%d-%d"' % r if r else ""
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" '
        'profiles="urn:mpeg:dash:profile:isoff-main:2011" type="static" '
        'mediaPresentationDuration="PT%.3fS" minBufferTime="PT2S">' % total,
        '<Period id="1" start="PT0S">',
        '<AdaptationSet id="1" contentType="audio" mimeType="audio/mp4" segmentAlignment="true" lang="und">',
        '<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc" '
        'cenc:default_KID="%s"/>' % uuid.UUID(bytes=pl["kid"]),
        '<ContentProtection schemeIdUri="urn:uuid:%s"><cenc:pssh>%s</cenc:pssh></ContentProtection>'
        % (WV_UUID, _pssh_b64(pl["kid"])),
        '<Representation id="1" codecs="mp4a.40.2" audioSamplingRate="%d" bandwidth="256000">' % sr,
        '<AudioChannelConfiguration schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" '
        'value="%d"/>' % ch,
        '<SegmentList timescale="1000" duration="%d">' % seg_ms,
        '<Initialization sourceURL=%s%s/>' % (quoteattr(pl["init"]["url"]), rng(pl["init"]["range"])),
    ]
    for sg in segs:
        out.append('<SegmentURL media=%s%s/>' % (quoteattr(sg["url"]), mrng(sg["range"])))
    out += ["</SegmentList>", "</Representation>", "</AdaptationSet>", "</Period>", "</MPD>"]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- experimental: informar de reproducciones
ACTIVITY = "https://universal-activity-service.itunes.apple.com/play"


def _container(ctx):
    """Contexto de reproducción -> (container-ids, container-type, feature-name), o None.

    ctx: "alb:<álbum de la biblioteca>", "pl:<playlist de la biblioteca>:<id global>",
    "cat:<álbum del catálogo>" o "plc:<playlist del catálogo>" (este último, deducido y sin verificar).
    """
    kind, _, rest = (ctx or "").partition(":")
    ids = rest.split(":")
    if kind == "alb" and ids[0]:
        return {"cloud-album-id": ids[0]}, 3, "home / grouping / album_detail"
    if kind == "pl" and ids[0]:
        c = {"universal-library-id": ids[0]}
        if len(ids) > 1 and ids[1]:
            c["global-playlist-id"] = ids[1]
        return c, 2, "home / grouping"
    if kind == "cat" and ids[0]:
        return {"album-adam-id": ids[0]}, 3, "new / artist_detail"
    if kind == "plc" and ids[0]:
        return {"global-playlist-id": ids[0]}, 2, "home / grouping"
    return None


def report_play(adam_id, lib_id, event, start_ms, end_ms, duration_ms, reason=0, hint=0, ctx=""):
    """Evento de reproducción como el del reproductor web.

    event 1 = empieza la pista; event 0 = termina (con end_ms y reason: 1 fin natural, 2 salto, 3 parada).
    """
    ids = {"subscription-adam-id": str(adam_id)}
    if lib_id:
        ids["cloud-id"] = lib_id
    cont = _container(ctx)
    ev = {
        "build-version": "AppleMusic/1.0 Linux/0.0 model/Linux x86_64 build/2646.9.0-external",
        "developer-token": developer_token(),
        "event-type": event,
        "feature-name": cont[2] if cont else "search / search_results",
        "ids": ids,
        "internal-build": False,
        "media-duration-in-milliseconds": int(duration_ms),
        "media-type": 0,
        "offline": False,
        "persistent-id": secrets.token_hex(8),
        "play-mode": {"auto-play-mode": 1, "repeat-play-mode": 1, "shuffle-play-mode": 1},
        "private-enabled": False,
        "sb-enabled": True,
        "siri-initiated": False,
        "source-type": 16,
        "start-position-in-milliseconds": int(start_ms),
        "store-front": storefront(),
        "type": 1,
        "user-agent": UA,
        "user-token": addon().getSetting("media_user_token").strip(),
        "utc-offset-in-seconds": time.localtime().tm_gmtoff,
        "milliseconds-since-play": 0,
    }
    if cont:
        ev["container-ids"], ev["container-type"] = cont[0], cont[1]
    else:  # canción suelta: la web manda tipo 0 y ningún container-ids
        ev["container-type"] = 0
    if event == 1:
        ev["event-reason-hint-type"] = hint
    else:
        # el reproductor web redondea a segundos, salvo en el final natural; nunca pasa de la duración
        pos = int(end_ms) if reason == 1 else int(round(end_ms / 1000.0)) * 1000
        if duration_ms:
            pos = min(pos, int(duration_ms))
        ev["end-position-in-milliseconds"] = pos
        ev["end-reason-type"] = reason
    body = {"client_id": "JSCLIENT", "event_type": "JSPLAY", "data": [ev]}
    r = requests.post(ACTIVITY, json=body, headers=dict(_headers(), **{"Content-Type": "application/json"}),
                      timeout=15)
    log("actividad %s evento %s: HTTP %s %s | respuesta: %s"
        % (adam_id, event, r.status_code, r.reason, r.text[:150] or "(vacía)"))
    return r.status_code
