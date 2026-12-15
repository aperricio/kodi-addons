import os
import sys
from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs

from resources.lib import api

HANDLE = int(sys.argv[1])
BASE = sys.argv[0]

TRACKS = {
    "album": "/v1/catalog/{sf}/albums/{id}/tracks",
    "playlist": "/v1/catalog/{sf}/playlists/{id}/tracks",
    "library-album": "/v1/me/library/albums/{id}/tracks",
    "library-playlist": "/v1/me/library/playlists/{id}/tracks",
    "artist": "/v1/catalog/{sf}/artists/{id}/albums",
    "library-artist": "/v1/me/library/artists/{id}/albums",
}
# tipo de la API -> (tipo para abrirlo, contenido de Kodi)
KINDS = {
    "albums": ("album", "albums"),
    "library-albums": ("library-album", "albums"),
    "playlists": ("playlist", "albums"),
    "library-playlists": ("library-playlist", "albums"),
    "artists": ("artist", "artists"),
    "library-artists": ("library-artist", "artists"),
}
SONGS = ("songs", "library-songs")


def link(**kw):
    return BASE + "?" + urlencode(kw)


# ---------------------------------------------------------------- carátulas
def artwork(a, size=600):
    if not a or not a.get("url"):
        return {}
    u = a["url"].replace("{w}", str(size)).replace("{h}", str(size))
    return {"thumb": u, "icon": u, "poster": u, "fanart": u}


def item_art(it):
    a = it.get("attributes", {}).get("artwork")
    if not a:  # artistas de biblioteca: la imagen está en el catálogo
        cat = it.get("relationships", {}).get("catalog", {}).get("data", [])
        if cat:
            a = cat[0].get("attributes", {}).get("artwork")
    return artwork(a)


# ---------------------------------------------------------------- elementos
def add_folder(label, icon=None, **kw):
    li = xbmcgui.ListItem(label)
    if icon:
        li.setArt({"icon": icon, "thumb": icon})
    xbmcplugin.addDirectoryItem(HANDLE, link(**kw), li, True)


def song_entry(item, ctx="", lib=""):
    """(enlace, ListItem) de una canción reproducible, o None si no se puede reproducir."""
    at = item.get("attributes", {})
    pp = at.get("playParams", {})
    adam = pp.get("catalogId") or pp.get("reportingId") or pp.get("id")
    if not adam:
        return None
    li = xbmcgui.ListItem(at.get("name", "?"))
    tag = li.getMusicInfoTag()
    tag.setTitle(at.get("name", ""))
    tag.setArtist(at.get("artistName", ""))
    tag.setAlbum(at.get("albumName", ""))
    if at.get("durationInMillis"):
        tag.setDuration(int(at["durationInMillis"] / 1000))
    if at.get("trackNumber"):
        tag.setTrack(at["trackNumber"])
    yr = (at.get("releaseDate") or "")[:4]
    if yr.isdigit():
        tag.setYear(int(yr))
    tag.setMediaType("song")
    li.setArt(item_art(item))
    li.setProperty("IsPlayable", "true")
    kw = {"action": "play", "id": adam}
    lib = lib or str(pp.get("id", ""))
    if lib.startswith("i."):
        kw["lib"] = lib
    if at.get("durationInMillis"):
        kw["ms"] = at["durationInMillis"]
    if ctx:
        kw["ctx"] = ctx
    return link(**kw), li, adam, kw.get("lib", "")


def queue_menu(**kw):
    """Entradas del menú contextual para añadir a la cola de reproducción de Kodi."""
    return [("Añadir a la cola", "RunPlugin(%s)" % link(action="queue", mode="end", **kw)),
            ("Reproducir a continuación", "RunPlugin(%s)" % link(action="queue", mode="next", **kw))]


def add_song(item, ctx=""):
    e = song_entry(item, ctx)
    if not e:
        return
    url, li, adam, lib = e
    kw = {"kind": "song", "id": adam}
    if lib:
        kw["lib"] = lib
    if ctx:
        kw["ctx"] = ctx
    li.addContextMenuItems(queue_menu(**kw))
    xbmcplugin.addDirectoryItem(HANDLE, url, li, False)


