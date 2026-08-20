#!/usr/bin/env python3
"""EzPartage - partage simple d'un dossier vers les appareils du reseau local.

Aucune dependance externe : uniquement la bibliotheque standard Python.

Gestion du pare-feu : le port est ouvert automatiquement au demarrage du
partage et referme dans tous les cas de figure --
  * clic sur ARRETER            -> fermeture immediate
  * fermeture de la fenetre     -> protocole WM_DELETE_WINDOW
  * plantage / exception        -> atexit
  * fermeture forcee (kill)     -> processus veilleur detache
  * coupure de courant          -> balayage des regles orphelines au lancement

Deux options de telechargement ZIP, decochees par defaut, sont proposees
uniquement si le dossier partage s'y prete (contenu present, sous-dossiers
presents) : archive du dossier complet, archive de chaque sous-dossier.

La page consultee reste utilisable par les navigateurs anciens, Internet
Explorer 6 sur Windows XP compris : HTML 4.01, mise en page par tableau,
noms d'entrees ZIP en cp437 et tolerance aux URL qui ne sont pas en UTF-8.

Un menu deroulant liste les cartes reseau actives avant le partage. Par
defaut le systeme designe lui-meme l'interface, comme auparavant ; une
carte choisie explicitement limite le partage a celle-ci, regle pare-feu
comprise.
"""

import atexit
import ctypes
import functools
import html
import http.server
import io
import ipaddress
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
import urllib.parse
import webbrowser
import zipfile
from datetime import datetime

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "EzPartage"
APP_VERSION = "1.2.0"
RULE_PREFIX = "EzPartage"
PORT_RANGE = range(8000, 8021)

# Prefixe d'URL reserve aux archives : volontairement improbable pour ne pas
# masquer un vrai sous-dossier du partage.
ZIP_PREFIX = "/__ezpartage-zip__/"

# Choix par defaut du menu des cartes reseau : comportement historique, le
# systeme designe lui-meme l'interface qui sort du poste.
AUTO_ADAPTER = "Automatique"

GREEN = "#1f8b4c"
GREEN_DARK = "#166b3a"
RED = "#b3261e"
RED_DARK = "#8c1d17"
GREY = "#8a8a8a"

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008


# --------------------------------------------------------------------------
# Chemins
# --------------------------------------------------------------------------

def app_directory():
    """Dossier ou se trouve le programme (gere le cas .exe PyInstaller)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(name):
    """Chemin d'une ressource embarquee (dossier temporaire si .exe onefile)."""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


# --------------------------------------------------------------------------
# Elevation : demandee une seule fois, au lancement
# --------------------------------------------------------------------------

def is_admin():
    if os.name != "nt":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_as_admin():
    """Relance le programme en administrateur. True si le relais est parti."""
    if getattr(sys, "frozen", False):
        target, params = sys.executable, ""
    else:
        target = sys.executable
        params = f'"{os.path.abspath(__file__)}"'
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", target, params, None, 1)
    except (AttributeError, OSError):
        return False
    return rc > 32


# --------------------------------------------------------------------------
# Reseau
# --------------------------------------------------------------------------

def get_lan_ip():
    """IP de l'interface utilisee pour sortir du poste (aucun paquet envoye)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def local_subnet(ip, prefix=24):
    """Sous-reseau de l'IP, pour restreindre la regle pare-feu.

    Le prefixe reel de la carte compte : un lien direct sans routeur vit en
    169.254.0.0/16, ou deux machines n'ont presque jamais le meme /24.
    """
    try:
        return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))
    except (ValueError, TypeError):
        return None


def find_free_port(host="0.0.0.0"):
    """Premier port disponible : l'utilisateur n'a jamais a s'en occuper."""
    for port in PORT_RANGE:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    return None


# --------------------------------------------------------------------------
# Cartes reseau : enumeration via GetAdaptersAddresses (iphlpapi)
# --------------------------------------------------------------------------

AF_INET = 2
GAA_SKIP = 0x2 | 0x4 | 0x8            # anycast, multicast, serveurs DNS
IF_TYPE_ETHERNET = 6
IF_TYPE_LOOPBACK = 24
IF_TYPE_WIFI = 71
IF_STATUS_UP = 1


class _SockaddrIn(ctypes.Structure):
    _fields_ = [("sin_family", ctypes.c_ushort), ("sin_port", ctypes.c_ushort),
                ("sin_addr", ctypes.c_ubyte * 4), ("sin_zero", ctypes.c_char * 8)]


class _SocketAddress(ctypes.Structure):
    _fields_ = [("lpSockaddr", ctypes.POINTER(_SockaddrIn)),
                ("iSockaddrLength", ctypes.c_int)]


class _UnicastAddress(ctypes.Structure):
    pass


# Champs declares jusqu'a la longueur de prefixe, la suite de la structure
# n'etant pas lue.
_UnicastAddress._fields_ = [
    ("Length", ctypes.c_ulong), ("Flags", ctypes.c_ulong),
    ("Next", ctypes.POINTER(_UnicastAddress)),
    ("Address", _SocketAddress),
    ("PrefixOrigin", ctypes.c_int), ("SuffixOrigin", ctypes.c_int),
    ("DadState", ctypes.c_int),
    ("ValidLifetime", ctypes.c_ulong), ("PreferredLifetime", ctypes.c_ulong),
    ("LeaseLifetime", ctypes.c_ulong),
    ("OnLinkPrefixLength", ctypes.c_ubyte),
]


class _Adapter(ctypes.Structure):
    pass


_Adapter._fields_ = [
    ("Length", ctypes.c_ulong), ("IfIndex", ctypes.c_ulong),
    ("Next", ctypes.POINTER(_Adapter)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.POINTER(_UnicastAddress)),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.c_void_p),
    ("DnsSuffix", ctypes.c_wchar_p),
    ("Description", ctypes.c_wchar_p),
    ("FriendlyName", ctypes.c_wchar_p),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", ctypes.c_ulong),
    ("Flags", ctypes.c_ulong),
    ("Mtu", ctypes.c_ulong),
    ("IfType", ctypes.c_ulong),
    ("OperStatus", ctypes.c_int),
]


