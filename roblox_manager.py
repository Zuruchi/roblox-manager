"""
Roblox Manager (macOS + Windows)
--------------------------------
Save several of YOUR OWN Roblox accounts and launch each into a game,
as separate Roblox windows on one computer.

Install / update
  Mac:      bash ~/Downloads/setup_roblox_manager.sh
  Windows:  double-click "Install Roblox Manager.bat"

Notes:
- Login happens in a normal sign-in window that YOU sign into. The app never
  sees your password, only the session Roblox gives back. It is stored in the
  macOS Keychain, or on Windows encrypted with your Windows account (DPAPI).
  It is never in a plain file and never in backups.
- Mac: each account gets its own untouched copy of Roblox.app plus its own data
  folder and private keychain. The Roblox app is never modified.
- Windows: multiple windows work by holding Roblox's "one instance" lock open,
  the way other account managers do. Roblox files are never modified.
- Running several clients at once isn't an official Roblox feature and may
  break after a Roblox update. Use it for testing / your own alts.
"""

import json
import math
import queue
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, quote, urlparse

import requests

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
if IS_MAC:
    import keyring

APP_NAME = "RobloxManagerMac"  # also the Keychain service name on Mac
if IS_WIN:
    DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "RobloxManager")
else:
    DATA_DIR = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
ACCOUNTS_FILE = os.path.join(DATA_DIR, "accounts.json")  # names/ids/notes only, no logins
GAMES_FILE = os.path.join(DATA_DIR, "games.json")
GROUPS_FILE = os.path.join(DATA_DIR, "groups.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
INSTANCES_DIR = os.path.join(DATA_DIR, "Instances")
ROBLOX_APP = "/Applications/Roblox.app"
HERE = os.path.dirname(os.path.abspath(__file__))
UA = "Mozilla/5.0 RobloxManager/2.1"
SAFARI_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Safari/605.1.15")

DEFAULT_SETTINGS = {"theme": "modern", "auto_arrange": True, "lock": False, "separate": True}


# ================================================================= storage
def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _save(path, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load_accounts():
    accs = _load(ACCOUNTS_FILE, [])
    for a in accs:
        a.setdefault("note", "")
        a.setdefault("color", "")
    return accs


def save_accounts(a):
    _save(ACCOUNTS_FILE, a)


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(_load(SETTINGS_FILE, {}))
    return s


# Windows: logins are encrypted with DPAPI, which ties them to this Windows
# user account (another user, or a copied file on another PC, can't read them).
SECRETS_DIR = os.path.join(DATA_DIR, "secrets")


def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = BLOB()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None if not protect else "RobloxManager", None, None, None, 0x1,
            ctypes.byref(blob_out))  # 0x1 = CRYPTPROTECT_UI_FORBIDDEN
    if not ok:
        raise OSError("Windows couldn't encrypt/decrypt the saved login.")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _secret_path(user_id):
    return os.path.join(SECRETS_DIR, f"{int(user_id)}.bin")


def set_cookie(user_id, cookie):
    if IS_WIN:
        os.makedirs(SECRETS_DIR, exist_ok=True)
        with open(_secret_path(user_id), "wb") as fh:
            fh.write(_dpapi(cookie.encode(), True))
    else:
        keyring.set_password(APP_NAME, str(user_id), cookie)


def get_cookie(user_id):
    if IS_WIN:
        try:
            with open(_secret_path(user_id), "rb") as fh:
                return _dpapi(fh.read(), False).decode()
        except (FileNotFoundError, OSError):
            return None
    return keyring.get_password(APP_NAME, str(user_id))


def delete_cookie(user_id):
    if IS_WIN:
        try:
            os.remove(_secret_path(user_id))
        except FileNotFoundError:
            pass
        return
    try:
        keyring.delete_password(APP_NAME, str(user_id))
    except keyring.errors.PasswordDeleteError:
        pass


def export_backup(path, accounts, games, groups, settings):
    """Names, notes, saved games, groups and settings. Never logins."""
    data = {
        "app": APP_NAME, "version": 2, "exported": time.strftime("%Y-%m-%d %H:%M"),
        "accounts": [{k: a.get(k, "") for k in ("id", "name", "display", "note", "color")} for a in accounts],
        "games": games, "groups": groups,
        "settings": {k: v for k, v in settings.items() if k != "lock"},
    }
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def import_backup(path, accounts, games, groups):
    with open(path) as f:
        data = json.load(f)
    if data.get("app") != APP_NAME:
        raise RuntimeError("That file isn't a Roblox Manager backup.")
    known = {a["id"] for a in accounts}
    added = 0
    for a in data.get("accounts", []):
        if a.get("id") and a["id"] not in known:
            accounts.append({"id": a["id"], "name": a.get("name", ""), "display": a.get("display", ""),
                             "note": a.get("note", ""), "color": a.get("color", "")})
            added += 1
    names = {g["name"] for g in games}
    games += [g for g in data.get("games", []) if g.get("name") not in names]
    names = {g["name"] for g in groups}
    groups += [g for g in data.get("groups", []) if g.get("name") not in names]
    return added


# ================================================================= roblox api
def session_for(cookie=None):
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://www.roblox.com/",
                      "Origin": "https://www.roblox.com", "Accept": "application/json"})
    if cookie:
        s.cookies.set(".ROBLOSECURITY", cookie, domain=".roblox.com")
    return s


def post_json(cookie, url, body=None):
    """POST JSON with Roblox's CSRF handshake (first try returns 403 + token)."""
    s = session_for(cookie)
    r = s.post(url, json=body or {}, timeout=15)
    token = r.headers.get("x-csrf-token")
    if r.status_code == 403 and token:
        r = s.post(url, json=body or {}, headers={"X-CSRF-TOKEN": token}, timeout=15)
    return r


def get_user_info(cookie):
    r = session_for(cookie).get("https://users.roblox.com/v1/users/authenticated", timeout=15)
    if r.status_code != 200:
        raise RuntimeError("That login didn't work. Try signing in again.")
    return r.json()  # {id, name, displayName}


def check_login(cookie):
    """'ok', 'expired' or 'unknown' (network trouble)."""
    if not cookie:
        return "expired"
    try:
        r = session_for(cookie).get("https://users.roblox.com/v1/users/authenticated", timeout=10)
    except requests.RequestException:
        return "unknown"
    if r.status_code == 200:
        return "ok"
    return "expired" if r.status_code == 401 else "unknown"


def get_auth_ticket(cookie):
    """One-time ticket the Roblox client uses to sign in."""
    r = post_json(cookie, "https://auth.roblox.com/v1/authentication-ticket/")
    ticket = r.headers.get("rbx-authentication-ticket")
    if not ticket:
        if r.status_code == 401:
            raise RuntimeError("This account's login expired. Click 'Sign in again' on its card.")
        raise RuntimeError(f"Couldn't get auth ticket (HTTP {r.status_code}).")
    return ticket


def parse_place_id(text):
    """Accepts a plain Place ID or a full roblox.com/games/<id>/... link."""
    text = (text or "").strip()
    m = re.search(r"/games/(\d+)", text)
    if m:
        return m.group(1)
    return text if text.isdigit() else None


def is_private_link(text):
    return "share" in (text or "") or "privateServerLinkCode" in (text or "")


def private_server_access_code(cookie, place_id, link_code):
    r = session_for(cookie).get(f"https://www.roblox.com/games/{place_id}",
                                params={"privateServerLinkCode": link_code}, timeout=15)
    m = re.search(r"Roblox\.GameLauncher\.joinPrivateGame\(\d+\s*,\s*'([^']+)'", r.text)
    if not m:
        raise RuntimeError("Couldn't open that private server link. Check it's still valid.")
    return m.group(1)


def resolve_server(cookie, place_id, server_text):
    """Server field -> (place_id, target). Accepts empty, a Job ID, a private
    server share link (roblox.com/share?code=...&type=Server) or a
    ...?privateServerLinkCode=... link."""
    text = (server_text or "").strip()
    if not text:
        return place_id, None
    q = parse_qs(urlparse(text).query) if ("://" in text or "?" in text) else {}
    if "code" in q and q.get("type", ["Server"])[0].lower() == "server":
        r = post_json(cookie, "https://apis.roblox.com/sharelinks/v1/resolve-link",
                      {"linkId": q["code"][0], "linkType": "Server"})
        invite = (r.json() if r.ok else {}).get("privateServerInviteData") or {}
        if str(invite.get("status", "")).lower() != "valid" or not invite.get("linkCode"):
            raise RuntimeError("That private server link isn't valid (expired, or this account can't use it).")
        place_id = str(invite["placeId"])
        link = invite["linkCode"]
        return place_id, ("private", private_server_access_code(cookie, place_id, link), link)
    if "privateServerLinkCode" in q:
        place_id = parse_place_id(text) or place_id
        if not place_id:
            raise RuntimeError("Couldn't find the game in that link.")
        link = q["privateServerLinkCode"][0]
        return place_id, ("private", private_server_access_code(cookie, place_id, link), link)
    return place_id, ("job", text)


def game_name(place_id):
    try:
        u = requests.get(f"https://apis.roblox.com/universes/v1/places/{place_id}/universe",
                         timeout=10).json().get("universeId")
        g = requests.get("https://games.roblox.com/v1/games", params={"universeIds": u}, timeout=10).json()
        return g["data"][0]["name"]
    except Exception:
        return ""