def add_collection(it):
    at = it.get("attributes", {})
    kind, content = KINDS[it["type"]]
    name = at.get("name", "?")
    sub = at.get("artistName") or at.get("curatorName") or ""
    li = xbmcgui.ListItem(name)
    tag = li.getMusicInfoTag()
    if content == "artists":
        tag.setArtist(name)
        tag.setMediaType("artist")
    else:
        if sub:
            li.setLabel2(sub)
        tag.setTitle(name)
        tag.setAlbum(name)
        tag.setArtist(sub)
        tag.setMediaType("album")
        yr = (at.get("releaseDate") or "")[:4]
        if yr.isdigit():
            tag.setYear(int(yr))
    li.setArt(item_art(it))
    kw = {"action": "tracks", "kind": kind, "id": it["id"]}
    gid = at.get("playParams", {}).get("globalId")
    if gid:
        kw["gid"] = gid
    if content != "artists":
        li.addContextMenuItems(queue_menu(kind=kind, id=it["id"], **({"gid": gid} if gid else {})))
    xbmcplugin.addDirectoryItem(HANDLE, link(**kw), li, True)


def render(items, nxt=None, ctx=""):
    types = {it.get("type") for it in items}
    if types and types <= set(SONGS):
        content = "songs"
    elif types and types <= {"albums", "library-albums", "playlists", "library-playlists"}:
        content = "albums"
    elif types and types <= {"artists", "library-artists"}:
        content = "artists"
    else:
        content = "files"
    xbmcplugin.setContent(HANDLE, content)
    for it in items:
        t = it.get("type")
        if t in SONGS:
            add_song(it, ctx)
        elif t in KINDS:
            add_collection(it)
    if nxt:
        add_folder("Siguiente página >>", action="page", path=nxt, ctx=ctx)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    if content != "songs":
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL_IGNORE_THE)
    xbmcplugin.endOfDirectory(HANDLE)
    vid = api.addon().getSetting("view_id").strip()
    if vid.isdigit() and content in ("albums", "artists"):
        xbmc.executebuiltin("Container.SetViewMode(%s)" % vid)


def fetch_all(path, params=None, pages=5):
    d = api.call(path, params)
    items, nxt, n = d.get("data", []), d.get("next"), 1
    while nxt and n < pages:
        d = api.call(nxt)
        items += d.get("data", [])
        nxt = d.get("next")
        n += 1
    return items, nxt


# ---------------------------------------------------------------- pantallas
def root():
    icon = os.path.join(api.addon().getAddonInfo("path"), "icon.png")
    add_folder("Playlists", icon, action="lib", what="playlists")
    add_folder("Álbumes", icon, action="lib", what="albums")
    add_folder("Artistas", icon, action="lib", what="artists")
    add_folder("Canciones", icon, action="lib", what="songs")
    add_folder("Recomendaciones", icon, action="recs")
    add_folder("Reproducciones recientes", icon, action="recents")
    add_folder("Historial de reproducción", icon, action="recent")
    add_folder("Buscar", icon, action="search")
    xbmcplugin.endOfDirectory(HANDLE)


def library(what):
    params = {"limit": 100}
    if what == "artists":
        params["include"] = "catalog"
    if what == "songs":
        d = api.call("/v1/me/library/songs", params)
        render(d.get("data", []), d.get("next"))
    else:
        items, nxt = fetch_all("/v1/me/library/" + what, params)
        render(items, nxt)


def recs():
    d = api.call("/v1/me/recommendations", {"limit": 10})
    items = []
    for grp in d.get("data", []):
        items += grp.get("relationships", {}).get("contents", {}).get("data", [])
    render(items)


def recents():
    """Lo mismo que «Recientes» en Apple Music: álbumes y playlists (las emisoras no se muestran)."""
    items, nxt = fetch_all("/v1/me/recent/played", {"limit": 10}, pages=3)
    render(items, nxt)