def _adapter_kind(if_type):
    if if_type == IF_TYPE_WIFI:
        return "Wi-Fi"
    if if_type == IF_TYPE_ETHERNET:
        return "Ethernet"
    return "Reseau"


def list_adapters():
    """Cartes actives et leurs adresses IPv4 : [(nom, type, ip, prefixe), ...].

    Les cartes eteintes et la boucle locale sont ecartees ; les adresses
    automatiques (169.254.x.x) sont conservees, ce sont celles d'un cable
    branche en direct entre deux machines.
    """
    if os.name != "nt":
        return _adapters_fallback()
    try:
        query = ctypes.windll.iphlpapi.GetAdaptersAddresses
        size = ctypes.c_ulong(0)
        query(AF_INET, GAA_SKIP, None, None, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        node = ctypes.cast(buffer, ctypes.POINTER(_Adapter))
        if query(AF_INET, GAA_SKIP, None, node, ctypes.byref(size)) != 0:
            return _adapters_fallback()
    except (AttributeError, OSError, ValueError):
        return _adapters_fallback()

    found = []
    while node:
        card = node.contents
        if card.OperStatus == IF_STATUS_UP and card.IfType != IF_TYPE_LOOPBACK:
            kind = _adapter_kind(card.IfType)
            name = card.FriendlyName or card.Description or kind
            address = card.FirstUnicastAddress
            while address:
                entry = address.contents
                sockaddr = entry.Address.lpSockaddr
                if sockaddr and sockaddr.contents.sin_family == AF_INET:
                    ip = socket.inet_ntoa(bytes(sockaddr.contents.sin_addr))
                    found.append((name, kind, ip, entry.OnLinkPrefixLength or 24))
                address = entry.Next
        node = card.Next

    # Cable avant sans-fil, adresses routables avant adresses automatiques
    found.sort(key=lambda card: (card[1] != "Ethernet", card[2].startswith("169.254."),
                                 card[0].lower()))
    return found


def _adapters_fallback():
    """Recours sans nom de carte, si l'API systeme n'a rien donne."""
    found = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in [c[2] for c in found]:
                found.append(("Adresse locale", "Reseau", ip, 24))
    except OSError:
        pass
    return found


# --------------------------------------------------------------------------
# Pare-feu : ouverture automatique, fermeture garantie
# --------------------------------------------------------------------------

def _powershell(command, detached=False):
    """Execute une commande PowerShell sans fenetre visible."""
    args = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    if detached:
        return subprocess.Popen(
            args, creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=45,
                              creationflags=CREATE_NO_WINDOW)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class Firewall:
    """Ouvre et referme la regle entrante, avec plusieurs filets de securite."""

    def __init__(self, logger):
        self.log = logger
        self.rule = None          # nom de la regle actuellement posee
        self.watchdog = None      # processus veilleur associe
        self.available = os.name == "nt" and is_admin()
        atexit.register(self.close)

    # -- ouverture ---------------------------------------------------------

    def open(self, port, scope=None):
        """Ouvre le port ; scope restreint la regle au sous-reseau indique."""
        if not self.available:
            return False
        self.close()
        name = f"{RULE_PREFIX} {port} #{os.getpid()}"
        if scope is None:
            scope = local_subnet(get_lan_ip())
        remote = f"-RemoteAddress {scope} " if scope else ""
        ok = _powershell(
            f"New-NetFirewallRule -DisplayName '{name}' -Direction Inbound "
            f"-Protocol TCP -LocalPort {port} {remote}-Action Allow -Profile Any"
        )
        if not ok:
            self.log("Le pare-feu n'a pas pu etre ouvert")
            return False
        self.rule = name
        self._start_watchdog(name)
        self.log(f"Port {port} ouvert" + (f" (limite a {scope})" if scope else ""))
        return True

    def _start_watchdog(self, name):
        """Processus detache qui refermera le port si l'appli est tuee."""
        escaped = name.replace("'", "''")
        script = (
            "$ErrorActionPreference='SilentlyContinue';"
            f"$p=Get-Process -Id {os.getpid()};"
            "if($p){$p.WaitForExit()};"
            f"Get-NetFirewallRule -DisplayName '{escaped}' | Remove-NetFirewallRule"
        )
        try:
            self.watchdog = _powershell(script, detached=True)
        except (OSError, subprocess.SubprocessError):
            self.watchdog = None

    # -- fermeture ---------------------------------------------------------

    def close(self):
        if not self.rule:
            return
        name, self.rule = self.rule, None
        escaped = name.replace("'", "''")
        _powershell(
            f"Get-NetFirewallRule -DisplayName '{escaped}' | Remove-NetFirewallRule")
        if self.watchdog is not None:
            try:
                self.watchdog.terminate()
            except OSError:
                pass
            self.watchdog = None
        self.log("Port referme")

    # -- menage au lancement ----------------------------------------------

    @staticmethod
    def sweep_orphans():
        """Supprime les regles laissees par une session precedente disparue."""
        if os.name != "nt" or not is_admin():
            return
        _powershell(
            "$ErrorActionPreference='SilentlyContinue';"
            f"Get-NetFirewallRule -DisplayName '{RULE_PREFIX} *' | ForEach-Object {{"
            "  if ($_.DisplayName -match '#(\\d+)$') {"
            "    if (-not (Get-Process -Id $matches[1] -ErrorAction SilentlyContinue))"
            "      { Remove-NetFirewallRule -Name $_.Name }"
            "  } else { Remove-NetFirewallRule -Name $_.Name }"
            "}"
        )
        # regles laissees par la version precedente de l'outil
        _powershell(
            "$ErrorActionPreference='SilentlyContinue';"
            "Get-NetFirewallRule -DisplayName 'Partage HTTP temporaire *' |"
            " Remove-NetFirewallRule"
        )


# --------------------------------------------------------------------------
# Inspection du dossier partage
# --------------------------------------------------------------------------

def scan_content(directory):
    """(contient quelque chose, contient au moins un sous-dossier).

    Sert a n'activer une option ZIP que si elle a un sens pour ce dossier.
    """
    has_any = False
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                has_any = True
                try:
                    if entry.is_dir(follow_symlinks=False):
                        return True, True     # inutile d'aller plus loin
                except OSError:
                    continue
    except OSError:
        return False, False
    return has_any, False


def human_size(size):
    """Taille de fichier lisible, pour la page consultee sur l'autre appareil."""
    if size < 1024:
        return f"{size} o"
    value = float(size)
    for unit in ("Ko", "Mo", "Go"):
        value /= 1024
        if value < 1024 or unit == "Go":
            break
    return f"{value:.1f} {unit}"


# --------------------------------------------------------------------------
# Serveur
# --------------------------------------------------------------------------

# CSS volontairement limite a ce que comprend Internet Explorer 6 : mise en
# page par tableau, aucune propriete de positionnement moderne. Les quelques
# proprietes recentes (border-radius) sont ignorees sans degat par les vieux
# navigateurs et ne servent qu'a l'affichage sur les postes actuels.
LISTING_STYLE = """
body { margin: 0; padding: 20px 12px 40px; background: #f4f4f4; color: #333;
       font-family: "Segoe UI", Tahoma, Arial, sans-serif; font-size: 14px; }
#page { width: 96%; max-width: 760px; margin: 0 auto; }
h1 { margin: 0 0 4px; font-size: 20px; color: #1f8b4c; }
p.hint { margin: 0 0 16px; font-size: 12px; color: #8a8a8a; }
p.tout { margin: 0 0 16px; }
a.zip-all { display: inline-block; padding: 9px 15px; background: #1f8b4c;
            color: #fff; text-decoration: none; font-weight: bold;
            border-radius: 5px; }
a.zip-all:hover { background: #166b3a; }
table.liste { width: 100%; border-collapse: collapse; background: #fff; }
table.liste td { padding: 9px 12px; border-bottom: 1px solid #ececec;
                 vertical-align: middle; }
td.nom a { color: #1a1a1a; text-decoration: none; }
td.nom a:hover { text-decoration: underline; }
td.dossier a { color: #146c3c; font-weight: bold; }
td.info { width: 110px; text-align: right; font-size: 12px; color: #8a8a8a;
          white-space: nowrap; }
td.action { width: 58px; text-align: right; }
a.zip { padding: 2px 6px; border: 1px solid #1f8b4c; color: #1f8b4c;
        font-size: 11px; font-weight: bold; text-decoration: none; }
a.zip:hover { background: #1f8b4c; color: #fff; }
p.pied { margin: 18px 0 0; font-size: 12px; color: #8a8a8a; text-align: center; }
"""


class XPZipInfo(zipfile.ZipInfo):
    """Entree d'archive dont le nom reste lisible sous Windows XP.

    L'explorateur de XP ignore le drapeau UTF-8 de la specification ZIP : un
    nom accentue ecrit en UTF-8 y apparait illisible. cp437 est l'encodage
    qu'il attend, et les Windows actuels le relisent sans probleme. Les noms
    qu'il ne sait pas representer (autres alphabets) repassent en UTF-8.
    """

    UTF8_FLAG = 0x800

    def _encodeFilenameFlags(self):
        for encoding in ("ascii", "cp437"):
            try:
                return self.filename.encode(encoding), self.flag_bits
            except UnicodeEncodeError:
                continue
        return self.filename.encode("utf-8"), self.flag_bits | self.UTF8_FLAG


class ShareHandler(http.server.SimpleHTTPRequestHandler):
    """Lecture seule : listing maison, telechargement, archives ZIP a la volee.

    Les logs partent vers l'interface au lieu de stderr.
    """

    log_queue = None
    server_version = APP_NAME
    sys_version = ""

    def __init__(self, *args, zip_root=False, zip_subdirs=False, **kwargs):
        # Poses avant super() : la requete est traitee pendant __init__.
        self.zip_root = zip_root
        self.zip_subdirs = zip_subdirs
        super().__init__(*args, **kwargs)

    # -- routage -----------------------------------------------------------

    def _is_zip_request(self):
        path = self.path.split("?", 1)[0]
        return path.startswith(ZIP_PREFIX) or path == ZIP_PREFIX.rstrip("/")

    def do_GET(self):
        if self._is_zip_request():
            self._serve_zip(body=True)
            return
        super().do_GET()

    def do_HEAD(self):
        if self._is_zip_request():
            self._serve_zip(body=False)
            return
        super().do_HEAD()

    # -- archives ZIP ------------------------------------------------------

    def _zip_folder(self):
        """Dossier vise par une requete ZIP, ou None si hors partage / refuse."""
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        relative = path[len(ZIP_PREFIX):] if path.startswith(ZIP_PREFIX) else ""
        folder = os.path.realpath(self.translate_path("/" + relative))
        root = os.path.realpath(self.directory)
        if not os.path.isdir(folder):
            return None
        if folder == root:
            return folder if self.zip_root else None
        if not folder.startswith(root + os.sep):
            return None
        return folder if self.zip_subdirs else None

    @staticmethod
    def _add_to_zip(archive, source, arcname):
        """Ajoute un fichier a l'archive avec un nom d'entree lisible sous XP.

        ZipFile.write() fabrique lui-meme un ZipInfo standard : on passe donc
        par open(..., 'w') pour imposer XPZipInfo.
        """
        entry = XPZipInfo.from_file(source, arcname.replace("\\", "/"))
        entry.compress_type = zipfile.ZIP_DEFLATED
        with open(source, "rb") as origin, archive.open(entry, "w") as target:
            shutil.copyfileobj(origin, target, 64 * 1024)

    @classmethod
    def _write_zip(cls, folder, base, stream):
        """Archive le dossier dans stream ; les fichiers illisibles sont sautes."""
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for current, dirs, files in os.walk(folder):
                dirs.sort()
                files.sort()
                relative = os.path.relpath(current, folder)
                inside = base if relative == "." else os.path.join(base, relative)
                if not dirs and not files:
                    archive.writestr(XPZipInfo(inside.replace("\\", "/") + "/"), "")
                    continue
                for name in files:
                    try:
                        cls._add_to_zip(archive, os.path.join(current, name),
                                        os.path.join(inside, name))
                    except (OSError, ValueError):
                        continue

    @staticmethod
    def _attachment(filename):
        """En-tete Content-Disposition acceptant les accents (RFC 6266).

        Le nom de repli est reduit a l'ASCII et debarrasse de ses espaces :
        Internet Explorer 6, qui ignore `filename*`, tronque sinon le nom au
        premier espace. Les navigateurs actuels lisent `filename*` et
        conservent le nom exact.
        """
        fallback = filename.encode("ascii", "replace").decode("ascii")
        for bad in ' "\\;,':
            fallback = fallback.replace(bad, "_")
        return (f'attachment; filename="{fallback}"; '
                f"filename*=UTF-8''{urllib.parse.quote(filename)}")

    def translate_path(self, path):
        """Chemin disque vise, en tolerant les URL qui ne sont pas en UTF-8.

        Internet Explorer 6 n'envoie les chemins en UTF-8 que si l'option
        correspondante est active ; sinon il emet du cp1252. On ne devine rien :
        on ne retient un autre encodage que s'il designe un chemin qui existe.
        """
        target = super().translate_path(path)
        if os.path.exists(target):
            return target
        raw = urllib.parse.unquote_to_bytes(path.split("?", 1)[0].split("#", 1)[0])
        for encoding in ("cp1252", "cp850"):
            try:
                decoded = raw.decode(encoding)
            except UnicodeDecodeError:
                continue
            candidate = super().translate_path(urllib.parse.quote(decoded))
            if os.path.exists(candidate):
                return candidate
        return target

    def _serve_zip(self, body=True):
        folder = self._zip_folder()
        if folder is None:
            self.send_error(404, "Archive indisponible")
            return
        name = os.path.basename(folder.rstrip("\\/")) or APP_NAME

        # Fichier temporaire plutot que memoire : un dossier partage peut peser
        # plusieurs Go, et cela donne un Content-Length exact (barre de
        # progression cote navigateur).
        try:
            archive = tempfile.TemporaryFile()
        except OSError:
            self.send_error(500, "Archive impossible a preparer")
            return
        with archive:
            try:
                self._write_zip(folder, name, archive)
                size = archive.seek(0, os.SEEK_END)
                archive.seek(0)
            except (OSError, ValueError):
                self.send_error(500, "Archive impossible a preparer")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", self._attachment(name + ".zip"))
            self.end_headers()
            if body:
                try:
                    shutil.copyfileobj(archive, self.wfile, 64 * 1024)
                except OSError:          # navigateur parti en cours de route
                    self.close_connection = True

    # -- listing -----------------------------------------------------------

    def list_directory(self, path):
        try:
            with os.scandir(path) as scan:
                entries = sorted(scan, key=self._sort_key)
        except OSError:
            self.send_error(403, "Dossier illisible")
            return None
        page = self._listing_page(path, entries).encode("utf-8", "replace")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        return io.BytesIO(page)

    @staticmethod
    def _sort_key(entry):
        """Dossiers d'abord, puis ordre alphabetique insensible a la casse."""
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        return (not is_dir, entry.name.lower())

    def _listing_page(self, path, entries):
        here = urllib.parse.unquote(self.path.split("?", 1)[0])
        if not here.endswith("/"):
            here += "/"
        title = os.path.basename(path.rstrip("\\/")) or APP_NAME

        rows = []
        if here != "/":
            rows.append(self._row('<a href="..">Dossier parent</a>', "", ""))
        for entry in entries:
            rows.append(self._listing_row(here, entry))
        if not rows:
            rows.append(self._row("Dossier vide", "", ""))

        # Bouton d'archive du dossier affiche : racine ou sous-dossier selon
        # les options cochees dans l'application.
        button = ""
        if self.zip_root if here == "/" else self.zip_subdirs:
            href = ZIP_PREFIX + urllib.parse.quote(here.strip("/"))
            label = ("Telecharger tout le dossier en ZIP" if here == "/"
                     else "Telecharger ce dossier en ZIP")
            button = (f'<p class="tout"><a class="zip-all" '
                      f'href="{html.escape(href)}">{label}</a></p>')

        # HTML 4.01 : pas de balise sectionnante ni de meta charset abregee,
        # pour rester lisible par Internet Explorer 6.
        return (
            '<!DOCTYPE html><html lang="fr"><head>'
            '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{html.escape(title)} - {APP_NAME}</title>"
            f"<style>{LISTING_STYLE}</style></head><body>"
            f'<div id="page"><h1>{html.escape(title)}</h1>'
            f'<p class="hint">{html.escape(here)}</p>'
            f"{button}"
            f'<table class="liste">{"".join(rows)}</table>'
            f'<p class="pied">{APP_NAME} - partage temporaire en lecture seule</p>'
            "</div></body></html>"
        )

    def _row(self, name_cell, info, action, folder=False):
        """Une ligne du tableau ; la colonne d'archive n'existe que si utile."""
        classes = "nom dossier" if folder else "nom"
        cells = f'<td class="{classes}">{name_cell}</td><td class="info">{info}</td>'
        if self.zip_subdirs:
            cells += f'<td class="action">{action}</td>'
        return f"<tr>{cells}</tr>"

    def _listing_row(self, here, entry):
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        # Le slash final et la graisse distinguent les dossiers : pas d'icone,
        # les emojis s'affichent en carres vides sous Windows XP.
        href = urllib.parse.quote(entry.name) + ("/" if is_dir else "")
        shown = html.escape(entry.name) + ("/" if is_dir else "")
        name_cell = f'<a href="{html.escape(href)}">{shown}</a>'

        action = ""
        if is_dir:
            info = "Dossier"
            if self.zip_subdirs:
                inside = here.strip("/")
                inside = f"{inside}/{entry.name}" if inside else entry.name
                target = ZIP_PREFIX + urllib.parse.quote(inside)
                action = f'<a class="zip" href="{html.escape(target)}">ZIP</a>'
        else:
            try:
                info = human_size(entry.stat().st_size)
            except OSError:
                info = ""
        return self._row(name_cell, info, action, folder=is_dir)

    # -- journal -----------------------------------------------------------

    def log_request(self, code="-", size="-"):
        if ShareHandler.log_queue is None:
            return
        target = urllib.parse.unquote(getattr(self, "path", "?").split("?", 1)[0])
        if target.startswith(ZIP_PREFIX.rstrip("/")):
            inside = target[len(ZIP_PREFIX):].strip("/")
            name = inside.split("/")[-1] if inside else "tout le dossier"
            target, verb = f"l'archive ZIP de {name}", "a telecharge"
        else:
            verb = "a ouvert"
        if not (isinstance(code, int) and code < 400):
            verb = "n'a pas pu ouvrir"
        ShareHandler.log_queue.put(f"{self.client_address[0]} {verb} {target}")

    def log_message(self, fmt, *args):
        pass

    def log_error(self, fmt, *args):
        pass


class ServerController:
    def __init__(self, log_queue):
        self.httpd = None
        self.log_queue = log_queue

    @property
    def running(self):
        return self.httpd is not None

    def start(self, directory, port, host="0.0.0.0", zip_root=False, zip_subdirs=False):
        handler = functools.partial(ShareHandler, directory=directory,
                                    zip_root=zip_root, zip_subdirs=zip_subdirs)
        ShareHandler.log_queue = self.log_queue
        self.httpd = http.server.ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        if not self.httpd:
            return
        httpd, self.httpd = self.httpd, None
        threading.Thread(target=self._shutdown, args=(httpd,), daemon=True).start()

    @staticmethod
    def _shutdown(httpd):
        try:
            httpd.shutdown()
        finally:
            httpd.server_close()


# --------------------------------------------------------------------------
# Interface
# --------------------------------------------------------------------------

class App(ttk.Frame):
    def __init__(self, master, scale=1.0):
        super().__init__(master, padding=int(18 * scale))
        self.scale = scale
        self.grid(sticky="nsew")
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)

        self.log_queue = queue.Queue()
        self.server = ServerController(self.log_queue)
        self.firewall = Firewall(self._append)
        self.port = None

        self.directory = tk.StringVar(value=app_directory())
        self.address = tk.StringVar(value="")
        self.zip_root = tk.BooleanVar(value=False)      # decoche par defaut
        self.zip_subdirs = tk.BooleanVar(value=False)   # decoche par defaut
        self.adapter_choice = tk.StringVar(value=AUTO_ADAPTER)
        self.adapters = []                              # (libelle, ip, prefixe)

        self._build()
        self._show_stopped()
        self._poll_log()
        master.protocol("WM_DELETE_WINDOW", self.on_close)

        if not self.firewall.available:
            self._append("Mode restreint : le pare-feu ne peut pas etre gere")

    # -- construction ------------------------------------------------------

    def _font(self, size, weight="normal"):
        return ("Segoe UI", size, weight)

    def _build(self):
        row = 0

        header = ttk.Frame(self)
        header.grid(row=row, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=APP_NAME, font=self._font(20, "bold"),
                  foreground=GREEN).grid(row=0, column=0, sticky="w")
        ttk.Label(header, foreground=GREY, font=self._font(9),
                  text="Partagez un dossier avec un autre appareil du meme reseau"
                  ).grid(row=1, column=0, sticky="w")
        row += 1

        ttk.Separator(self).grid(row=row, column=0, sticky="ew", pady=12)
        row += 1

        # Etape 1 : le dossier
        step = self._step(row, "1", "Le dossier a partager")
        step.columnconfigure(0, weight=1)
        self.dir_label = ttk.Label(step, textvariable=self.directory, font=self._font(9),
                                   foreground="#333333", wraplength=int(360 * self.scale),
                                   justify="left")
        self.dir_label.grid(row=0, column=0, sticky="w")
        self.browse_btn = ttk.Button(step, text="Changer...", command=self.pick_directory)
        self.browse_btn.grid(row=0, column=1, sticky="e", padx=(10, 0))

        # Options ZIP : proposees seulement si le dossier s'y prete
        options = ttk.Frame(step)
        options.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.zip_root_check = ttk.Checkbutton(
            options, variable=self.zip_root,
            text="Proposer le telechargement du dossier complet en ZIP")
        self.zip_root_check.grid(row=0, column=0, sticky="w")
        self.zip_subdirs_check = ttk.Checkbutton(
            options, variable=self.zip_subdirs,
            text="Proposer le telechargement de chaque sous-dossier en ZIP")
        self.zip_subdirs_check.grid(row=1, column=0, sticky="w")
        self.zip_hint = ttk.Label(options, foreground=GREY, font=self._font(8),
                                  wraplength=int(430 * self.scale), justify="left")
        self.zip_hint.grid(row=2, column=0, sticky="w", padx=(20, 0))
        row += 1

        # Etape 2 : la carte reseau, puis le bouton
        step = self._step(row, "2", "Demarrer le partage")
        step.columnconfigure(0, weight=1)
        card = ttk.Frame(step)
        card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        card.columnconfigure(1, weight=1)
        ttk.Label(card, text="Carte reseau :", font=self._font(9)).grid(
            row=0, column=0, sticky="w", padx=(0, 8))
        self.adapter_box = ttk.Combobox(card, textvariable=self.adapter_choice,
                                        state="readonly", font=self._font(9))
        self.adapter_box.grid(row=0, column=1, sticky="ew")
        # La liste est relue a l'ouverture du menu : une carte peut etre
        # branchee pendant que la fenetre est deja ouverte.
        self.adapter_box.bind("<Button-1>", self._on_adapter_menu)
        self.toggle_btn = tk.Button(
            step, command=self.toggle, font=self._font(13, "bold"),
            fg="white", relief="flat", cursor="hand2", borderwidth=0,
            height=2, activeforeground="white")
        self.toggle_btn.grid(row=1, column=0, sticky="ew")
        row += 1

        # Etape 3 : l'adresse
        step = self._step(row, "3", "Adresse a taper sur l'autre appareil")
        step.columnconfigure(0, weight=1)
        self.address_label = tk.Label(step, textvariable=self.address,
                                      font=self._font(16, "bold"), anchor="center")
        self.address_label.grid(row=0, column=0, sticky="ew", pady=(2, 10))
        actions = ttk.Frame(step)
        actions.grid(row=1, column=0)
        self.copy_btn = ttk.Button(actions, text="Copier l'adresse", command=self.copy_address)
        self.copy_btn.grid(row=0, column=0, padx=4)
        self.open_btn = ttk.Button(actions, text="Tester ici", command=self.open_browser)
        self.open_btn.grid(row=0, column=1, padx=4)
        row += 1

        # Voyant pare-feu
        light = ttk.Frame(self)
        light.grid(row=row, column=0, sticky="ew", pady=(16, 0))
        light.columnconfigure(1, weight=1)
        self.dot = tk.Label(light, text="●", font=self._font(16))
        self.dot.grid(row=0, column=0, padx=(0, 8))
        self.light_label = ttk.Label(light, font=self._font(10, "bold"))
        self.light_label.grid(row=0, column=1, sticky="w")
        self.light_hint = ttk.Label(self, foreground=GREY, font=self._font(8),
                                    wraplength=int(500 * self.scale), justify="left")
        self.light_hint.grid(row=row + 1, column=0, sticky="w", padx=(28, 0))
        row += 2

        # Journal
        box = ttk.LabelFrame(self, text=" Activite ", padding=6)
        box.grid(row=row, column=0, sticky="nsew", pady=(16, 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.rowconfigure(row, weight=1)
        # width volontairement bas : sans cela les 80 colonnes par defaut
        # imposeraient une largeur minimale de fenetre superflue.
        self.log = tk.Text(box, height=6, width=40, wrap="none", state="disabled",
                           font=("Consolas", 9), background="#f4f4f4",
                           foreground="#333333", relief="flat", padx=6, pady=4)
        self.log.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.log.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=scroll.set)

    def _step(self, row, number, title):
        """Cadre numerote, pour guider l'oeil de haut en bas."""
        frame = ttk.Frame(self)
        frame.grid(row=row, column=0, sticky="ew", pady=(0, 14))
        frame.columnconfigure(1, weight=1)
        badge = tk.Label(frame, text=number, font=self._font(10, "bold"),
                         background=GREEN, foreground="white", width=3)
        badge.grid(row=0, column=0, sticky="nw", padx=(0, 10))
        ttk.Label(frame, text=title, font=self._font(10, "bold")).grid(
            row=0, column=1, sticky="w")
        body = ttk.Frame(frame)
        body.grid(row=1, column=1, sticky="ew", pady=(6, 0))
        body.columnconfigure(0, weight=1)
        return body

    # -- affichage d'etat --------------------------------------------------

    def _refresh_zip_options(self):
        """Active chaque option ZIP seulement si le dossier s'y prete.

        Detection automatique a chaque changement de dossier : contenu present
        pour l'archive complete, sous-dossier present pour les archives de
        sous-dossiers. Une option desactivee est aussi decochee.
        """
        directory = self.directory.get()
        if os.path.isdir(directory):
            has_content, has_subdir = scan_content(directory)
        else:
            has_content = has_subdir = False

        for check, allowed, variable in (
                (self.zip_root_check, has_content, self.zip_root),
                (self.zip_subdirs_check, has_subdir, self.zip_subdirs)):
            check.state(["!disabled"] if allowed else ["disabled"])
            if not allowed:
                variable.set(False)

        if not has_content:
            self.zip_hint.configure(text="Ce dossier est vide : rien a archiver.")
        elif not has_subdir:
            self.zip_hint.configure(text="Aucun sous-dossier detecte dans ce dossier.")
        else:
            self.zip_hint.configure(text="")

    # -- cartes reseau -----------------------------------------------------

    def _refresh_adapters(self):
        """Relit les cartes actives sans perdre le choix de l'utilisateur."""
        chosen_ip = self._selected_adapter()[0]
        automatic = get_lan_ip()
        cards = list_adapters()

        label = AUTO_ADAPTER
        for name, kind, ip, _prefix in cards:
            if ip == automatic:
                label = f"{AUTO_ADAPTER} ({name} - {ip})"
                break
        self.adapters = [(label, None, None)]
        for name, kind, ip, prefix in cards:
            shown = name if name.lower().startswith(kind.lower()) else f"{name} ({kind})"
            self.adapters.append((f"{shown} - {ip}", ip, prefix))

        labels = [entry[0] for entry in self.adapters]
        self.adapter_box.configure(values=labels)
        # La carte choisie a pu disparaitre entre-temps : retour a l'automatique
        keep = next((entry[0] for entry in self.adapters if entry[1] == chosen_ip), labels[0])
        self.adapter_choice.set(keep)

    def _on_adapter_menu(self, event):
        if "disabled" not in self.adapter_box.state():
            self._refresh_adapters()

    def _selected_adapter(self):
        """(ip, prefixe) de la carte choisie, (None, None) en automatique."""
        current = self.adapter_choice.get()
        for label, ip, prefix in self.adapters:
            if label == current:
                return ip, prefix
        return None, None

    def _show_stopped(self):
        self.toggle_btn.configure(text="DEMARRER LE PARTAGE", background=GREEN,
                                  activebackground=GREEN_DARK)
        self.address.set("- - -")
        self.address_label.configure(foreground=GREY)
        self.copy_btn.state(["disabled"])
        self.open_btn.state(["disabled"])
        self.browse_btn.state(["!disabled"])
        self.adapter_box.state(["!disabled"])
        self._refresh_zip_options()
        self._refresh_adapters()
        self.dot.configure(foreground=RED)
        self.light_label.configure(text="Port ferme", foreground=RED)
        self.light_hint.configure(
            text="Rien n'est partage. Personne ne peut acceder a vos fichiers.")

    def _show_running(self):
        self.toggle_btn.configure(text="ARRETER LE PARTAGE", background=RED,
                                  activebackground=RED_DARK)
        self.address_label.configure(foreground=GREEN)
        self.copy_btn.state(["!disabled"])
        self.open_btn.state(["!disabled"])
        self.browse_btn.state(["disabled"])
        # Les reglages sont lus au demarrage du serveur : figes pendant le partage
        self.zip_root_check.state(["disabled"])
        self.zip_subdirs_check.state(["disabled"])
        self.adapter_box.state(["disabled"])
        if self.firewall.rule:
            self.dot.configure(foreground=GREEN)
            self.light_label.configure(text="Port ouvert", foreground=GREEN)
            self.light_hint.configure(
                text="Les appareils de votre reseau peuvent voir et telecharger "
                     "le contenu du dossier. Le port se refermera tout seul a l'arret.")
        else:
            self.dot.configure(foreground=RED)
            self.light_label.configure(text="Port ferme", foreground=RED)
            self.light_hint.configure(
                text="Le partage tourne mais le pare-feu bloque les autres appareils. "
                     "Fermez EzPartage et relancez-le en repondant Oui a la demande "
                     "d'autorisation Windows.")

    # -- actions -----------------------------------------------------------

    def pick_directory(self):
        chosen = filedialog.askdirectory(initialdir=self.directory.get(),
                                         title="Choisir le dossier a partager")
        if chosen:
            self.directory.set(os.path.normpath(chosen))
            self._refresh_zip_options()

    def toggle(self):
        if self.server.running:
            self.stop_sharing()
        else:
            self.start_sharing()

    def start_sharing(self):
        directory = self.directory.get()
        if not os.path.isdir(directory):
            messagebox.showerror(APP_NAME, "Ce dossier n'existe plus.\n"
                                           "Cliquez sur \"Changer...\" pour en choisir un autre.")
            return

        # La carte choisie a pu etre debranchee depuis l'ouverture du menu
        chosen_ip, chosen_prefix = self._selected_adapter()
        self._refresh_adapters()
        if chosen_ip is not None and self._selected_adapter()[0] != chosen_ip:
            messagebox.showerror(APP_NAME, f"La carte reseau {chosen_ip} n'est plus "
                                           "disponible.\nChoisissez-en une autre.")
            return

        # En automatique le serveur reste joignable par toutes les cartes ;
        # une carte choisie limite le partage a celle-ci.
        if chosen_ip is None:
            host, ip = "0.0.0.0", get_lan_ip() or "127.0.0.1"
            prefix = next((entry[2] for entry in self.adapters if entry[1] == ip), 24)
        else:
            host = ip = chosen_ip
            prefix = chosen_prefix

        port = find_free_port(host)
        if port is None:
            messagebox.showerror(APP_NAME, "Aucun port disponible sur cet ordinateur.\n"
                                           "Redemarrez-le puis reessayez.")
            return

        # Le dossier a pu changer depuis le dernier scan : on verifie a nouveau
        self._refresh_zip_options()
        zip_root, zip_subdirs = self.zip_root.get(), self.zip_subdirs.get()

        # Regle pare-feu limitee au sous-reseau de la carte reellement utilisee
        self.firewall.open(port, local_subnet(ip, prefix or 24))
        try:
            self.server.start(directory, port, host, zip_root, zip_subdirs)
        except OSError as exc:
            self.firewall.close()
            messagebox.showerror(APP_NAME, f"Le partage n'a pas pu demarrer :\n{exc}")
            return

        self.port = port
        self.address.set(f"http://{ip}:{port}")
        self._append(f"Partage demarre : {self.address.get()}")
        if chosen_ip is not None:
            self._append(f"Limite a la carte {self.adapter_choice.get()}")
        if zip_root or zip_subdirs:
            cibles = []
            if zip_root:
                cibles.append("dossier complet")
            if zip_subdirs:
                cibles.append("sous-dossiers")
            self._append("Telechargement ZIP propose : " + " et ".join(cibles))
        self._show_running()

    def stop_sharing(self):
        self.server.stop()
        self.firewall.close()             # fermeture immediate du port
        self._append("Partage arrete")
        self._show_stopped()

    def copy_address(self):
        self.clipboard_clear()
        self.clipboard_append(self.address.get())
        self._append("Adresse copiee dans le presse-papiers")

    def open_browser(self):
        webbrowser.open(self.address.get())

    # -- journal -----------------------------------------------------------

    def _append(self, text):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"{stamp}  {text}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _poll_log(self):
        try:
            while True:
                self._append(self.log_queue.get_nowait())
        except queue.Empty:
            pass
        self.after(250, self._poll_log)

    def on_close(self):
        self.server.stop()
        self.firewall.close()             # fermeture du port a la sortie
        self.master.destroy()


# --------------------------------------------------------------------------

def enable_dpi_awareness():
    """Evite une fenetre floue sur les ecrans a mise a l'echelle (125 %, 150 %...)."""
    if os.name != "nt":
        return 1.0
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            return 1.0
    try:
        return ctypes.windll.user32.GetDpiForSystem() / 96.0
    except (AttributeError, OSError):
        return 1.0


def work_area(root, scale):
    """Zone d'ecran reellement utilisable : (x, y, largeur, hauteur).

    SPI_GETWORKAREA exclut la barre des taches ; a defaut on retire une marge
    forfaitaire a la resolution brute rapportee par Tk.
    """
    if os.name == "nt":
        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
        rect = RECT()
        try:
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0,
                                                          ctypes.byref(rect), 0):
                return (rect.left, rect.top,
                        rect.right - rect.left, rect.bottom - rect.top)
        except (AttributeError, OSError):
            pass
    return (0, 0, root.winfo_screenwidth(),
            root.winfo_screenheight() - round(48 * scale))


