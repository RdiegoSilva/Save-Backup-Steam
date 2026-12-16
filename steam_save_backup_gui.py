#!/usr/bin/env python3
"""
Interface gráfica do Steam Save Backup.
Precisa estar na mesma pasta que steam_save_backup.py.
"""

import io
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from datetime import datetime
from pathlib import Path
import tkinter as tk
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox, simpledialog, ttk

try:  # imagens dos jogos (opcional): pip install pillow
    from PIL import Image, ImageOps, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

import steam_save_backup as core


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def fmt_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def folder_stats(path):
    """(quantidade de arquivos, tamanho total em bytes, data do arquivo mais recente)"""
    if path.is_file():
        st = path.stat()
        return 1, st.st_size, st.st_mtime
    count = size = 0
    newest = 0.0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                st = f.stat()
                count += 1
                size += st.st_size
                newest = max(newest, st.st_mtime)
        except OSError:
            pass
    return count, size, newest


def fmt_when(ts):
    """'hoje', 'ontem', 'há 5 dias' ou a data."""
    days = (datetime.now().date() - datetime.fromtimestamp(ts).date()).days
    if days <= 0:
        return "hoje"
    if days == 1:
        return "ontem"
    if days < 30:
        return f"há {days} dias"
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y")


# --------------------------------------------------------------------------
# Saves da Ubisoft: .../Ubisoft Game Launcher/savegames/<código da conta>/<id do jogo>
# --------------------------------------------------------------------------
def ubi_info(path):
    """None se não é save do Ubisoft Connect; senão o código da conta ("" se não achar)."""
    parts = [x for x in str(path).replace("\\", "/").split("/") if x]
    low = [x.lower() for x in parts]
    for i in range(1, len(low)):
        if low[i] == "savegames" and low[i - 1] == "ubisoft game launcher":
            return parts[i + 1] if i + 1 < len(parts) else ""
    return None


def ubi_label(account, accounts):
    """Nome legível no lugar do código da conta."""
    if not account:
        return "Ubisoft"
    if not accounts or len(accounts) <= 1:
        return "Ubisoft • sua conta"
    return f"Ubisoft • conta {accounts.index(account) + 1} ({account[:8]})"


def manifest_accounts(manifest):
    return sorted({a for m in manifest for a in [ubi_info(m["dest"])] if a})


def shown_kind(it):
    """Texto da coluna 'Origem'. Na Ubisoft inclui quando o save foi mexido pela última vez."""
    if it.get("ubi_path") and it.get("played"):
        return f"{it['kind']} • última vez jogado: {fmt_when(it['played'])}"
    return it["kind"]


def describe(prefix, dest=None, accounts=None):
    """Converte o prefixo do zip em (nome do jogo, appid, tipo).
    Com o caminho original (dest), saves da Ubisoft ganham um nome legível."""
    parts = prefix.split("/")
    kind_root = parts[0]
    if kind_root == "userdata":
        appid, _, name = parts[2].partition(" - ")
        kind = "Steam Cloud (userdata)"
    elif kind_root == "proton":
        appid, _, name = parts[1].partition(" - ")
        kind = "Proton: " + "/".join(parts[2:])
    elif kind_root == "games":
        appid, _, name = parts[1].partition(" - ")
        kind = "Reconhecido: " + parts[2].split("_", 1)[-1]
        account = ubi_info(dest) if dest else None
        if account is not None:
            kind = ubi_label(account, accounts)
    elif kind_root == "windows":
        return parts[1].replace("_", " / "), "", "Pasta comum do Windows"
    elif kind_root == "extra":
        return parts[1].split("_", 1)[-1], "", "Pasta extra"
    else:
        return prefix, "", ""
    if name in ("", "desconhecido"):
        name = f"AppID {appid} (jogo não instalado)"
    return name, appid, kind


