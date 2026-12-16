"""
Reconhecimento de jogos e de onde cada um guarda seus saves.

Usa a base da comunidade Ludusavi (https://github.com/mtkennerly/ludusavi-manifest),
que lista, para milhares de jogos da Steam, as pastas de save no Windows, no
Linux e (via Proton) no Linux rodando jogos do Windows.

A base é baixada uma vez (uns 18 MB), reduzida só aos jogos da Steam e guardada
em cache/saves_db.json. Ela é atualizada sozinha a cada 14 dias.
Precisa do PyYAML apenas para montar o cache (pip install pyyaml).
"""

import functools
import getpass
import glob
import itertools
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

MANIFEST_URL = ("https://raw.githubusercontent.com/mtkennerly/"
                "ludusavi-manifest/master/data/manifest.yaml")
BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CACHE = BASE / "cache" / "saves_db.json"
MAX_AGE = 14 * 86400  # segundos


# --------------------------------------------------------------------------
# Base de dados
# --------------------------------------------------------------------------
def load_db(log=print, force=False):
    """Devolve {appid(str): {"name", "dirs", "files"}}; {} se não houver base."""
    fresh = CACHE.exists() and (time.time() - CACHE.stat().st_mtime) < MAX_AGE
    if fresh and not force:
        try:
            db = json.loads(CACHE.read_text(encoding="utf-8"))
            # cache feito por uma versão antiga (sem o aviso "ubi"): refaz uma vez
            if not db or "ubi" in next(iter(db.values())):
                return db
        except Exception:
            pass
    try:
        db = _download_and_build(log)
        CACHE.parent.mkdir(exist_ok=True)
        CACHE.write_text(json.dumps(db, ensure_ascii=False), encoding="utf-8")
        log(f"Base de jogos atualizada: {len(db)} ids da Steam reconhecíveis.")
        return db
    except Exception as e:
        log(f"Não foi possível atualizar a base de jogos: {e}")
        if CACHE.exists():
            try:
                log("Usando a base antiga que já estava salva.")
                return json.loads(CACHE.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}


