# Scripts de Gestion Seedbox

Scripts de gestion de l'installation seedbox multi-utilisateurs
(installés dans `/opt/seedbox/scripts`). Tous requièrent `sudo`.
Le plus simple reste le menu : `sudo /opt/seedbox/menu.sh`.

## 👤 Utilisateurs

### `add_user.sh`
```bash
sudo ./add_user.sh <username> <password> <email> [quota_gb] [--admin]
```
Crée le compte système (UID ≥ 2001), le compte Authelia, les dossiers, le
quota projet et les services de base **qBittorrent + Homarr + FileBrowser Quantum**,
tous avec les mêmes identifiants. En terminal interactif, propose ensuite les
services optionnels.

- `username` : `^[a-z][a-z0-9]{0,31}$` (sert de sous-domaine et de nom de conteneur)
- `password` : 8 caractères minimum, dont 1 majuscule et 1 caractère spécial
- `quota_gb` : 500 par défaut, 0 = illimité (quotas à activer avant, voir `enable_quotas.sh`)
- `--admin` : membre du groupe `admins` d'Authelia (accès Traefik, Portainer…)

```bash
sudo ./add_user.sh john 'Seedbox!2026x' john@example.com 500
```

### `add_user_service.sh`
```bash
sudo ./add_user_service.sh <username> <service>
```
Services : `sonarr radarr prowlarr seerr calibre`.
Configuration automatique (`arr_setup.sh`), tableau de bord Homarr mis à jour.

### `list_user_services.sh`
```bash
sudo ./list_user_services.sh john
```
```
Services de john (UID 2001) :
  qbittorrent  ● actif  https://john.exemple.com/qbittorrent
  homarr       ● actif  https://john.exemple.com
  sonarr       ● actif  https://john.exemple.com/sonarr
[INFO] Port torrent entrant : 20010 (TCP/UDP)
[INFO] Services installables : radarr readarr …
```

### `remove_user.sh`
```bash
sudo ./remove_user.sh <username> [--keep-data] [--yes]
```
Retire conteneurs, blocs du `docker-compose.yml`, compte Authelia, règle de
pare-feu, quota et compte système. Refuse de supprimer le dernier administrateur.

> Les comptes seedbox sont des **comptes de service sans shell** (pas d'accès
> SSH/SFTP) : les fichiers se gèrent via FileBrowser Quantum.

### `remove_service.sh`
```bash
sudo ./remove_service.sh sonarr-john   # service d'un utilisateur
sudo ./remove_service.sh portainer     # service système
```
Les données restent sur le disque. Authelia, FlareSolverr, Traefik et les
services de base d'un utilisateur ne peuvent pas être retirés ainsi.

### `update_password.sh`
```bash
sudo ./update_password.sh <username> [nouveau_mot_de_passe]
```
Met à jour : Linux, Authelia, qBittorrent et Jellyfin (les autres services passent par la connexion unique).
Sans mot de passe en argument, il est demandé de façon masquée.

### `update_quota.sh` / `enable_quotas.sh`
```bash
sudo ./enable_quotas.sh            # une fois (redémarrage si FS racine)
sudo ./update_quota.sh john 1000   # 1 To ; 0 = illimité
```
Quotas **projet** : la limite porte sur le dossier `data/users/<user>`.

### `configure_jellyfin_user.sh <user> [mdp]`
Crée/met à jour son compte Jellyfin (accès limité à ses bibliothèques).

### `priority.sh [--apply|--off]`
Les applications passent avant les téléchargements, sans rien brider quand
le serveur est calme (lancé par l'installation et `generate_traefik_labels.sh` ;
minuteur `seedbox-priority` chaque minute) :
- disque : ordonnanceur BFQ sur les disques des données (règle udev
  `60-seedbox-bfq.rules`), conteneurs qBittorrent au poids 10 (100 par défaut) ;
- réseau sortant : file `prio` sur l'interface de sortie ; trafic des
  conteneurs qBittorrent (adresses relues chaque minute) dans le niveau le
  plus bas, le reste (Traefik, Jellyfin…) au-dessus.
`--off` retire tout.

