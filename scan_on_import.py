#!/usr/bin/python3
"""Webhook receiver: Radarr/Sonarr import -> Jellyfin scan.

Scan immediat a l'import, puis le worker surveille le dossier :
des qu'un NOUVEAU fichier media apparait (imports en rafale) OU qu'un
sous-titre sidecar (Bazarr) arrive, il re-scanne immediatement.
Seul le meme contenu est ignore (dedup par chemin).

Configuration : fichier `media-webhook.conf` (cle=valeur) a cote du script,
ou variables d'environnement du meme nom (l'env est prioritaire).
Voir media-webhook.conf.example.
"""
import datetime
import glob
import os
import http.server
import json
import subprocess
import threading
import time
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("MEDIA_WEBHOOK_CONFIG",
                             os.path.join(SCRIPT_DIR, "media-webhook.conf"))


def _load_conf(path):
    conf = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return conf


_CONF = _load_conf(CONFIG_FILE)


def cfg(name, default=None):
    """Priorite : variable d'environnement > fichier de config > defaut."""
    return os.environ.get(name) or _CONF.get(name) or default


# --- configuration -----------------------------------------------------
PORT = int(cfg("PORT", "8199"))
LOG = cfg("LOG_FILE", os.path.join(SCRIPT_DIR, "webhook.log"))
STATE_DIR = cfg("STATE_DIR", SCRIPT_DIR)
MOVIES_SEEN = os.path.join(STATE_DIR, ".movies_seen.json")

JF_BASE = cfg("JF_BASE_URL", "http://localhost:8096")
JF_URL = JF_BASE + "/Library/Refresh"
JF_AUTH = JF_BASE + "/Users/AuthenticateByName"
JF_USER, JF_PASS = cfg("JF_USER"), cfg("JF_PASS")
TOKEN_FILE = cfg("JF_TOKEN_FILE", os.path.join(SCRIPT_DIR, "jf_token"))

RADARR_URL = cfg("RADARR_URL", "http://localhost:7878")
RADARR_KEY = cfg("RADARR_API_KEY")
SONARR_URL = cfg("SONARR_URL", "http://localhost:8989")
SONARR_KEY = cfg("SONARR_API_KEY")

DISCORD_URL_FILE = cfg("DISCORD_URL_FILE",
                       os.path.join(SCRIPT_DIR, "discord_webhook_url"))
DISCORD_USERNAME = cfg("DISCORD_USERNAME", "Media Server")

SUB_TIMEOUT_S = 15 * 60      # duree max de surveillance d'un dossier
UTC = datetime.timezone.utc
POLL_S = 20
DEDUP_S = 120
MEDIA_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mpg", ".mpeg", ".iso", ".strm"}

lock = threading.Lock()
recent = {}  # path -> timestamp du dernier traitement


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def discord_notify(title, desc):
    """Notification Discord (meilleur effort, jamais bloquante)."""
    try:
        url = cfg("DISCORD_URL")
        if not url:
            with open(DISCORD_URL_FILE) as f:
                url = f.read().strip()
        if not url:
            return
        payload = json.dumps({
            "username": DISCORD_USERNAME,
            "embeds": [{"title": title, "description": desc, "color": 5763719}],  # vert
        }).encode()
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "User-Agent": "Media-Webhook/1.0"})
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        log(f"discord_notify KO: {e}")


def count_media(path):
    n = 0
    for _root, _dirs, files in os.walk(path):
        for f in files:
            if os.path.splitext(f)[1].lower() in MEDIA_EXTS:
                n += 1
    return n


def jf_scan(reason):
    token = ""
    try:
        with open(TOKEN_FILE) as f:
            token = f.read().split("=", 1)[1].strip()
    except OSError:
        pass
    code = subprocess.run(
        ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST", JF_URL,
         "-H", f"Authorization: MediaBrowser Token={token}"], timeout=30, capture_output=True, text=True).stdout
    if code != "204":
        # token expire -> re-auth puis retry
        out = subprocess.run(
            ["curl", "-s", "-X", "POST", JF_AUTH, "-H", "Content-Type: application/json",
             "-H", 'Authorization: MediaBrowser Client="vibe", Device="webhook", DeviceId="webhook1", Version="1.0"',
             "-d", json.dumps({"Username": JF_USER, "Pw": JF_PASS})], timeout=30, capture_output=True, text=True).stdout
        token = json.loads(out).get("AccessToken", "")
        with open(TOKEN_FILE, "w") as f:
            f.write(f"TOKEN={token}")
        code = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST", JF_URL,
             "-H", f"Authorization: MediaBrowser Token={token}"], timeout=30, capture_output=True, text=True).stdout
    log(f"SCAN jellyfin ({reason}) -> HTTP {code}")