def friends_in_game(cookie, user_id):
    """Friends of this account who are in a game right now."""
    s = session_for(cookie)
    r = s.get(f"https://friends.roblox.com/v1/users/{user_id}/friends/online", timeout=15)
    if r.status_code == 401:
        raise RuntimeError("This account's login expired. Sign in again first.")
    items = r.json().get("data", []) if r.ok else []
    names = {}
    for it in items:
        uid = it.get("id")
        if uid:
            names[uid] = (it.get("name") or "", it.get("displayName") or it.get("name") or "")
    if not names:
        return []
    out = []
    ids = list(names)
    for i in range(0, len(ids), 50):
        pr = post_json(cookie, "https://presence.roblox.com/v1/presence/users", {"userIds": ids[i:i + 50]})
        for p in (pr.json().get("userPresences", []) if pr.ok else []):
            if p.get("userPresenceType") == 2:  # 2 = in game
                uid = p["userId"]
                name, display = names.get(uid, ("", ""))
                if not name:
                    continue
                out.append({"id": uid, "name": name, "display": display,
                            "place_id": p.get("placeId") or p.get("rootPlaceId"),
                            "location": p.get("lastLocation") or "In a game"})
    return out


def fetch_headshots(user_ids):
    """{user_id: PIL.Image} of circular avatar headshots."""
    from PIL import Image
    import io
    if not user_ids:
        return {}
    out = {}
    for i in range(0, len(user_ids), 50):
        r = requests.get("https://thumbnails.roblox.com/v1/users/avatar-headshot",
                         params={"userIds": ",".join(map(str, user_ids[i:i + 50])), "size": "150x150",
                                 "format": "Png", "isCircular": "true"}, timeout=15)
        for item in r.json().get("data", []):
            url = item.get("imageUrl")
            if item.get("state") == "Completed" and url:
                out[item["targetId"]] = Image.open(io.BytesIO(requests.get(url, timeout=15).content)).convert("RGBA")
    return out


def build_launch_uri(ticket, place_id, target=None):
    tracker = random.randint(10**11, 10**12 - 1)
    kind = target[0] if target else None
    if kind == "job":
        req = (f"RequestGameJob&browserTrackerId={tracker}&placeId={place_id}"
               f"&gameId={target[1]}&isPlayTogetherGame=false")
    elif kind == "private":
        req = f"RequestPrivateGame&placeId={place_id}&accessCode={target[1]}&linkCode={target[2]}"
    elif kind == "follow":
        req = f"RequestFollowUser&browserTrackerId={tracker}&userId={target[1]}&isPlayTogetherGame=false"
    else:
        req = f"RequestGame&browserTrackerId={tracker}&placeId={place_id}&isPlayTogetherGame=false"
    launcher = quote(f"https://assetgame.roblox.com/game/PlaceLauncher.ashx?request={req}", safe="")
    return (
        "roblox-player:1+launchmode:play"
        f"+gameinfo:{ticket}"
        f"+launchtime:{int(time.time() * 1000)}"
        f"+placelauncherurl:{launcher}"
        f"+browsertrackerid:{tracker}"
        "+robloxLocale:en_us+gameLocale:en_us+channel:+LaunchExp:InApp"
    )


# ================================================================= isolated copies
# Each account gets (1) its own untouched copy of Roblox.app (an APFS clone,
# so it barely uses disk) and (2) its own "home" folder, so settings, cache
# and login don't collide. We start that copy directly and hand it the join
# link through an Apple Event, the same way macOS hands it a roblox-player link.
def instance_paths(user_id):
    root = os.path.join(INSTANCES_DIR, str(user_id))
    return os.path.join(root, "Roblox.app"), os.path.join(root, "Home")


def instance_exe(user_id):
    return os.path.realpath(os.path.join(instance_paths(user_id)[0], "Contents/MacOS/RobloxPlayer"))


def roblox_version(app_path):
    import plistlib
    with open(os.path.join(app_path, "Contents/Info.plist"), "rb") as f:
        return plistlib.load(f).get("CFBundleShortVersionString", "")


def prepare_instance(user_id):
    app_copy, home = instance_paths(user_id)
    if not os.path.isdir(ROBLOX_APP):
        raise RuntimeError("Roblox isn't installed in /Applications.")
    if not os.path.isdir(app_copy) or roblox_version(app_copy) != roblox_version(ROBLOX_APP):
        subprocess.run(["rm", "-rf", app_copy], check=True)
        os.makedirs(os.path.dirname(app_copy), exist_ok=True)
        subprocess.run(["cp", "-cR", ROBLOX_APP, app_copy], check=True)  # -c = APFS clone
    for sub in ("Application Support", "Caches/TemporaryItems", "HTTPStorages", "Logs",
                "Preferences", "Roblox", "WebKit", "Keychains"):
        os.makedirs(os.path.join(home, "Library", sub), exist_ok=True)
    return app_copy, home


def instance_env(home):
    """Environment that points Roblox at the account's own data folder."""
    env = {
        "HOME": home,
        "CFFIXED_USER_HOME": home,
        "TMPDIR": os.path.join(home, "Library/Caches/TemporaryItems") + "/",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }
    for k in ("LANG", "LC_ALL", "TZ"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def prepare_keychain(home, env):
    """Give this Roblox copy its own empty, unlocked keychain.

    Roblox saves its login in "the" keychain. Because each copy has its own
    home folder, it finds none and macOS shows "Keychain Not Found". A fresh
    private keychain per launch fixes that and keeps accounts from sharing a
    saved login. Your real login keychain is never touched: every command
    runs with HOME set to this account's folder and names this file only."""
    kc_dir = os.path.join(home, "Library", "Keychains")
    kc = os.path.join(kc_dir, "login.keychain-db")
    if not kc.startswith(INSTANCES_DIR + "/"):
        raise RuntimeError("Refusing to touch a keychain outside Roblox Manager's folder.")
    sec = "/usr/bin/security"

    def run(*args, check=True):
        r = subprocess.run([sec, *args], env=env, capture_output=True, text=True)
        if check and r.returncode != 0:
            raise RuntimeError(f"Couldn't set up this account's private keychain: {r.stderr.strip()}")
        return r

    run("delete-keychain", kc, check=False)  # forget the previous launch's one
    subprocess.run(["rm", "-rf", kc_dir])
    os.makedirs(kc_dir, exist_ok=True)
    password = "".join(random.SystemRandom().choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(40))
    run("create-keychain", "-p", password, kc)     # created unlocked
    run("set-keychain-settings", kc)               # no auto-lock
    run("default-keychain", "-d", "user", "-s", kc)
    run("list-keychains", "-d", "user", "-s", kc)


def process_table():
    """[(pid, rss_bytes, executable path)] for all processes."""
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid=,rss=,comm="], capture_output=True, text=True).stdout
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]) * 1024, parts[2]))
    return rows


def running_map(user_ids, table=None):
    """{user_id: {"main": pid, "pids": [...], "mem": bytes}} for accounts whose
    Roblox copy is running. Memory includes Roblox's helper processes."""
    if IS_WIN:
        return win_running_map(user_ids)
    table = table if table is not None else process_table()
    out = {}
    for uid in user_ids:
        exe = instance_exe(uid)
        bundle = os.path.dirname(os.path.dirname(os.path.dirname(exe))) + "/"
        main = [pid for pid, _, path in table if path == exe]
        if not main:
            continue
        procs = [(pid, rss) for pid, rss, path in table if path.startswith(bundle)]
        out[uid] = {"main": min(main), "pids": [p for p, _ in procs], "mem": sum(r for _, r in procs)}
    return out


def system_memory():
    """{"total", "free_pct", "swap"} in bytes/percent. Uses macOS's own
    memory-pressure number, the same one Activity Monitor's graph is based on."""
    if IS_WIN:
        return win_system_memory()
    info = {"total": 0, "free_pct": None, "swap": 0}
    try:
        info["total"] = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"],
                                           capture_output=True, text=True).stdout.strip())
    except Exception:
        pass
    try:
        out = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True,
                             timeout=5).stdout
        m = re.search(r"free percentage:\s*(\d+)%", out)
        if m:
            info["free_pct"] = int(m.group(1))
    except Exception:
        pass
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "vm.swapusage"], capture_output=True, text=True).stdout
        m = re.search(r"used = ([\d.]+)M", out)
        if m:
            info["swap"] = int(float(m.group(1)) * 1024 * 1024)
    except Exception:
        pass
    return info


def gb(n):
    return f"{n / 1024**3:.1f} GB"


def send_url_to_pid(url, pid, tries=25):
    """Send a 'GetURL' Apple Event to one specific process."""
    from Foundation import NSAppleEventDescriptor

    GURL = 0x4755524C  # 'GURL'
    for _ in range(tries):
        target = NSAppleEventDescriptor.descriptorWithProcessIdentifier_(pid)
        event = NSAppleEventDescriptor.appleEventWithEventClass_eventID_targetDescriptor_returnID_transactionID_(
            GURL, GURL, target, -1, 0)
        event.setParamDescriptor_forKeyword_(NSAppleEventDescriptor.descriptorWithString_(url), 0x2D2D2D2D)
        _, err = event.sendEventWithOptions_timeout_error_(1, 2.0, None)  # 1 = no reply
        if err is None:
            return
        time.sleep(0.3)
    raise RuntimeError("Roblox started but didn't accept the join link.")