def _download_and_build(log):
    try:
        import yaml
    except ImportError:
        raise RuntimeError("PyYAML não está instalado (rode: pip install pyyaml)")

    log("Baixando a base de jogos (uns 18 MB, só de vez em quando)...")
    req = urllib.request.Request(MANIFEST_URL, headers={"User-Agent": "steam-save-backup"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()

    log("Processando a base de jogos (pode levar até 1 minuto)...")
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    data = yaml.load(raw, Loader=loader)

    db = {}
    for name, game in data.items():
        if not isinstance(game, dict):
            continue
        ids = []
        sid = (game.get("steam") or {}).get("id")
        if sid:
            ids.append(int(sid))
        ids += [int(x) for x in ((game.get("id") or {}).get("steamExtra") or [])]
        if not ids:
            continue
        files = []
        # jogo com nuvem da Ubisoft (Ubisoft Connect pode devolver o save antigo)
        ubi = bool((game.get("cloud") or {}).get("uplay"))
        for path, info in (game.get("files") or {}).items():
            info = info or {}
            if "save" in (info.get("tags") or []):
                when = info.get("when") or []
                ubi = ubi or any(isinstance(c, dict) and c.get("store") == "uplay"
                                 for c in when)
                files.append({"p": path, "w": when})
        entry = {"name": name,
                 "dirs": list((game.get("installDir") or {}).keys()),
                 "files": files,
                 "ubi": ubi}
        for i in ids:
            db[str(i)] = entry
    return db


def ubi_appids():
    """AppIDs de jogos que usam a nuvem da Ubisoft, pela base já salva em cache.
    Nunca baixa nada (é chamada a cada varredura)."""
    try:
        db = json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return set()
    return {a for a, e in db.items() if e.get("ubi")}


def store_names(appids, log=print, limit=60):
    """Nomes pela API pública da loja Steam, para ids fora da base. Usa cache."""
    cache_file = CACHE.with_name("names.json")
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    todo = [a for a in sorted(appids, key=int) if a not in cache][:limit]
    if todo:
        log(f"Consultando o nome de {len(todo)} jogos na loja da Steam...")
    for appid in todo:
        try:
            url = f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic"
            req = urllib.request.Request(url, headers={"User-Agent": "steam-save-backup"})
            with urllib.request.urlopen(req, timeout=8) as r:
                info = json.loads(r.read().decode("utf-8")).get(appid, {})
            cache[appid] = (info.get("data") or {}).get("name", "") if info.get("success") else ""
        except Exception:
            break  # sem internet ou limite da API: tenta de novo na próxima vez
    if todo:
        try:
            CACHE.parent.mkdir(exist_ok=True)
            cache_file.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return {a: n for a, n in cache.items() if n and a in appids}


# --------------------------------------------------------------------------
# Informações da instalação local
# --------------------------------------------------------------------------
def installed_info(libs):
    """{appid: (pasta_da_biblioteca, installdir)} lendo os appmanifest_*.acf."""
    out = {}
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            try:
                t = acf.read_text(encoding="utf-8", errors="ignore")
                appid = re.search(r'"appid"\s+"(\d+)"', t).group(1)
                d = re.search(r'"installdir"\s+"([^"]+)"', t).group(1)
                out[appid] = (lib, d)
            except Exception:
                continue
    return out


def known_appids(steam, libs):
    """AppIDs que deixaram rastro neste PC: userdata e prefixos do Proton."""
    ids = set()
    for user in (steam / "userdata").glob("*"):
        if user.name.isdigit():
            ids |= {a.name for a in user.iterdir() if a.is_dir() and a.name.isdigit()}
    for lib in libs:
        compat = lib / "steamapps" / "compatdata"
        if compat.exists():
            ids |= {a.name for a in compat.iterdir() if a.is_dir() and a.name.isdigit()}
    return ids


# --------------------------------------------------------------------------
# Resolução dos caminhos
# --------------------------------------------------------------------------
def _plats():
    if os.name == "nt":
        return ["windows"]
    if sys.platform == "darwin":
        return ["mac"]
    return ["linux", "windows"]  # "windows" = jogos do Windows via Proton


@functools.lru_cache(maxsize=None)
def _win_documents():
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf)  # CSIDL_PERSONAL
        if buf.value:
            return buf.value
    except Exception:
        pass
    return str(Path.home() / "Documents")


def _platform_ctx(plat, appid, libs):
    """Valores dos <marcadores> de sistema; None se não se aplica a este PC."""
    home = Path.home()
    if plat == "windows" and os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", str(home / "AppData/Local"))
        return {
            "home": str(home),
            "winAppData": os.environ.get("APPDATA", str(home / "AppData/Roaming")),
            "winLocalAppData": local,
            "winLocalAppDataLow": str(Path(local).parent / "LocalLow"),
            "winDocuments": _win_documents(),
            "winPublic": os.environ.get("PUBLIC", r"C:\Users\Public"),
            "winProgramData": os.environ.get("ProgramData", r"C:\ProgramData"),
            "winDir": os.environ.get("SystemRoot", r"C:\Windows"),
            "osUserName": os.environ.get("USERNAME", ""),
        }
    if plat == "windows":  # Linux + Proton
        for lib in libs:
            drive = lib / "steamapps" / "compatdata" / appid / "pfx" / "drive_c"
            if drive.exists():
                user = drive / "users" / "steamuser"
                return {
                    "_drive": str(drive),
                    "home": str(user),
                    "winAppData": str(user / "AppData/Roaming"),
                    "winLocalAppData": str(user / "AppData/Local"),
                    "winLocalAppDataLow": str(user / "AppData/LocalLow"),
                    "winDocuments": str(user / "Documents"),
                    "winPublic": str(drive / "users/Public"),
                    "winProgramData": str(drive / "ProgramData"),
                    "winDir": str(drive / "windows"),
                    "osUserName": "steamuser",
                }
        return None
    if plat == "linux" and sys.platform.startswith("linux"):
        return {
            "home": str(home),
            "xdgData": os.environ.get("XDG_DATA_HOME") or str(home / ".local/share"),
            "xdgConfig": os.environ.get("XDG_CONFIG_HOME") or str(home / ".config"),
            "osUserName": getpass.getuser(),
        }
    if plat == "mac" and sys.platform == "darwin":
        return {"home": str(home), "osUserName": getpass.getuser()}
    return None


def _rule_store(when, plat, template):
    """
    Loja a que a regra se refere: "steam", "uplay" ou "" (qualquer).
    None se a regra não vale para este sistema.
    """
    if not when:
        return ""
    store_specific = any(m in template for m in ("<root>", "<base>", "<game>", "<storeUserId>"))
    for cond in when:
        if "os" in cond and cond["os"] != plat:
            continue
        store = cond.get("store", "")
        if store in ("", "steam", "uplay"):
            return store
        if not store_specific:  # ex.: mesma pasta do AppData em GOG/Epic
            return ""
    return None


def _uplay_roots(ctx):
    """Pastas do Ubisoft Connect (onde ficam savegames/ e games/)."""
    cands = []
    if ctx.get("_drive"):  # Proton
        cands.append(Path(ctx["_drive"]) / "Program Files (x86)/Ubisoft/Ubisoft Game Launcher")
    elif os.name == "nt":
        try:
            import winreg
            for key in (r"SOFTWARE\WOW6432Node\Ubisoft\Launcher", r"SOFTWARE\Ubisoft\Launcher"):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                        cands.append(Path(winreg.QueryValueEx(k, "InstallDir")[0]))
                except OSError:
                    pass
        except ImportError:
            pass
        for env in ("ProgramFiles(x86)", "ProgramFiles"):
            if os.environ.get(env):
                cands.append(Path(os.environ[env]) / "Ubisoft" / "Ubisoft Game Launcher")
    out, seen = [], set()
    for c in cands:
        if c.exists() and _norm(c) not in seen:
            seen.add(_norm(c))
            out.append(c)
    return out


def _expand(template, ctx, steam, libs, dirs, users, store=""):
    """Troca os <marcadores> e devolve padrões de glob."""
    combos = []  # (root, base_dir_parent, game_dir, user_id)
    if store == "uplay":
        for root in _uplay_roots(ctx):
            ids = ([u.name for u in (root / "savegames").glob("*") if u.is_dir()]
                   if "<storeUserId>" in template else [""])
            for d, u in itertools.product(dirs if ("<base>" in template or "<game>" in template)
                                          else [""], ids):
                combos.append((root, root / "games", d, u))
    else:
        roots = libs if ("<root>" in template or "<base>" in template) else [steam]
        dir_opts = dirs if ("<base>" in template or "<game>" in template) else [""]
        user_opts = users if "<storeUserId>" in template else [""]
        for root, d, u in itertools.product(roots, dir_opts, user_opts):
            combos.append((root, Path(root) / "steamapps" / "common", d, u))

    out = []
    for root, common, d, u in combos:
        values = dict(ctx)
        values.update(root=str(root), game=d, storeUserId=u, base=str(Path(common) / d))
        p = re.sub(r"<(\w+)>",
                   lambda m: glob.escape(values[m.group(1)]) if m.group(1) in values else m.group(0),
                   template)
        if "<" in p:  # marcador que não sabemos resolver
            continue
        out.append(os.path.normpath(p))
    return out


def find_game_saves(entry, appid, steam, libs, users, installed):
    """Caminhos de save que existem de fato neste PC para o jogo."""
    dirs = []
    if appid in installed:
        dirs.append(installed[appid][1])
    dirs += [d for d in entry["dirs"] if d not in dirs]

    found, seen = [], set()
    for plat in _plats():
        ctx = _platform_ctx(plat, appid, libs)
        if ctx is None:
            continue
        for f in entry["files"]:
            store = _rule_store(f["w"], plat, f["p"])
            if store is None:
                continue
            for pattern in _expand(f["p"], ctx, steam, libs, dirs, users, store):
                for hit in glob.glob(pattern, recursive=True):
                    key = os.path.normcase(os.path.abspath(hit))
                    if key not in seen:
                        seen.add(key)
                        found.append(Path(hit))
    return found


# --------------------------------------------------------------------------
# Filtros de segurança
# --------------------------------------------------------------------------
def _norm(p):
    return os.path.normcase(os.path.abspath(str(p)))


@functools.lru_cache(maxsize=None)
def _broad_paths():
    home = Path.home()
    paths = [home, home / "Documents", home / "Desktop", home / "Saved Games",
             home / "AppData", home / "AppData/Roaming", home / "AppData/Local",
             home / "AppData/LocalLow", home / ".config", home / ".local",
             home / ".local/share", home / "Library", home / "Library/Application Support",
             Path(_win_documents()) if os.name == "nt" else home / "Documents"]
    for var in ("APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PUBLIC"):
        if os.environ.get(var):
            paths.append(Path(os.environ[var]))
    if os.environ.get("LOCALAPPDATA"):
        paths.append(Path(os.environ["LOCALAPPDATA"]).parent / "LocalLow")
    return {_norm(p) for p in paths}


def too_broad(path):
    """Evita 'salvar' a pasta pessoal inteira ou a instalação inteira do jogo."""
    path = Path(path)
    if _norm(path) in _broad_paths() or len(path.resolve().parts) <= 2:
        return True
    if path.parent.name == "common" and path.parent.parent.name == "steamapps":
        return True  # pasta de instalação do jogo (pode ter vários GB)
    return False


def is_inside(path, parent):
    a, b = _norm(path), _norm(parent)
    return a == b or a.startswith(b + os.sep)
