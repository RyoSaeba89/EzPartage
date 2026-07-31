# EzPartage

Partage temporaire d'un dossier Windows vers les appareils du réseau local, via
un serveur HTTP et une interface graphique réduite à un seul bouton.

L'appareil qui consulte n'a rien à installer : il ouvre une adresse dans son
navigateur, parcourt le dossier et peut, en option, en récupérer une archive
ZIP. Le poste qui partage n'a rien à installer non plus — l'exécutable embarque
Python.

> **Sur Windows XP**, ce programme ne s'installe pas : Python ne tourne plus sur
> ce système au-delà de la 3.4. Un portage existe pour ces machines —
> [EzPartageXP](https://github.com/RyoSaeba89/EzPartageXP).
>
> À noter : un poste XP peut déjà **consulter** un partage servi ici, depuis
> Internet Explorer 6 et archives ZIP comprises. Le portage ne sert que dans
> l'autre sens, quand c'est le poste XP qui doit partager.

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

## Téléchargement en ZIP

Deux options indépendantes, **décochées par défaut**, dans l'étape 1 de
l'interface :

| Option | Effet sur la page consultée |
|---|---|
| *Proposer le téléchargement du dossier complet en ZIP* | un bouton en haut de la racine renvoie tout le dossier en une archive |
| *Proposer le téléchargement de chaque sous-dossier en ZIP* | un lien `ZIP` en face de chaque sous-dossier, et un bouton en haut de chaque sous-dossier ouvert |

Rien n'est proposé tant que rien n'est coché : le comportement par défaut reste
la simple navigation fichier par fichier.

### Détection automatique

`scan_content()` inspecte le dossier à chaque changement de sélection et au
démarrage du partage, puis active ou grise chaque case selon ce qu'il trouve.
Une case grisée est aussi décochée, pour qu'aucune option inapplicable ne reste
armée.

| Contenu du dossier | Archive complète | Archives des sous-dossiers |
|---|---|---|
| vide | grisée — « Ce dossier est vide : rien à archiver. » | grisée |
| fichiers seulement | disponible | grisée — « Aucun sous-dossier détecté dans ce dossier. » |
| fichiers et sous-dossiers | disponible | disponible |

Les deux cases sont figées pendant le partage : les options sont lues au
démarrage du serveur, comme le dossier lui-même.

### Génération

Les archives sont produites à la demande sous le préfixe d'URL réservé
`/__ezpartage-zip__/`, suivi du chemin du dossier visé (vide pour la racine).

- Écriture dans un `tempfile.TemporaryFile` plutôt qu'en mémoire : un dossier
  partagé peut peser plusieurs gigaoctets, et cela permet d'annoncer un
  `Content-Length` exact, donc une barre de progression côté navigateur.
- Compression `ZIP_DEFLATED`, arborescence préservée sous un dossier racine
  portant le nom du dossier partagé, dossiers vides inclus.
- Un fichier verrouillé ou illisible est ignoré plutôt que de faire échouer
  toute l'archive.
- `Content-Disposition` en double forme (ASCII + `filename*=UTF-8''`) pour que
  les noms accentués arrivent intacts.

### Garde-fous

- Le chemin demandé passe par `translate_path()` puis est vérifié par
  `realpath()` : une archive ne peut jamais désigner un dossier situé hors du
  partage (`/__ezpartage-zip__/../..` → 404).
- Une archive dont l'option n'est pas cochée est refusée côté serveur, pas
  seulement absente de la page : URL devinée → 404.

---

## Choix de la carte réseau

Un menu déroulant, dans l'étape 2, liste les cartes actives avant le partage :

```
Carte reseau : [ Automatique (Wi-Fi - 192.168.6.143) ]
                 Ethernet - 169.254.79.74
                 Wi-Fi - 192.168.6.143
```

- **Automatique** est le choix par défaut et reproduit exactement le
  comportement précédent : le système désigne l'interface qui sort du poste,
  le serveur écoute sur `0.0.0.0` et reste donc joignable par toutes les
  cartes.
- **Une carte choisie** limite le partage à celle-ci : le serveur n'écoute que
  sur son adresse, l'adresse affichée est la sienne, et la règle pare-feu est
  calée sur son sous-réseau.

Le menu est figé pendant le partage, comme le dossier et les options ZIP.

### Pourquoi ce réglage existe

`get_lan_ip()` suit la route par défaut : sur un poste où le Wi-Fi porte la
seule route, une carte Ethernet pourtant branchée n'est jamais retenue — cas
typique d'un câble tiré en direct vers une machine ancienne, sans routeur ni
DHCP, où Windows attribue une adresse automatique en `169.254.x.x`.

Ces adresses sont donc **conservées dans la liste** : ce sont précisément
celles d'un lien direct entre deux machines.

### Énumération

`list_adapters()` appelle `GetAdaptersAddresses` (iphlpapi) par `ctypes` :
instantané, sans processus externe ni dépendance. Les cartes éteintes
(`OperStatus != Up`) et la boucle locale sont écartées ; les cartes filaires
sont proposées avant le sans-fil, et les adresses routables avant les adresses
automatiques. Si l'API échoue, un recours par `getaddrinfo()` fournit au moins
les adresses locales, sans nom de carte.

La liste est relue à l'ouverture du menu — une carte peut être branchée
pendant que la fenêtre est déjà ouverte — et au moment du démarrage : si la
carte retenue a disparu entre-temps, le partage ne démarre pas et le menu
revient à *Automatique*.

### Conséquence sur le pare-feu

La règle ne suppose plus un `/24` : elle utilise le **préfixe réel** de la
carte, lu dans `OnLinkPrefixLength`. C'est indispensable pour un lien direct,
où les deux machines vivent en `169.254.0.0/16` et n'ont presque jamais le
même `/24` — la règle précédente aurait bloqué le poste d'en face.

---

## Compatibilité des appareils qui consultent

La page servie est lisible par les navigateurs anciens, **Internet Explorer 6
sur Windows XP compris**, sans mode dégradé ni option à cocher : il n'existe
qu'une seule page, écrite pour passer partout. Aucune fonctionnalité n'est
retirée aux navigateurs actuels — le ZIP, les tailles de fichiers et la
navigation sont identiques des deux côtés.

Ce que cela impose côté rendu :

- **HTML 4.01** : mise en page par `<table>`, pas de `<main>`/`<footer>`, et
  `<meta http-equiv="Content-Type">` plutôt que `<meta charset>`, qu'IE6 ne
  comprend pas. Le doctype court suffit à le placer en mode standards.
- **CSS 2.0** : ni `flex`, ni `grid`, ni `gap`, ni `box-sizing`, ni sélecteurs
  structurels. Les propriétés récentes conservées (`border-radius`,
  `max-width`) sont ignorées sans dégât par les vieux navigateurs.
- **Pas d'emoji** : les icônes de dossier hors du plan multilingue de base
  s'affichent en carrés vides sous XP. Un dossier se reconnaît à son slash
  final, à sa graisse et à la mention *Dossier* dans la colonne de droite.

Et côté protocole :

- **URL non-UTF-8 tolérées** : IE6 n'envoie les chemins en UTF-8 que si
  l'option correspondante est active, sinon il émet du cp1252.
  `translate_path()` réessaie en cp1252 puis cp850, et ne retient un autre
  encodage que s'il désigne un chemin qui existe réellement — aucune
  supposition, donc aucun faux positif.
- **`Content-Disposition` à double détente** : le nom de repli ASCII est
  débarrassé de ses espaces, qu'IE6 utilise comme fin de nom, tandis que
  `filename*=UTF-8''` conserve le nom exact pour les navigateurs actuels.
- Le serveur répond déjà en HTTP/1.0 avec un `Content-Length` exact, ce
  qu'IE6 attend pour télécharger une archive.

### Archives lisibles sous XP

L'explorateur de Windows XP ignore le drapeau UTF-8 de la spécification ZIP :
un nom accentué écrit en UTF-8 y apparaît illisible. `XPZipInfo` écrit donc les
noms d'entrées en **cp437** dès qu'ils sortent de l'ASCII, encodage que XP
attend et que les Windows actuels relisent sans problème. Les noms qu'il ne
sait pas représenter (autres alphabets) repassent en UTF-8 avec le drapeau,
comme avant.

`ZipFile.write()` fabriquant lui-même un `ZipInfo` standard, l'ajout passe par
`ZipFile.open(entry, "w")` pour imposer cette classe.

---

## Modèle de sécurité

- La règle pare-feu est **restreinte au sous-réseau de la carte utilisée**
  (`-RemoteAddress 192.168.x.0/24`), avec le préfixe réel de celle-ci, pas
  ouverte à tout le monde.
- Une carte choisie explicitement **restreint aussi l'écoute** : le serveur ne
  répond que sur son adresse, les autres réseaux du poste ne voient rien.
- Aucune authentification : tant que le voyant est vert, le contenu du dossier
  est listable et téléchargeable par tout appareil du sous-réseau. C'est assumé
  et affiché explicitement dans l'interface.
- Le serveur est en **lecture seule** : `SimpleHTTPRequestHandler` ne traite que
  `GET` et `HEAD`, aucun envoi de fichier n'est possible.
- Les archives ZIP restent bornées au dossier partagé et ne sont servies que si
  l'option correspondante est cochée (voir *Téléchargement en ZIP*).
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
├── list_adapters()                     cartes actives via GetAdaptersAddresses
├── find_free_port()                    premier port libre dans 8000-8020
├── Firewall                            ouverture, fermeture, veilleur, balayage
├── scan_content() / human_size()       détection du contenu, tailles lisibles
├── XPZipInfo                           noms d'entrées ZIP lisibles sous XP
├── ShareHandler                        listing HTML, archives ZIP, logs → IHM
├── ServerController                    ThreadingHTTPServer sur un thread démon
├── App (ttk.Frame)                     interface en 3 étapes + options ZIP + voyant
└── work_area() / window_decoration() / window_layout() / fit_to_screen()
                                        fenêtre dimensionnée pour l'écran du poste
```

Points d'implémentation notables :

- **Détection d'IP** — `socket.connect()` sur un datagramme UDP vers `8.8.8.8` :
  aucun paquet n'est réellement émis, la table de routage suffit à révéler
  l'interface sortante. Elle ne révèle en revanche *que* celle-là, d'où le
  menu de choix de carte.
- **Choix du port** — automatique, jamais exposé à l'utilisateur. Supprime le
  mode d'échec « port déjà utilisé ».
- **Page consultée** — listing maison plutôt que celui de
  `SimpleHTTPRequestHandler` : dossiers en tête, tailles lisibles, mise en page
  utilisable au doigt sur un téléphone comme dans Internet Explorer 6, et
  emplacement pour les liens ZIP.
- **Journal** — le handler HTTP tourne sur des threads de travail ; les messages
  transitent par une `queue.Queue` relue toutes les 250 ms par la boucle Tk,
  seul thread autorisé à toucher aux widgets.
- **Arrêt du serveur** — `shutdown()` est bloquant et ne peut pas être appelé
  depuis le thread qui sert : il est délégué à un thread jetable, suivi de
  `server_close()` pour libérer le port immédiatement.
- **HiDPI** — `SetProcessDpiAwareness(1)` avant toute création de fenêtre, puis
  `tk scaling` et géométrie multipliées par le facteur système. Sans cela la
  fenêtre est floue à 125 % ou 150 %.
- **Fenêtre adaptée à l'écran** — voir ci-dessous ; le dimensionnement a lieu
  après la construction de l'interface, quand la place qu'elle réclame est
  connue.
- **Premier plan** — après une élévation UAC, le nouveau processus n'hérite pas
  du focus. `bring_to_front()` combine `lift()`, `-topmost` temporaire,
  `focus_force()` et `AllowSetForegroundWindow`, puis relâche le `-topmost` au
  bout de 1,5 s pour ne pas gêner.

---

## Fenêtre adaptée à la résolution

La géométrie n'est plus une constante : elle est calculée au lancement à partir
de l'écran du poste, pour ne déborder ni d'un 1024×768 ni paraître minuscule sur
un 4K.

Trois entrées, dans cet ordre de priorité :

1. **La zone d'écran réellement utilisable** — `SystemParametersInfoW`
   (`SPI_GETWORKAREA`) exclut la barre des tâches ; à défaut, la résolution
   rapportée par Tk moins une marge forfaitaire. Elle prime sur tout : la
   fenêtre ne sort jamais de l'écran.
2. **La place réclamée par l'interface** — `winfo_reqwidth/reqheight` après
   `update_idletasks()`, d'où l'appel à `fit_to_screen()` *après* la
   construction de `App`. Elle sert de plancher tant que l'écran le permet,
   pour ne jamais rogner un libellé.
3. **Des bornes de confort** — hauteur visée à 72 % de la zone utile, bornée
   entre 620 et 900 px logiques ; largeur à 80 % de la hauteur retenue, bornée
   entre 520 et 760. Multipliées par le facteur DPI.

Deux détails qui font la différence :

- **La décoration compte.** Tk raisonne en zone client, alors que la fenêtre
  posée sur le bureau inclut sa barre de titre et son cadre
  (`SM_CYCAPTION`, `SM_CYFRAME`, `SM_CXPADDEDBORDER` — 39 px de haut à 100 %).
  Sans cette correction, une fenêtre calculée au plus juste passe sous la barre
  des tâches.
- **La taille minimale est plafonnée** par la taille retenue : sinon, sur un
  écran plus petit que le contenu, la fenêtre devient impossible à réduire.

La fenêtre est enfin centrée horizontalement et placée au tiers supérieur de la
zone utile, décoration comprise.

Résultats du calcul, contenu mesuré à 407 × 685 px logiques :

| Zone utile | Fenêtre obtenue (avec décoration) |
|---|---|
| 1024 × 728 | 564 × 724 |
| 1366 × 720 | 564 × 720 |
| 1920 × 1040 | 593 × 760 |
| 1920 × 1040 à 150 % | 810 × 1040 |
| 2560 × 1400 | 736 × 939 |
| 3840 × 2120 à 200 % | 1208 × 1548 |
| 800 × 560 | 536 × 560 |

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
- Archives ZIP servies pour de vrai puis rouvertes avec `zipfile` : arborescence
  complète, dossiers vides présents, contenus identiques, sous-dossier limité à
  lui-même, `Content-Length` conforme à l'octet près.
- Refus vérifiés : `..%2F..%2FWindows` → 404, dossier inconnu → 404, URL d'une
  archive dont l'option est décochée → 404, page sans le moindre lien ZIP quand
  les deux cases sont décochées.
- Détection automatique éprouvée sur trois dossiers (vide, sans sous-dossier,
  avec sous-dossiers) : cases grisées et décochées comme attendu, réactivées
  après l'arrêt du partage.
- Énumération des cartes confrontée à `Get-NetIPAddress` sur un poste à deux
  cartes actives : mêmes interfaces, mêmes adresses, mêmes préfixes, boucle
  locale et cartes éteintes bien écartées. Partage démarré sur la carte
  choisie puis testé au socket : joignable sur son adresse, injoignable sur
  l'autre carte. Carte disparue en cours de route : démarrage refusé et retour
  à *Automatique*.
- Compatibilité ancienne : page vérifiée sans `flex`, `grid`, `gap`,
  `box-sizing`, sélecteurs structurels, balises HTML5 ni caractère hors du plan
  de base, balises équilibrées au parseur. Chemins accentués demandés en cp1252
  comme le fait IE6 — dossier, fichier et archive servis correctement, un
  chemin inexistant renvoyant toujours 404. Entrée d'archive accentuée relue à
  l'identique, sans drapeau UTF-8.
- Géométrie calculée sur huit configurations d'écran, de 800 × 600 à 4K à
  200 %, écran secondaire inclus : fenêtre entièrement visible à chaque fois,
  taille minimale toujours atteignable, contenu non rogné dès que l'écran le
  permet. Vérifié ensuite sur la fenêtre réelle via `GetWindowRect` : 561 × 720
  dans une zone utile de 1366 × 720.

---

## Limites connues

- **Windows 7 et suivants.** Le cœur HTTP est portable, mais toute la gestion du
  pare-feu et l'élévation reposent sur `netsh` / `NetSecurity` et l'API Win32.
  Pour Windows XP, voir [EzPartageXP](https://github.com/RyoSaeba89/EzPartageXP).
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
- **Archive construite avant l'envoi.** Le téléchargement d'un ZIP ne démarre
  qu'une fois l'archive écrite dans le fichier temporaire : sur un dossier de
  plusieurs gigaoctets, le navigateur attend d'abord, et il faut autant de place
  libre dans `%TEMP%`. Le prix à payer pour un `Content-Length` exact.
- **Préfixe d'URL réservé.** Un sous-dossier qui s'appellerait
  `__ezpartage-zip__` serait masqué par la route des archives.
- **Archives de plus de 2 Go sous XP.** Au-delà de ~2 Go ou de 65 535 fichiers,
  `zipfile` bascule en zip64, que l'explorateur de Windows XP ne sait pas
  ouvrir — 7-Zip s'en charge. En deçà, l'archive est lisible nativement.
- **Compatibilité IE6 vérifiée par construction**, pas sur un poste réel :
  respect de HTML 4.01 / CSS 2.0 et comportement des en-têtes sont testés
  automatiquement, le rendu final reste à confirmer sur une machine XP.
- **Options figées pendant le partage.** Changer d'avis suppose d'arrêter puis
  de relancer le partage, comme pour le dossier.

---

## Licence

MIT — voir [LICENSE](LICENSE).