### `test_update.sh <service> <version> | --rollback | --keep | --status`
Essayer une nouvelle version d'une appli avec retour en arrière rapide (versions
signalées par What's Up Docker) :
```bash
sudo ./test_update.sh seerr-louis v3.5.0   # essai (un seul utilisateur pour une appli par utilisateur)
sudo ./test_update.sh seerr-louis --rollback   # ancienne version + données d'avant l'essai (~1 min)
sudo ./test_update.sh seerr-louis --keep       # nouvelle version gardée
```
L'essai arrête l'appli, sauvegarde ses données de configuration (jamais les
fichiers des utilisateurs) dans `update_tests/<service>`, lance la nouvelle
version et rejoue ses automatismes (Homarr : création des tableaux ; Seerr :
configuration). La version essayée est retenue dans `image_overrides` et
conservée par les régénérations du compose, jusqu'à ce que la seedbox fixe
une version égale ou plus récente.

### `torrent_cleanup.sh [--dry-run] [user...]`
Ménage des torrents de Radarr / Sonarr dans qBittorrent, pour chaque
utilisateur (minuteur `seedbox-torrent-cleanup` toutes les 5 minutes,
installé par `arr_setup.sh`) :
- encore dans la bibliothèque : partage sans limite ;
- doublon (mise à niveau) : supprimé avec son fichier après 7 jours ;
- supprimé dans Radarr / Sonarr : supprimé dès 72 h de partage atteintes ;
- en attente d'import, ou ajouté à la main : jamais touché.
Délais : `CLEANUP_DUPLICATE_HOURS` / `CLEANUP_DELETED_HOURS` dans `.env`.
`--dry-run` : affiche sans rien supprimer. Journal :
`journalctl -u seedbox-torrent-cleanup`.

### `portainer_sso.sh`
Installation existante : connexion à Portainer via Authelia (client OIDC
réservé au groupe `admins`, bouton « Login with OAuth », session de 7 jours).
Demande une fois le compte et le mot de passe administrateur de Portainer.
Une nouvelle installation (ou `add_service.sh portainer`) le fait seule.

### `arr_setup.sh <user> | --all`
Configuration automatique des applis d'un utilisateur (lancée par
`add_user.sh`, `add_user_service.sh` et `generate_traefik_labels.sh`) :
- Sonarr / Radarr / Prowlarr (`lib_arr.sh`) : connexion « External » (Authelia),
  appliquée seulement si le service est sur le réseau privé de l'utilisateur ;
  dossiers racine ; qBittorrent par sa clé d'API ; Prowlarr → Sonarr/Radarr ;
  FlareSolverr de l'utilisateur ;
- Calibre-web (`lib_calibre.sh`) : connexion par l'en-tête secret de Traefik,
  compte `admin` renommé (mot de passe aléatoire), bibliothèque vide dans `books/` ;
- Seerr (`lib_seerr.sh`) : jeton Jellyfin au nom de l'utilisateur (Quick
  Connect autorisé par la clé seedbox : ni son mot de passe, ni la clé
  administrateur de Jellyfin dans Seerr), administrateur = son compte
  Jellyfin, ses bibliothèques, ses Sonarr / Radarr (HD-1080p).

Idempotent. `disable_arr_auth.sh` (ancien nom) le lance aussi.

### Réseau privé de chaque utilisateur (`lib_traefik.sh`)
`seedbox_u_<user>` (sous-réseau /24 libre, `10.213.x.0/24` de préférence) :
ses services y sont seuls (Seerr aussi sur `traefik_proxy` pour Jellyfin,
qBittorrent aussi sur `seedbox_sso`) ; Traefik et Homarr y sont raccordés.
Créé à l'ajout de l'utilisateur, supprimé avec lui (`remove_user.sh`).

## 🔧 Services système

### `add_service.sh`
```bash
sudo ./add_service.sh <jellyfin|portainer|scrutiny|uptime-kuma|dashdot|watchtower|duplicati|stirling-pdf|convertx|veille|wud>
```
Reconstruit la partie système du `docker-compose.yml` (validation avant
application). Portainer et Jellyfin : compte admin créé automatiquement.

