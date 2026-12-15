"""Busca el media-user-token de music.apple.com en los navegadores instalados.

Solo lee UNA cookie (media-user-token, dominio apple.com), solo cuando el usuario
lo pide, y no guarda ni envía nada más. Firefox funciona en cualquier sistema;
los navegadores basados en Chromium, en Linux.
"""
import glob
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile

from resources.lib import api

HOME = os.path.expanduser("~")
COOKIE = "media-user-token"
TOKEN_RE = re.compile(r"[\w\-+/=.%]{60,}")

FIREFOX = {
    "Firefox": [".mozilla/firefox", ".config/mozilla/firefox",
                "snap/firefox/common/.mozilla/firefox",
                ".var/app/org.mozilla.firefox/.mozilla/firefox"],
    "LibreWolf": [".librewolf", ".var/app/io.gitlab.librewolf-community/.librewolf"],
}
# nombre -> (carpetas de datos, nombre en el llavero)
CHROMIUM = {
    "Chrome": ([".config/google-chrome", ".var/app/com.google.Chrome/config/google-chrome"], "Chrome"),
    "Chromium": ([".config/chromium", "snap/chromium/common/chromium",
                  ".var/app/org.chromium.Chromium/config/chromium"], "Chromium"),
    "Brave": ([".config/BraveSoftware/Brave-Browser",
               ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser"], "Brave"),
    "Vivaldi": ([".config/vivaldi", ".var/app/com.vivaldi.Vivaldi/config/vivaldi"], "Vivaldi"),
    "Edge": ([".config/microsoft-edge"], "Microsoft Edge"),
}


# ---------------------------------------------------------------- utilidades
def _query(db_path, sql, args=()):
    """Consulta una copia temporal de la base de datos (el navegador puede tenerla bloqueada)."""
    tmp = tempfile.mkdtemp(prefix="am_")
    try:
        base = os.path.basename(db_path)
        for suf in ("", "-wal", "-shm", "-journal"):
            if os.path.exists(db_path + suf):
                shutil.copy2(db_path + suf, os.path.join(tmp, base + suf))
        con = sqlite3.connect(os.path.join(tmp, base))
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()
    except Exception as e:
        api.log("no pude leer %s: %s" % (db_path, e))
        return []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _aes_cbc_decrypt(key, iv, data):
    try:
        from Crypto.Cipher import AES  # opcional (script.module.pycryptodome)
    except ImportError:
        AES = None
    if AES:
        pt = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
        pad = pt[-1]
        if not 1 <= pad <= 16:
            raise ValueError("relleno incorrecto")
        return pt[:-pad]
    p = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex()],
                       input=data, capture_output=True, timeout=10)
    if p.returncode != 0:
        raise ValueError("openssl no pudo descifrar")
    return p.stdout


def _parse_secret_tool(text, label):
    out, cur = [], {}
    for line in text.splitlines() + ["["]:
        if line.startswith("["):
            if cur.get("label") == label and cur.get("secret"):
                out.append(cur["secret"])
            cur = {}
        elif " = " in line:
            k, v = line.split(" = ", 1)
            cur[k.strip()] = v
    return out


def _passwords(keyname):
    """Contraseñas posibles con las que Chromium cifra sus cookies en Linux."""
    pw = []
    for schema in ("chrome_libsecret_os_crypt_password_v2", "chrome_libsecret_os_crypt_password_v1"):
        try:
            r = subprocess.run(["secret-tool", "search", "--all", "xdg:schema", schema],
                               capture_output=True, text=True, timeout=15)
            pw += _parse_secret_tool(r.stdout, keyname + " Safe Storage")
        except (OSError, subprocess.SubprocessError):
            break
    pw += ["peanuts", ""]  # "peanuts" es la clave por defecto cuando no hay llavero
    return list(dict.fromkeys(pw))


def _decrypt(enc, host, passwords):
    if enc[:3] not in (b"v10", b"v11"):
        return None
    for pw in passwords:
        key = hashlib.pbkdf2_hmac("sha1", pw.encode(), b"saltysalt", 1, 16)
        try:
            pt = _aes_cbc_decrypt(key, b" " * 16, enc[3:])
        except Exception:
            continue
        digest = hashlib.sha256(host.encode()).digest()
        if pt.startswith(digest):  # Chromium reciente antepone un hash del dominio
            pt = pt[32:]
        try:
            s = pt.decode("ascii")
        except UnicodeDecodeError:
            continue
        if TOKEN_RE.fullmatch(s):
            return s
    return None


# ---------------------------------------------------------------- navegadores
def _firefox():
    out = []
    for name, roots in FIREFOX.items():
        for root in roots:
            for db in sorted(glob.glob(os.path.join(HOME, root, "*", "cookies.sqlite"))):
                rows = _query(db, "SELECT value FROM moz_cookies WHERE name=? AND host LIKE '%apple.com' "
                                  "ORDER BY expiry DESC", (COOKIE,))
                out += [(name, v) for (v,) in rows if v]
    return out


def _chromium():
    out = []
    for name, (roots, keyname) in CHROMIUM.items():
        pw = None
        for root in roots:
            base = os.path.join(HOME, root)
            profiles = glob.glob(os.path.join(base, "Default")) + sorted(glob.glob(os.path.join(base, "Profile *")))
            for prof in profiles:
                for rel in ("Network/Cookies", "Cookies"):
                    db = os.path.join(prof, rel)
                    if not os.path.isfile(db):
                        continue
                    rows = _query(db, "SELECT host_key, value, encrypted_value FROM cookies "
                                      "WHERE name=? AND host_key LIKE '%apple.com' "
                                      "ORDER BY expires_utc DESC", (COOKIE,))
                    for host, val, enc in rows:
                        tok = val or None
                        if not tok and enc:
                            if pw is None:
                                pw = _passwords(keyname)
                            tok = _decrypt(bytes(enc), host, pw)
                        if tok:
                            out.append(("%s (%s)" % (name, os.path.basename(prof)), tok))
    return out


def find_tokens():
    """Lista de (navegador, token) sin repetidos, en orden de preferencia."""
    seen, out = set(), []
    for label, tok in _firefox() + _chromium():
        if tok not in seen:
            seen.add(tok)
            out.append((label, tok))
    api.log("sesiones encontradas en navegadores: %s" % (", ".join(l for l, _ in out) or "ninguna"))
    return out