def open_folder(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(path)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def normalize(text):
    """Minúsculas e sem acentos, para a busca."""
    text = unicodedata.normalize("NFD", str(text).lower())
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


# --------------------------------------------------------------------------
# Preferências (modo de exibição e ordem), lembradas entre uma abertura e outra
# --------------------------------------------------------------------------
SORTS = {"az": "Nome (A → Z)", "za": "Nome (Z → A)",
         "recent": "Jogados há pouco", "size": "Maior tamanho"}


def _prefs_file():
    return core.app_dir() / "cache" / "prefs.json"


def load_prefs():
    try:
        return json.loads(_prefs_file().read_text(encoding="utf-8"))
    except Exception:  # noqa
        return {}


def save_prefs(**kw):
    try:
        data = load_prefs()
        data.update(kw)
        f = _prefs_file()
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------
# Situação do backup de cada save
# --------------------------------------------------------------------------
BACKUP_NAME = re.compile(r"steam_saves_(?:completo|parcial)_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.zip$")
STAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"


def norm_path(p):
    return os.path.normcase(os.path.abspath(str(p)))


def last_backups(folder):
    """{caminho do save: instante do backup mais recente que o incluiu}.
    Lê o manifest de cada .zip da pasta de backups (só os que mudaram desde a
    última vez, o resto vem de cache/backup_index.json)."""
    folder = Path(folder)
    idx_file = core.app_dir() / "cache" / "backup_index.json"
    try:
        idx = json.loads(idx_file.read_text(encoding="utf-8"))
    except Exception:  # noqa
        idx = {}
    known = idx.get(str(folder), {})
    fresh = {}
    for z in folder.glob("steam_saves_*.zip"):
        m = BACKUP_NAME.search(z.name)
        if not m:
            continue
        try:
            st = z.stat()
            old = known.get(z.name)
            if old and old["size"] == st.st_size and old["mtime"] == st.st_mtime:
                fresh[z.name] = old
                continue
            with zipfile.ZipFile(z) as zf:
                dests = [x["dest"] for x in json.loads(zf.read(core.MANIFEST_NAME))]
            fresh[z.name] = dict(size=st.st_size, mtime=st.st_mtime, dests=dests,
                                 t=datetime.strptime(m.group(1), STAMP_FORMAT).timestamp())
        except Exception:  # noqa  (zip em andamento, incompleto ou corrompido)
            continue
    idx[str(folder)] = fresh
    try:
        idx_file.parent.mkdir(exist_ok=True)
        idx_file.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    out = {}
    for e in fresh.values():
        for d in e["dests"]:
            k = norm_path(d)
            if e["t"] > out.get(k, 0):
                out[k] = e["t"]
    return out


def verify_backup(zip_path, expected_files):
    """Confere o .zip recém-criado. Devolve None se está ok, senão o motivo."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            bad = zf.testzip()  # lê tudo e confere o CRC de cada arquivo
            if bad:
                return f"arquivo corrompido dentro do zip: {bad}"
            names = [i.filename for i in zf.infolist() if i.filename != core.MANIFEST_NAME]
            if len(names) != expected_files:
                return f"o zip tem {len(names)} arquivos, o esperado eram {expected_files}"
            json.loads(zf.read(core.MANIFEST_NAME))
    except Exception as e:  # noqa
        return str(e)
    return None


# --------------------------------------------------------------------------
# Carregar / substituir / excluir saves
# --------------------------------------------------------------------------
def local_env():
    """O que existe neste PC: Steam, bibliotecas, contas e jogos instalados."""
    import game_recognition as gr
    steam = core.find_steam_path()
    if not steam:
        raise RuntimeError("Pasta da Steam não encontrada.")
    libs = core.library_folders(steam)
    users = [u for u in (steam / "userdata").glob("*")
             if u.is_dir() and u.name.isdigit() and u.name != "0"]
    users.sort(key=lambda u: u.stat().st_mtime, reverse=True)
    return dict(steam=steam, libs=libs, users=[u.name for u in users],
                installed=gr.installed_info(libs))


def default_target(m, env):
    """(pasta padrão deste PC para o item do backup, problema ou "").
    O caminho gravado no backup é o do PC antigo: aqui ele é adaptado para a
    conta da Steam, a biblioteca e o usuário atuais."""
    s = m["dest"].replace("\\", "/")
    appid = describe(m["prefix"])[1]

    hit = re.search(r"/userdata/(\d+)/(.+)$", s)
    if hit:
        uid, rest = hit.groups()
        if uid not in env["users"]:
            if not env["users"]:
                return Path(m["dest"]), "entre na sua conta na Steam uma vez"
            uid = env["users"][0]  # conta usada mais recentemente
        return env["steam"] / "userdata" / uid / rest, ""

    hit = re.search(r"/steamapps/compatdata/(\d+)/(.+)$", s)
    if hit:
        pid, rest = hit.groups()
        for lib in env["libs"]:
            pfx = lib / "steamapps" / "compatdata" / pid
            if pfx.exists():
                return pfx / rest, ""
        return Path(m["dest"]), "abra o jogo uma vez antes (falta o Proton)"

    hit = re.search(r"/steamapps/common/([^/]+)(?:/(.+))?$", s)
    if hit:
        d, rest = hit.group(1), hit.group(2) or ""
        if appid in env["installed"]:
            lib, d = env["installed"][appid]
            return lib / "steamapps" / "common" / d / rest, ""
        for lib in env["libs"]:
            base = lib / "steamapps" / "common" / d
            if base.exists():
                return base / rest, ""
        return Path(m["dest"]), "instale o jogo antes"

    hit = re.match(r"^(?:[A-Za-z]:/Users/(?!Public(?:/|$))[^/]+|/home/[^/]+|/Users/[^/]+)/(.+)$",
                   s, re.I)
    if hit:
        rest = hit.group(1)
        original = Path(m["dest"])
        if original.is_absolute() and original.parent.is_dir():  # a pasta original existe neste PC: usa ela
            return original, ""
        if os.name == "nt" and rest.lower().startswith("documents/"):
            import game_recognition as gr  # Documentos pode estar no OneDrive
            return Path(gr._win_documents()) / rest[len("documents/"):], ""
        return Path.home() / rest, ""

    return Path(m["dest"]), ""


def has_files(path):
    if path.is_file():
        return True
    return path.is_dir() and any(f.is_file() for f in path.rglob("*"))


def has_conflict(zp, m, target):
    """Já existe save onde este item seria gravado? Em pastas de um jogo só,
    qualquer arquivo conta; em pastas compartilhadas (My Games, AppData...),
    só contam os arquivos que o backup gravaria por cima."""
    if m["is_file"] or m["prefix"].split("/")[0] in ("userdata", "games"):
        return has_files(target)
    pre = m["prefix"] + "/"
    with zipfile.ZipFile(zp) as zf:
        return any((target / n[len(pre):]).is_file() for n in zf.namelist()
                   if n.startswith(pre) and not n.endswith("/"))


def make_safety_zip(entries, folder):
    """Copia o que está no PC antes de mexer. entries: [(prefixo, Path)].
    Qualquer erro aqui cancela a operação. Devolve o zip, ou None se não havia nada."""
    entries = [(pre, p) for pre, p in entries if has_files(p)]
    if not entries:
        return None
    folder = Path(folder) / "seguranca"
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"antes_de_alterar_{datetime.now():%Y-%m-%d_%H-%M-%S-%f}.zip"
    manifest = []
    try:
        with zipfile.ZipFile(out, "x", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            for pre, p in entries:
                is_file = p.is_file()
                files = [p] if is_file else [f for f in p.rglob("*") if f.is_file()]
                for f in files:
                    rel = p.name if is_file else f.relative_to(p).as_posix()
                    zf.write(f, f"{pre}/{rel}")
                manifest.append({"prefix": pre, "dest": str(p), "is_file": is_file})
            zf.writestr(core.MANIFEST_NAME, json.dumps(manifest, indent=2, ensure_ascii=False))
    except Exception as e:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"não consegui fazer a cópia de segurança, nada foi alterado: {e}")
    return out


def safety_before_restore(zp, entries, folder):
    """Copia os arquivos que a restauração vai gravar por cima (só eles).
    Qualquer erro cancela a restauração. Devolve o zip, ou None se não há nada."""
    folder = Path(folder) / "seguranca"
    out = folder / f"antes_de_restaurar_{datetime.now():%Y-%m-%d_%H-%M-%S-%f}.zip"
    try:
        with zipfile.ZipFile(zp) as src:
            names = [i.filename for i in src.infolist() if not i.is_dir()]
        found = []
        for m in entries:
            pre, base = m["prefix"] + "/", Path(m["dest"])
            files = {}
            for n in names:
                if not n.startswith(pre):
                    continue
                f = base if m["is_file"] else base / n[len(pre):]
                if not m["is_file"] and base.resolve() not in f.resolve().parents:
                    continue
                if f.is_file():
                    files[f] = pre + (f.name if m["is_file"] else f.relative_to(base).as_posix())
            if files:
                found.append((m, files))
        if not found:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "x", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            for _m, files in found:
                for f, arc in files.items():
                    zf.write(f, arc)
            zf.writestr(core.MANIFEST_NAME,
                        json.dumps([m for m, _f in found], indent=2, ensure_ascii=False))
    except Exception as e:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"não consegui fazer a cópia de segurança, nada foi alterado: {e}")
    return out


def remove_path(path):
    def retry(func, p, _exc):  # arquivos "somente leitura" no Windows
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if path.is_dir():
        shutil.rmtree(path, onerror=retry)
    elif path.exists():
        path.unlink()


def put_save(zf, m, target, clean):
    """Coloca um item do backup em target. Com clean=True a pasta fica igual ao
    backup (os arquivos atuais saem); senão, só grava por cima.
    Tudo é extraído numa pasta temporária antes, para um zip ruim não deixar
    o save pela metade."""
    pre = m["prefix"] + "/"
    infos = [i for i in zf.infolist() if not i.is_dir() and i.filename.startswith(pre)]
    if not infos:
        raise RuntimeError("esse item está vazio no backup")
    with tempfile.TemporaryDirectory(prefix="steam_save_") as tmp:
        stage = Path(tmp) / "novo"
        stage.mkdir()
        for info in infos:
            out = stage / info.filename[len(pre):]
            if stage.resolve() not in out.resolve().parents:
                raise RuntimeError(f"caminho suspeito no backup: {info.filename}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)

        if m["is_file"]:
            files = [f for f in stage.rglob("*") if f.is_file()]
            if len(files) != 1:
                raise RuntimeError("backup inconsistente para esse arquivo")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(files[0], target)
            return 1

        if clean and target.exists():
            old = target.with_name(target.name + ".antigo_tmp")
            if old.exists():
                raise RuntimeError(f"já existe {old}, confira essa pasta antes")
            target.rename(old)
            try:
                shutil.copytree(stage, target)
            except Exception:
                if target.exists():
                    remove_path(target)
                old.rename(target)
                raise
            remove_path(old)
        else:
            shutil.copytree(stage, target, dirs_exist_ok=True)
    return len(infos)


def can_clean(prefix, target):
    """Só apagamos pastas que são de um jogo específico (nunca My Games inteiro etc.)."""
    import game_recognition as gr
    return (prefix.split("/")[0] in ("userdata", "games")
            and not target.is_symlink() and not gr.too_broad(target))


# --------------------------------------------------------------------------
# Imagens dos jogos (capa da Steam)
# --------------------------------------------------------------------------
class Thumbs:
    """Miniaturas das capas. A Steam já guarda várias em appcache/librarycache;
    as que faltam são baixadas e ficam em cache/thumbs."""
    W, H = 92, 43

    def __init__(self):
        self.steam = None
        self.dir = core.app_dir() / "cache" / "thumbs"
        self.photos = {}    # appid -> PhotoImage | None
        self.waiting = {}   # appid -> [funções a chamar quando a imagem chegar]
        self.q = queue.Queue()
        self.pool = ThreadPoolExecutor(max_workers=6) if HAS_PIL else None

    def request(self, appids, on_ready):
        if not HAS_PIL:
            return
        for a in appids:
            if not a:
                continue
            if a in self.photos:
                if self.photos[a] is not None:
                    on_ready(a, self.photos[a])
            elif a in self.waiting:
                self.waiting[a].append(on_ready)
            else:
                self.waiting[a] = [on_ready]
                self.pool.submit(self._load, a)

    def drain(self):
        """Chamado pela janela (thread principal): cria as imagens do Tk."""
        try:
            while True:
                appid, img = self.q.get_nowait()
                photo = ImageTk.PhotoImage(img) if img is not None else None
                self.photos[appid] = photo
                for cb in self.waiting.pop(appid, []):
                    if photo is not None:
                        try:
                            cb(appid, photo)
                        except tk.TclError:  # janela já fechada
                            pass
        except queue.Empty:
            pass

    # -- thread de trabalho --
    def _load(self, appid):
        img = None
        try:
            img = self._from_disk(appid) or self._from_steam(appid) or self._download(appid)
        except Exception:
            img = None
        self.q.put((appid, img))

    def _fit(self, img, appid):
        resample = getattr(Image, "Resampling", Image).LANCZOS
        img = ImageOps.fit(img.convert("RGB"), (self.W, self.H), resample)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            img.save(self.dir / f"{appid}.png")
        except OSError:
            pass
        return img

    def _from_disk(self, appid):
        f = self.dir / f"{appid}.png"
        if f.exists():
            img = Image.open(f)
            img.load()
            return img.convert("RGB")
        return None

    def _from_steam(self, appid):
        if not self.steam:
            return None
        base = Path(self.steam) / "appcache" / "librarycache"
        for pat in (f"{appid}_header.jpg", f"{appid}_library_header.jpg",
                    f"{appid}/header.jpg", f"{appid}/**/header.jpg",
                    f"{appid}/**/library_header.jpg"):
            for f in base.glob(pat):
                try:
                    img = Image.open(f)
                    img.load()
                    return self._fit(img, appid)
                except Exception:
                    continue
        return None

    def _download(self, appid):
        for url in (f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
                    f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "steam-save-backup"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    img = Image.open(io.BytesIO(r.read()))
                    img.load()
                return self._fit(img, appid)
            except Exception:
                continue
        return None


# --------------------------------------------------------------------------
# Lista com caixas de seleção, busca e imagens
# --------------------------------------------------------------------------
class CheckTree(ttk.Frame):
    ON, OFF = "☑", "☐"

    def __init__(self, master, columns, on_change=None, images=False):
        super().__init__(master)
        self.on_change = on_change
        self.use_images = images
        self.checked_set = set()
        self.order = []       # chaves, na ordem em que foram adicionadas
        self.rows = {}        # chave -> valores (sem a caixa)
        self.search = {}      # chave -> texto normalizado para a busca
        self.photos = {}      # chave -> imagem
        self.query = ""
        self.extra_filter = None  # função(chave) -> bool, combinada com a busca

        ids = [c[0] for c in columns]
        self.tree = ttk.Treeview(self, columns=["sel"] + ids, selectmode="browse",
                                 show="tree headings" if images else "headings",
                                 height=5)
        if images:
            self.tree.heading("#0", text="")
            self.tree.column("#0", width=Thumbs.W + 14, minwidth=Thumbs.W + 14, stretch=False)
        self.tree.heading("sel", text=self.OFF, command=self.toggle_all_visible)
        self.tree.column("sel", width=40, anchor="center", stretch=False)
        for cid, head, width, anchor in columns:
            self.tree.heading(cid, text=head)
            self.tree.column(cid, width=width, anchor=anchor)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._click)
        self.tree.bind("<space>", self._space)
        self.tree.bind("<Control-a>", lambda e: (self.set_all(True), "break")[1])

    def on_right_click(self, build):
        """build(menu, chave | None) preenche o menu do botão direito."""
        def show(e):
            iid = self.tree.identify_row(e.y) or None
            if iid:
                self.tree.selection_set(iid)
                self.tree.focus(iid)
            menu = tk.Menu(self.tree, tearoff=False)
            build(menu, iid)
            self.menu = menu
            try:
                menu.tk_popup(e.x_root, e.y_root)
            finally:
                menu.grab_release()
        buttons = ("<Button-2>", "<Control-Button-1>") if sys.platform == "darwin" else ("<Button-3>",)
        for b in buttons:
            self.tree.bind(b, show)

    # -- conteúdo --
    def clear(self):
        self.tree.delete(*self.tree.get_children())
        self.checked_set.clear()
        self.order.clear()
        self.rows.clear()
        self.search.clear()
        self.photos.clear()
        self._heading()

    def add(self, key, values, checked=True):
        self.order.append(key)
        self.rows[key] = tuple(values)
        self.search[key] = normalize(" ".join(str(v) for v in values))
        if checked:
            self.checked_set.add(key)
        if self._matches(key):
            self._insert(key)
        self._heading()

    def set_image(self, key, photo):
        self.photos[key] = photo
        if self.tree.exists(key):
            self.tree.item(key, image=photo)

    def reorder(self, keys):
        """Nova ordem das linhas (as marcações e a busca continuam valendo)."""
        known = set(keys)
        self.order = [k for k in keys if k in self.rows] + [k for k in self.order if k not in known]
        self.set_filter(self.query)

    def update_row(self, key, values):
        self.rows[key] = tuple(values)
        self.search[key] = normalize(" ".join(str(v) for v in values))
        if self.tree.exists(key):
            mark = self.ON if key in self.checked_set else self.OFF
            self.tree.item(key, values=(mark, *self.rows[key]))

    def _matches(self, key):
        return (all(word in self.search[key] for word in self.query.split())
                and (self.extra_filter is None or self.extra_filter(key)))

    def _insert(self, key):
        mark = self.ON if key in self.checked_set else self.OFF
        kw = {"image": self.photos[key]} if key in self.photos else {}
        self.tree.insert("", "end", iid=key, values=(mark, *self.rows[key]), **kw)

    # -- busca --
    def set_filter(self, text):
        self.query = normalize(text).strip()
        self.tree.delete(*self.tree.get_children())
        for key in self.order:
            if self._matches(key):
                self._insert(key)
        self._heading()
        if self.on_change:
            self.on_change()

    def visible_keys(self):
        return list(self.tree.get_children())

    # -- seleção --
    def _set(self, key, state):
        if state:
            self.checked_set.add(key)
        else:
            self.checked_set.discard(key)
        if self.tree.exists(key):
            vals = list(self.tree.item(key, "values"))
            vals[0] = self.ON if state else self.OFF
            self.tree.item(key, values=vals)

    def toggle(self, key):
        self._set(key, key not in self.checked_set)
        self._heading()
        if self.on_change:
            self.on_change()

    def set_all(self, state):
        """Marca/desmarca todos os itens que estão aparecendo (respeita a busca)."""
        for key in self.visible_keys():
            self._set(key, state)
        self._heading()
        if self.on_change:
            self.on_change()

    def toggle_all_visible(self):
        keys = self.visible_keys()
        self.set_all(not (keys and all(k in self.checked_set for k in keys)))

    def checked(self):
        return [k for k in self.order if k in self.checked_set]

    def _heading(self):
        keys = self.visible_keys()
        all_on = bool(keys) and all(k in self.checked_set for k in keys)
        self.tree.heading("sel", text=self.ON if all_on else self.OFF)

    def _click(self, e):
        iid = self.tree.identify_row(e.y)
        if iid and self.tree.identify_region(e.x, e.y) in ("cell", "tree"):
            self.toggle(iid)

    def _space(self, _e):
        for iid in self.tree.selection():
            self.toggle(iid)


# --------------------------------------------------------------------------
# Aparência
# --------------------------------------------------------------------------
C = dict(bg="#171a21", side="#10131a", card="#1e2530", field="#2a3441",
         hover="#364456", line="#303b4a", text="#e5ecf3", muted="#8f9bab",
         accent="#1a9fff", accent_hover="#47b2ff", danger="#e5737b", danger_bg="#4a252b",
         select="#24496b")


# cor, texto curto (na capa), texto completo, emoji (na lista)
STATUS = {
    "ok":    ("#3fb950", "em dia", "Backup em dia", "🟢"),
    "stale": ("#e3b341", "desatualizado", "Jogou depois do último backup", "🟡"),
    "none":  ("#f85149", "sem backup", "Nunca fez backup", "🔴"),
}


def apply_theme(root):
    ui = "Segoe UI" if os.name == "nt" else "Helvetica"
    st = ttk.Style(root)
    st.theme_use("clam")
    root.configure(bg=C["bg"])
    root.option_add("*Toplevel.background", C["bg"])
    for k, v in (("background", C["card"]), ("foreground", C["text"]),
                 ("activeBackground", C["select"]), ("activeForeground", C["text"]),
                 ("disabledForeground", C["muted"]), ("relief", "flat")):
        root.option_add(f"*Menu.{k}", v)

    flat = lambda c: dict(background=c, bordercolor=c, lightcolor=c, darkcolor=c)
    st.configure(".", font=(ui, 10), foreground=C["text"], troughcolor=C["card"],
                 fieldbackground=C["field"], insertcolor=C["text"], arrowcolor=C["text"],
                 selectbackground=C["select"], selectforeground=C["text"],
                 focuscolor=C["accent"], **flat(C["bg"]))
    st.configure("Side.TFrame", **flat(C["side"]))
    st.configure("Card.TFrame", **flat(C["card"]))
    st.configure("Muted.TLabel", foreground=C["muted"])
    st.configure("Card.TLabel", background=C["card"], foreground=C["muted"])
    st.configure("Logo.TLabel", background=C["side"], font=(ui, 16, "bold"))
    st.configure("LogoSub.TLabel", background=C["side"], foreground=C["accent"],
                 font=(ui, 10, "bold"))
    st.configure("Section.TLabel", background=C["side"], foreground=C["muted"],
                 font=(ui, 8, "bold"))
    st.configure("Title.TLabel", font=(ui, 17, "bold"))

    def button(name, bg, fg, hover, anchor="center", pad=(12, 6), font=(ui, 10)):
        st.configure(name, foreground=fg, padding=pad, anchor=anchor, font=font,
                     relief="flat", focuscolor=bg, **flat(bg))
        opts = {k: [("disabled", bg), ("pressed", hover), ("active", hover)]
                for k in ("background", "bordercolor", "lightcolor", "darkcolor")}
        st.map(name, foreground=[("disabled", C["muted"])], **opts)

    button("TButton", C["field"], C["text"], C["hover"])
    button("Side.TButton", C["side"], C["text"], C["card"], "w", (12, 7))
    button("Danger.Side.TButton", C["side"], C["danger"], C["danger_bg"], "w", (12, 7))
    button("On.TButton", C["select"], "#ffffff", C["select"])
    button("Accent.TButton", C["accent"], "#ffffff", C["accent_hover"], "w", (12, 10),
           (ui, 10, "bold"))

    st.configure("TEntry", padding=6, **{**flat(C["line"]), "background": C["field"]})
    st.map("TEntry", bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])])
    st.configure("TSpinbox", padding=4, **{**flat(C["line"]), "background": C["field"]})
    st.configure("TCheckbutton", background=C["card"], padding=3,
                 indicatorbackground=C["field"], indicatorforeground="#ffffff",
                 upperbordercolor=C["line"], lowerbordercolor=C["line"])
    st.map("TCheckbutton", background=[("active", C["card"])],
           indicatorbackground=[("selected", C["accent"])])
    st.configure("Treeview", background=C["card"], fieldbackground=C["card"],
                 foreground=C["text"], borderwidth=0, bordercolor=C["card"],
                 lightcolor=C["card"], darkcolor=C["card"],
                 rowheight=(Thumbs.H + 8) if HAS_PIL else 30)
    st.map("Treeview", background=[("selected", C["select"])],
           foreground=[("selected", "#ffffff")])
    st.configure("Treeview.Heading", foreground=C["muted"], padding=7, relief="flat",
                 font=(ui, 9, "bold"), **flat(C["field"]))
    st.map("Treeview.Heading", background=[("active", C["hover"])])
    st.configure("TScrollbar", gripcount=0, arrowsize=12, **flat(C["field"]))
    st.map("TScrollbar", background=[("active", C["hover"])])
    st.configure("TProgressbar", thickness=6, troughcolor=C["card"],
                 **{**flat(C["accent"]), "bordercolor": C["card"]})

    if os.name == "nt":  # barra de título escura no Windows 10/11
        try:
            import ctypes
            root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            on = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), 20, ctypes.byref(on), ctypes.sizeof(on))
        except Exception:  # noqa
            pass


# --------------------------------------------------------------------------
# Visual de biblioteca (capas em grade)
# --------------------------------------------------------------------------
class Covers(Thumbs):
    """Capas verticais, as mesmas da biblioteca da Steam."""
    W, H = 160, 240

    def __init__(self):
        super().__init__()
        self.dir = core.app_dir() / "cache" / "covers"

    def _from_steam(self, appid):
        if not self.steam:
            return None
        base = Path(self.steam) / "appcache" / "librarycache"
        for pat in (f"{appid}_library_600x900.jpg", f"{appid}/library_600x900.jpg",
                    f"{appid}/**/library_600x900.jpg", f"{appid}/**/library_capsule.jpg"):
            for f in base.glob(pat):
                try:
                    img = Image.open(f)
                    img.load()
                    return self._fit(img, appid)
                except Exception:
                    continue
        return None

    def _download(self, appid):
        for host in ("https://cdn.cloudflare.steamstatic.com/steam/apps",
                     "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps"):
            try:
                req = urllib.request.Request(f"{host}/{appid}/library_600x900.jpg",
                                             headers={"User-Agent": "steam-save-backup"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    img = Image.open(io.BytesIO(r.read()))
                    img.load()
                return self._fit(img, appid)
            except Exception:
                continue
        return None


class Library(ttk.Frame):
    """Grade de jogos. Usa a mesma seleção e a mesma busca da lista."""
    GAP, TEXT_H = 18, 46

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.covers = Covers()
        self.photos = {}
        self.asked = set()
        self.games = []      # [(id do jogo, [chaves])], na ordem desenhada
        self.pending = None
        self.cv = tk.Canvas(self, bg=C["card"], highlightthickness=0, bd=0,
                            yscrollincrement=30)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.cv.yview)
        self.cv.configure(yscrollcommand=sb.set)
        self.cv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.cv.bind("<Configure>", lambda e: self.schedule())
        self.cv.bind("<Button-1>", self._click)
        for b in (("<Button-2>", "<Control-Button-1>") if sys.platform == "darwin"
                  else ("<Button-3>",)):
            self.cv.bind(b, self._menu)
        self.cv.bind("<Enter>", lambda e: self._wheel(True))
        self.cv.bind("<Leave>", lambda e: self._wheel(False))

    def _wheel(self, on):
        def scroll(units):
            box = self.cv.bbox("all")
            if box and box[3] > self.cv.winfo_height():
                self.cv.yview_scroll(units, "units")
        events = {"<MouseWheel>": lambda e: scroll(-3 if e.delta > 0 else 3),
                  "<Button-4>": lambda e: scroll(-3), "<Button-5>": lambda e: scroll(3)}
        for ev, fn in events.items():
            if on:
                self.cv.bind_all(ev, fn)
            else:
                self.cv.unbind_all(ev)

    def schedule(self):
        if self.pending is None:
            self.pending = self.after(30, self.render)

    def render(self):
        if self.pending is not None:
            self.after_cancel(self.pending)
            self.pending = None
        cv, W, H = self.cv, Covers.W, Covers.H
        cv.delete("all")
        groups = {}
        for key in self.app.tree.visible_keys():
            it = self.app.items.get(key)
            if it:
                groups.setdefault(it["appid"] or "nome:" + it["name"], []).append(key)
        self.games = list(groups.items())
        width = max(cv.winfo_width(), W + 2 * self.GAP)
        cols = max(1, (width - self.GAP) // (W + self.GAP))
        ui = "Segoe UI" if os.name == "nt" else "Helvetica"
        checked = self.app.tree.checked_set
        for i, (gid, keys) in enumerate(self.games):
            x = self.GAP + (i % cols) * (W + self.GAP)
            y = self.GAP + (i // cols) * (H + self.TEXT_H + self.GAP)
            tag = f"g{i}"
            it = self.app.items[keys[0]]
            photo = self.photos.get(gid)
            if photo:
                cv.create_image(x, y, image=photo, anchor="nw", tags=tag)
            else:
                cv.create_rectangle(x, y, x + W, y + H, fill=C["field"], outline="", tags=tag)
                cv.create_text(x + W / 2, y + H / 2, text=it["name"], width=W - 24,
                               justify="center", fill=C["text"], font=(ui, 12, "bold"), tags=tag)
            on = sum(k in checked for k in keys)
            if on:
                cv.create_rectangle(x - 2, y - 2, x + W + 1, y + H + 1,
                                    outline=C["accent"], width=3, tags=tag)
            cv.create_rectangle(x + W - 32, y + 6, x + W - 6, y + 32, width=2,
                                fill=C["accent"] if on else C["side"],
                                outline="#ffffff", tags=tag)
            if on:
                cv.create_text(x + W - 19, y + 19, text="✓" if on == len(keys) else "–",
                               fill="#ffffff", font=(ui, 12, "bold"), tags=tag)
            st = STATUS[self.app.game_status(keys)]
            cv.create_oval(x + 6, y + 6, x + 26, y + 26, fill=st[0], outline="#ffffff",
                           width=2, tags=tag)
            profile = active_profile_name(it["appid"])
            if profile:
                cv.create_rectangle(x, y + H - 26, x + W, y + H, fill=C["select"],
                                    outline="", tags=tag)
                short = profile if len(profile) <= 22 else profile[:21] + "…"
                cv.create_text(x + W / 2, y + H - 13, text="🎭 " + short, fill="#ffffff",
                               font=(ui, 9, "bold"), tags=tag)
            name = it["name"] if len(it["name"]) <= 24 else it["name"][:23] + "…"
            size = fmt_size(sum(self.app.items[k]["size"] for k in keys))
            cv.create_text(x, y + H + 8, text=name, anchor="nw", fill=C["text"],
                           font=(ui, 10, "bold"), tags=tag)
            cv.create_text(x, y + H + 27, text=size, anchor="nw", fill=C["muted"],
                           font=(ui, 9), tags=tag)
            cv.create_text(x + W, y + H + 27, text=st[1], anchor="ne", fill=st[0],
                           font=(ui, 9), tags=tag)
        rows = -(-len(self.games) // cols)
        cv.configure(scrollregion=(0, 0, width, max(rows * (H + self.TEXT_H + self.GAP) + self.GAP,
                                                    cv.winfo_height())))
        new = [g for g, _k in self.games if g.isdigit() and g not in self.asked]
        self.asked.update(new)
        self.covers.steam = self.app.thumbs.steam
        self.covers.request(new, self._ready)

    def _ready(self, appid, photo):
        self.photos[appid] = photo
        self.schedule()

    def game_at(self, e):
        x, y = self.cv.canvasx(e.x), self.cv.canvasy(e.y)
        for item in reversed(self.cv.find_overlapping(x, y, x, y)):
            for t in self.cv.gettags(item):
                if t[:1] == "g" and t[1:].isdigit():
                    return self.games[int(t[1:])]
        return None

    def _click(self, e):
        g = self.game_at(e)
        if g:
            self.toggle(g[1])

    def toggle(self, keys):
        tree = self.app.tree
        state = not all(k in tree.checked_set for k in keys)
        for k in keys:
            tree._set(k, state)
        tree._heading()
        self.app.update_summary()

    def fill_menu(self, menu, game):
        if not game:
            self.app._main_menu(menu, None)
            return
        keys = game[1]
        if len(keys) == 1:
            self.app._main_menu(menu, keys[0])
            return
        for k in keys:
            sub = tk.Menu(menu, tearoff=False)
            self.app._main_menu(sub, k)
            menu.add_cascade(label=self.app.items[k]["kind"], menu=sub)
        it = self.app.items[keys[0]]
        if it["appid"]:
            menu.add_separator()
            self.app._profile_menu(menu, it)

    def _menu(self, e):
        menu = tk.Menu(self.cv, tearoff=False)
        self.fill_menu(menu, self.game_at(e))
        self.menu = menu
        try:
            menu.tk_popup(e.x_root, e.y_root)
        finally:
            menu.grab_release()


# --------------------------------------------------------------------------
# Perfis de save
# --------------------------------------------------------------------------
def profiles_dir(appid):
    # pasta fixa: trocar a "pasta dos backups" na tela não faz os perfis sumirem
    return core.default_dest() / "perfis" / str(appid)


def read_profiles(appid):
    f = profiles_dir(appid) / "perfis.json"
    if not f.exists():
        return {"active": None, "profiles": {}, "paths": {}}
    return json.loads(f.read_text(encoding="utf-8"))


def write_profiles(appid, data):
    d = profiles_dir(appid)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "perfis.json.tmp"
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, d / "perfis.json")


def active_profile_name(appid):
    if not appid:
        return None
    try:
        data = read_profiles(appid)
        return data["profiles"].get(data["active"])
    except Exception:
        return None


def game_save_paths(appid, data, scan_all=True):
    """{caminho: prefixo} dos saves do jogo que existem agora. Procura de novo,
    porque o jogo pode ter criado arquivos desde a última atualização da lista."""
    steam = core.find_steam_path()
    if not steam:
        raise RuntimeError("Pasta da Steam não encontrada.")
    libs = core.library_folders(steam)
    found = dict(data["paths"])
    for prefix, p in core.collect_sources(steam, libs, core.game_names(libs), [], False,
                                          True, scan_all):
        if describe(prefix)[1] == str(appid):
            found[str(p)] = prefix
    out = {}
    for path, prefix in found.items():
        p = Path(path)
        if can_clean(prefix, p) and has_files(p):
            out[path] = prefix
    # se uma pasta já está dentro de outra da lista, a de fora basta
    return {p: pre for p, pre in out.items()
            if not any(o != p and Path(o) in Path(p).parents for o in out)}


def snapshot_profile(appid, pid, paths):
    d = profiles_dir(appid)
    d.mkdir(parents=True, exist_ok=True)
    out, tmp = d / f"{pid}.zip", d / f"{pid}.zip.tmp"
    manifest = []
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            for path, prefix in paths.items():
                p = Path(path)
                is_file = p.is_file()
                for f in ([p] if is_file else [f for f in p.rglob("*") if f.is_file()]):
                    zf.write(f, f"{prefix}/{p.name if is_file else f.relative_to(p).as_posix()}")
                manifest.append({"prefix": prefix, "dest": path, "is_file": is_file})
            zf.writestr(core.MANIFEST_NAME, json.dumps(manifest, indent=2, ensure_ascii=False))
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)


def profile_action(appid, action, backup_dir, name=None, pid=None, scan_all=True):
    """action: "copy" (novo perfil com o save atual), "empty" (novo do zero)
    ou "switch" (usar o perfil pid). O progresso atual é sempre guardado antes."""
    data = read_profiles(appid)
    paths = game_save_paths(appid, data, scan_all)
    data["paths"].update(paths)

    if data["active"]:
        snapshot_profile(appid, data["active"], paths)
    elif paths and action != "copy":
        first = new_profile_id(data)
        snapshot_profile(appid, first, paths)
        data["profiles"][first] = "Original"
        data["active"] = first
    write_profiles(appid, data)

    if action == "copy":
        if not paths:
            raise RuntimeError("esse jogo não tem save agora. Use 'Começar do zero'.")
        pid = new_profile_id(data)
        snapshot_profile(appid, pid, paths)
        data["profiles"][pid] = name
        data["active"] = pid
        write_profiles(appid, data)
        return

    manifest = []
    if action == "switch":
        if pid == data["active"]:
            return
        zp = profiles_dir(appid) / f"{pid}.zip"
        with zipfile.ZipFile(zp) as zf:  # confere o perfil ANTES de apagar o save atual
            if zf.testzip():
                raise RuntimeError("o arquivo desse perfil está corrompido, nada foi alterado")
            manifest = json.loads(zf.read(core.MANIFEST_NAME))
        for m in manifest:
            if not can_clean(m["prefix"], Path(m["dest"])):
                raise RuntimeError(f"pasta não permitida no perfil: {m['dest']}")

    safety = make_safety_zip([(pre, Path(p)) for p, pre in paths.items()], backup_dir)
    try:
        for p in paths:
            remove_path(Path(p))
        if manifest:
            with zipfile.ZipFile(zp) as zf:
                for m in manifest:
                    put_save(zf, m, Path(m["dest"]), False)
    except Exception as e:
        try:
            for m in manifest:
                remove_path(Path(m["dest"]))
            if safety:
                with zipfile.ZipFile(safety) as zf:
                    for m in json.loads(zf.read(core.MANIFEST_NAME)):
                        remove_path(Path(m["dest"]))
                        put_save(zf, m, Path(m["dest"]), False)
        except Exception as e2:
            raise RuntimeError(f"a troca falhou ({e}) e não consegui desfazer ({e2}). "
                               f"Seu save está em: {safety}")
        raise RuntimeError(f"a troca falhou e o save voltou a ser o de antes: {e}")

    if action == "empty":
        pid = new_profile_id(data)
        snapshot_profile(appid, pid, {})
        data["profiles"][pid] = name
    for m in manifest:
        data["paths"][m["dest"]] = m["prefix"]
    data["active"] = pid
    write_profiles(appid, data)


def new_profile_id(data):
    n = 1
    while f"p{n}" in data["profiles"]:
        n += 1
    return f"p{n}"


# --------------------------------------------------------------------------
# Aplicativo
# --------------------------------------------------------------------------
class App:
    def __init__(self, root):
        self.root = root
        root.title("Steam Save Backup")
        w = min(1280, root.winfo_screenwidth() - 40)
        h = min(780, root.winfo_screenheight() - 80)
        root.geometry(f"{w}x{h}")
        root.minsize(min(1040, w), min(660, h))
        apply_theme(root)

        self.q = queue.Queue()
        self.items = {}
        self.backed = {}        # caminho do save -> instante do último backup
        self.ubi_apps = set()   # appids de jogos que usam a nuvem da Ubisoft
        self.busy = False
        self.action_buttons = []

        self.dest = tk.StringVar(value=str(core.default_dest()))
        self.keep = tk.IntVar(value=10)
        self.appdata = tk.BooleanVar(value=False)
        self.recognize = tk.BooleanVar(value=True)
        self.scan_all = tk.BooleanVar(value=True)
        self.query = tk.StringVar()
        self.thumbs = Thumbs()
        prefs = load_prefs()
        self.sort_mode = prefs.get("sort") if prefs.get("sort") in SORTS else "az"
        self.sort_var = tk.StringVar(value=SORTS[self.sort_mode])
        self.start_view = prefs.get("view") if prefs.get("view") in ("grid", "list") else "grid"
        self.status_filter = None   # None = todos | "none" | "stale" | "ok"
        self.groups = {}            # id do jogo -> [chaves]

        self._build()
        self.root.after(100, self._poll)
        self.refresh()

    # ---------------- interface ----------------
    def _build(self):
        root = self.root

        # ---- barra lateral ----
        side = ttk.Frame(root, style="Side.TFrame", padding=(12, 18))
        side.pack(side="left", fill="y")
        ttk.Label(side, text="Steam", style="Logo.TLabel").pack(anchor="w", padx=12)
        ttk.Label(side, text="SAVE BACKUP", style="LogoSub.TLabel").pack(
            anchor="w", padx=12, pady=(0, 14))

        def section(text):
            ttk.Label(side, text=text, style="Section.TLabel").pack(
                anchor="w", padx=12, pady=(14, 4))

        def action(text, cmd, style="Side.TButton"):
            b = ttk.Button(side, text=text, command=cmd, style=style, cursor="hand2")
            b.pack(fill="x", pady=1)
            self.action_buttons.append(b)

        action("💾  Fazer backup", self.start_backup, "Accent.TButton")
        action("🔄  Backup só do que mudou", self.start_backup_pending)
        section("MEUS SAVES")
        action("📂  Carregar save na pasta original...", lambda: self.start_put(False))
        action("🔁  Substituir save...", lambda: self.start_put(True))
        action("📤  Salvar em qualquer pasta...", self.start_export)
        action("♻  Restaurar backup...", self.start_restore)
        action("🎭  Perfis de save...", self.open_selected_profiles)
        action("🗑  Excluir save...", self.start_delete, "Danger.Side.TButton")
        section("FERRAMENTAS")
        action("⟳  Atualizar lista", self.refresh)
        action("⬇  Atualizar base de jogos", self.update_db)
        action("＋  Adicionar pasta extra...", self.add_extra)

        # ---- área principal ----
        main = ttk.Frame(root, padding=(20, 16, 20, 14))
        main.pack(side="left", fill="both", expand=True)

        head = ttk.Frame(main)
        head.pack(fill="x")
        ttk.Label(head, text="Seus jogos", style="Title.TLabel").pack(side="left")
        self.view_btns = {}
        for view, text in (("grid", "▦  Biblioteca"), ("list", "☰  Lista")):
            b = ttk.Button(head, text=text, cursor="hand2",
                           command=lambda v=view: self.show_view(v))
            b.pack(side="right", padx=(6, 0))
            self.view_btns[view] = b
        self.summary = ttk.Label(main, text="", style="Muted.TLabel")
        self.summary.pack(anchor="w", pady=(2, 4))
        # legenda que também filtra: clique para ver só aquele status, clique de novo para voltar
        legend = ttk.Frame(main)
        legend.pack(anchor="w", pady=(0, 10))
        self.filter_btns = {}
        for key in ("none", "stale", "ok"):
            color, _short, label, _emoji = STATUS[key]
            tk.Label(legend, text="●", fg=color, bg=C["bg"], font=("Helvetica", 12)
                     ).pack(side="left")
            b = ttk.Button(legend, cursor="hand2", command=lambda k=key: self.set_status_filter(k))
            b.pack(side="left", padx=(2, 10))
            self.filter_btns[key] = (b, label)
        self.update_filter_ui()

        opts = ttk.Frame(main, style="Card.TFrame", padding=12)
        opts.pack(fill="x")
        line = ttk.Frame(opts, style="Card.TFrame")
        line.pack(fill="x", pady=(0, 6))
        ttk.Label(line, text="Pasta dos backups", style="Card.TLabel").pack(side="left")
        ttk.Button(line, text="Abrir", command=lambda: open_folder(self.dest.get())
                   ).pack(side="right")
        ttk.Button(line, text="Procurar...", command=self.pick_dest).pack(side="right", padx=6)
        ttk.Entry(line, textvariable=self.dest).pack(side="left", fill="x", expand=True,
                                                     padx=(10, 0))
        line = ttk.Frame(opts, style="Card.TFrame")
        line.pack(fill="x")
        ttk.Checkbutton(line, text="Reconhecer jogos", variable=self.recognize,
                        command=self.refresh).pack(side="left")
        ttk.Checkbutton(line, text="Busca completa (Ubisoft, fora da Steam)", variable=self.scan_all,
                        command=self.refresh).pack(side="left", padx=12)
        ttk.Checkbutton(line, text="AppData inteiro", variable=self.appdata,
                        command=self.refresh).pack(side="left")
        ttk.Spinbox(line, from_=0, to=999, width=4, textvariable=self.keep
                    ).pack(side="right")
        ttk.Label(line, text="Manter backups completos (0 = todos)", style="Card.TLabel"
                  ).pack(side="right", padx=6)

        bar = ttk.Frame(main)
        bar.pack(fill="x", pady=(12, 8))
        ttk.Label(bar, text="🔍").pack(side="left")
        entry = ttk.Entry(bar, textvariable=self.query)
        entry.pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(bar, text="✕", width=3, command=lambda: self.query.set("")
                   ).pack(side="left")
        ttk.Label(bar, text="Ordem:").pack(side="left", padx=(14, 4))
        root.option_add("*TCombobox*Listbox.background", C["field"])
        root.option_add("*TCombobox*Listbox.foreground", C["text"])
        root.option_add("*TCombobox*Listbox.selectBackground", C["select"])
        cb = ttk.Combobox(bar, state="readonly", width=17, values=list(SORTS.values()),
                          textvariable=self.sort_var)
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self.set_sort(
            next(k for k, v in SORTS.items() if v == self.sort_var.get())))
        ttk.Button(bar, text="Selecionar todos", command=lambda: self.tree.set_all(True)
                   ).pack(side="left", padx=6)
        ttk.Button(bar, text="Desmarcar todos", command=lambda: self.tree.set_all(False)
                   ).pack(side="left")
        self.query.trace_add("write", lambda *_: self.tree.set_filter(self.query.get()))
        entry.focus_set()

        # de baixo para cima, para o registro não sumir em janelas pequenas
        logf = ttk.Frame(main)
        logf.pack(side="bottom", fill="x")
        self.logbox = tk.Text(logf, height=5, state="disabled", wrap="word", bd=0,
                              padx=10, pady=8, bg=C["side"], fg=C["muted"],
                              highlightthickness=0, font="TkSmallCaptionFont")
        sb = ttk.Scrollbar(logf, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")
        self.progress = ttk.Progressbar(main, mode="determinate")
        self.progress.pack(side="bottom", fill="x", pady=8)

        self.tree = CheckTree(main, [
            ("name", "Jogo", 230, "w"),
            ("appid", "AppID", 70, "center"),
            ("kind", "Origem", 330, "w"),
            ("status", "Backup", 210, "w"),
            ("files", "Arquivos", 70, "e"),
            ("size", "Tamanho", 80, "e"),
        ], on_change=self.update_summary, images=HAS_PIL)
        self.tree.extra_filter = self._passes_filter
        self.tree.tree.heading("name", command=lambda: self.set_sort(
            "za" if self.sort_mode == "az" else "az"))
        self.tree.tree.heading("size", command=lambda: self.set_sort("size"))
        self.tree.on_right_click(self._main_menu)
        self.library = Library(main, self)
        self.view = None
        self.show_view(self.start_view if HAS_PIL else "list")

    def show_view(self, view):
        if view == self.view:
            return
        self.view = view
        save_prefs(view=view)
        self.tree.pack_forget()
        self.library.pack_forget()
        (self.library if view == "grid" else self.tree).pack(fill="both", expand=True)
        for v, b in self.view_btns.items():
            b.configure(style="On.TButton" if v == view else "TButton")
        if view == "grid":
            self.library.schedule()

    # ---------------- helpers ----------------
    def log(self, text):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", f"[{datetime.now():%H:%M:%S}] {text}\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def set_busy(self, busy):
        self.busy = busy
        for b in self.action_buttons:
            b.configure(state="disabled" if busy else "normal")
        if not busy:
            self.progress.configure(value=0)

    # ---------------- status do backup ----------------
    def item_status(self, it):
        t = self.backed.get(norm_path(it["path"]))
        if t is None:
            return "none"
        if it.get("played") and it["played"] > t + 2:  # 2 s de folga (relógio dos arquivos)
            return "stale"
        return "ok"

    def game_status(self, keys):
        st = [self.item_status(self.items[k]) for k in keys]
        if all(s == "none" for s in st):
            return "none"
        return "ok" if all(s == "ok" for s in st) else "stale"

    def row_values(self, it):
        s = STATUS[self.item_status(it)]
        return (it["name"], it["appid"], shown_kind(it), f"{s[3]} {s[2]}",
                it["count"], fmt_size(it["size"]))

    def sort_items(self, items):
        """Ordena mantendo as pastas do mesmo jogo juntas (sem diferenciar acentos/maiúsculas)."""
        gid = self.group_id
        played, size = {}, {}
        for it in items:
            g = gid(it)
            played[g] = max(played.get(g, 0), it.get("played") or 0)
            size[g] = size.get(g, 0) + it["size"]
        name = lambda it: (normalize(it["name"]), gid(it), it["kind"])
        mode = self.sort_mode
        if mode == "za":
            return sorted(items, key=name, reverse=True)
        if mode == "recent":
            return sorted(items, key=lambda it: (-played[gid(it)], *name(it)))
        if mode == "size":
            return sorted(items, key=lambda it: (-size[gid(it)], *name(it)))
        return sorted(items, key=name)

    def set_sort(self, mode):
        self.sort_mode = mode
        self.sort_var.set(SORTS[mode])
        save_prefs(sort=mode)
        self.tree.reorder([it["key"] for it in self.sort_items(list(self.items.values()))])

    def group_id(self, it):
        return it["appid"] or "nome:" + it["name"]

    def rebuild_groups(self):
        self.groups = {}
        for key, it in self.items.items():
            self.groups.setdefault(self.group_id(it), []).append(key)

    def _passes_filter(self, key):
        """Filtro por status vale para o jogo inteiro, não para cada pasta separada."""
        if self.status_filter is None:
            return True
        it = self.items.get(key)
        return bool(it) and self.game_status(self.groups[self.group_id(it)]) == self.status_filter

    def set_status_filter(self, status):
        self.status_filter = None if self.status_filter == status else status
        self.update_filter_ui()
        self.tree.set_filter(self.query.get())  # reaplica (e atualiza capas e resumo)

    def update_filter_ui(self):
        counts = {"none": 0, "stale": 0, "ok": 0}
        for keys in self.groups.values():
            counts[self.game_status(keys)] += 1
        for key, (btn, label) in self.filter_btns.items():
            btn.configure(text=f"{label} ({counts[key]})",
                          style="On.TButton" if self.status_filter == key else "TButton")

    def refresh_status(self):
        for key, it in self.items.items():
            self.tree.update_row(key, self.row_values(it))
        self.update_filter_ui()
        if self.status_filter:
            self.tree.set_filter(self.query.get())  # o jogo pode ter saído do filtro
        self.library.schedule()

    def start_backup_pending(self):
        """Backup só do que está 🔴 ou 🟡."""
        sel = [it for it in self.items.values() if self.item_status(it) != "ok"]
        if not sel:
            messagebox.showinfo("Backup", "Tudo já está com backup em dia. 🟢")
            return
        self.start_backup(sel)

    # ---------------- aviso da nuvem da Ubisoft ----------------
    def is_ubi(self, appid, path=None):
        return (path is not None and ubi_info(path) is not None) or bool(
            appid and appid in self.ubi_apps)

    def ubi_warning(self, names, action, parent=None):
        """Mostra o passo a passo para desligar a nuvem da Ubisoft. True = pode continuar."""
        names = sorted(set(names))
        if not names:
            return True
        shown = "\n".join("• " + n for n in names[:6])
        if len(names) > 6:
            shown += f"\n... e mais {len(names) - 6}"
        text = (
            f"Esse jogo é da Ubisoft, desliga a sincronização antes.\n\n{shown}\n\n"
            "O Ubisoft Connect guarda os saves na nuvem e pode trazer o save antigo de "
            f"volta logo depois de {action}.\n\n"
            "Como desligar:\n"
            "  1. Feche o jogo.\n"
            "  2. Abra o Ubisoft Connect.\n"
            "  3. Menu (≡) → Configurações → Geral.\n"
            "  4. Desmarque a sincronização de saves na nuvem.\n"
            "  5. Feche o Ubisoft Connect (ícone perto do relógio → Sair).\n\n"
            "Depois de abrir o jogo e conferir o save, pode ligar a sincronização de novo. "
            "Se aparecer aviso de conflito, escolha o save deste PC.\n\n"
            "Já desliguei. Continuar?")
        kw = {"parent": parent} if parent else {}
        return messagebox.askyesno("Sincronização da Ubisoft", text, icon="warning",
                                   default="no", **kw)

    def update_summary(self):
        self.library.schedule()
        sel = [self.items[k] for k in self.tree.checked()]
        files = sum(i["count"] for i in sel)
        size = sum(i["size"] for i in sel)
        shown = len(self.tree.visible_keys())
        filtro = f"  •  mostrando {shown} da busca" if self.tree.query else ""
        self.summary.configure(
            text=f"{len(sel)} de {len(self.items)} selecionados  •  "
                 f"{files} arquivos  •  {fmt_size(size)}{filtro}")

    def pick_dest(self):
        d = filedialog.askdirectory(initialdir=self.dest.get() or None)
        if d:
            self.dest.set(d)

    def add_extra(self):
        d = filedialog.askdirectory(title="Escolha a pasta de saves")
        if not d:
            return
        f = core.app_dir() / "extra_paths.txt"
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(d + "\n")
        self.log(f"Pasta extra adicionada: {d}")
        self.refresh()

    def _keep_value(self):
        try:
            return max(0, int(self.keep.get()))
        except (tk.TclError, ValueError):
            return 0

    # ---------------- varredura ----------------
    def refresh(self):
        if self.busy:
            return
        self.set_busy(True)
        self.tree.clear()
        self.items.clear()
        self.groups = {}
        self.library.schedule()
        self.summary.configure(text="")
        self.log("Procurando saves...")
        threading.Thread(target=self._scan, daemon=True,
                         args=(self.appdata.get(), self.recognize.get(),
                               self.scan_all.get(),
                               Path(self.dest.get()).expanduser())).start()

    def update_db(self):
        if self.busy:
            return
        self.set_busy(True)
        self.log("Atualizando a base de jogos...")

        def work():
            try:
                import game_recognition as gr
                gr.load_db(lambda m: self.q.put(("log", m)), force=True)
            except Exception as e:  # noqa
                self.q.put(("log", f"Falha ao atualizar a base: {e}"))
            self.q.put(("refresh",))
        threading.Thread(target=work, daemon=True).start()

    def _scan(self, include_appdata, recognize, scan_all, backup_dir):
        core.LOG = lambda m: self.q.put(("log", m))
        try:
            steam = core.find_steam_path()
            if not steam:
                self.q.put(("error", "Pasta da Steam não encontrada."))
                return
            libs = core.library_folders(steam)
            names = core.game_names(libs)
            sources = core.collect_sources(steam, libs, names, [], include_appdata,
                                           recognize, scan_all)
            accounts = sorted({a for _p, pth in sources for a in [ubi_info(pth)] if a})
            try:
                import game_recognition as gr
                ubi_apps = set(gr.ubi_appids())
            except Exception:  # noqa
                ubi_apps = set()
            try:
                backed = last_backups(backup_dir)
            except Exception as e:  # noqa
                backed = {}
                self.q.put(("log", f"Não consegui ler os backups antigos: {e}"))
            items = []
            for i, (prefix, path) in enumerate(sources, 1):
                name, appid, kind = describe(prefix, path, accounts)
                count, size, newest = folder_stats(path)
                if count:
                    is_ubi_path = ubi_info(path) is not None
                    items.append(dict(key=prefix, path=path, name=name, appid=appid,
                                      kind=kind, count=count, size=size, played=newest,
                                      ubi_path=is_ubi_path))
                    if is_ubi_path and appid:
                        ubi_apps.add(appid)
                self.q.put(("progress", i, len(sources)))
            self.q.put(("items", items, str(steam), backed, ubi_apps))
        except Exception as e:  # noqa
            self.q.put(("error", f"Erro ao procurar saves: {e}"))

    # ---------------- backup ----------------
    def start_backup(self, sel=None):
        only = sel is not None
        if sel is None:
            sel = [self.items[k] for k in self.tree.checked()]
        if not sel:
            messagebox.showinfo("Backup", "Marque pelo menos um jogo.")
            return
        dest = Path(self.dest.get()).expanduser()
        self.set_busy(True)
        threading.Thread(target=self._backup_worker,
                         # backup de um jogo só não apaga os backups completos antigos
                         args=(sel, dest, self._keep_value(),
                               not only and len(sel) == len(self.items)), daemon=True).start()

    def _backup_worker(self, sel, dest, keep, full=False):
        try:
            dest.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime(STAMP_FORMAT)
            kind = "completo" if full else "parcial"
            zip_path = dest / f"steam_saves_{kind}_{stamp}.zip"
            total = sum(i["count"] for i in sel)
            done = written = 0
            manifest = []
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for it in sel:
                    src = it["path"]
                    files = [src] if src.is_file() else [f for f in src.rglob("*") if f.is_file()]
                    n = 0
                    for f in files:
                        arc = f"{it['key']}/{src.name if src.is_file() else f.relative_to(src).as_posix()}"
                        try:
                            zf.write(f, arc)
                            n += 1
                            written += 1
                        except OSError as e:
                            self.q.put(("log", f"Pulado: {f} ({e})"))
                        done += 1
                        if done % 20 == 0:
                            self.q.put(("progress", done, total))
                    if n:
                        manifest.append({"prefix": it["key"], "dest": str(src),
                                         "is_file": src.is_file()})
                    self.q.put(("log", f"✔ {it['name']} ({n} arquivos)"))
                zf.writestr(core.MANIFEST_NAME,
                            json.dumps(manifest, indent=2, ensure_ascii=False))

            self.q.put(("log", "Conferindo se o backup está íntegro..."))
            problem = verify_backup(zip_path, written)
            if problem:
                # sai do padrão steam_saves_*.zip: não conta como backup nem apaga os antigos
                bad = zip_path.with_name(zip_path.name + ".corrompido")
                try:
                    zip_path.replace(bad)
                except OSError:
                    bad = zip_path
                self.q.put(("error", "O backup saiu com erro e NÃO deve ser usado:\n"
                            f"{problem}\n\nOs backups antigos foram mantidos. "
                            f"O arquivo ruim ficou em:\n{bad}\n\n"
                            "Tente de novo; se repetir, confira o espaço e a saúde do disco."))
                return

            if full and keep:  # só backups completos contam e só eles são apagados
                for old in sorted(dest.glob("steam_saves_completo_*.zip"))[:-keep]:
                    old.unlink()
                    self.q.put(("log", f"Backup antigo removido: {old.name}"))
            size = fmt_size(zip_path.stat().st_size)
            self.q.put(("backed", str(dest), datetime.strptime(stamp, STAMP_FORMAT).timestamp(),
                        [m["dest"] for m in manifest]))
            self.q.put(("done", f"Backup criado e conferido ✔: {zip_path} ({size})", True))
        except Exception as e:  # noqa
            self.q.put(("error", f"Falha no backup: {e}"))

    # ---------------- restauração ----------------
    def start_restore(self):
        zp = filedialog.askopenfilename(
            title="Escolha o backup (.zip)",
            initialdir=self.dest.get() if Path(self.dest.get()).exists() else None,
            filetypes=[("Backups", "*.zip"), ("Todos", "*.*")])
        if not zp:
            return
        try:
            with zipfile.ZipFile(zp) as zf:
                manifest = json.loads(zf.read(core.MANIFEST_NAME))
        except Exception as e:  # noqa
            messagebox.showerror("Restaurar", f"Arquivo de backup inválido:\n{e}")
            return

        win = tk.Toplevel(self.root)
        win.title("Restaurar backup")
        win.geometry("860x480")
        win.transient(self.root)
        win.grab_set()
        ttk.Label(win, justify="left",
                  text=f"Backup: {Path(zp).name}\n"
                       "Marque o que deseja restaurar. Arquivos existentes serão sobrescritos."
                  ).pack(anchor="w", padx=8, pady=6)
        ct = CheckTree(win, [("name", "Jogo", 260, "w"), ("kind", "Origem", 220, "w"),
                             ("dest", "Será restaurado em", 360, "w")], images=HAS_PIL)
        ct.pack(fill="both", expand=True, padx=8)
        by_key = {}
        accts = manifest_accounts(manifest)
        for m in manifest:
            name, _appid, kind = describe(m["prefix"], m["dest"], accts)
            ct.add(m["prefix"], (name, kind, m["dest"]))
            by_key[m["prefix"]] = m

        by_app = {}
        for m in manifest:
            appid = describe(m["prefix"])[1]
            if appid:
                by_app.setdefault(appid, []).append(m["prefix"])
        self.thumbs.request(list(by_app), lambda a, ph: [ct.set_image(k, ph) for k in by_app[a]])

        def go():
            keys = ct.checked()
            if not keys:
                return
            warn = [describe(k)[0] for k in keys
                    if self.is_ubi(describe(k)[1], by_key[k]["dest"])]
            if not self.ubi_warning(warn, "restaurar o backup", win):
                return
            if not messagebox.askyesno(
                    "Confirmar",
                    f"Restaurar {len(keys)} item(ns)?\n\n"
                    "Feche a Steam e os jogos antes de continuar.\n"
                    "Os saves atuais serão sobrescritos.", parent=win):
                return
            win.destroy()
            self.set_busy(True)
            threading.Thread(target=self._restore_worker,
                             args=(zp, [by_key[k] for k in keys],
                                   Path(self.dest.get()).expanduser()), daemon=True).start()

        row = ttk.Frame(win)
        row.pack(fill="x", padx=8, pady=8)
        ttk.Button(row, text="Marcar todos", command=lambda: ct.set_all(True)).pack(side="left")
        ttk.Button(row, text="Desmarcar todos", command=lambda: ct.set_all(False)
                   ).pack(side="left", padx=4)
        ttk.Button(row, text="Cancelar", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Restaurar selecionados", command=go).pack(side="right", padx=6)

    def _restore_worker(self, zp, entries, backup_dir):
        try:
            safety = safety_before_restore(zp, entries, backup_dir)
            if safety:
                self.q.put(("log", f"Cópia de segurança: {safety}"))
            by_prefix = {m["prefix"] + "/": m for m in entries}
            count = 0
            with zipfile.ZipFile(zp) as zf:
                infos = [i for i in zf.infolist()
                         if not i.is_dir() and i.filename != core.MANIFEST_NAME
                         and any(i.filename.startswith(p) for p in by_prefix)]
                total = len(infos)
                for n, info in enumerate(infos, 1):
                    for pre, m in by_prefix.items():
                        if not info.filename.startswith(pre):
                            continue
                        base = Path(m["dest"])
                        target = base if m["is_file"] else base / info.filename[len(pre):]
                        if not m["is_file"] and base.resolve() not in target.resolve().parents:
                            break  # proteção contra caminhos maliciosos
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as s, open(target, "wb") as o:
                            shutil.copyfileobj(s, o)
                        count += 1
                        break
                    if n % 20 == 0:
                        self.q.put(("progress", n, total))
            msg = f"{count} arquivos restaurados."
            if safety:
                msg += f"\n\nO que foi substituído ficou guardado em:\n{safety}"
            self.q.put(("done", msg, False))
        except Exception as e:  # noqa
            self.q.put(("error", f"Falha na restauração: {e}"))

    # ---------------- botão direito ----------------
    def _main_menu(self, menu, key):
        it = self.items.get(key)
        state = "disabled" if self.busy else "normal"
        menu.add_command(label="📂 Carregar save na pasta original...", state=state,
                         command=lambda: self.start_put(False, it))
        menu.add_command(label="🔁 Substituir save...", state=state,
                         command=lambda: self.start_put(True, it))
        if not it:
            return
        menu.add_command(label="🗑 Excluir save...",
                         state=state if can_clean(key, it["path"]) else "disabled",
                         command=lambda: self.start_delete(key))
        menu.add_separator()
        menu.add_command(label="💾 Fazer backup só deste", state=state,
                         command=lambda: self.start_backup([it]))
        if it["appid"]:
            self._profile_menu(menu, it)
        menu.add_command(label="📤 Salvar em qualquer pasta...", state=state,
                         command=lambda: self.start_export([it]))
        p = it["path"]
        menu.add_command(label="📁 Abrir pasta do save",
                         command=lambda: open_folder(p.parent if p.is_file() else p))
        menu.add_command(label="📋 Copiar caminho", command=lambda: (
            self.root.clipboard_clear(), self.root.clipboard_append(str(p))))

    # ---------------- perfis de save ----------------
    def _profile_menu(self, menu, it):
        state = "disabled" if self.busy else "normal"
        try:
            data = read_profiles(it["appid"])
        except Exception:
            data = {"active": None, "profiles": {}}
        sub = tk.Menu(menu, tearoff=False)
        for pid, name in data["profiles"].items():
            on = pid == data["active"]
            sub.add_command(label=("●  " if on else "○  ") + name,
                            state="disabled" if on or self.busy else "normal",
                            command=lambda p=pid, n=name: self.switch_profile(it, p, n))
        if data["profiles"]:
            sub.add_separator()
        sub.add_command(label="Gerenciar perfis...", command=lambda: self.open_profiles(it))
        menu.add_cascade(label="🎭 Perfis de save", menu=sub)

    def open_selected_profiles(self):
        sel = self.tree.tree.selection() if self.view == "list" else ()
        keys = list(sel) or self.tree.checked()
        games = {self.items[k]["appid"]: self.items[k] for k in keys if self.items[k]["appid"]}
        if len(games) != 1:
            messagebox.showinfo("Perfis de save", "Clique com o botão direito no jogo e escolha "
                                "'Perfis de save'.\n\n(Ou deixe só um jogo marcado e clique aqui.)")
            return
        self.open_profiles(next(iter(games.values())))

    def switch_profile(self, it, pid, name, parent=None):
        if self.busy:
            return
        if self.is_ubi(it["appid"], it["path"]) and not self.ubi_warning(
                [it["name"]], "trocar o perfil", parent):
            return
        if not messagebox.askyesno(
                "Trocar perfil", f"{it['name']}\n\nUsar o perfil \"{name}\"?\n\n"
                "Seu progresso atual fica guardado no perfil em uso.\n"
                "Feche o jogo antes de continuar.", **({"parent": parent} if parent else {})):
            return
        if parent:
            parent.destroy()
        self._run_profile(it, "switch", pid=pid,
                          done=f"{it['name']}: agora usando o perfil \"{name}\".")

    def _run_profile(self, it, action, done, **kw):
        self.set_busy(True)
        args = (it["appid"], action, Path(self.dest.get()).expanduser())
        kw["scan_all"] = self.scan_all.get()

        def work():
            core.LOG = lambda m: self.q.put(("log", m))
            try:
                profile_action(*args, **kw)
                self.q.put(("done_refresh", done))
            except Exception as e:  # noqa
                self.q.put(("error", f"Perfis: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def open_profiles(self, it):
        if self.busy:
            return
        appid = it["appid"]
        win = tk.Toplevel(self.root)
        win.title(f"Perfis de save - {it['name']}")
        win.geometry("620x470")
        win.transient(self.root)
        win.grab_set()
        box = ttk.Frame(win, padding=18)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text=it["name"], style="Title.TLabel").pack(anchor="w")
        ttk.Label(box, style="Muted.TLabel", justify="left",
                  text="Cada perfil é um save separado desse jogo. Ao trocar, o progresso atual\n"
                       "fica guardado no perfil em uso. Feche o jogo antes de trocar."
                  ).pack(anchor="w", pady=(4, 12))
        btns = ttk.Frame(box)
        btns.pack(side="bottom", fill="x", pady=(10, 0))
        new = ttk.Frame(box)
        new.pack(side="bottom", fill="x", pady=(10, 0))
        tv = ttk.Treeview(box, columns=["name", "state"], show="headings",
                          selectmode="browse", height=5)
        tv.heading("name", text="Perfil")
        tv.heading("state", text="")
        tv.column("name", width=380)
        tv.column("state", width=120, anchor="e")
        tv.pack(fill="both", expand=True)

        def fill():
            tv.delete(*tv.get_children())
            data = read_profiles(appid)
            for pid, name in data["profiles"].items():
                tv.insert("", "end", iid=pid,
                          values=(name, "● em uso" if pid == data["active"] else ""))

        def selected():
            sel = tv.selection()
            if not sel:
                messagebox.showinfo("Perfis", "Clique em um perfil primeiro.", parent=win)
                return None
            return sel[0]

        def ask_name(current=""):
            n = simpledialog.askstring("Nome do perfil", "Nome (ex.: história, 100%, com mods):",
                                       initialvalue=current, parent=win)
            n = (n or "").strip()
            if n and n != current and n.lower() in (
                    x.lower() for x in read_profiles(appid)["profiles"].values()):
                messagebox.showinfo("Perfis", "Já existe um perfil com esse nome.", parent=win)
                return None
            return n or None

        def create(action):
            n = ask_name()
            if not n:
                return
            if (action == "empty" and self.is_ubi(appid, it["path"])
                    and not self.ubi_warning([it["name"]], "começar do zero", win)):
                return
            if action == "empty" and not messagebox.askyesno(
                    "Começar do zero", f"O jogo vai abrir sem save, no perfil \"{n}\".\n\n"
                    "Seu save atual fica guardado no perfil em uso (ou em um chamado "
                    "\"Original\") e dá para voltar quando quiser.\n\nFeche o jogo antes.",
                    parent=win):
                return
            win.destroy()
            self._run_profile(it, action, name=n, done=f"Perfil \"{n}\" criado e em uso.")

        def use(_e=None):
            pid = selected()
            if not pid:
                return
            data = read_profiles(appid)
            if pid == data["active"]:
                messagebox.showinfo("Perfis", "Esse perfil já está em uso.", parent=win)
                return
            self.switch_profile(it, pid, data["profiles"][pid], parent=win)

        def rename():
            pid = selected()
            if not pid:
                return
            data = read_profiles(appid)
            n = ask_name(data["profiles"][pid])
            if n:
                data["profiles"][pid] = n
                write_profiles(appid, data)
                fill()
                self.library.schedule()

        def delete():
            pid = selected()
            if not pid:
                return
            data = read_profiles(appid)
            if pid == data["active"]:
                messagebox.showinfo("Perfis", "Esse perfil está em uso. Troque para outro "
                                    "antes de excluir.", parent=win)
                return
            if not messagebox.askyesno("Excluir perfil",
                                       f"Excluir o perfil \"{data['profiles'][pid]}\"?",
                                       icon="warning", default="no", parent=win):
                return
            z = profiles_dir(appid) / f"{pid}.zip"
            if z.exists():  # vai para a pasta de segurança em vez de sumir
                safe_dir = Path(self.dest.get()).expanduser() / "seguranca"
                safe_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(z), str(safe_dir /
                            f"perfil_excluido_{appid}_{datetime.now():%Y-%m-%d_%H-%M-%S-%f}.zip"))
            del data["profiles"][pid]
            write_profiles(appid, data)
            fill()

        tv.bind("<Double-1>", use)
        ttk.Button(new, text="＋ Novo perfil com o save atual",
                   command=lambda: create("copy")).pack(side="left")
        ttk.Button(new, text="＋ Começar do zero",
                   command=lambda: create("empty")).pack(side="left", padx=6)
        ttk.Button(btns, text="Usar esse perfil", style="Accent.TButton",
                   command=use).pack(side="left")
        ttk.Button(btns, text="Renomear", command=rename).pack(side="left", padx=6)
        ttk.Button(btns, text="Excluir", command=delete).pack(side="left")
        ttk.Button(btns, text="Fechar", command=win.destroy).pack(side="right")
        fill()

    # ---------------- salvar em qualquer pasta ----------------
    def start_export(self, sel=None):
        if self.busy:
            return
        if sel is None:
            sel = [self.items[k] for k in self.tree.checked()]
        if not sel:
            messagebox.showinfo("Salvar em qualquer pasta", "Marque pelo menos um jogo.")
            return
        d = filedialog.askdirectory(title="Escolha onde salvar")
        if not d:
            return
        ans = messagebox.askyesnocancel(
            "Como salvar?", f"{len(sel)} item(ns) para:\n{d}\n\n"
            "Sim = em um arquivo .zip (dá para carregar de volta por este programa)\n"
            "Não = arquivos soltos, em pastas com o nome do jogo\n"
            "Cancelar = não fazer nada")
        if ans is None:
            return
        dest = Path(d).resolve()
        for it in sel:
            src = it["path"].resolve()
            if src.is_dir() and (dest == src or src in dest.parents):
                messagebox.showerror("Salvar em qualquer pasta",
                                     "Essa pasta fica dentro do próprio save. Escolha outra.")
                return
        self.set_busy(True)
        if ans:
            threading.Thread(target=self._backup_worker, args=(sel, dest, 0),
                             daemon=True).start()
        else:
            threading.Thread(target=self._export_worker, args=(sel, dest),
                             daemon=True).start()

    def _export_worker(self, sel, dest):
        try:
            # pasta nova a cada vez: nunca grava por cima do que já está lá
            out = dest / f"Saves_{datetime.now():%Y-%m-%d_%H-%M-%S}"
            n = 2
            while out.exists():
                out = dest / f"Saves_{datetime.now():%Y-%m-%d_%H-%M-%S} ({n})"
                n += 1
            out.mkdir(parents=True)
            clean = lambda t: core.safe(t).rstrip(". ") or "save"
            errors = 0
            for i, it in enumerate(sel, 1):
                src = it["path"]
                base = out / clean(it["name"])
                folder, n = base / clean(it["kind"]), 2
                while folder.exists():
                    folder = base / f"{clean(it['kind'])} ({n})"
                    n += 1
                try:
                    if src.is_file():
                        folder.mkdir(parents=True)
                        shutil.copy2(src, folder / src.name)
                    else:
                        shutil.copytree(src, folder)
                    self.q.put(("log", f"✔ {it['name']} → {folder}"))
                except Exception as e:  # noqa
                    errors += 1
                    self.q.put(("log", f"✖ {it['name']}: {e}"))
                self.q.put(("progress", i, len(sel)))
            msg = f"Saves salvos em:\n{out}"
            if errors:
                msg += f"\n\n{errors} item(ns) com erro (veja o registro)."
            self.q.put(("done", msg, False))
        except Exception as e:  # noqa
            self.q.put(("error", f"Falha ao salvar: {e}"))

    # ---------------- carregar / substituir ----------------
    def start_put(self, replace, focus=None):
        if self.busy:
            return
        title = "Substituir save" if replace else "Carregar save na pasta original"
        zp = filedialog.askopenfilename(
            title="Escolha o backup (.zip)",
            initialdir=self.dest.get() if Path(self.dest.get()).exists() else None,
            filetypes=[("Backups", "*.zip"), ("Todos", "*.*")])
        if not zp:
            return
        try:
            with zipfile.ZipFile(zp) as zf:
                manifest = json.loads(zf.read(core.MANIFEST_NAME))
            env = local_env()
            rows = {m["prefix"]: dict(m=m, manual=False) for m in manifest}
            for r in rows.values():
                r["target"], r["problem"] = default_target(r["m"], env)
        except Exception as e:  # noqa
            messagebox.showerror(title, f"Não consegui abrir esse backup:\n{e}")
            return

        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("1100x500")
        win.transient(self.root)
        win.grab_set()
        help_text = ("O save do PC é trocado pelo do backup. Antes disso, o atual é copiado "
                     "para a pasta 'seguranca'." if replace else
                     "Para quando você acabou de baixar o jogo. Só grava onde ainda não tem save; "
                     "se já tiver, use 'Substituir save'.")
        ttk.Label(win, justify="left",
                  text=f"Backup: {Path(zp).name}\n{help_text}\n"
                       "Marque o jogo. Se a pasta estiver errada, clique na linha e em 'Escolher outra pasta'."
                  ).pack(anchor="w", padx=8, pady=6)

        row = ttk.Frame(win)
        row.pack(side="bottom", fill="x", padx=8, pady=8)
        search = tk.StringVar()
        sf = ttk.Frame(win)
        sf.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(sf, text="🔍 Buscar:").pack(side="left")
        ttk.Entry(sf, textvariable=search).pack(side="left", fill="x", expand=True, padx=6)

        ct = CheckTree(win, [("name", "Jogo", 220, "w"), ("kind", "Origem", 160, "w"),
                             ("status", "Situação", 200, "w"),
                             ("dest", "Pasta neste PC", 380, "w")], images=HAS_PIL)
        ct.pack(fill="both", expand=True, padx=8)
        search.trace_add("write", lambda *_: ct.set_filter(search.get()))

        accts = manifest_accounts(manifest)

        def values(key):
            r = rows[key]
            name, _a, kind = describe(key, r["m"]["dest"], accts)
            if r["problem"]:
                status = "⚠ " + r["problem"]
            elif has_conflict(zp, r["m"], r["target"]):
                status = "já tem save"
            else:
                status = "sem save"
            return (name, kind, status, str(r["target"]))

        by_app = {}
        for key in rows:
            ct.add(key, values(key), checked=False)
            appid = describe(key)[1]
            if appid:
                by_app.setdefault(appid, []).append(key)
        self.thumbs.request(list(by_app), lambda a, ph: [ct.set_image(k, ph) for k in by_app[a]])

        if focus:  # veio do botão direito: já mostra e marca esse jogo
            same = [k for k in rows if k == focus["key"]] or \
                   [k for k in rows if focus["appid"] and describe(k)[1] == focus["appid"]]
            for k in same:
                ct._set(k, True)
            if same:
                search.set(focus["appid"] or focus["name"])
            else:
                self.log(f"Não achei {focus['name']} pelo nome nesse backup, mostrando tudo.")

        def choose():
            sel = ct.tree.selection()
            if not sel:
                messagebox.showinfo(title, "Clique primeiro na linha do jogo.", parent=win)
                return
            key = sel[0]
            d = filedialog.askdirectory(parent=win, title="Pasta onde o save deve ficar")
            if not d:
                return
            r = rows[key]
            name = r["m"]["dest"].replace("\\", "/").rsplit("/", 1)[-1]
            r["target"] = Path(d) / name if r["m"]["is_file"] else Path(d)
            r["problem"], r["manual"] = "", True
            ct.rows[key] = values(key)
            ct.tree.item(key, values=(ct.ON, *ct.rows[key]))
            ct.checked_set.add(key)

        def go():
            keys = ct.checked()
            if not keys:
                messagebox.showinfo(title, "Marque pelo menos um jogo.", parent=win)
                return
            bad = [k for k in keys if rows[k]["problem"]]
            if bad:
                messagebox.showwarning(title, "Resolva ou desmarque estes:\n\n" + "\n".join(
                    f"{describe(k)[0]}: {rows[k]['problem']}" for k in bad[:12]), parent=win)
                return
            warn = [describe(k)[0] for k in keys
                    if self.is_ubi(describe(k)[1], rows[k]["m"]["dest"])]
            if not self.ubi_warning(warn, "substituir o save" if replace else "carregar o save",
                                    win):
                return
            lines = "\n".join(f"{describe(k)[0]}\n   → {rows[k]['target']}" for k in keys[:8])
            if len(keys) > 8:
                lines += f"\n... e mais {len(keys) - 8}"
            if not messagebox.askyesno(
                    "Confirmar", f"{title}:\n\n{lines}\n\nFeche o jogo antes de continuar.",
                    parent=win):
                return
            mode = replace
            if not replace:
                taken = [k for k in keys if has_conflict(zp, rows[k]["m"], rows[k]["target"])]
                if taken:
                    ans = messagebox.askyesnocancel(
                        "Já tem save", "Já existe save nessas pastas:\n\n" +
                        "\n".join(f"{describe(k)[0]}\n   {rows[k]['target']}" for k in taken[:8]) +
                        "\n\nSim = substituir pelo do backup (o atual vai para a pasta 'seguranca')"
                        "\nNão = deixar esses como estão"
                        "\nCancelar = não fazer nada", parent=win)
                    if ans is None:
                        return
                    mode = "ask_yes" if ans else False
            win.destroy()
            self.set_busy(True)
            threading.Thread(target=self._put_worker, daemon=True,
                             args=(zp, [rows[k] for k in keys], mode,
                                   Path(self.dest.get()).expanduser())).start()

        def row_menu(menu, key):
            if key:
                menu.add_command(label="Marcar / desmarcar", command=lambda: ct.toggle(key))
                menu.add_command(label="Escolher outra pasta...", command=choose)
        ct.on_right_click(row_menu)
        ttk.Button(row, text="Escolher outra pasta...", command=choose).pack(side="left")
        ttk.Button(row, text="Cancelar", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Substituir selecionados" if replace else "Carregar selecionados",
                   command=go).pack(side="right", padx=6)

    def _put_worker(self, zp, rows, replace, backup_dir):
        try:
            # decide antes de gravar qualquer coisa (um item pode criar a pasta de outro)
            todo, skipped, taken = [], [], []
            for r in rows:
                conflict = has_conflict(zp, r["m"], r["target"])
                r["replace"] = replace is True or (replace == "ask_yes" and conflict)
                if conflict and not replace:
                    skipped.append(r)
                else:
                    todo.append(r)
                    if r["replace"]:
                        taken.append(r)
            for r in skipped:
                self.q.put(("log", f"Pulado, já tem save: {r['target']}  (use 'Substituir save')"))
            safety = None
            if taken:
                safety = make_safety_zip([(r["m"]["prefix"], r["target"]) for r in taken], backup_dir)
                if safety:
                    self.q.put(("log", f"Cópia de segurança: {safety}"))
            done, errors = 0, []
            with zipfile.ZipFile(zp) as zf:
                for n, r in enumerate(todo, 1):
                    name = describe(r["m"]["prefix"])[0]
                    clean = (r["replace"] and not r["manual"]
                             and can_clean(r["m"]["prefix"], r["target"]))
                    try:
                        count = put_save(zf, r["m"], r["target"], clean)
                        done += 1
                        self.q.put(("log", f"✔ {name} ({count} arquivos) → {r['target']}"))
                    except Exception as e:  # noqa
                        errors.append(name)
                        self.q.put(("log", f"✖ {name}: {e}"))
                    self.q.put(("progress", n, len(todo)))
            msg = f"{done} save(s) {'substituído(s)' if replace is True else 'carregado(s)'}."
            if skipped:
                msg += f"\n{len(skipped)} pulado(s) porque já tinham save. Use 'Substituir save'."
            if errors:
                msg += "\nFalharam (veja o registro): " + ", ".join(errors[:8])
            if safety:
                msg += f"\n\nO save anterior ficou guardado em:\n{safety}"
            if done:
                msg += "\n\nSe a Steam perguntar sobre conflito na nuvem, escolha os arquivos locais."
            self.q.put(("done", msg, False))
        except Exception as e:  # noqa
            self.q.put(("error", f"Falha: {e}"))

    # ---------------- excluir ----------------
    def start_delete(self, only=None):
        if self.busy:
            return
        items = {k: it for k, it in self.items.items() if can_clean(k, it["path"])}
        if not items:
            messagebox.showinfo("Excluir save", "Nenhum save de jogo encontrado. "
                                "Clique em 'Atualizar lista' e tente de novo.")
            return
        win = tk.Toplevel(self.root)
        win.title("Excluir save")
        win.geometry("1100x500")
        win.transient(self.root)
        win.grab_set()
        ttk.Label(win, justify="left",
                  text="Marque o que quer apagar deste PC. Antes de apagar, uma cópia vai para a "
                       "pasta 'seguranca',\ne dá para trazer de volta pelo botão 'Restaurar backup'."
                  ).pack(anchor="w", padx=8, pady=6)
        row = ttk.Frame(win)
        row.pack(side="bottom", fill="x", padx=8, pady=8)
        search = tk.StringVar()
        sf = ttk.Frame(win)
        sf.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(sf, text="🔍 Buscar:").pack(side="left")
        ttk.Entry(sf, textvariable=search).pack(side="left", fill="x", expand=True, padx=6)
        ct = CheckTree(win, [("name", "Jogo", 250, "w"), ("kind", "Origem", 320, "w"),
                             ("size", "Tamanho", 80, "e"), ("path", "Pasta", 400, "w")],
                       images=HAS_PIL)
        ct.pack(fill="both", expand=True, padx=8)
        search.trace_add("write", lambda *_: ct.set_filter(search.get()))
        by_app = {}
        for k, it in items.items():
            ct.add(k, (it["name"], shown_kind(it), fmt_size(it["size"]), str(it["path"])),
                   checked=False)
            if it["appid"]:
                by_app.setdefault(it["appid"], []).append(k)
        self.thumbs.request(list(by_app), lambda a, ph: [ct.set_image(k, ph) for k in by_app[a]])
        if only in items:
            ct._set(only, True)
            search.set(items[only]["appid"])

        def go():
            keys = ct.checked()
            if not keys:
                messagebox.showinfo("Excluir save", "Marque pelo menos um save.", parent=win)
                return
            warn = [items[k]["name"] for k in keys
                    if self.is_ubi(items[k]["appid"], items[k]["path"])]
            if not self.ubi_warning(warn, "excluir o save", win):
                return
            lines = "\n".join(f"{items[k]['name']}\n   {items[k]['path']}" for k in keys[:8])
            if len(keys) > 8:
                lines += f"\n... e mais {len(keys) - 8}"
            if not messagebox.askyesno(
                    "Excluir save", f"Apagar {len(keys)} item(ns)?\n\n{lines}\n\n"
                    "Feche o jogo e a Steam antes de continuar.",
                    icon="warning", default="no", parent=win):
                return
            win.destroy()
            self.set_busy(True)
            threading.Thread(target=self._delete_worker, daemon=True,
                             args=([(k, items[k]["path"]) for k in keys],
                                   Path(self.dest.get()).expanduser())).start()

        ttk.Button(row, text="Cancelar", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Excluir selecionados", command=go).pack(side="right", padx=6)

    def _delete_worker(self, entries, backup_dir):
        try:
            safety = make_safety_zip(entries, backup_dir)
            if safety:
                self.q.put(("log", f"Cópia de segurança: {safety}"))
            errors = []
            for _k, p in entries:
                try:
                    remove_path(p)
                    self.q.put(("log", f"🗑 Apagado: {p}"))
                except Exception as e:  # noqa
                    errors.append(str(p))
                    self.q.put(("log", f"✖ Não consegui apagar {p}: {e}"))
            msg = f"{len(entries) - len(errors)} item(ns) apagado(s)."
            if errors:
                msg += f"\n{len(errors)} falharam (veja o registro)."
            if safety:
                msg += f"\n\nCópia de segurança em:\n{safety}"
            self.q.put(("done_refresh", msg))
        except Exception as e:  # noqa
            self.q.put(("error", f"Falha ao excluir: {e}"))

    # ---------------- fila de mensagens das threads ----------------
    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.log(msg[1])
                elif kind == "progress":
                    self.progress.configure(maximum=max(msg[2], 1), value=msg[1])
                elif kind == "refresh":
                    self.set_busy(False)
                    self.refresh()
                elif kind == "items":
                    self.backed, self.ubi_apps = msg[3], msg[4]
                    for it in msg[1]:
                        self.items[it["key"]] = it
                    self.rebuild_groups()
                    self.update_filter_ui()
                    for it in self.sort_items(msg[1]):
                        self.tree.add(it["key"], self.row_values(it))
                    self.log(f"Steam: {msg[2]}  •  {len(msg[1])} saves encontrados.")
                    self._load_images(msg[2])
                    self.set_busy(False)
                    self.update_summary()
                elif kind == "backed":  # um backup acabou de ser feito na pasta de backups
                    _k, folder, ts, paths = msg
                    if Path(folder) == Path(self.dest.get()).expanduser():
                        for pth in paths:
                            self.backed[norm_path(pth)] = max(ts, self.backed.get(norm_path(pth), 0))
                        self.refresh_status()
                elif kind == "done":
                    self.set_busy(False)
                    self.log(msg[1])
                    messagebox.showinfo("Concluído", msg[1])
                elif kind == "done_refresh":
                    self.set_busy(False)
                    self.log(msg[1])
                    messagebox.showinfo("Concluído", msg[1])
                    self.refresh()
                elif kind == "error":
                    self.set_busy(False)
                    self.log(msg[1])
                    messagebox.showerror("Erro", msg[1])
        except queue.Empty:
            pass
        self.thumbs.drain()
        self.library.covers.drain()
        self.root.after(100, self._poll)

    def _load_images(self, steam_path):
        if not HAS_PIL:
            self.log("Dica: instale o Pillow (pip install pillow) para ver as capas dos jogos.")
            return
        self.thumbs.steam = steam_path
        by_app = {}
        for it in self.items.values():
            if it["appid"]:
                by_app.setdefault(it["appid"], []).append(it["key"])

        def ready(appid, photo):
            for key in by_app.get(appid, []):
                self.tree.set_image(key, photo)
        self.thumbs.request(list(by_app), ready)


def main():
    try:  # nitidez em telas de alta resolução no Windows
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa
        pass
    try:  # sem isto o Windows agrupa a janela com o Python na barra de tarefas
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SteamSaveBackup.App")
    except Exception:  # noqa
        pass
    root = tk.Tk()
    try:  # ícone da janela (app_icon.py é opcional)
        import app_icon
        root.iconphoto(True, tk.PhotoImage(data=app_icon.PNG_B64))
    except Exception:  # noqa
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
