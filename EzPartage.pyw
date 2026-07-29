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
"""

import atexit
import ctypes
import functools
import http.server
import ipaddress
import os
import queue
import socket
import subprocess
import sys
import threading
import traceback
import webbrowser
from datetime import datetime

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "EzPartage"
RULE_PREFIX = "EzPartage"
PORT_RANGE = range(8000, 8021)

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


def local_subnet(ip):
    """Sous-reseau /24 de l'IP, pour restreindre la regle pare-feu."""
    try:
        return str(ipaddress.ip_network(f"{ip}/24", strict=False))
    except (ValueError, TypeError):
        return None


def find_free_port():
    """Premier port disponible : l'utilisateur n'a jamais a s'en occuper."""
    for port in PORT_RANGE:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("0.0.0.0", port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    return None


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

    def open(self, port):
        if not self.available:
            return False
        self.close()
        name = f"{RULE_PREFIX} {port} #{os.getpid()}"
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
# Serveur
# --------------------------------------------------------------------------

class LoggingHandler(http.server.SimpleHTTPRequestHandler):
    """Handler qui renvoie ses logs vers l'interface au lieu de stderr."""

    log_queue = None

    def log_message(self, fmt, *args):
        if LoggingHandler.log_queue is not None:
            message = fmt % args
            if isinstance(message, str) and '"' in message:
                message = message.split('"')[1] if len(message.split('"')) > 1 else message
            LoggingHandler.log_queue.put(f"{self.client_address[0]} a ouvert {message}")

    def log_error(self, fmt, *args):
        pass


class ServerController:
    def __init__(self, log_queue):
        self.httpd = None
        self.log_queue = log_queue

    @property
    def running(self):
        return self.httpd is not None

    def start(self, directory, port):
        handler = functools.partial(LoggingHandler, directory=directory)
        LoggingHandler.log_queue = self.log_queue
        self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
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
        row += 1

        # Etape 2 : le bouton
        step = self._step(row, "2", "Demarrer le partage")
        step.columnconfigure(0, weight=1)
        self.toggle_btn = tk.Button(
            step, command=self.toggle, font=self._font(13, "bold"),
            fg="white", relief="flat", cursor="hand2", borderwidth=0,
            height=2, activeforeground="white")
        self.toggle_btn.grid(row=0, column=0, sticky="ew")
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
        self.log = tk.Text(box, height=6, wrap="none", state="disabled",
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

    def _show_stopped(self):
        self.toggle_btn.configure(text="DEMARRER LE PARTAGE", background=GREEN,
                                  activebackground=GREEN_DARK)
        self.address.set("- - -")
        self.address_label.configure(foreground=GREY)
        self.copy_btn.state(["disabled"])
        self.open_btn.state(["disabled"])
        self.browse_btn.state(["!disabled"])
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

        port = find_free_port()
        if port is None:
            messagebox.showerror(APP_NAME, "Aucun port disponible sur cet ordinateur.\n"
                                           "Redemarrez-le puis reessayez.")
            return

        self.firewall.open(port)          # ouverture automatique, sans question
        try:
            self.server.start(directory, port)
        except OSError as exc:
            self.firewall.close()
            messagebox.showerror(APP_NAME, f"Le partage n'a pas pu demarrer :\n{exc}")
            return

        self.port = port
        ip = get_lan_ip() or "127.0.0.1"
        self.address.set(f"http://{ip}:{port}")
        self._append(f"Partage demarre : {self.address.get()}")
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
    root.geometry(f"{round(560 * scale)}x{round(700 * scale)}")
    root.minsize(round(520 * scale), round(620 * scale))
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
