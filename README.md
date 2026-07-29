# EzPartage

Partage temporaire d'un dossier Windows vers les appareils du réseau local, via
un serveur HTTP et une interface graphique réduite à un seul bouton.

L'appareil qui consulte n'a rien à installer : il ouvre une adresse dans son
navigateur. Le poste qui partage n'a rien à installer non plus — l'exécutable
embarque Python.

| À l'arrêt | En partage |
|---|---|
| ![Interface à l'arrêt](docs/capture-arrete.png) | ![Interface en partage](docs/capture-actif.png) |

Pour l'utilisateur final, voir [docs/GUIDE-UTILISATEUR.txt](docs/GUIDE-UTILISATEUR.txt).

---

## Ce que le programme garantit

Le port ouvert dans le pare-feu Windows est **refermé dans tous les cas de
figure**, y compris ceux où le processus ne peut plus exécuter de code. C'est la
contrainte de conception centrale du projet.

| Situation | Mécanisme de fermeture |
|---|---|
| Clic sur *ARRÊTER LE PARTAGE* | appel direct de `Firewall.close()` |
| Fermeture de la fenêtre | protocole `WM_DELETE_WINDOW` |
| Exception non rattrapée | `atexit` |
| **Fin de tâche forcée** (`taskkill /F`, gestionnaire des tâches) | **processus veilleur détaché** |
| Coupure de courant, arrêt brutal de Windows | balayage des règles orphelines au lancement suivant |

### Le processus veilleur

Un processus tué ne peut rien nettoyer derrière lui. Au moment où la règle
pare-feu est créée, EzPartage lance donc un processus PowerShell **détaché**
(`DETACHED_PROCESS`) qui ne fait qu'une chose :

```powershell
$p = Get-Process -Id <PID de l'application>
if ($p) { $p.WaitForExit() }
Get-NetFirewallRule -DisplayName '<nom de la règle>' | Remove-NetFirewallRule
```

Ce veilleur survit à la mort de son parent, quelle qu'en soit la cause, et
supprime la règle à sa place. Quand l'application se ferme proprement, elle
supprime la règle elle-même puis termine le veilleur devenu inutile.

Mesuré : nettoyage déclenché en moins de 0,5 s après un `taskkill /F`.

### Nommage des règles

Chaque règle porte le PID de l'instance qui l'a créée :

```
EzPartage 8000 #12345
```

Deux instances lancées en parallèle ne se suppriment donc pas mutuellement leurs
règles. Au démarrage, le balayage ne retire que les règles `EzPartage *` dont le
PID n'appartient plus à aucun processus vivant.

---

## Élévation

La manipulation du pare-feu Windows exige les droits administrateur. Plutôt que
de déclencher une invite UAC à chaque démarrage de partage, l'application se
relance **une seule fois** en élévation au lancement
(`ShellExecuteW(..., "runas", ...)`). Tout le reste du cycle de vie est ensuite
silencieux.

Si l'utilisateur refuse l'élévation, l'application démarre quand même en mode
restreint : le serveur HTTP fonctionne, le voyant reste rouge, et un message
explique que le pare-feu bloquera les autres appareils.

---

## Modèle de sécurité

- La règle pare-feu est **restreinte au sous-réseau /24** de l'interface active
  (`-RemoteAddress 192.168.x.0/24`), pas ouverte à tout le monde.
- Aucune authentification : tant que le voyant est vert, le contenu du dossier
  est listable et téléchargeable par tout appareil du sous-réseau. C'est assumé
  et affiché explicitement dans l'interface.
- Le serveur est en **lecture seule** : `SimpleHTTPRequestHandler` ne traite que
  `GET` et `HEAD`, aucun envoi de fichier n'est possible.
- Le partage est borné dans le temps par une action utilisateur ; rien ne
  démarre automatiquement au boot.
- Le journal affiche en direct chaque requête servie, avec l'IP source.

Destiné aux réseaux de confiance (domicile, bureau). À éviter sur un wifi
public.

---

## Architecture

Fichier unique, bibliothèque standard exclusivement — aucune dépendance à
installer.

```
EzPartage.pyw
├── app_directory() / resource_path()   chemins, avec prise en charge du gel PyInstaller
├── is_admin() / relaunch_as_admin()    élévation unique au lancement
├── get_lan_ip() / local_subnet()       détection réseau (socket UDP, aucun paquet émis)
├── find_free_port()                    premier port libre dans 8000-8020
├── Firewall                            ouverture, fermeture, veilleur, balayage
├── LoggingHandler                      SimpleHTTPRequestHandler → file d'attente de l'IHM
├── ServerController                    ThreadingHTTPServer sur un thread démon
└── App (ttk.Frame)                     interface en 3 étapes + voyant
```

Points d'implémentation notables :

- **Détection d'IP** — `socket.connect()` sur un datagramme UDP vers `8.8.8.8` :
  aucun paquet n'est réellement émis, la table de routage suffit à révéler
  l'interface sortante.
- **Choix du port** — automatique, jamais exposé à l'utilisateur. Supprime le
  mode d'échec « port déjà utilisé ».
- **Journal** — le handler HTTP tourne sur des threads de travail ; les messages
  transitent par une `queue.Queue` relue toutes les 250 ms par la boucle Tk,
  seul thread autorisé à toucher aux widgets.
- **Arrêt du serveur** — `shutdown()` est bloquant et ne peut pas être appelé
  depuis le thread qui sert : il est délégué à un thread jetable, suivi de
  `server_close()` pour libérer le port immédiatement.
- **HiDPI** — `SetProcessDpiAwareness(1)` avant toute création de fenêtre, puis
  `tk scaling` et géométrie multipliées par le facteur système. Sans cela la
  fenêtre est floue à 125 % ou 150 %.
- **Premier plan** — après une élévation UAC, le nouveau processus n'hérite pas
  du focus. `bring_to_front()` combine `lift()`, `-topmost` temporaire,
  `focus_force()` et `AllowSetForegroundWindow`, puis relâche le `-topmost` au
  bout de 1,5 s pour ne pas gêner.

---

## Construire l'exécutable

```powershell
pip install pyinstaller
.\build.ps1
```

Produit `EzPartage.exe` à la racine (~12 Mo, fichier unique). Le script
régénère au passage `EzPartage.ico` via `tools/make_icon.py`, qui écrit une
icône multi-résolutions (16 à 256 px, entrées BMP 32 bits) sans Pillow ni
aucune bibliothèque graphique.

Sans build, la version script fonctionne telle quelle :

```powershell
pythonw EzPartage.pyw     # ou double-clic sur "Lancer EzPartage.bat"
```

---

## Vérifications effectuées

- Séquence pare-feu tracée commande par commande : création avec
  `-RemoteAddress`, veilleur lancé, suppression et arrêt du veilleur à la
  fermeture.
- Veilleur éprouvé sur un vrai `taskkill /F` : marqueur absent avant le kill,
  nettoyage déclenché en moins de 0,5 s après.
- Cycle serveur complet : démarrage, `GET` renvoyant 200 avec le bon contenu,
  arrêt, port effectivement relibéré.
- Exécutable lancé pour de vrai, fenêtre capturée via `PrintWindow` dans les
  deux états, dossier de l'exe correctement détecté une fois gelé.
- Mise au premier plan vérifiée face à une fenêtre concurrente déjà active.
- Cycle pare-feu réel (voyant vert puis rouge) confirmé manuellement sous UAC.

---

## Limites connues

- **Windows uniquement.** Le cœur HTTP est portable, mais toute la gestion du
  pare-feu et l'élévation reposent sur `netsh` / `NetSecurity` et l'API Win32.
- **Exécutable non signé.** SmartScreen affiche un avertissement au premier
  lancement (*Informations complémentaires* → *Exécuter quand même*). Certains
  antivirus signalent parfois les binaires PyInstaller « onefile » : faux
  positif classique du format d'empaquetage.
- **Réutilisation de PID.** Le balayage des règles orphelines identifie les
  instances par PID ; un PID recyclé par un autre processus pourrait faire
  survivre une règle jusqu'au lancement suivant. Le veilleur couvre déjà ce cas
  en pratique.
- **Arrêt de Windows.** Une extinction brutale emporte aussi le veilleur ; la
  règle est alors nettoyée au lancement suivant.
- **IPv4 seulement.**

---

## Licence

MIT — voir [LICENSE](LICENSE).