def extract_path(payload):
    for key in ("movie", "series"):
        obj = payload.get(key)
        if isinstance(obj, dict):
            for pkey in ("folderPath", "path"):
                if obj.get(pkey):
                    return obj[pkey]
    return None


def worker(payload):
    path = extract_path(payload) or "?"
    title = (payload.get("movie") or payload.get("series") or {}).get("title", payload.get("eventType", "?"))
    log(f"EVENT {payload.get('eventType')} | {title} | {path}")
    if payload.get("eventType") == "Download":
        discord_notify("📦 Nouveau contenu importé", f"**{title}** est arrivé dans Jellyfin (scan lancé).")
    baseline = count_media(path) if path != "?" else 0
    jf_scan("import immediat")
    if path == "?":
        return
    start = time.time()
    while time.time() - start < SUB_TIMEOUT_S:
        time.sleep(POLL_S)
        # nouveaux fichiers media arrives depuis le dernier scan (imports en rafale)
        n = count_media(path)
        if n > baseline:
            baseline = n
            time.sleep(10)  # laisser l'import en cours finir d'ecrire
            jf_scan(f"nouveaux fichiers media detectes ({baseline} au total)")
            continue
        # sous-titres sidecar Bazarr arrives
        subs = [p for p in glob.glob(f"{path}/**/*.srt", recursive=True)
                if os.path.getmtime(p) >= start]
        if subs:
            time.sleep(15)  # laisse Bazarr finir d'ecrire
            jf_scan(f"sous-titres detectes: {[os.path.basename(s) for s in subs]}")
            return
    log(f"FIN surveillance {title} (15 min sans nouveaute) — scan 12h de secours")



def arr_get(app, path):
    base, key = (RADARR_URL, RADARR_KEY) if app == "radarr" else (SONARR_URL, SONARR_KEY)
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"{base}/api/v3/{path}", headers={"X-Api-Key": key}), timeout=15) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        log(f"arr_get KO {path}: {e}")
        return None


def fdate(s):
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def movie_reason(m):
    today = datetime.datetime.now(UTC).date()
    dig, phys, cin = fdate(m.get("digitalRelease")), fdate(m.get("physicalRelease")), fdate(m.get("inCinemas"))
    if m.get("status") == "upcoming" or (cin and cin > today):
        return f"pas encore sorti (cinéma le {cin:%d/%m/%Y})" if cin else "pas encore sorti"
    if (dig and dig > today) or (phys and phys > today):
        d = min([x for x in (dig, phys) if x and x > today])
        return f"sortie attendue le {d:%d/%m/%Y} — rien avant cette date"
    if dig is None and phys is None and cin and cin <= today:
        return f"sorti au cinéma le {cin:%d/%m/%Y} mais aucune date WEB/BluRay annoncée — rien à télécharger pour l'instant"
    return None  # disponible


def series_reason(s):
    today = datetime.datetime.now(UTC).date()
    if s.get("status") == "upcoming":
        first = fdate(s.get("firstAired"))
        return "pas encore diffusée" + (f" (première diffusion prévue le {first:%d/%m/%Y})" if first else "")
    return None


MOVIE_CHECKS = set()
MOVIE_CHECKS_LOCK = threading.Lock()


def delayed_movie_check(mid, title, wait_s=300):
    """Une seule verification 5 min apres l'ajout : dispo mais toujours rien ?
    (le film peut arriver par 2 chemins : event MovieAdded ET poll Radarr)"""
    key = str(mid)
    with MOVIE_CHECKS_LOCK:
        if key in MOVIE_CHECKS:
            return
        MOVIE_CHECKS.add(key)
    try:
        time.sleep(wait_s)
        m = arr_get("radarr", f"movie/{mid}")
        q = arr_get("radarr", "queue?pageSize=100")
        if not m or m.get("hasFile"):
            return
        if any(rec.get("movieId") == mid for rec in (q or {}).get("records", [])):
            return  # grab en cours
        r = movie_reason(m)
        if r:
            discord_notify("🎬 Toujours rien", f"**{title}** : {r}")
        else:
            discord_notify("🎬 Disponible mais rien trouvé",
                           f"**{title}** : la recherche n'a rien donné → essaie de redemander avec l'autre profil "
                           f"(Français 1080p ↔ VOSTFR 1080p) ou lance une recherche interactive.")
    finally:
        with MOVIE_CHECKS_LOCK:
            MOVIE_CHECKS.discard(key)