def launch(user_id, cookie, place_id, server_text="", new_instance=True, target=None):
    if target is None:
        place_id, target = resolve_server(cookie, place_id, server_text)
        if not place_id:
            raise RuntimeError("Enter a Place ID or the game's roblox.com link.")
    uri = build_launch_uri(get_auth_ticket(cookie), place_id or "0", target)
    if IS_WIN:
        _launch_win(user_id, uri)
        return
    if not new_instance:
        subprocess.run(["open", uri], check=True)
        return
    if running_map([user_id]):
        raise RuntimeError("This account already has a Roblox window open. Stop it first.")
    app_copy, home = prepare_instance(user_id)
    exe = os.path.join(app_copy, "Contents/MacOS/RobloxPlayer")
    env = instance_env(home)
    prepare_keychain(home, env)
    proc = subprocess.Popen([exe, "-www.roblox.com", ""], cwd=os.path.dirname(exe), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    send_url_to_pid(uri, proc.pid)


def launch_with_retry(user_id, cookie, place_id, server_text, new_instance, target=None, status=None):
    """Launch, then make sure Roblox is still running ~10s later; retry once if not."""
    for attempt in (1, 2):
        launch(user_id, cookie, place_id, server_text, new_instance, target)
        if not new_instance:
            return
        for _ in range(10):
            time.sleep(1)
            if not running_map([user_id]):
                break
        else:
            return  # still running after 10s: good
        if attempt == 1 and status:
            status("Roblox closed right away, retrying…")
    raise RuntimeError("Roblox keeps closing for this account. Try launching it again in a minute.")


def stop(user_id):
    for pid in running_map([user_id]).get(user_id, {}).get("pids", []):
        try:
            if IS_WIN:
                import psutil
                psutil.Process(pid).terminate()
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass


# ================================================================= Windows
# Roblox normally allows one window: each new client checks a named lock
# ("ROBLOX_singletonMutex", older builds "ROBLOX_singletonEvent") and closes
# the other one. Creating and holding those locks ourselves, before any Roblox
# runs, makes every client think it isn't first, so they all stay open.
_win_handles = []
WIN_PIDS_FILE = os.path.join(DATA_DIR, "windows_pids.json")
_win_pids = {}   # user_id -> (pid, create_time)
_win_lock = threading.Lock()


def win_multi_instance():
    """Returns True if the multi-window lock is held, False if Roblox was
    already running (close it and restart Roblox Manager)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    ok = True
    h = k32.CreateMutexW(None, True, "ROBLOX_singletonMutex")
    if h:
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: Roblox got there first
            ok = False
        _win_handles.append(h)
    h = k32.CreateEventW(None, True, False, "ROBLOX_singletonEvent")
    if h:
        _win_handles.append(h)
    return ok


def _win_roblox_procs():
    import psutil
    out = {}
    for p in psutil.process_iter(["pid", "name", "create_time"]):
        if (p.info["name"] or "").lower() == "robloxplayerbeta.exe":
            out[p.info["pid"]] = p.info["create_time"]
    return out


def _win_load_pids():
    global _win_pids
    data = _load(WIN_PIDS_FILE, {})
    _win_pids = {int(k): tuple(v) for k, v in data.items()}


def _win_save_pids():
    _save(WIN_PIDS_FILE, {str(k): list(v) for k, v in _win_pids.items()})


def _launch_win(user_id, uri):
    with _win_lock:
        if win_running_map([user_id]):
            raise RuntimeError("This account already has a Roblox window open. Stop it first.")
        before = _win_roblox_procs()
        os.startfile(uri)
        claimed = {v[0] for v in _win_pids.values()}
        for _ in range(90):  # Roblox may update itself first, so wait up to 90s
            time.sleep(1)
            new = {pid: ct for pid, ct in _win_roblox_procs().items()
                   if pid not in before and pid not in claimed}
            if new:
                pid = min(new, key=lambda k: new[k])
                _win_pids[user_id] = (pid, new[pid])
                _win_save_pids()
                return
    raise RuntimeError("Roblox didn't open. Check Roblox is installed (roblox.com → Play once).")


def win_running_map(user_ids):
    import psutil
    procs = _win_roblox_procs()
    out = {}
    for uid in user_ids:
        pid, ct = _win_pids.get(uid, (None, None))
        if pid in procs and abs(procs[pid] - ct) < 2:
            try:
                mem = psutil.Process(pid).memory_info().rss
            except Exception:
                mem = 0
            out[uid] = {"main": pid, "pids": [pid], "mem": mem}
    return out


def win_system_memory():
    import psutil
    vm = psutil.virtual_memory()
    return {"total": vm.total, "free_pct": int(vm.available * 100 / vm.total), "swap": 0}


def win_tile_windows(pids):
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    pids = [p for p in pids if p]
    if not pids:
        return 0
    found = {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if u32.IsWindowVisible(hwnd) and not u32.GetWindow(hwnd, 4):  # 4 = GW_OWNER
            pid = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and pid.value not in found and u32.GetWindowTextLengthW(hwnd) > 0:
                found[pid.value] = hwnd
        return True

    u32.EnumWindows(each, 0)
    rect = wintypes.RECT()
    u32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    x0, y0, W, H = rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
    hwnds = [found[p] for p in pids if p in found]
    n = len(hwnds)
    if not n:
        return 0
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    w, h = W // cols, H // rows
    for i, hwnd in enumerate(hwnds):
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        u32.MoveWindow(hwnd, x0 + (i % cols) * w, y0 + (i // cols) * h, w, h, True)
    return n


def win_app_identity():
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("RobloxManager.App")
    except Exception:
        pass
    # Pixel font: load it for this app only (no install needed).
    path = os.path.join(HERE, "PressStart2P-Regular.ttf")
    if os.path.exists(path):
        try:
            import ctypes
            ctypes.windll.gdi32.AddFontResourceExW(path, 0x10, 0)  # FR_PRIVATE
        except Exception:
            pass


# ================================================================= windows / mac
def screen_area():
    """(x, y, w, h) of the main screen's usable area, top-left origin."""
    try:
        from AppKit import NSScreen
        scr = NSScreen.mainScreen()
        fr, vf = scr.frame(), scr.visibleFrame()
        top = fr.size.height - (vf.origin.y + vf.size.height)
        return int(vf.origin.x), int(top), int(vf.size.width), int(vf.size.height)
    except Exception:
        return 0, 25, 1440, 875


def tile_windows(pids):
    """Arrange one window per process in a grid. Mac needs Accessibility permission."""
    if IS_WIN:
        return win_tile_windows(pids)
    pids = [p for p in pids if p]
    if not pids:
        return 0
    x0, y0, W, H = screen_area()
    n = len(pids)
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    w, h = W // cols, H // rows
    lines = ['tell application "System Events"']
    for i, pid in enumerate(pids):
        x, y = x0 + (i % cols) * w, y0 + (i // cols) * h
        lines += [f"  try",
                  f"    tell (first process whose unix id is {pid})",
                  f"      set position of window 1 to {{{x}, {y}}}",
                  f"      set size of window 1 to {{{w}, {h}}}",
                  f"    end tell",
                  f"  end try"]
    lines.append("end tell")
    r = subprocess.run(["osascript", "-e", "\n".join(lines)], capture_output=True, text=True)
    if r.returncode != 0 and ("assistive" in r.stderr.lower() or "-25211" in r.stderr or "-1719" in r.stderr):
        raise PermissionError(
            "macOS needs permission to move windows. Open System Settings → Privacy & Security → "
            "Accessibility, turn on Roblox Manager (or Terminal), then try again.")
    return n


def authenticate(reason):
    """Touch ID, or the Mac password if Touch ID isn't available. Blocks."""
    if not IS_MAC:
        return True
    try:
        from LocalAuthentication import LAContext
    except ImportError:
        return True
    ctx = LAContext.new()
    done, result = threading.Event(), {}

    def reply(ok, err):
        result["ok"] = bool(ok)
        done.set()

    ctx.evaluatePolicy_localizedReason_reply_(2, reason, reply)  # 2 = Touch ID or password
    done.wait(180)
    return result.get("ok", False)


def mac_app_identity():
    """Menu bar name + Dock icon when run as a plain script."""
    if IS_WIN:
        win_app_identity()
        return
    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = "Roblox Manager"
    except Exception:
        pass


def set_dock_icon():
    if not IS_MAC:
        return
    try:
        from AppKit import NSApplication, NSImage
        path = os.path.join(HERE, "icon.png")
        if os.path.exists(path):
            NSApplication.sharedApplication().setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(path))
    except Exception:
        pass


# ================================================================= login window
# Native sign-in window (Safari's engine on Mac, Edge's WebView2 on Windows):
# Roblox's human-verification loops forever in automation browsers. It runs as a short-lived child process (macOS allows
# one GUI toolkit per process) and passes the session back through a pipe.
def _login_window_main():
    import webview

    found = {}

    def watch(window):
        for _ in range(900):
            time.sleep(1)
            try:
                jars = window.get_cookies()
            except Exception:
                continue
            for jar in jars or []:
                m = jar.get(".ROBLOSECURITY")
                if m is not None and m.value:
                    found["cookie"] = m.value
                    window.destroy()
                    return
        window.destroy()

    win = webview.create_window("Sign in to Roblox", "https://www.roblox.com/login", width=520, height=760)
    webview.start(watch, win, private_mode=True, user_agent=SAFARI_UA if IS_MAC else None)
    if found:
        sys.stdout.write(found["cookie"])


def browser_login(timeout_s=900):
    exe, flags = sys.executable, 0
    if IS_WIN:
        # pythonw has no console streams; use python.exe with its console hidden.
        console = os.path.join(os.path.dirname(exe), "python.exe")
        exe = console if os.path.exists(console) else exe
        flags = 0x08000000  # CREATE_NO_WINDOW
    r = subprocess.run([exe, os.path.abspath(__file__), "--login"],
                       capture_output=True, text=True, timeout=timeout_s, creationflags=flags)
    cookie = r.stdout.strip()
    if not cookie:
        raise RuntimeError("The sign-in window closed before you finished signing in.")
    return cookie


# ================================================================= GUI
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

import customtkinter as ctk

THEMES = {
    "modern": dict(
        bg="#0E1014", sidebar="#14171D", panel="#1A1E26", card="#1F242E", card_hover="#262C38",
        card_sel="#1D2B40", border="#2A303C", accent="#3B82F6", accent_hover="#2563EB", accent_text="#FFFFFF",
        text="#E8ECF3", muted="#8B94A7", green="#22C55E", green_bg="#143222", red="#EF4444",
        red_bg="#3A1518", red_hover="#7F1D1D", yellow="#EAB308", neutral="#2A303C", neutral_hover="#353C4A",
        check_border="#4B5363", radius=12, border_w=1, font="SF Pro Display", scale=1.0, logo="◆",
    ),
    "pixel": dict(
        bg="#0B0E1A", sidebar="#11152B", panel="#161B38", card="#1A2045", card_hover="#232A58",
        card_sel="#2B2A12", border="#3A4380", accent="#FFCC00", accent_hover="#E6B800", accent_text="#14110A",
        text="#F4F4F4", muted="#8F97C7", green="#3CFF7A", green_bg="#0E3A22", red="#FF4F6D",
        red_bg="#3D1222", red_hover="#6E1A30", yellow="#FFB020", neutral="#2A3166", neutral_hover="#353E80",
        check_border="#5A64A8", radius=0, border_w=2, font="Press Start 2P", scale=0.68, logo="▣",
    ),
}
TAG_COLORS = {"None": "", "Blue": "#3B82F6", "Green": "#22C55E", "Yellow": "#EAB308", "Orange": "#F97316",
              "Pink": "#EC4899", "Purple": "#8B5CF6", "Red": "#EF4444", "Gray": "#6B7280"}
T = dict(THEMES["modern"])


def f(size, bold=False):
    weight = "bold" if bold and T["font"] != "Press Start 2P" else "normal"
    return ctk.CTkFont(family=T["font"], size=max(8, round(size * T["scale"])), weight=weight)


def btn(master, text, cmd, kind="neutral", **kw):
    colors = {
        "primary": (T["accent"], T["accent_hover"], T["accent_text"]),
        "neutral": (T["neutral"], T["neutral_hover"], T["text"]),
        "ghost": ("transparent", T["neutral"], T["text"]),
        "danger": ("transparent", T["red_hover"], T["muted"]),
    }[kind]
    kw.setdefault("height", 32)
    kw.setdefault("font", f(13, kind == "primary"))
    return ctk.CTkButton(master, text=text, command=cmd, corner_radius=T["radius"] and 9,
                         fg_color=colors[0], hover_color=colors[1], text_color=colors[2], **kw)


def entry(master, placeholder, **kw):
    return ctk.CTkEntry(master, height=36, corner_radius=T["radius"] and 9, border_color=T["border"],
                        border_width=T["border_w"], fg_color=T["card"], text_color=T["text"],
                        font=f(13), placeholder_text=placeholder, **kw)


def checkbox(master, var, cmd, text=""):
    return ctk.CTkCheckBox(master, text=text, width=22, checkbox_width=20, checkbox_height=20,
                           corner_radius=T["radius"] and 6, variable=var, command=cmd, font=f(13),
                           text_color=T["muted"], fg_color=T["accent"], hover_color=T["accent_hover"],
                           checkmark_color=T["accent_text"], border_color=T["check_border"])


class Modal(ctk.CTkToplevel):
    """Themed dialog that blocks until closed (use .show())."""

    def __init__(self, parent, title, width=420):
        super().__init__(parent, fg_color=T["panel"])
        self.title(title)
        self.resizable(False, False)
        self.result = None
        self.transient(parent)
        self.body = ctk.CTkFrame(self, fg_color="transparent")
        self.body.pack(fill="both", expand=True, padx=22, pady=20)
        self.body.configure(width=width)
        self.bind("<Escape>", lambda e: self.close())

    def close(self, result=None):
        self.result = result
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()

    def show(self):
        self.update_idletasks()
        p = self.master
        x = p.winfo_rootx() + (p.winfo_width() - self.winfo_width()) // 2
        y = p.winfo_rooty() + (p.winfo_height() - self.winfo_height()) // 3
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        self.after(80, lambda: (self.grab_set(), self.focus_force()))
        self.master.wait_window(self)
        return self.result


def ask_text(parent, title, label, initial=""):
    m = Modal(parent, title)
    ctk.CTkLabel(m.body, text=label, font=f(13), text_color=T["muted"], anchor="w").pack(fill="x")
    e = entry(m.body, "", width=360)
    e.pack(fill="x", pady=(8, 16))
    if initial:
        e.insert(0, initial)
    e.focus_set()
    row = ctk.CTkFrame(m.body, fg_color="transparent")
    row.pack(fill="x")
    btn(row, "Save", lambda: m.close(e.get().strip() or None), "primary", width=90).pack(side="right")
    btn(row, "Cancel", m.close, "neutral", width=90).pack(side="right", padx=8)
    e.bind("<Return>", lambda ev: m.close(e.get().strip() or None))
    return m.show()


_initials_cache = {}


def initials_avatar(letter, color):
    """Placeholder avatar (colored circle/square with a letter) until the real one loads."""
    from PIL import Image, ImageDraw, ImageFont
    key = (letter, color, T["radius"])
    if key not in _initials_cache:
        img = Image.new("RGBA", (92, 92), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        if T["radius"]:
            d.ellipse([0, 0, 91, 91], fill=color)
        else:
            d.rectangle([0, 0, 91, 91], fill=color)
        font = None
        for path in ("/System/Library/Fonts/SFNS.ttf", "/System/Library/Fonts/Helvetica.ttc",
                     "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"):
            try:
                font = ImageFont.truetype(path, 44)
                break
            except Exception:
                pass
        font = font or ImageFont.load_default()
        d.text((46, 46), letter, fill="#FFFFFF", font=font, anchor="mm")
        _initials_cache[key] = ctk.CTkImage(light_image=img, dark_image=img, size=(46, 46))
    return _initials_cache[key]


class AccountCard(ctk.CTkFrame):
    def __init__(self, master, app, acc):
        super().__init__(master, fg_color=T["card"], corner_radius=T["radius"] + 2 if T["radius"] else 0,
                         border_width=T["border_w"], border_color=T["border"])
        self.app, self.acc = app, acc
        self.selected = ctk.BooleanVar(value=acc["id"] in app.selected_ids)
        self.drop_hint = False
        self.grid_columnconfigure(3, weight=1)

        self.handle = ctk.CTkLabel(self, text="⋮⋮", width=18, font=f(16), text_color=T["muted"], cursor="fleur")
        self.handle.grid(row=0, column=0, padx=(12, 0))
        for ev, fn in (("<ButtonPress-1>", app.drag_start), ("<B1-Motion>", app.drag_move),
                       ("<ButtonRelease-1>", app.drag_end)):
            self.handle.bind(ev, lambda e, fn=fn: fn(self, e))

        checkbox(self, self.selected, self._on_select).grid(row=0, column=1, padx=(8, 4), pady=14)

        initials = (acc.get("display") or acc.get("name") or "?")[:1].upper()
        self.avatar = ctk.CTkLabel(self, text="", width=46, height=46, fg_color="transparent",
                                   image=initials_avatar(initials, acc.get("color") or T["neutral"]))
        self.avatar.grid(row=0, column=2, padx=(6, 12), pady=12)
        if acc["id"] in app.avatar_cache:
            self.set_avatar(app.avatar_cache[acc["id"]])

        names = ctk.CTkFrame(self, fg_color="transparent")
        names.grid(row=0, column=3, sticky="w")
        top = ctk.CTkFrame(names, fg_color="transparent")
        top.pack(anchor="w")
        ctk.CTkLabel(top, text=acc.get("display") or acc["name"], font=f(15, True),
                     text_color=T["text"]).pack(side="left")
        if acc.get("note"):
            ctk.CTkLabel(top, text=f" {acc['note']} ", font=f(11, True), height=20,
                         corner_radius=T["radius"] and 6, fg_color=acc.get("color") or T["neutral"],
                         text_color="#FFFFFF").pack(side="left", padx=8)
        ctk.CTkLabel(names, text=f"@{acc['name']}  ·  {acc['id']}", font=f(12),
                     text_color=T["muted"]).pack(anchor="w")

        self.pill = ctk.CTkLabel(self, text="", width=150, height=26, corner_radius=T["radius"] and 13,
                                 font=f(12, True))
        self.pill.grid(row=0, column=4, padx=8)
        self.launch_btn = btn(self, "Launch", lambda: app.on_card_launch(acc), "primary", width=84)
        self.launch_btn.grid(row=0, column=5, padx=4)
        btn(self, "Stop", lambda: app.stop_accounts([acc]), "neutral", width=60).grid(row=0, column=6, padx=4)
        btn(self, "⋯", lambda: app.edit_account(acc), "ghost", width=32).grid(row=0, column=7, padx=(4, 0))
        btn(self, "✕", lambda: app.remove_accounts([acc]), "danger", width=32).grid(row=0, column=8, padx=(2, 12))

        for w in (self, names, self.avatar):
            w.bind("<Enter>", lambda e: self.paint(hover=True))
            w.bind("<Leave>", lambda e: self.paint(hover=False))
        self.paint()
        self.update_state()

    def paint(self, hover=False):
        if self.drop_hint:
            self.configure(border_color=T["accent"], fg_color=T["card_hover"])
        elif self.selected.get():
            self.configure(fg_color=T["card_sel"], border_color=T["accent"])
        else:
            self.configure(fg_color=T["card_hover"] if hover else T["card"], border_color=T["border"])

    def _on_select(self):
        if self.selected.get():
            self.app.selected_ids.add(self.acc["id"])
        else:
            self.app.selected_ids.discard(self.acc["id"])
        self.paint()
        self.app.update_selection_count()

    def set_avatar(self, img):
        self.avatar.configure(image=img)

    def update_state(self):
        uid = self.acc["id"]
        login = self.app.login_state.get(uid, "unknown")
        if uid in self.app.running:
            mem = self.app.running[uid].get("mem", 0)
            self.pill.configure(text=f"●  Running · {gb(mem)}" if mem else "●  Running",
                                fg_color=T["green_bg"], text_color=T["green"])
        elif login == "expired":
            self.pill.configure(text="●  Signed out", fg_color=T["red_bg"], text_color=T["red"])
        else:
            self.pill.configure(text="●  Idle", fg_color=T["neutral"], text_color=T["muted"])
        if login == "expired":
            self.launch_btn.configure(text="Sign in again", width=112)
        else:
            self.launch_btn.configure(text="Launch", width=84)


class App(ctk.CTk):
    def __init__(self):
        mac_app_identity()
        ctk.set_appearance_mode("dark")
        super().__init__()
        set_dock_icon()
        self.title("Roblox Manager")
        if IS_WIN:
            ico = os.path.join(HERE, "icon.ico")
            if os.path.exists(ico):
                try:
                    self.iconbitmap(ico)
                except Exception:
                    pass
        self.geometry("1120x800")
        self.minsize(960, 680)

        self.settings = load_settings()
        if not IS_MAC:
            self.settings["lock"] = False  # Touch ID lock is Mac-only
        self.multi_ok = True
        if IS_WIN:
            _win_load_pids()
            self.multi_ok = win_multi_instance()
        self.accounts = load_accounts()
        self.games = _load(GAMES_FILE, [])
        self.groups = _load(GROUPS_FILE, [])
        self.cards = {}
        self.selected_ids = set()
        self.avatar_cache = {}
        self.running = {}
        self.sysmem = {"total": 0, "free_pct": None, "swap": 0}
        self.login_state = {}
        self.unlocked_at = 0 if self.settings["lock"] else time.time()
        self.drag = None
        self._ui_queue = queue.Queue()
        self._pump()

        self.apply_theme()
        self.build_ui()
        self.after(1000, self._poll_running)
        self.after(1500, self._check_logins)
        if self.settings["lock"]:
            self.show_lock()
        if not self.multi_ok:
            self.set_status("Roblox was already open, so only one window can run. Close all Roblox windows, "
                            "then quit and reopen Roblox Manager.", T["red"])

    # ------------------------------------------------------------ theme / layout
    def apply_theme(self):
        name = self.settings.get("theme", "modern")
        T.clear()
        T.update(THEMES.get(name, THEMES["modern"]))
        families = set(tkfont.families(self))
        if T["font"] not in families:
            if IS_WIN:
                T["font"] = "Consolas" if name == "pixel" else "Segoe UI"
            else:
                T["font"] = "Menlo" if name == "pixel" else "Helvetica Neue"
            if name == "pixel":
                T["scale"] = 1.0
        self.configure(fg_color=T["bg"])

    def build_ui(self):
        for w in self.winfo_children():
            if not isinstance(w, ctk.CTkToplevel):
                w.destroy()
        self.cards = {}
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_main()
        self.refresh()

    def _build_sidebar(self):
        side = ctk.CTkFrame(self, width=250, fg_color=T["sidebar"], corner_radius=0)
        side.grid(row=0, column=0, sticky="nsw")
        side.grid_propagate(False)
        side.pack_propagate(False)

        logo = ctk.CTkFrame(side, fg_color="transparent")
        logo.pack(fill="x", padx=22, pady=(26, 2))
        ctk.CTkLabel(logo, text=T["logo"], font=f(22, True), text_color=T["accent"]).pack(side="left")
        ctk.CTkLabel(logo, text="  Roblox Manager", font=f(17, True), text_color=T["text"]).pack(side="left")
        ctk.CTkLabel(side, text="Multi-account launcher", font=f(12), text_color=T["muted"]).pack(
            anchor="w", padx=24, pady=(0, 20))

        def side_btn(text, cmd, primary=False):
            b = btn(side, text, cmd, "primary" if primary else "ghost", height=38, anchor="w",
                    font=f(14, primary))
            b.pack(fill="x", padx=14, pady=3)

        side_btn("＋   Add account", self.add_account, primary=True)
        side_btn("▶   Launch all", lambda: self.launch_accounts(list(self.accounts)))
        side_btn("■   Stop all", lambda: self.stop_accounts(list(self.accounts)))
        side_btn("⊞   Arrange windows", self.arrange_windows)
        side_btn("☺   Join a friend", self.join_friend_dialog)

        bottom = ctk.CTkFrame(side, fg_color="transparent")
        bottom.pack(side="bottom", fill="x", padx=14, pady=16)
        mbox = ctk.CTkFrame(bottom, fg_color=T["panel"], corner_radius=T["radius"] and 12,
                            border_width=T["border_w"], border_color=T["border"])
        mbox.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(mbox, text="MEMORY", font=f(11, True), text_color=T["muted"]).pack(
            anchor="w", padx=12, pady=(10, 4))
        self.meter = ctk.CTkProgressBar(mbox, height=10, corner_radius=T["radius"] and 5,
                                        fg_color=T["neutral"], progress_color=T["green"])
        self.meter.set(0)
        self.meter.pack(fill="x", padx=12)
        self.meter_used = ctk.CTkLabel(mbox, text="Measuring…", font=f(12), text_color=T["text"])
        self.meter_used.pack(anchor="w", padx=12, pady=(6, 0))
        self.meter_roblox = ctk.CTkLabel(mbox, text="", font=f(12), text_color=T["muted"])
        self.meter_roblox.pack(anchor="w", padx=12)
        self.meter_hint = ctk.CTkLabel(mbox, text="", font=f(12, True), text_color=T["green"])
        self.meter_hint.pack(anchor="w", padx=12, pady=(0, 10))
        btn(bottom, "⚙   Settings", self.settings_dialog, "ghost", height=36, anchor="w",
            font=f(14)).pack(fill="x")
        self.count_label = ctk.CTkLabel(bottom, text="", font=f(12), text_color=T["muted"])
        self.count_label.pack(anchor="w", padx=10, pady=(8, 0))

        gh = ctk.CTkFrame(side, fg_color="transparent")
        gh.pack(fill="x", padx=24, pady=(22, 4))
        ctk.CTkLabel(gh, text="GROUPS", font=f(11, True), text_color=T["muted"]).pack(side="left")
        btn(gh, "＋ New", self.new_group, "ghost", width=60, height=24, font=f(12)).pack(side="right")
        self.groups_frame = ctk.CTkScrollableFrame(side, fg_color="transparent",
                                                   scrollbar_button_color=T["sidebar"],
                                                   scrollbar_button_hover_color=T["neutral"])
        self.groups_frame.pack(fill="both", expand=True, padx=8)

    def _build_main(self):
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=24, pady=(22, 14))
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(main, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        ctk.CTkLabel(header, text="Accounts", font=f(24, True), text_color=T["text"]).pack(side="left")
        self.select_all = ctk.BooleanVar(value=False)
        checkbox(header, self.select_all, self._toggle_all, "Select all").pack(side="right")
        self.search = entry(header, "Search name, @user or label", width=260)
        self.search.pack(side="right", padx=16)
        self.search.bind("<KeyRelease>", lambda e: self.apply_filter())

        self.list_frame = ctk.CTkScrollableFrame(main, fg_color="transparent",
                                                 scrollbar_button_color=T["neutral"],
                                                 scrollbar_button_hover_color=T["neutral_hover"])
        self.list_frame.grid(row=1, column=0, sticky="nsew")
        self.list_frame.grid_columnconfigure(0, weight=1)

        self.empty = ctk.CTkFrame(self.list_frame, fg_color="transparent")
        ctk.CTkLabel(self.empty, text="◇", font=f(42), text_color=T["neutral_hover"]).pack(pady=(60, 6))
        self.empty_title = ctk.CTkLabel(self.empty, text="", font=f(17, True), text_color=T["text"])
        self.empty_title.pack()
        self.empty_sub = ctk.CTkLabel(self.empty, text="", font=f(13), text_color=T["muted"])
        self.empty_sub.pack(pady=(4, 0))

        # launch panel
        panel = ctk.CTkFrame(main, fg_color=T["panel"], corner_radius=T["radius"] and 16,
                             border_width=T["border_w"], border_color=T["border"])
        panel.grid(row=2, column=0, sticky="ew", pady=(14, 8))
        panel.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(panel, text="Saved", font=f(12, True), text_color=T["muted"]).grid(
            row=0, column=0, sticky="w", padx=(18, 10), pady=(16, 4))
        srow = ctk.CTkFrame(panel, fg_color="transparent")
        srow.grid(row=0, column=1, sticky="ew", pady=(16, 4))
        self.game_menu = ctk.CTkOptionMenu(srow, values=["—"], command=self.pick_game, height=34,
                                           corner_radius=T["radius"] and 9, font=f(13), dropdown_font=f(13),
                                           fg_color=T["card"], button_color=T["neutral"],
                                           button_hover_color=T["neutral_hover"], text_color=T["text"],
                                           dropdown_fg_color=T["panel"], dropdown_hover_color=T["neutral"],
                                           dropdown_text_color=T["text"], dynamic_resizing=False, width=300)
        self.game_menu.pack(side="left")
        btn(srow, "☆ Save current", self.save_game, "neutral", width=120, height=34).pack(side="left", padx=8)
        btn(srow, "Delete", self.delete_game, "danger", width=70, height=34).pack(side="left")

        ctk.CTkLabel(panel, text="Game", font=f(12, True), text_color=T["muted"]).grid(
            row=1, column=0, sticky="w", padx=(18, 10), pady=4)
        self.place = entry(panel, "Place ID or roblox.com/games/… link")
        self.place.grid(row=1, column=1, sticky="ew", pady=4)
        ctk.CTkLabel(panel, text="Server", font=f(12, True), text_color=T["muted"]).grid(
            row=2, column=0, sticky="w", padx=(18, 10), pady=(4, 16))
        self.job = entry(panel, "Optional: Job ID or private server link")
        self.job.grid(row=2, column=1, sticky="ew", pady=(4, 16))

        right = ctk.CTkFrame(panel, fg_color="transparent")
        right.grid(row=0, column=2, rowspan=3, padx=18)
        self.multi = ctk.BooleanVar(value=self.settings.get("separate", True) or IS_WIN)
        if IS_WIN:  # Windows always runs separate windows
            ctk.CTkLabel(right, text="● Multi-window on" if self.multi_ok else "● Multi-window off",
                         font=f(13), text_color=T["green"] if self.multi_ok else T["red"]).pack(anchor="w", pady=(0, 10))
        else:
            ctk.CTkSwitch(right, text="Separate windows", variable=self.multi, font=f(13), text_color=T["text"],
                          progress_color=T["accent"], button_color=T["text"],
                          command=lambda: self.set_setting("separate", self.multi.get())).pack(anchor="w", pady=(0, 10))
        self.launch_sel_btn = btn(right, "Launch selected", self.launch_selected, "primary",
                                  height=42, width=200, font=f(14, True))
        self.launch_sel_btn.pack()

        self.status = ctk.CTkLabel(main, text="Ready", font=f(12), text_color=T["muted"], anchor="w")
        self.status.grid(row=3, column=0, sticky="ew")

    # ------------------------------------------------------------ helpers
    def ui(self, fn):
        """Run fn on the UI thread (safe to call from background threads)."""
        self._ui_queue.put(fn)

    def _pump(self):
        try:
            while True:
                self._ui_queue.get_nowait()()
        except queue.Empty:
            pass
        except Exception as e:
            print("UI error:", e, file=sys.stderr)
        self.after(50, self._pump)

    def set_status(self, text, color=None):
        self.ui(lambda: self.status.configure(text=text, text_color=color or T["muted"]))

    def set_setting(self, key, value):
        self.settings[key] = value
        _save(SETTINGS_FILE, self.settings)

    def run_bg(self, fn, on_error=None):
        def wrapper():
            try:
                fn()
            except Exception as e:
                msg = str(e)
                self.ui(lambda: messagebox.showerror("Roblox Manager", msg, parent=self))
                self.set_status(msg, T["red"])
                if on_error:
                    self.ui(on_error)
        threading.Thread(target=wrapper, daemon=True).start()

    def require_unlock(self, then, reason="launch your Roblox accounts"):
        """If the lock is on and it's been >10 min, ask for Touch ID first."""
        if not self.settings["lock"] or time.time() - self.unlocked_at < 600:
            then()
            return

        def work():
            ok = authenticate(f"Roblox Manager wants to {reason}")
            if ok:
                self.unlocked_at = time.time()
                self.ui(then)
            else:
                self.set_status("Not unlocked.", T["red"])
        threading.Thread(target=work, daemon=True).start()

    def show_lock(self):
        cover = ctk.CTkFrame(self, fg_color=T["bg"], corner_radius=0)
        cover.place(relx=0, rely=0, relwidth=1, relheight=1)
        box = ctk.CTkFrame(cover, fg_color="transparent")
        box.place(relx=0.5, rely=0.45, anchor="center")
        ctk.CTkLabel(box, text="🔒", font=ctk.CTkFont(size=48)).pack()
        ctk.CTkLabel(box, text="Roblox Manager is locked", font=f(18, True), text_color=T["text"]).pack(pady=(8, 4))
        ctk.CTkLabel(box, text="Use Touch ID or your Mac password to open it.", font=f(13),
                     text_color=T["muted"]).pack()

        def unlock():
            def work():
                if authenticate("Roblox Manager wants to unlock"):
                    self.unlocked_at = time.time()
                    self.ui(cover.destroy)
            threading.Thread(target=work, daemon=True).start()

        btn(box, "Unlock", unlock, "primary", width=160, height=40).pack(pady=18)
        self.after(400, unlock)

    def selected_accounts(self):
        return [a for a in self.accounts if a["id"] in self.selected_ids]

    def update_selection_count(self):
        n = len(self.selected_ids)
        self.launch_sel_btn.configure(text=f"Launch selected ({n})" if n else "Launch selected")

    def _toggle_all(self):
        on = self.select_all.get()
        for uid, c in self.cards.items():
            if c.winfo_ismapped() or not on:
                c.selected.set(on)
                (self.selected_ids.add if on else self.selected_ids.discard)(uid)
                c.paint()
        self.update_selection_count()

    # ------------------------------------------------------------ list
    def refresh(self):
        for c in self.cards.values():
            c.destroy()
        self.cards = {}
        ids = {a["id"] for a in self.accounts}
        self.selected_ids &= ids
        for acc in self.accounts:
            self.cards[acc["id"]] = AccountCard(self.list_frame, self, acc)
        self.apply_filter()
        n = len(self.accounts)
        self.count_label.configure(text=f"{n} account{'s' if n != 1 else ''} saved")
        self.update_selection_count()
        self.refresh_games()
        self.refresh_groups()
        self._load_avatars()

    def matches(self, acc, q):
        return not q or any(q in (acc.get(k) or "").lower() for k in ("display", "name", "note")) or q in str(acc["id"])

    def apply_filter(self):
        q = self.search.get().strip().lower() if hasattr(self, "search") else ""
        row = 0
        for acc in self.accounts:
            card = self.cards.get(acc["id"])
            if not card:
                continue
            if self.matches(acc, q):
                card.grid(row=row, column=0, sticky="ew", pady=5, padx=(0, 6))
                row += 1
            else:
                card.grid_remove()
        if row == 0:
            if self.accounts:
                self.empty_title.configure(text="No matches")
                self.empty_sub.configure(text="Try a different name or label.")
            else:
                self.empty_title.configure(text="No accounts yet")
                self.empty_sub.configure(text="Click  ＋ Add account  to sign in to your first one.")
            self.empty.grid(row=0, column=0, sticky="ew")
        else:
            self.empty.grid_forget()

    def _load_avatars(self):
        missing = [a["id"] for a in self.accounts if a["id"] not in self.avatar_cache]
        if not missing:
            return

        def work():
            try:
                imgs = fetch_headshots(missing)
            except Exception:
                return

            def apply():
                for uid, pil in imgs.items():
                    self.avatar_cache[uid] = ctk.CTkImage(light_image=pil, dark_image=pil, size=(46, 46))
                    if uid in self.cards:
                        self.cards[uid].set_avatar(self.avatar_cache[uid])
            self.ui(apply)
        threading.Thread(target=work, daemon=True).start()

    def _poll_running(self):
        ids = [a["id"] for a in self.accounts]

        def work():
            r = running_map(ids)
            mem = system_memory()
            self.ui(lambda: self._apply_running(r, mem))
        threading.Thread(target=work, daemon=True).start()
        self.after(2000, self._poll_running)

    def _apply_running(self, r, mem):
        self.running, self.sysmem = r, mem
        for c in self.cards.values():
            c.update_state()
        self.update_meter()

    def memory_room(self):
        """How many more Roblox windows fit while keeping ~15% of RAM free."""
        m = self.sysmem
        if not m["total"] or m["free_pct"] is None:
            return None
        n = len(self.running)
        avg = (sum(v["mem"] for v in self.running.values()) / n) if n else 1.5 * 1024**3
        avg = max(avg, 0.8 * 1024**3)
        free = m["total"] * m["free_pct"] / 100
        return max(0, int((free - 0.15 * m["total"]) // avg))

    def update_meter(self):
        m = self.sysmem
        if not hasattr(self, "meter") or not m["total"] or m["free_pct"] is None:
            return
        used = 1 - m["free_pct"] / 100
        color = T["green"] if m["free_pct"] > 25 else T["yellow"] if m["free_pct"] > 10 else T["red"]
        self.meter.configure(progress_color=color)
        self.meter.set(used)
        n = len(self.running)
        rmem = sum(v["mem"] for v in self.running.values())
        self.meter_used.configure(text=f"{gb(m['total'] * used)} of {gb(m['total'])} used")
        self.meter_roblox.configure(text=f"Roblox: {gb(rmem)} in {n} window{'s' if n != 1 else ''}" if n
                                    else "No Roblox windows open")
        room = self.memory_room()
        if m["free_pct"] <= 10 or m["swap"] > 2 * 1024**3:
            msg = "Over the limit: expect lag"
        elif m["free_pct"] <= 25 or room == 0:
            msg = "Near the limit"
        else:
            msg = f"Room for about {room} more"
        self.meter_hint.configure(text=msg, text_color=color)

    def _check_logins(self):
        accs = list(self.accounts)

        def work():
            for a in accs:
                state = check_login(get_cookie(a["id"]))
                if state != "unknown" or a["id"] not in self.login_state:
                    self.login_state[a["id"]] = state
                time.sleep(0.3)
            self.ui(lambda: [c.update_state() for c in self.cards.values()])
            expired = [a["name"] for a in accs if self.login_state.get(a["id"]) == "expired"]
            if expired:
                self.set_status(f"Signed out: {', '.join(expired)}. Click 'Sign in again' on the card.", T["red"])
        threading.Thread(target=work, daemon=True).start()
        self.after(15 * 60 * 1000, self._check_logins)

    # ------------------------------------------------------------ drag to reorder
    def drag_start(self, card, e):
        if self.search.get().strip():
            self.set_status("Clear the search box to reorder accounts.", T["red"])
            self.drag = None
            return
        self.drag = {"card": card, "target": None}
        card.configure(border_color=T["accent"])

    def drag_move(self, card, e):
        if not self.drag:
            return
        y = e.y_root
        target = None
        for acc in self.accounts:
            c = self.cards[acc["id"]]
            top = c.winfo_rooty()
            if y < top + c.winfo_height() / 2:
                target = acc["id"]
                break
        if target != self.drag["target"]:
            if self.drag["target"] in self.cards:
                self.cards[self.drag["target"]].drop_hint = False
                self.cards[self.drag["target"]].paint()
            self.drag["target"] = target
            if target in self.cards and target != card.acc["id"]:
                self.cards[target].drop_hint = True
                self.cards[target].paint()

    def drag_end(self, card, e):
        if not self.drag:
            return
        target = self.drag["target"]
        if target in self.cards:
            self.cards[target].drop_hint = False
        moving = card.acc
        if target != moving["id"]:
            self.accounts.remove(moving)
            idx = len(self.accounts) if target is None else next(
                i for i, a in enumerate(self.accounts) if a["id"] == target)
            self.accounts.insert(idx, moving)
            save_accounts(self.accounts)
        self.drag = None
        self.apply_filter()
        for c in self.cards.values():
            c.paint()

    # ------------------------------------------------------------ accounts
    def add_account(self, expect=None):
        def work():
            self.set_status("Sign in using the Roblox window that just opened…", T["accent"])
            cookie = browser_login()
            info = get_user_info(cookie)
            if expect and info["id"] != expect["id"]:
                raise RuntimeError(f"You signed in as @{info['name']}, not @{expect['name']}. "
                                   f"It was added as a separate account.")
            set_cookie(info["id"], cookie)
            existing = next((a for a in self.accounts if a["id"] == info["id"]), None)
            if existing:
                existing.update(name=info["name"], display=info["displayName"])
            else:
                self.accounts.append({"id": info["id"], "name": info["name"], "display": info["displayName"],
                                      "note": "", "color": ""})
            self.login_state[info["id"]] = "ok"
            save_accounts(self.accounts)
            self.ui(self.refresh)
            self.set_status(f"Signed in as @{info['name']}", T["green"])
        self.run_bg(work)

    def edit_account(self, acc):
        m = Modal(self, f"Edit @{acc['name']}")
        ctk.CTkLabel(m.body, text="Label (e.g. Main, Alt, Trader)", font=f(13), text_color=T["muted"],
                     anchor="w").pack(fill="x")
        e = entry(m.body, "No label", width=360)
        e.pack(fill="x", pady=(8, 14))
        if acc.get("note"):
            e.insert(0, acc["note"])
        ctk.CTkLabel(m.body, text="Color", font=f(13), text_color=T["muted"], anchor="w").pack(fill="x")
        current = next((k for k, v in TAG_COLORS.items() if v == acc.get("color")), "None")
        color = ctk.StringVar(value=current)
        swatches = ctk.CTkFrame(m.body, fg_color="transparent")
        swatches.pack(fill="x", pady=(8, 18))
        buttons = {}

        def pick(name):
            color.set(name)
            for n, b in buttons.items():
                b.configure(border_width=3 if n == name else 0)

        for name, hexv in TAG_COLORS.items():
            b = ctk.CTkButton(swatches, text="∅" if not hexv else "", width=30, height=30,
                              corner_radius=T["radius"] and 8, fg_color=hexv or T["neutral"],
                              hover_color=hexv or T["neutral_hover"], border_color=T["text"],
                              text_color=T["muted"], command=lambda n=name: pick(n))
            b.pack(side="left", padx=3)
            buttons[name] = b
        pick(current)

        row = ctk.CTkFrame(m.body, fg_color="transparent")
        row.pack(fill="x")

        def save():
            acc["note"] = e.get().strip()[:20]
            acc["color"] = TAG_COLORS[color.get()]
            save_accounts(self.accounts)
            m.close(True)

        btn(row, "Save", save, "primary", width=90).pack(side="right")
        btn(row, "Cancel", m.close, "neutral", width=90).pack(side="right", padx=8)
        if m.show():
            self.refresh()

    def remove_accounts(self, accounts):
        names = ", ".join("@" + a["name"] for a in accounts)
        if not accounts or not messagebox.askyesno(
                "Remove account", f"Remove {names}?\nIts saved login will be deleted.", parent=self):
            return
        ids = {a["id"] for a in accounts}
        for i in ids:
            stop(i)
            delete_cookie(i)
            if IS_MAC:
                import shutil
                shutil.rmtree(os.path.dirname(instance_paths(i)[0]), ignore_errors=True)
            self.avatar_cache.pop(i, None)
        self.accounts = [a for a in self.accounts if a["id"] not in ids]
        for g in self.groups:
            g["account_ids"] = [i for i in g.get("account_ids", []) if i not in ids]
        _save(GROUPS_FILE, self.groups)
        save_accounts(self.accounts)
        self.refresh()
        self.set_status(f"Removed {names}")

    # ------------------------------------------------------------ launching
    def on_card_launch(self, acc):
        if self.login_state.get(acc["id"]) == "expired":
            self.add_account(expect=acc)
        else:
            self.launch_accounts([acc])

    def stop_accounts(self, accounts):
        for a in accounts:
            stop(a["id"])
        self.set_status(f"Stopped {len(accounts)} account(s)")

    def launch_selected(self):
        accs = self.selected_accounts()
        if not accs:
            self.set_status("Tick at least one account first.", T["red"])
            return
        self.launch_accounts(accs)

    def launch_accounts(self, accounts, place_text=None, server_text=None, target=None, label=None):
        if not accounts:
            self.set_status("No accounts to launch.", T["red"])
            return
        place_text = self.place.get() if place_text is None else place_text
        server = (self.job.get() if server_text is None else server_text).strip()
        place = parse_place_id(place_text)
        if target is None and not place and not is_private_link(server):
            self.set_status("Enter a Place ID, paste a game link, or pick a saved game.", T["red"])
            self.place.focus()
            return
        multi = self.multi.get()
        new = [a for a in accounts if a["id"] not in self.running]
        room = self.memory_room()
        if multi and room is not None and len(new) > room:
            more = "no more" if room == 0 else f"about {room} more"
            if not messagebox.askyesno(
                    "Memory is running low",
                    f"Your computer has room for {more} Roblox window(s), and you're launching {len(new)}.\n\n"
                    "Going over can make every window lag or crash. Launch anyway?", parent=self):
                self.set_status("Launch cancelled to save memory.")
                return
        self.require_unlock(lambda: self._do_launch(accounts, place, server, multi, target, label))

    def _do_launch(self, accounts, place, server, multi, target, label):
        def work():
            failed = []
            for i, a in enumerate(accounts):
                cookie = get_cookie(a["id"])
                if not cookie or self.login_state.get(a["id"]) == "expired":
                    failed.append(f"@{a['name']} (signed out)")
                    continue
                self.set_status(f"Launching @{a['name']} ({i + 1}/{len(accounts)})…", T["accent"])
                try:
                    launch_with_retry(a["id"], cookie, place, server, multi, target,
                                      status=lambda s: self.set_status(s, T["accent"]))
                except Exception as e:
                    failed.append(f"@{a['name']}: {e}")
                    if "expired" in str(e):
                        self.login_state[a["id"]] = "expired"
                if i < len(accounts) - 1:
                    time.sleep(5)
            self.ui(lambda: [c.update_state() for c in self.cards.values()])
            ok = len(accounts) - len(failed)
            if multi and ok > 1 and self.settings.get("auto_arrange"):
                time.sleep(6)
                try:
                    self._tile([a["id"] for a in accounts])
                except PermissionError as e:
                    self.set_status(str(e), T["red"])
            if failed:
                msg = "\n".join(failed)
                self.ui(lambda: messagebox.showwarning(
                    "Some accounts didn't launch", msg, parent=self))
                self.set_status(f"Launched {ok}, {len(failed)} failed", T["red"])
            else:
                self.set_status(f"Launched {ok} account(s){' · ' + label if label else ''}", T["green"])
        threading.Thread(target=work, daemon=True).start()

    def _tile(self, ids=None):
        ids = ids or [a["id"] for a in self.accounts]
        r = running_map(ids)
        pids = [r[i]["main"] for i in ids if i in r]
        return tile_windows(pids)

    def arrange_windows(self):
        def work():
            n = self._tile()
            self.set_status(f"Arranged {n} window(s)" if n else "No Roblox windows are running.",
                            T["green"] if n else None)
        self.run_bg(work)

    # ------------------------------------------------------------ saved games
    def refresh_games(self):
        names = [g["name"] for g in self.games]
        self.game_menu.configure(values=names or ["No saved games"])
        self.game_menu.set("Pick a saved game…" if names else "No saved games")

    def pick_game(self, name):
        g = next((g for g in self.games if g["name"] == name), None)
        if not g:
            return
        self.place.delete(0, "end")
        self.job.delete(0, "end")
        if g.get("place"):
            self.place.insert(0, g["place"])
        if g.get("server"):
            self.job.insert(0, g["server"])
        self.set_status(f"Loaded {name}")

    def save_game(self):
        place = parse_place_id(self.place.get())
        server = self.job.get().strip()
        if not place and not is_private_link(server):
            self.set_status("Fill in Game (and optionally Server) first, then save.", T["red"])
            return

        def work():
            default = game_name(place) if place else ""
            if server and default:
                default += " (private)" if is_private_link(server) else " (server)"
            self.ui(lambda: self._finish_save_game(place, server, default or "My game"))
        self.set_status("Looking up game name…")
        self.run_bg(work)

    def _finish_save_game(self, place, server, default):
        name = ask_text(self, "Save game", "Name for this game / server", default)
        if not name:
            return
        self.games = [g for g in self.games if g["name"] != name]
        self.games.append({"name": name, "place": place or "", "server": server})
        _save(GAMES_FILE, self.games)
        self.refresh_games()
        self.game_menu.set(name)
        self.set_status(f"Saved {name}", T["green"])

    def delete_game(self):
        name = self.game_menu.get()
        if not any(g["name"] == name for g in self.games):
            self.set_status("Pick a saved game to delete.", T["red"])
            return
        if messagebox.askyesno("Delete saved game", f"Delete {name}?", parent=self):
            self.games = [g for g in self.games if g["name"] != name]
            _save(GAMES_FILE, self.games)
            self.refresh_games()

    # ------------------------------------------------------------ groups
    def refresh_groups(self):
        for w in self.groups_frame.winfo_children():
            w.destroy()
        if not self.groups:
            for line in ("Tick accounts, then", "＋ New to make a group."):
                ctk.CTkLabel(self.groups_frame, text=line, font=f(12), text_color=T["muted"],
                             anchor="w").pack(anchor="w", padx=8)
        for g in self.groups:
            row = ctk.CTkFrame(self.groups_frame, fg_color="transparent")
            row.pack(fill="x", pady=2)
            n = len(g.get("account_ids", []))
            b = btn(row, f"▶  {g['name']}  ·  {n}", lambda g=g: self.launch_group(g), "neutral",
                    height=34, anchor="w", font=f(13))
            b.pack(side="left", fill="x", expand=True)
            btn(row, "✕", lambda g=g: self.delete_group(g), "danger", width=28, height=34).pack(side="left", padx=(4, 0))

    def new_group(self):
        accs = self.selected_accounts()
        if not accs:
            self.set_status("Tick the accounts for the group first, then click ＋ New.", T["red"])
            return
        name = ask_text(self, "New group", f"Name for this group of {len(accs)} account(s).\n"
                        "The current Game and Server are saved with it (leave them empty to choose each time).")
        if not name:
            return
        self.groups = [g for g in self.groups if g["name"] != name]
        self.groups.append({"name": name, "account_ids": [a["id"] for a in accs],
                            "place": parse_place_id(self.place.get()) or "", "server": self.job.get().strip()})
        _save(GROUPS_FILE, self.groups)
        self.refresh_groups()
        self.set_status(f"Group {name} created", T["green"])

    def launch_group(self, g):
        accs = [a for a in self.accounts if a["id"] in g.get("account_ids", [])]
        if g.get("place") or g.get("server"):
            self.launch_accounts(accs, g.get("place", ""), g.get("server", ""), label=g["name"])
        else:
            self.launch_accounts(accs, label=g["name"])

    def delete_group(self, g):
        if messagebox.askyesno("Delete group", f"Delete group {g['name']}? Accounts aren't affected.", parent=self):
            self.groups.remove(g)
            _save(GROUPS_FILE, self.groups)
            self.refresh_groups()

    # ------------------------------------------------------------ join a friend
    def join_friend_dialog(self):
        if not self.accounts:
            self.set_status("Add an account first.", T["red"])
            return
        m = Modal(self, "Join a friend", width=520)
        ctk.CTkLabel(m.body, text="Look at the friends of", font=f(13), text_color=T["muted"],
                     anchor="w").pack(fill="x")
        labels = {f"{a.get('display') or a['name']} (@{a['name']})": a for a in self.accounts}
        src = ctk.CTkOptionMenu(m.body, values=list(labels), height=34, width=460, font=f(13),
                                dropdown_font=f(13), fg_color=T["card"], button_color=T["neutral"],
                                button_hover_color=T["neutral_hover"], text_color=T["text"],
                                dropdown_fg_color=T["panel"], dropdown_hover_color=T["neutral"],
                                corner_radius=T["radius"] and 9, dynamic_resizing=False)
        src.pack(fill="x", pady=(6, 12))
        info = ctk.CTkLabel(m.body, text="", font=f(12), text_color=T["muted"], anchor="w", justify="left")
        info.pack(fill="x")
        lst = ctk.CTkScrollableFrame(m.body, height=300, width=470, fg_color=T["bg"],
                                     corner_radius=T["radius"] and 10)
        lst.pack(fill="both", pady=10)
        joiners = self.selected_accounts()

        def show(friends, source):
            for w in lst.winfo_children():
                w.destroy()
            if not friends:
                ctk.CTkLabel(lst, text="None of this account's friends are in a game right now\n"
                             "(or their privacy settings hide it).", font=f(13), text_color=T["muted"]).pack(pady=30)
                return
            for fr in friends:
                row = ctk.CTkFrame(lst, fg_color=T["card"], corner_radius=T["radius"] and 10)
                row.pack(fill="x", pady=3, padx=2)
                txt = ctk.CTkFrame(row, fg_color="transparent")
                txt.pack(side="left", padx=12, pady=8)
                ctk.CTkLabel(txt, text=f"{fr['display']}  @{fr['name']}", font=f(13, True),
                             text_color=T["text"]).pack(anchor="w")
                ctk.CTkLabel(txt, text=fr["location"][:48], font=f(12), text_color=T["muted"]).pack(anchor="w")
                go = [a for a in (joiners or self.accounts) if a["id"] != source["id"]]
                btn(row, f"Join ({len(go)})", lambda fr=fr, go=go: (m.close(), self.launch_accounts(
                    go, target=("follow", fr["id"]), label=f"joining @{fr['name']}")), "primary",
                    width=90).pack(side="right", padx=10)

        def load(*_):
            source = labels[src.get()]
            info.configure(text="Loading…")
            who = f"{len(joiners)} ticked account(s)" if joiners else "all your other accounts"
            for w in lst.winfo_children():
                w.destroy()

            def work():
                try:
                    friends = friends_in_game(get_cookie(source["id"]), source["id"])
                    self.ui(lambda: (info.configure(text=f"Friends in a game. Join sends {who}."),
                                           show(friends, source)))
                except Exception as e:
                    msg = str(e)
                    self.ui(lambda: info.configure(text=msg, text_color=T["red"]))
            threading.Thread(target=work, daemon=True).start()

        src.configure(command=load)
        btn(m.body, "Close", m.close, "neutral", width=90).pack(anchor="e")
        self.after(100, load)
        m.show()

    # ------------------------------------------------------------ settings
    def settings_dialog(self):
        m = Modal(self, "Settings", width=440)

        def section(text):
            ctk.CTkLabel(m.body, text=text, font=f(11, True), text_color=T["muted"], anchor="w").pack(
                fill="x", pady=(10, 6))

        section("APPEARANCE")
        theme = ctk.CTkSegmentedButton(m.body, values=["Modern", "Pixel"], font=f(13), height=34,
                                       selected_color=T["accent"], selected_hover_color=T["accent_hover"],
                                       unselected_color=T["card"], unselected_hover_color=T["neutral"],
                                       text_color=T["text"], corner_radius=T["radius"] and 9)
        theme.set(self.settings.get("theme", "modern").capitalize())
        theme.pack(fill="x")

        section("WINDOWS")
        arrange = ctk.BooleanVar(value=self.settings.get("auto_arrange", True))
        ctk.CTkSwitch(m.body, text="Arrange windows in a grid after launching several",
                      variable=arrange, font=f(13), text_color=T["text"], progress_color=T["accent"]).pack(anchor="w")

        lock = ctk.BooleanVar(value=self.settings.get("lock", False))
        if IS_MAC:
            section("SECURITY")
            ctk.CTkSwitch(m.body, text="Require Touch ID or password to open and launch",
                          variable=lock, font=f(13), text_color=T["text"], progress_color=T["accent"]).pack(anchor="w")

        section("BACKUP")
        ctk.CTkLabel(m.body, text="Backups hold names, labels, saved games and groups.\n"
                     "Logins are never included: sign in again after restoring.",
                     font=f(12), text_color=T["muted"], justify="left", anchor="w").pack(fill="x")
        brow = ctk.CTkFrame(m.body, fg_color="transparent")
        brow.pack(fill="x", pady=8)
        btn(brow, "Export backup…", lambda: self.export_backup(m), "neutral", width=150).pack(side="left")
        btn(brow, "Restore backup…", lambda: self.import_backup(m), "neutral", width=150).pack(side="left", padx=8)

        row = ctk.CTkFrame(m.body, fg_color="transparent")
        row.pack(fill="x", pady=(16, 0))

        def save():
            new_theme = theme.get().lower()
            changed = new_theme != self.settings.get("theme")
            turning_on_lock = lock.get() and not self.settings.get("lock")
            self.settings.update(theme=new_theme, auto_arrange=arrange.get(), lock=lock.get())
            _save(SETTINGS_FILE, self.settings)
            m.close(True)
            if turning_on_lock:
                self.unlocked_at = time.time()
            if changed:
                self.apply_theme()
                self.build_ui()
            self.set_status("Settings saved", T["green"])

        btn(row, "Save", save, "primary", width=90).pack(side="right")
        btn(row, "Cancel", m.close, "neutral", width=90).pack(side="right", padx=8)
        m.show()

    def export_backup(self, parent):
        path = filedialog.asksaveasfilename(parent=parent, defaultextension=".json",
                                            initialfile=f"roblox-manager-backup-{time.strftime('%Y%m%d')}.json")
        if path:
            export_backup(path, self.accounts, self.games, self.groups, self.settings)
            self.set_status(f"Backup saved to {os.path.basename(path)}", T["green"])

    def import_backup(self, parent):
        path = filedialog.askopenfilename(parent=parent, filetypes=[("Backup", "*.json")])
        if not path:
            return
        try:
            added = import_backup(path, self.accounts, self.games, self.groups)
        except Exception as e:
            messagebox.showerror("Restore backup", str(e), parent=parent)
            return
        save_accounts(self.accounts)
        _save(GAMES_FILE, self.games)
        _save(GROUPS_FILE, self.groups)
        for a in self.accounts:
            if not get_cookie(a["id"]):
                self.login_state[a["id"]] = "expired"
        self.refresh()
        self.set_status(f"Restored. {added} account(s) added: click 'Sign in again' on each.", T["green"])


if __name__ == "__main__":
    if "--login" in sys.argv:
        _login_window_main()
    else:
        App().mainloop()