def recent():
    """Últimas canciones oídas: sirve para comprobar si Apple ha registrado una reproducción."""
    items, nxt = fetch_all("/v1/me/recent/played/tracks", {"limit": 30}, pages=2)
    render(items, nxt)


def search():
    term = xbmcgui.Dialog().input("Buscar en Apple Music")
    if not term:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    for label, kind in (("Canciones", "songs"), ("Álbumes", "albums"),
                        ("Artistas", "artists"), ("Playlists", "playlists")):
        add_folder("%s: %s" % (label, term), action="sr", term=term, kind=kind)
    xbmcplugin.endOfDirectory(HANDLE)


def search_results(term, kind):
    d = api.call("/v1/catalog/%s/search" % api.storefront(),
                 {"term": term, "limit": 25, "types": kind})
    render(d.get("results", {}).get(kind, {}).get("data", []))


def make_ctx(kind, oid, gid=""):
    """Contexto de reproducción que se envía a Apple, según de dónde vengan las canciones."""
    if kind == "library-album":
        return "alb:%s" % oid
    if kind == "library-playlist":
        return "pl:%s:%s" % (oid, gid)
    if kind == "album":
        return "cat:%s" % oid
    if kind == "playlist":
        return "plc:%s" % oid
    return ""


def tracks(kind, oid, gid=""):
    path = TRACKS[kind].format(sf=api.storefront(), id=oid)
    if kind in ("artist", "library-artist"):
        if kind == "artist":
            add_folder("Canciones destacadas", action="topsongs", id=oid)
        items, nxt = fetch_all(path, {"limit": 25}, pages=4)
    else:
        items, nxt = fetch_all(path, {"limit": 100}, pages=3)
    ctx = make_ctx(kind, oid, gid)
    render(items, nxt, ctx)


def queue(mode, kind, oid, gid="", lib="", ctx=""):
    """Añade canciones a la cola de música de Kodi: al final (end) o justo después de la actual (next)."""
    dlg = xbmcgui.Dialog()
    if kind == "song":
        d = api.call("/v1/catalog/%s/songs/%s" % (api.storefront(), oid))
        entries = [song_entry(i, ctx, lib) for i in d.get("data", [])]
    else:
        items, _ = fetch_all(TRACKS[kind].format(sf=api.storefront(), id=oid), {"limit": 100}, pages=3)
        c = make_ctx(kind, oid, gid)
        entries = [song_entry(i, c) for i in items if i.get("type") in SONGS]
    entries = [e for e in entries if e]
    if not entries:
        dlg.notification("Apple Music", "No hay canciones que añadir", xbmcgui.NOTIFICATION_INFO, 3000)
        return
    pl = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
    base = -1
    if mode == "next" and xbmc.Player().isPlaying() and pl.getposition() >= 0:
        base = pl.getposition() + 1
    for i, (url, li, _, _) in enumerate(entries):
        pl.add(url, li, base + i if base >= 0 else -1)
    word = "a continuación" if base >= 0 else "a la cola"
    dlg.notification("Apple Music", "%d canción(es) añadidas %s" % (len(entries), word),
                     xbmcgui.NOTIFICATION_INFO, 3000)


def top_songs(oid):
    d = api.call("/v1/catalog/%s/artists/%s/view/top-songs" % (api.storefront(), oid), {"limit": 20})
    render(d.get("data", []))


def ensure_widevine(protocol):
    """Comprueba (e instala si falta) inputstream.adaptive y Widevine, como hacen otros complementos."""
    try:
        from inputstreamhelper import Helper
    except ImportError:
        api.log("inputstreamhelper no está instalado; se asume que Widevine ya está listo")
        return True
    try:
        return bool(Helper(protocol, drm="com.widevine.alpha").check_inputstream())
    except Exception as e:
        api.log("error en inputstreamhelper: %s" % e)
        return True


PLAYER_RULES = """<rule name="applemusic-url" filename=".*127\\.0\\.0\\.1:%d.*" player="VideoPlayer"/>
    <rule name="applemusic-mime" mimetypes="application/vnd.apple.mpegurl" player="VideoPlayer"/>""" % api.PORT