def window_decoration(scale):
    """Place prise par le cadre et la barre de titre : (largeur, hauteur).

    Tk raisonne en zone client alors que la fenetre posee sur le bureau inclut
    sa decoration : sans cette correction elle passe sous la barre des taches.
    """
    if os.name == "nt":
        try:
            metric = ctypes.windll.user32.GetSystemMetrics
            caption = metric(4)                      # SM_CYCAPTION
            border = metric(32) + metric(92)         # SM_CXFRAME + SM_CXPADDEDBORDER
            frame = metric(33) + metric(92)          # SM_CYFRAME + SM_CXPADDEDBORDER
            if caption > 0 and border >= 0:
                return 2 * border, caption + 2 * frame
        except (AttributeError, OSError):
            pass
    return round(16 * scale), round(40 * scale)


def window_layout(area, scale, content=(0, 0), decoration=(0, 0)):
    """Taille, position et taille minimale de la fenetre pour cet ecran.

    Renvoie (largeur, hauteur, x, y, largeur mini, hauteur mini), en zone
    client comme les attend Tk. Sur un petit portable la fenetre se resserre
    pour rester entierement visible ; sur un grand ecran elle profite de la
    place disponible. `content` est la place reclamee par l'interface : elle
    sert de plancher tant que l'ecran le permet, pour ne jamais rogner les
    libelles. Les autres bornes sont exprimees en pixels logiques, multipliees
    par le facteur DPI.
    """
    left, top, width, height = area
    need_w, need_h = content
    frame_w, frame_h = decoration
    margin = round(40 * scale)

    # Espace client reellement disponible, decoration deduite
    free_w, free_h = max(width - frame_w, 1), max(height - frame_h, 1)

    def dimension(ideal, low, high, needed, available):
        # Le besoin de l'interface prime sur les bornes esthetiques...
        size = min(max(ideal, low, needed), max(high, needed))
        # ...et l'ecran prime sur tout : la marge de confort saute avant que la
        # fenetre ne deborde de la zone visible.
        return min(max(min(size, available - margin), needed), available)

    # Hauteur : proportion de l'ecran, largeur : ratio agreable pour un
    # empilement vertical.
    target_h = dimension(round(free_h * 0.72), round(620 * scale),
                         round(900 * scale), need_h, free_h)
    target_w = dimension(round(target_h * 0.8), round(520 * scale),
                         round(760 * scale), need_w, free_w)

    # Plafonnee a la taille reelle : sinon la fenetre serait impossible a
    # reduire sur un ecran plus petit que son contenu.
    min_w = min(max(round(520 * scale), need_w), target_w)
    min_h = min(max(round(620 * scale), need_h), target_h)

    # geometry() place le coin de la fenetre decoration comprise
    x = left + max((width - target_w - frame_w) // 2, 0)
    y = top + max((height - target_h - frame_h) // 3, 0)   # un peu au-dessus du centre
    return target_w, target_h, x, y, min_w, min_h


def fit_to_screen(root, scale):
    """Dimensionne et centre la fenetre selon la resolution du poste."""
    root.update_idletasks()      # fige la place reclamee par l'interface
    content = (root.winfo_reqwidth(), root.winfo_reqheight())
    width, height, x, y, min_w, min_h = window_layout(
        work_area(root, scale), scale, content, window_decoration(scale))
    root.minsize(min_w, min_h)
    root.geometry(f"{width}x{height}+{x}+{y}")


def bring_to_front(root):
    """Place la fenetre au premier plan.

    Necessaire car apres l'elevation UAC le nouveau processus n'herite pas
    du focus : sans cela la fenetre s'ouvre derriere les autres.
    """
    root.deiconify()
    root.lift()
    root.attributes("-topmost", True)
    root.focus_force()
    if os.name == "nt":
        try:
            handle = ctypes.windll.user32.GetForegroundWindow()
            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
            ctypes.windll.user32.SetForegroundWindow(int(root.winfo_id()))
            del handle
        except (AttributeError, OSError, ValueError):
            pass
    # on relache le "toujours au-dessus" pour ne pas gener l'utilisateur
    root.after(1500, lambda: root.attributes("-topmost", False))


def main():
    # Une seule demande d'autorisation, au lancement : ensuite tout est silencieux.
    if os.name == "nt" and not is_admin() and relaunch_as_admin():
        return

    Firewall.sweep_orphans()

    scale = enable_dpi_awareness()
    root = tk.Tk()
    root.title(APP_NAME)
    root.tk.call("tk", "scaling", scale * 96.0 / 72.0)
    icon = resource_path("EzPartage.ico")
    if os.path.exists(icon):
        try:
            root.iconbitmap(icon)
        except tk.TclError:
            pass
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root, scale)
    # Apres la construction : la fenetre est dimensionnee en connaissant a la
    # fois la resolution de l'ecran et la place reclamee par l'interface.
    fit_to_screen(root, scale)
    root.after(100, lambda: bring_to_front(root))
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            box = tk.Tk()
            box.withdraw()
            messagebox.showerror(APP_NAME, traceback.format_exc())
        except Exception:
            sys.stderr.write(traceback.format_exc())
        raise