def _movies_seen_load():
    try:
        with open(MOVIES_SEEN) as f:
            return json.load(f)
    except Exception:
        return None


def _movies_seen_save(d):
    try:
        with open(MOVIES_SEEN, "w") as f:
            json.dump(d, f)
    except OSError:
        pass


def _mark_movie_seen(mid):
    with lock:
        seen = _movies_seen_load() or {}
        seen[str(mid)] = ""
        _movies_seen_save(seen)


def movie_poller():
    """Radarr 7 n'envoie pas l'event MovieAdded : on detecte les nouveaux films
    par polling API (HTTP uniquement, zero I/O disque) -> meme verif +5 min que les series."""
    seen = _movies_seen_load()
    first = seen is None          # premier demarrage : amorcage sans notification
    if first:
        seen = {}
    while True:
        try:
            for m in (arr_get("radarr", "movie") or []):
                mid = str(m.get("id"))
                if mid in seen:
                    continue
                seen[mid] = m.get("added", "")
                if not first:
                    log(f"nouveau film detecte (poll Radarr): {m.get('title')} -> verif dans 5 min")
                    threading.Thread(target=delayed_movie_check,
                                     args=(m.get("id"), m.get("title")), daemon=True).start()
            _movies_seen_save(seen)
        except Exception as e:
            log(f"movie_poller KO: {e}")
        first = False
        time.sleep(60)


def delayed_series_check(sid, title, wait_s=300):
    time.sleep(wait_s)
    s = arr_get("sonarr", f"series/{sid}")
    q = arr_get("sonarr", "queue?pageSize=100")
    if not s:
        return
    if any(rec.get("seriesId") == sid for rec in (q or {}).get("records", [])):
        return
    if (s.get("statistics") or {}).get("episodeFileCount", 0) > 0:
        return
    r = series_reason(s)
    if r:
        discord_notify("📺 Toujours rien", f"**{title}** : {r}")
        return
    eps = arr_get("sonarr", f"episode?seriesId={sid}")
    today = datetime.datetime.now(UTC).date()
    aired = [e for e in (eps or [])
             if e.get("monitored") and e.get("airDateUtc") and fdate(e["airDateUtc"]) <= today]
    if not aired:
        return  # rien de diffusé pour l'instant, pas anormal
    discord_notify("📺 Disponible mais rien trouvé",
                   f"**{title}** : {len(aired)} épisode(s) déjà diffusé(s) et rien de grabbé → essaie l'autre profil "
                   f"(Français 1080p ↔ VOSTFR 1080p).")


def handle_added(payload):
    """Pas de notif immediate a la demande : une seule verification 5 min apres,
    qui ne notifie que si rien n'a ete trouve (l'import declenchera sa propre notif)."""
    try:
        ev = payload.get("eventType")
        if ev == "MovieAdded":
            m = arr_get("radarr", f"movie/{payload['movie']['id']}")
            if m:
                _mark_movie_seen(m["id"])
                threading.Thread(target=delayed_movie_check, args=(m["id"], m["title"]), daemon=True).start()
        elif ev == "SeriesAdd":
            s = arr_get("sonarr", f"series/{payload['series']['id']}")
            if s:
                threading.Thread(target=delayed_series_check, args=(s["id"], s["title"]), daemon=True).start()
    except Exception as e:
        log(f"handle_added KO: {e}")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            payload = {}
        event = payload.get("eventType", "?")
        # Download = import/upgrade ; MovieAdded/SeriesAdd = demande -> raison unique
        if event in ("MovieAdded", "SeriesAdd"):
            threading.Thread(target=handle_added, args=(payload,), daemon=True).start()
        elif event in ("Download", "Test"):
            with lock:
                key = extract_path(payload) or event
                now = time.time()
                if event != "Test" and now - recent.get(key, 0) < DEDUP_S:
                    log(f"DEDUP ignore {key} (le worker existant surveille le dossier)")
                    return
                recent[key] = now
            threading.Thread(target=worker, args=(payload,), daemon=True).start()
        else:
            log(f"IGNORE event {event}")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    missing = [n for n, v in [("JF_USER", JF_USER), ("JF_PASS", JF_PASS),
                              ("RADARR_API_KEY", RADARR_KEY), ("SONARR_API_KEY", SONARR_KEY)] if not v]
    if missing:
        raise SystemExit(f"configuration manquante ({', '.join(missing)}) : "
                         f"renseigner {CONFIG_FILE} ou les variables d'environnement")
    log(f"demarrage webhook receiver port {PORT} (config: {CONFIG_FILE})")
    threading.Thread(target=movie_poller, daemon=True).start()
    http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