def _rules_path():
    return xbmcvfs.translatePath("special://profile/playercorefactory.xml")


def _rules_installed(path):
    try:
        with open(path, encoding="utf-8") as f:
            return "applemusic-url" in f.read()
    except OSError:
        return False


def _install_rules(path):
    """Crea (o fusiona, con copia de seguridad) la regla que fuerza el reproductor de vídeo."""
    import shutil
    import time
    import xml.etree.ElementTree as ET
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write('<playercorefactory>\n  <rules action="prepend">\n    %s\n  </rules>\n</playercorefactory>\n'
                    % PLAYER_RULES)
        return True
    shutil.copy2(path, "%s.bak-%d" % (path, int(time.time())))
    tree = ET.parse(path)
    root = tree.getroot()
    if root.tag != "playercorefactory":
        return False
    block = ET.fromstring("<x>%s</x>" % PLAYER_RULES)
    rules = next((r for r in root.findall("rules") if r.get("action") == "prepend"), None)
    if rules is None:
        rules = ET.Element("rules", {"action": "prepend"})
        root.insert(0, rules)
    for r in list(block):
        rules.append(r)
    ET.indent(tree)
    tree.write(path, encoding="utf-8", xml_declaration=False)
    return True


def ensure_player_rules():
    """Kodi necesita una regla de reproductor para este complemento (se pide permiso para crearla)."""
    path = _rules_path()
    win = xbmcgui.Window(10000)
    dlg = xbmcgui.Dialog()
    if _rules_installed(path):
        if win.getProperty("applemusic.rules_pending") == "1":
            if dlg.yesno("Apple Music", "La regla ya está creada, pero Kodi la lee al arrancar. "
                                        "¿Cerrar Kodi ahora para que se aplique?",
                         nolabel="Más tarde", yeslabel="Cerrar Kodi"):
                xbmc.executebuiltin("Quit")
            return False
        return True
    if not dlg.yesno("Apple Music",
                     "Para reproducir, Kodi necesita una regla de reproductor, solo para este complemento. "
                     "¿Crearla ahora? Si ya tienes un playercorefactory.xml, se hará una copia de seguridad.",
                     nolabel="Ahora no", yeslabel="Crear"):
        return False
    try:
        ok = _install_rules(path)
    except Exception as e:
        api.log("no pude crear la regla: %s" % e)
        ok = False
    if not ok:
        dlg.ok("Apple Music", "No he podido crear la regla automáticamente. Consulta el README para hacerlo a mano.")
        return False
    win.setProperty("applemusic.rules_pending", "1")
    if dlg.yesno("Apple Music", "Regla creada. Hay que reiniciar Kodi para que se aplique. ¿Cerrarlo ahora?",
                 nolabel="Más tarde", yeslabel="Cerrar Kodi"):
        xbmc.executebuiltin("Quit")
    return False


def native_hint():
    """Una sola vez: si el reproductor nativo falla en este sistema, dice cómo cambiar de modo."""
    flag = os.path.join(api.profile_dir(), "native_hint")
    if os.path.exists(flag):
        return
    open(flag, "w").close()
    xbmcgui.Dialog().notification(
        "Apple Music", "Si las canciones saltan sin sonar, desactiva el reproductor nativo en los ajustes.",
        xbmcgui.NOTIFICATION_INFO, 8000)


