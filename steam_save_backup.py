#!/usr/bin/env python3
"""
Steam Save Backup - faz backup e restaura saves de jogos da Steam.

Uso:
  python steam_save_backup.py backup  [--dest PASTA] [--keep N] [--extra CAMINHO ...]
  python steam_save_backup.py list    [--dest PASTA]
  python steam_save_backup.py restore ARQUIVO.zip [--yes]

O que é copiado:
  1. Steam/userdata/<id>/<appid>  (cópia local dos saves da Steam Cloud e configs)
  2. Pastas comuns fora da Steam:
       Documentos/My Games, Saved Games, AppData (apenas se --appdata for usado)
  3. No Linux: prefixos Proton (compatdata) -> Documents/My Games e Saved Games
  4. Qualquer caminho extra passado com --extra ou listado em extra_paths.txt
     (um caminho por linha, ao lado do script)

Sem dependências externas (somente biblioteca padrão do Python 3.8+).
"""

import argparse
import json
import os
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path

IS_WINDOWS = os.name == "nt"


def app_dir():
    """Pasta onde ficam cache, preferências e extra_paths.txt: ao lado do .exe
    (quando empacotado) ou ao lado dos scripts."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


MANIFEST_NAME = "manifest.json"
LOG = print  # a interface gráfica troca isto para mostrar as mensagens na janela


# --------------------------------------------------------------------------
# Localização da Steam
# --------------------------------------------------------------------------
def find_steam_path():
    if IS_WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                p = Path(winreg.QueryValueEx(k, "SteamPath")[0])
                if p.exists():
                    return p
        except OSError:
            pass
        candidates = [
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Steam",
        ]
    elif sys.platform == "darwin":
        candidates = [Path.home() / "Library/Application Support/Steam"]
    else:
        home = Path.home()
        candidates = [
            home / ".local/share/Steam",
            home / ".steam/steam",
            home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",  # Flatpak
        ]
    for c in candidates:
        if c.exists():
            return c
    return None


def library_folders(steam):
    """Todas as bibliotecas Steam (incluindo outros discos)."""
    libs = [steam]
    vdf = steam / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        text = vdf.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            p = Path(m.group(1).replace("\\\\", "\\"))
            if p.exists() and p not in libs:
                libs.append(p)
    return libs


def game_names(libs):
    """Mapa appid -> nome do jogo, lendo os appmanifest_*.acf."""
    names = {}
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            try:
                t = acf.read_text(encoding="utf-8", errors="ignore")
                appid = re.search(r'"appid"\s+"(\d+)"', t).group(1)
                name = re.search(r'"name"\s+"([^"]+)"', t).group(1)
                names[appid] = name
            except Exception:
                continue
    return names


def safe(name):
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


# --------------------------------------------------------------------------
# Coleta das fontes de saves
# --------------------------------------------------------------------------
def collect_sources(steam, libs, names, extras, include_appdata,
                    recognize=True, scan_all=True):
    """Retorna lista de (prefixo_no_zip, caminho_original)."""
    sources = []

    # 0) Reconhecimento de jogos pela base da comunidade (Ludusavi)
    names = dict(names)
    installed_ids = set(names)
    db = {}
    if recognize:
        try:
            import game_recognition as gr
            db = gr.load_db(LOG)
            for appid, entry in db.items():
                names.setdefault(appid, entry["name"])  # nome do jogo mesmo desinstalado
            unknown = gr.known_appids(steam, libs) - set(names)
            if unknown:
                names.update(gr.store_names(unknown, LOG))
        except Exception as ex:
            LOG(f"  [aviso] reconhecimento de jogos indisponível: {ex}")

    # 1) userdata
    userdata = steam / "userdata"
    if userdata.exists():
        for user in userdata.iterdir():
            if not (user.is_dir() and user.name.isdigit()):
                continue
            for app in user.iterdir():
                if not (app.is_dir() and app.name.isdigit()):
                    continue
                if app.name == "7":  # Steam client interno
                    continue
                label = f"{app.name} - {safe(names.get(app.name, 'desconhecido'))}"
                sources.append((f"userdata/{user.name}/{label}", app))

    # 2) Pastas comuns fora da Steam
    home = Path.home()
    common = []
    if IS_WINDOWS:
        docs = home / "Documents"
        common += [docs / "My Games", home / "Saved Games"]
        if include_appdata:
            common += [
                Path(os.environ.get("APPDATA", "")),
                Path(os.environ.get("LOCALAPPDATA", "")),
                Path(os.environ.get("LOCALAPPDATA", "")).parent / "LocalLow",
            ]
    elif sys.platform != "darwin":
        # Linux/Proton
        for lib in libs:
            compat = lib / "steamapps" / "compatdata"
            if not compat.exists():
                continue
            for pfx in compat.iterdir():
                user = pfx / "pfx/drive_c/users/steamuser"
                if not user.exists():
                    continue
                label = f"{pfx.name} - {safe(names.get(pfx.name, 'desconhecido'))}"
                for sub in ("Documents/My Games", "Saved Games"):
                    p = user / sub
                    if p.exists():
                        sources.append((f"proton/{label}/{sub}", p))
                if include_appdata:
                    for sub in ("AppData/Roaming", "AppData/Local", "AppData/LocalLow"):
                        p = user / sub
                        if p.exists():
                            sources.append((f"proton/{label}/{sub}", p))
    for p in common:
        if p.exists() and str(p) != ".":
            sources.append((f"windows/{safe(p.parent.name + '_' + p.name)}", p))

    # 2b) Saves de jogos reconhecidos (AppData, Documentos, pasta do jogo, Proton...)
    if db:
        userdata_srcs = [p for pre, p in sources if pre.startswith("userdata/")]
        appids = installed_ids | gr.known_appids(steam, libs)
        if scan_all:
            appids |= set(db)
        users = [u.name for u in (steam / "userdata").glob("*") if u.name.isdigit()]
        installed = gr.installed_info(libs)
        done = set()
        for appid in sorted(appids, key=int):
            entry = db.get(appid)
            if not entry or entry["name"] in done:
                continue
            hits = gr.find_game_saves(entry, appid, steam, libs, users, installed)
            hits = [h for h in hits
                    if not gr.too_broad(h)
                    and not any(gr.is_inside(h, u) for u in userdata_srcs)]
            if not hits:
                continue
            done.add(entry["name"])
            for i, h in enumerate(hits):
                label = names.get(appid) or entry["name"]
                sources.append((f"games/{appid} - {safe(label)}/{i}_{safe(h.name)}", h))
        LOG(f"Jogos reconhecidos com saves neste PC: {len(done)}")

    # 3) Caminhos extras
    extra_file = app_dir() / "extra_paths.txt"
    extra_list = list(extras or [])
    if extra_file.exists():
        extra_list += [l.strip() for l in extra_file.read_text(encoding="utf-8").splitlines()
                       if l.strip() and not l.startswith("#")]
    for i, e in enumerate(extra_list):
        p = Path(e).expanduser()
        if p.exists():
            sources.append((f"extra/{i}_{safe(p.name)}", p))
        else:
            LOG(f"  [aviso] caminho extra não existe: {p}")

    return sources


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------
def default_dest():
    return Path.home() / "SteamSaveBackups"


def do_backup(args):
    steam = find_steam_path()
    if not steam:
        sys.exit("Não encontrei a pasta da Steam. Instale a Steam ou ajuste o script.")
    print(f"Steam encontrada em: {steam}")

    libs = library_folders(steam)
    names = game_names(libs)
    sources = collect_sources(steam, libs, names, args.extra, args.appdata,
                              not args.no_recognize, not args.only_known)
    if not sources:
        sys.exit("Nenhum save encontrado.")

    dest = Path(args.dest).expanduser() if args.dest else default_dest()
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    zip_path = dest / f"steam_saves_completo_{stamp}.zip"

    manifest = []
    total_files = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for prefix, src in sources:
            count = 0
            if src.is_file():
                zf.write(src, f"{prefix}/{src.name}")
                count = 1
            else:
                for f in src.rglob("*"):
                    if not f.is_file():
                        continue
                    try:
                        zf.write(f, f"{prefix}/{f.relative_to(src).as_posix()}")
                        count += 1
                    except (PermissionError, OSError) as e:
                        print(f"  [pulado] {f}: {e}")
            if count:
                manifest.append({"prefix": prefix, "dest": str(src), "is_file": src.is_file()})
                total_files += count
                print(f"  + {prefix}  ({count} arquivos)")
        zf.writestr(MANIFEST_NAME, json.dumps(manifest, indent=2, ensure_ascii=False))

    size_mb = zip_path.stat().st_size / 1024 / 1024
    print(f"\nBackup criado: {zip_path}  ({total_files} arquivos, {size_mb:.1f} MB)")

    # Rotação: mantém só os N backups completos mais recentes
    if args.keep:
        backups = sorted(dest.glob("steam_saves_completo_*.zip"))
        for old in backups[:-args.keep]:
            old.unlink()
            print(f"Backup antigo removido: {old.name}")


# --------------------------------------------------------------------------
# Listar
# --------------------------------------------------------------------------
def do_list(args):
    dest = Path(args.dest).expanduser() if args.dest else default_dest()
    backups = sorted(dest.glob("steam_saves_*.zip"))
    if not backups:
        print(f"Nenhum backup em {dest}")
        return
    for b in backups:
        print(f"{b.name}  {b.stat().st_size / 1024 / 1024:.1f} MB")


# --------------------------------------------------------------------------
# Restaurar
# --------------------------------------------------------------------------
def do_restore(args):
    zip_path = Path(args.arquivo).expanduser()
    if not zip_path.exists():
        sys.exit(f"Arquivo não encontrado: {zip_path}")

    with zipfile.ZipFile(zip_path) as zf:
        manifest = json.loads(zf.read(MANIFEST_NAME))
        print("Serão restaurados (sobrescrevendo arquivos existentes):")
        for m in manifest:
            print(f"  {m['prefix']}  ->  {m['dest']}")
        if not args.yes and input("\nContinuar? [s/N] ").strip().lower() not in ("s", "y"):
            sys.exit("Cancelado.")

        # Evita restaurar com a Steam aberta (ela pode sobrescrever os arquivos)
        print("Dica: feche a Steam e os jogos antes de restaurar.")

        count = 0
        for info in zf.infolist():
            if info.filename == MANIFEST_NAME or info.is_dir():
                continue
            for m in manifest:
                pre = m["prefix"] + "/"
                if info.filename.startswith(pre):
                    rel = info.filename[len(pre):]
                    target = Path(m["dest"]) if m["is_file"] else Path(m["dest"]) / rel
                    # proteção contra path traversal
                    if not m["is_file"] and Path(m["dest"]).resolve() not in target.resolve().parents:
                        break
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as out:
                        out.write(src.read())
                    count += 1
                    break
        print(f"\n{count} arquivos restaurados.")


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Backup de saves de jogos Steam")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backup", help="criar backup")
    b.add_argument("--dest", help=f"pasta de destino (padrão: {default_dest()})")
    b.add_argument("--keep", type=int, default=0, help="manter só os N backups mais recentes")
    b.add_argument("--extra", nargs="*", help="caminhos extras para incluir")
    b.add_argument("--appdata", action="store_true",
                   help="incluir AppData inteiro (Windows/Proton) - pode ficar grande")
    b.add_argument("--no-recognize", action="store_true",
                   help="não usar a base de jogos da comunidade")
    b.add_argument("--only-known", action="store_true",
                   help="procurar só jogos que a Steam conhece neste PC (mais rápido)")
    b.set_defaults(func=do_backup)

    l = sub.add_parser("list", help="listar backups")
    l.add_argument("--dest")
    l.set_defaults(func=do_list)

    r = sub.add_parser("restore", help="restaurar backup")
    r.add_argument("arquivo", help="arquivo .zip do backup")
    r.add_argument("--yes", action="store_true", help="não pedir confirmação")
    r.set_defaults(func=do_restore)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