### `homarr_provision.sh`
```bash
sudo ./homarr_provision.sh <user> | --all | --remove <user>
sudo ./homarr_provision.sh --set-key '<id>.<jeton>'   # facultatif : clé créée à la main
```
Tableaux de bord Homarr : celui de chaque utilisateur (`https://<domaine>/boards/<user>` :
tuiles, téléchargements, calendrier, demandes, météo) et celui des admins
(`/boards/admin-serveur` : charge du serveur, Jellyfin, services système).
Intégrations (clés d'API) branchées automatiquement ; appelé par
add_user/add_user_service/remove_user. Relancer `--all` après avoir configuré
Seerr ou installé Dash.

Modèle de tableau de bord :
```bash
sudo ./homarr_provision.sh --save-template louis     # le tableau de louis devient le modèle
sudo ./homarr_provision.sh --apply-template --all    # tableaux existants remis en forme
```
Disposition (bureau et mobile), tailles, réglages et titres des widgets, et
widgets ajoutés à la main (avec les intégrations de l'utilisateur de même
nom). Chacun garde ses applis ; les nouveaux tableaux suivent le modèle.

### `setup_api.sh`
```bash
sudo ./setup_api.sh [--refresh|--disable]
```
Active l'API libre-service : chaque utilisateur redémarre ses services et
ajoute/retire ses services optionnels depuis `https://<user>.<domaine>/seedbox-api/`. Conteneur sans
privilège + ouvrier systemd côté hôte (`seedbox_api_worker.sh`) qui revalide
chaque demande. Détails : `docs/HOMARR_INTEGRATION.md`.

## 🌐 Accès distant

| Script | Rôle |
|--------|------|
| `setup_traefik.sh <domaine> <email>` | Installe Traefik + Let's Encrypt |
| `generate_traefik_labels.sh [--yes]` | Reconstruit le `docker-compose.yml` (labels, réseaux, applis) ; migre aussi une ancienne installation « port direct » (snapshot, validation, retour arrière auto) |
| `setup_cloudflare.sh` / `setup_duckdns.sh` | Enregistrements DNS |
| `check_dns.sh <domaine>` | Vérifie la résolution DNS (wildcard) |

## 🔄 Maintenance

| Script | Rôle |
|--------|------|
| `update.sh [--system\|--docker\|--seedbox\|--all]` | Mises à jour (snapshot avant, healthcheck après, rollback du compose si échec) |
| `healthcheck.sh [--quiet]` | Vérification complète (code retour 1 si échec) |
| `backup.sh [--auto] [--label x]` | Snapshot de configuration dans `/opt/seedbox/backups` (données média exclues) |
| `restore.sh [archive]` | Restauration (snapshot de sécurité préalable) |

## 📊 Port torrent

Seul port publié par utilisateur : son port torrent entrant (TCP+UDP),
`20010 + (UID − 2001) × 20` (20010, 20030…). Tout le reste passe par
`https://<user>.<domaine>/<service>` (et `https://seerr-<user>.<domaine>`).

## 📁 Structure

```
/opt/seedbox/
├── data/users/<user>/        # monté sur /data (qBittorrent + *arr)
│   ├── downloads/ tv/ movies/ books/
│   └── config/{qbittorrent,homarr,filebrowser}/
├── sonarr/<user>/ radarr/<user>/ readarr/<user>/
├── prowlarr/<user>/ seerr/<user>/ calibre/<user>/
├── authelia/  backups/  scripts/
├── docker-compose.yml
└── .env
```

Montage `/data` unique ⇒ imports Sonarr/Radarr par **hardlink** : aucun
doublon d'espace disque entre `downloads/` et la bibliothèque. Dans les *arr,
utilisez `/data/tv`, `/data/movies` ou `/data/books` comme dossier racine et
`qbittorrent-<user>` comme hôte du client torrent.

## 🧱 Bibliothèques internes (`lib_*.sh`)

Sourcées par les scripts, source unique de vérité :
`lib_ports.sh` (UID/ports), `lib_services.sh` (blocs compose utilisateur),
`lib_traefik.sh` (routage), `lib_compose_base.sh` (services système),
`lib_qbittorrent.sh` (hash PBKDF2), `lib_filebrowser.sh` (FileBrowser Quantum), `lib_lang.sh` (langue des interfaces), `lib_jellyfin.sh` (comptes Jellyfin, connexion Authelia), `lib_autoconfig.sh` (Portainer/Jellyfin),
`lib_quota.sh` (quotas projet).

## 🛠️ Dépannage

```bash
docker logs sonarr-john              # logs d'un service
docker restart radarr-alice          # redémarrage
sudo ./healthcheck.sh                # diagnostic global
```