def play(adam, lib="", ms="", ctx=""):
    native = api.addon().getSettingBool("native_player")
    if not ensure_widevine("mpd" if native else "hls"):
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    if native:
        native_hint()
    elif not ensure_player_rules():
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    try:
        url, key_uris = api.playback(adam)
    except Exception as e:
        api.log("fallo al preparar %s: %s" % (adam, e))
        xbmcgui.Dialog().notification("Apple Music", str(e)[:120], xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    lic = "http://127.0.0.1:%d/license?%s" % (
        api.PORT, urlencode([("adam", adam)] + [("uri", u) for u in key_uris]))
    route = "dash" if native else "master"
    query = urlencode({"url": url, "adam": adam, "lib": lib, "ms": ms, "ctx": ctx})
    li = xbmcgui.ListItem(path="http://127.0.0.1:%d/%s?%s" % (api.PORT, route, query))
    li.setProperty("inputstream", "inputstream.adaptive")
    li.setProperty("inputstream.adaptive.manifest_type", "mpd" if native else "hls")
    li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
    li.setProperty("inputstream.adaptive.license_key",
                   lic + "|Content-Type=application/octet-stream|R{SSM}|R")
    li.setMimeType("application/dash+xml" if native else "application/vnd.apple.mpegurl")
    li.setContentLookup(False)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def do_import():
    """Importa el media-user-token desde un navegador. Devuelve True si queda configurado."""
    from resources.lib import browsers
    dlg = xbmcgui.Dialog()
    found = browsers.find_tokens()
    if not found:
        dlg.ok("Apple Music",
               "No he encontrado una sesión de Apple Music en Firefox, Chrome, Chromium, Brave ni Vivaldi.\n"
               "Entra en music.apple.com con tu cuenta, y vuelve a intentarlo. "
               "Si usas otro navegador, copia la cookie media-user-token a mano en los ajustes.")
        return False
    unchecked = None
    for label, tok in found:
        sf = api.check_token(tok)
        if sf:
            api.addon().setSetting("media_user_token", tok)
            api.addon().setSetting("storefront", sf.lower())
            dlg.ok("Apple Music", "Sesión importada desde %s.\nTienda detectada: %s." % (label, sf.upper()))
            return True
        if sf is None and unchecked is None:
            unchecked = (label, tok)
    if unchecked:
        api.addon().setSetting("media_user_token", unchecked[1])
        dlg.ok("Apple Music", "He guardado la sesión de %s, pero no he podido comprobarla "
                              "(¿sin conexión?). Si no carga, repite la importación." % unchecked[0])
        return True
    dlg.ok("Apple Music",
           "He encontrado sesiones, pero Apple no las acepta (caducadas o sin suscripción activa).\n"
           "Entra de nuevo en music.apple.com y repite la importación.")
    return False


def ensure_login():
    if api.addon().getSetting("media_user_token").strip():
        return True
    yes = xbmcgui.Dialog().yesno(
        "Apple Music",
        "Falta iniciar sesión. ¿Quieres importar tu sesión desde el navegador "
        "(Firefox, Chrome, Chromium, Brave, Vivaldi)? Debes haber entrado antes en music.apple.com.",
        nolabel="Pegar a mano", yeslabel="Importar")
    if yes:
        return do_import()
    api.addon().openSettings()
    return False


def router():
    p = dict(parse_qsl(sys.argv[2][1:]))
    a = p.get("action")
    if a == "import_token":
        do_import()
        return
    if not ensure_login():
        if HANDLE >= 0:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    try:
        if a is None:
            root()
        elif a == "lib":
            library(p["what"])
        elif a == "page":
            d = api.call(p["path"])
            render(d.get("data", []), d.get("next"), p.get("ctx", ""))
        elif a == "tracks":
            tracks(p["kind"], p["id"], p.get("gid", ""))
        elif a == "queue":
            queue(p["mode"], p["kind"], p["id"], p.get("gid", ""), p.get("lib", ""), p.get("ctx", ""))
        elif a == "topsongs":
            top_songs(p["id"])
        elif a == "recs":
            recs()
        elif a == "recents":
            recents()
        elif a == "recent":
            recent()
        elif a == "search":
            search()
        elif a == "sr":
            search_results(p["term"], p["kind"])
        elif a == "play":
            play(p["id"], p.get("lib", ""), p.get("ms", ""), p.get("ctx", ""))
    except Exception as e:
        api.log("error en %s: %s" % (a, e))
        xbmcgui.Dialog().notification("Apple Music", str(e)[:120], xbmcgui.NOTIFICATION_ERROR)
        if a not in ("play", "queue") and HANDLE >= 0:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


router()
