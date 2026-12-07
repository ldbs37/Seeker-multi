#!/bin/bash

#######################
# Migration d'une installation en mode "port direct" vers Traefik + SSO
# Usage: ./generate_traefik_labels.sh [--yes]
#
# Prérequis : setup_traefik.sh <domaine> <email> déjà exécuté (réseau
# traefik_proxy, config statique et service "traefik" dans le compose).
#
# Reconstruit docker-compose.yml en mode Traefik plutôt que de modifier le YAML
# à la main : services système régénérés (labels, SSO, ports locaux), service
# traefik conservé tel quel, services utilisateurs régénérés (routage par
# chemin, sans ports publiés hormis le port torrent). Préconfigure les applis
# (URL de base des *arr, reverse-proxy qBittorrent), sauvegarde la
# configuration avant, valide avant d'appliquer, puis vérifie (healthcheck).
#######################

set -e

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
log() { echo -e "${GREEN}[$(date +'%Y-%m-%d %H:%M:%S')]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }
warn() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
info() { echo -e "${BLUE}[INFO]${NC} $1"; }

INSTALL_DIR="/opt/seedbox"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DOCKER_COMPOSE_FILE="$INSTALL_DIR/docker-compose.yml"
ENV_FILE="$INSTALL_DIR/.env"

for lib in lib_ports lib_traefik lib_qbittorrent lib_services lib_compose_base lib_homarr lib_password lib_autoconfig; do
    [ -f "$SCRIPT_DIR/$lib.sh" ] || error "$lib.sh introuvable dans $SCRIPT_DIR"
    # shellcheck source=/dev/null
    source "$SCRIPT_DIR/$lib.sh"
done

[[ $EUID -eq 0 ]] || error "Ce script doit être exécuté en tant que root"
[ -f "$DOCKER_COMPOSE_FILE" ] || error "docker-compose.yml introuvable ($DOCKER_COMPOSE_FILE)"
[ -f "$ENV_FILE" ] || error ".env introuvable ($ENV_FILE)"
grep -q '^  traefik:' "$DOCKER_COMPOSE_FILE" \
    || error "Service Traefik absent : exécutez d'abord setup_traefik.sh <domaine> <email>"

envget() { grep "^$1=" "$ENV_FILE" | cut -d'=' -f2; }
DOMAIN=$(envget DOMAIN); TZ=$(envget TZ); ADMIN_UID=$(envget ADMIN_UID); ADMIN_GID=$(envget ADMIN_GID)
TZ=${TZ:-Europe/Paris}; ADMIN_UID=${ADMIN_UID:-1000}; ADMIN_GID=${ADMIN_GID:-1000}
[ -n "$DOMAIN" ] || error "DOMAIN absent du .env"
# shellcheck disable=SC2034  # lue par les bibliothèques sourcées
USE_TRAEFIK=true

# Copie installée des scripts ($INSTALL_DIR/scripts, faite par install.sh et
# utilisée par les minuteurs et l'API libre-service) à jour depuis ce dépôt
if [ -d "$INSTALL_DIR/scripts" ] && [ "$(cd "$INSTALL_DIR/scripts" && pwd -P)" != "$(cd "$SCRIPT_DIR" && pwd -P)" ]; then
    cp -r "$SCRIPT_DIR/"* "$INSTALL_DIR/scripts/" && log "✓ Scripts installés ($INSTALL_DIR/scripts) mis à jour"
fi

log "Migration vers Traefik pour le domaine $DOMAIN..."

#######################
# Inventaire du compose actuel
#######################
mapfile -t NAMES < <(compose_service_names "$DOCKER_COMPOSE_FILE")
detect_system_services "$DOCKER_COMPOSE_FILE"
USER_ENTRIES=(); CUSTOM=(); DROPPED=(); REMOVED_CFG=()
for n in "${NAMES[@]}"; do
    [[ " $SYSTEM_SERVICES traefik " == *" $n "* ]] && continue
    # Service système obsolète (remplacé) : retiré, pas conservé
    [[ " $SYSTEM_SERVICES_OBSOLETE " == *" $n "* ]] && { DROPPED+=("$n"); continue; }
    svc=${n%-*}; usr=${n##*-}
    # FlareSolverr d'un utilisateur : régénéré avec son Prowlarr ; Chrome de
    # l'ancien Changedetection : retiré (non régénéré)
    [[ "$svc" == flaresolverr || "$svc" == chrome ]] && id "$usr" &>/dev/null && continue
    if [[ "$n" == *-* ]] && [[ " $USER_SERVICES $USER_SERVICES_LEGACY $USER_SERVICES_REMOVED " == *" $svc "* ]] && id "$usr" &>/dev/null; then
        # Mode Traefik : Homarr partagé ; les Homarr individuels sont retirés
        # (leurs fichiers restent dans data/users/<user>/config/homarr)
        [ "$svc" = homarr ] && { DROPPED+=("$n"); continue; }
        # Changedetection : remplacé par Veille (service commun), installée à
        # sa place ; ses données restent sur le disque ($INSTALL_DIR/changedetection)
        if [ "$svc" = changedetection ]; then
            DROPPED+=("$n"); INSTALL_VEILLE=true; continue
        fi
        # Service supprimé (Bazarr) : retiré avec sa configuration
        [[ " $USER_SERVICES_REMOVED " == *" $svc "* ]] && { DROPPED+=("$n"); REMOVED_CFG+=("$INSTALL_DIR/$svc/$usr"); continue; }
        USER_ENTRIES+=("$svc:$usr")
    else
        CUSTOM+=("$n")
    fi
done
info "Services utilisateurs : ${#USER_ENTRIES[@]} ; blocs personnalisés conservés : ${CUSTOM[*]:-aucun}"

if [ "${1:-}" != "--yes" ]; then
    warn "Le docker-compose.yml va être reconstruit (sauvegarde automatique)."
    read -r -p "Continuer ? (o/N): " c
    [[ "$c" =~ ^[oO]$ ]] || { info "Annulé"; exit 0; }
fi

#######################
# Sauvegardes
#######################
[ -x "$SCRIPT_DIR/backup.sh" ] && INSTALL_DIR="$INSTALL_DIR" "$SCRIPT_DIR/backup.sh" --auto --label pre-traefik >/dev/null 2>&1 \
    && log "✓ Snapshot de configuration créé (restore.sh pour revenir en arrière)"
cp "$DOCKER_COMPOSE_FILE" "${DOCKER_COMPOSE_FILE}.pre-migration"
cp "$ENV_FILE" "${ENV_FILE}.pre-migration"
AUTHELIA_CFG="$INSTALL_DIR/authelia/configuration.yml"
[ -f "$AUTHELIA_CFG" ] && cp -p "$AUTHELIA_CFG" "${AUTHELIA_CFG}.pre-migration"
AUTHELIA_DB="$INSTALL_DIR/authelia/users_database.yml"
[ -f "$AUTHELIA_DB" ] && cp -p "$AUTHELIA_DB" "${AUTHELIA_DB}.pre-migration"

#######################
# Construction du nouveau compose
#######################
TMP="${DOCKER_COMPOSE_FILE%.yml}.new.yml"
# Interface VueTorrent de qBittorrent (montée par les blocs générés ci-dessous)
if vuetorrent_ensure; then vuetorrent_set_defaults || true
else warn "VueTorrent non téléchargé : interface d'origine de qBittorrent"; fi
generate_docker_compose "$TMP"           # services système + .env (USE_TRAEFIK=true)
# Connexion unique qBittorrent/Filebrowser : réseau dédié et en-tête secret
# (.env, lus par les labels générés ci-dessous)
SSO_OK=false
if sso_net_ensure; then SSO_OK=true
else warn "Réseau $SSO_NET non créé : qBittorrent et Filebrowser garderont leur mot de passe"; fi
# Homarr partagé : secrets (.env, avant la validation) et client OIDC Authelia
AUTHELIA_CHANGED=false
if homarr_prepare; then AUTHELIA_CHANGED=true; fi
# Groupes personnels u-<user> (droits sur les tableaux de bord Homarr)
authelia_ensure_user_groups "$INSTALL_DIR/authelia/users_database.yml" && AUTHELIA_CHANGED=true
compose_extract_blocks "${DOCKER_COMPOSE_FILE}.pre-migration" traefik >> "$TMP"
for e in "${USER_ENTRIES[@]}"; do
    svc=${e%%:*}; USERNAME=${e#*:}
    USER_ID=$(id -u "$USERNAME"); USER_DIR="$INSTALL_DIR/data/users/$USERNAME"
    service_block "$svc" >> "$TMP"
done
[ ${#CUSTOM[@]} -gt 0 ] && compose_extract_blocks "${DOCKER_COMPOSE_FILE}.pre-migration" "${CUSTOM[@]}" >> "$TMP"
# Blocs recopiés tels quels (Traefik, API libre-service) : version à jour
sed -i -E "s#^    image: traefik:v3\.[0-9.]+\$#    image: ${TRAEFIK_IMAGE}#; s#^    image: python:3\.[0-9.]+-alpine\$#    image: ${SEEDBOX_API_IMAGE}#" "$TMP"
[ "$SSO_OK" = true ] && { compose_ensure_sso_net "$TMP" || true; }
# Réseau privé de chaque utilisateur (Traefik et Homarr raccordés)
compose_sync_user_nets "$TMP"; [ $? -eq 2 ] && { rm -f "$TMP"; error "Réseaux des utilisateurs non créés (docker network create)"; }

# Versions en cours d'essai ou gardées (test_update.sh)
compose_apply_image_overrides "$TMP"
if ! compose_validate "$TMP"; then
    rm -f "$TMP"
    cp "${ENV_FILE}.pre-migration" "$ENV_FILE"
    [ -f "${AUTHELIA_CFG}.pre-migration" ] && cp -p "${AUTHELIA_CFG}.pre-migration" "$AUTHELIA_CFG"
    [ -f "${AUTHELIA_DB}.pre-migration" ] && cp -p "${AUTHELIA_DB}.pre-migration" "$AUTHELIA_DB"
    error "Le compose généré est invalide — aucune modification appliquée"
fi

#######################
# Application
#######################
log "Arrêt des services utilisateurs pour préconfiguration..."
for e in "${USER_ENTRIES[@]}"; do
    docker stop "${e%%:*}-${e#*:}" >/dev/null 2>&1 || true
done

PROXY_NET=$(docker network inspect traefik_proxy -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)
declare -A DONE_USERS=()
for e in "${USER_ENTRIES[@]}"; do
    svc=${e%%:*}; USERNAME=${e#*:}; USER_ID=$(id -u "$USERNAME")
    # shellcheck disable=SC2034  # lue par les bibliothèques sourcées
    USER_DIR="$INSTALL_DIR/data/users/$USERNAME"
    cfg=$(service_config_dir "$svc")
    case "$svc" in
        qbittorrent)
            conf="$cfg/qBittorrent/qBittorrent.conf"
            [ -f "$conf" ] && { qbit_vuetorrent_configure "$conf"; qbit_lang_configure "$conf"; }
            if [ -f "$conf" ] && [ "$SSO_OK" = true ]; then
                # Connexion unique : Traefik seul dispensé de mot de passe
                qbit_sso_configure "$conf"
                chown "$USER_ID:$USER_ID" "$conf"
            elif [ -f "$conf" ] && [ -n "$PROXY_NET" ]; then
                ini_set "$conf" Preferences 'WebUI\ReverseProxySupportEnabled' 'true'
                ini_set "$conf" Preferences 'WebUI\TrustedReverseProxiesList' "$PROXY_NET"
                chown "$USER_ID:$USER_ID" "$conf"
            fi ;;
        filebrowser)
            # FileBrowser Quantum (remplace Filebrowser, archivé) : configuration
            # avec connexion unique ; nouvelle base (fichiers inchangés)
            fbq_write_config "$cfg/config.yaml" "$USERNAME"
            chown -R "$USER_ID:$USER_ID" "$cfg" ;;
        *) traefik_prepare_app "$svc" "$cfg" "$USER_ID" ;;
    esac
    DONE_USERS[$USERNAME]=1
done

mv "$TMP" "$DOCKER_COMPOSE_FILE"
log "✓ docker-compose.yml reconstruit en mode Traefik"

log "Redémarrage des services..."
cd "$INSTALL_DIR"
if ! compose_cmd up -d --remove-orphans; then
    warn "Échec du démarrage — restauration de la configuration précédente"
    cp "${DOCKER_COMPOSE_FILE}.pre-migration" "$DOCKER_COMPOSE_FILE"
    cp "${ENV_FILE}.pre-migration" "$ENV_FILE"
    [ -f "${AUTHELIA_CFG}.pre-migration" ] && cp -p "${AUTHELIA_CFG}.pre-migration" "$AUTHELIA_CFG"
    [ -f "${AUTHELIA_DB}.pre-migration" ] && cp -p "${AUTHELIA_DB}.pre-migration" "$AUTHELIA_DB"
    compose_cmd up -d --remove-orphans || true
    error "Migration annulée (configuration restaurée)"
fi

# Accueil https://<domaine> (Homarr partagé) : règle d'accès + redirection
# après connexion (configurations Authelia antérieures), client OIDC
authelia_ensure_home "$INSTALL_DIR/authelia/configuration.yml" "$DOMAIN" && AUTHELIA_CHANGED=true
# Client OIDC Jellyfin (bouton « Se connecter avec Authelia »)
if grep -q "^  jellyfin:" "$DOCKER_COMPOSE_FILE"; then
    authelia_ensure_oidc_jellyfin "$INSTALL_DIR/authelia/configuration.yml" && AUTHELIA_CHANGED=true
fi
# Client OIDC What's Up Docker (connexion via Authelia, administrateurs)
if grep -q "^  wud:" "$DOCKER_COMPOSE_FILE"; then
    authelia_ensure_oidc_wud "$INSTALL_DIR/authelia/configuration.yml" && AUTHELIA_CHANGED=true
fi
if [ "$AUTHELIA_CHANGED" = true ]; then
    docker restart authelia >/dev/null 2>&1 \
        && log "✓ Authelia : connexion unique Homarr + redirection vers le tableau de bord" \
        || warn "Redémarrez Authelia : docker restart authelia"
    # What's Up Docker lit la configuration OIDC d'Authelia au démarrage
    grep -q "^  wud:" "$DOCKER_COMPOSE_FILE" && { docker restart wud >/dev/null 2>&1 || true; }
fi
# Outils d'administration sans deuxième connexion (Duplicati : jeton
# présenté par Traefik, déjà dans le compose)
if grep -q "^  uptime-kuma:" "$DOCKER_COMPOSE_FILE"; then
    autoconfig_uptime_kuma "$INSTALL_DIR" "$(autoconfig_first_admin "$INSTALL_DIR")" || true
fi
if grep -q "^  portainer:" "$DOCKER_COMPOSE_FILE" \
    && ! grep -q "client_id: 'portainer'" "$INSTALL_DIR/authelia/configuration.yml" 2>/dev/null; then
    info "Portainer via Authelia (une fois, mot de passe Portainer demandé) : sudo $SCRIPT_DIR/portainer_sso.sh"
fi
# Applications prioritaires sur les téléchargements (disque, réseau)
"$SCRIPT_DIR/priority.sh" || warn "Priorité des applications non appliquée (sudo $SCRIPT_DIR/priority.sh)"
# API libre-service (« Mes services ») : son conteneur sert une copie du code,
# faite par setup_api.sh ; remise à jour (nouveaux services), puis son état
if grep -q '^SEEDBOX_API=true' "$ENV_FILE" && [ -d "$INSTALL_DIR/api/app" ]; then
    if ! cmp -s "$SCRIPT_DIR/seedbox_api.py" "$INSTALL_DIR/api/app/seedbox_api.py"; then
        install -m 644 "$SCRIPT_DIR/seedbox_api.py" "$INSTALL_DIR/api/app/seedbox_api.py"
        docker restart seedbox-api >/dev/null 2>&1 && log "✓ « Mes services » mis à jour"
    fi
    "$SCRIPT_DIR/seedbox_api_worker.sh" --state >/dev/null 2>&1 || true
fi
# Correctifs de sécurité d'Ubuntu installés automatiquement chaque nuit
system_auto_updates_ensure || warn "Mises à jour de sécurité automatiques non activées (unattended-upgrades)"
[ ${#DROPPED[@]} -gt 0 ] && info "Services remplacés ou supprimés, retirés : ${DROPPED[*]}"
# Configuration des services supprimés (Bazarr ; sous-titres déjà
# téléchargés, à côté des médias, conservés)
for d in "${REMOVED_CFG[@]}"; do rm -rf -- "$d"; done
for s in $USER_SERVICES_REMOVED; do rmdir "$INSTALL_DIR/$s" 2>/dev/null || true; done

# Anciennes versions des applis (images plus utilisées par aucun conteneur)
# supprimées ; gardées pendant un essai de mise à jour (retour en arrière
# instantané, test_update.sh)
if grep -qs '^STATE="en cours"' "$INSTALL_DIR"/update_tests/*/state; then
    info "Essai de mise à jour en cours : anciennes versions des applis conservées"
else
    freed=$(docker image prune -af 2>/dev/null | sed -n 's/^Total reclaimed space: //p')
    [ -n "$freed" ] && log "✓ Anciennes versions des applis supprimées ($freed libérés)"
fi

log "${GREEN}✓${NC} Migration terminée"
info "Portail SSO : https://auth.$DOMAIN"
for u in "${!DONE_USERS[@]}"; do info "   $u : https://$u.$DOMAIN"; done
info "Les certificats Let's Encrypt sont obtenus au premier accès (DNS *.${DOMAIN} requis)."

# Homarr partagé : configuration initiale (assistant, groupe admins, compte
# de service et clé d'API) si nécessaire
homarr_bootstrap && log "✓ Homarr : configuration initiale automatique (groupe admins, clé d'API)"

# Jellyfin : assistant terminé si besoin (premier administrateur seedbox),
# comptes et bibliothèques privées de chaque utilisateur, connexion via
# Authelia (plugin SSO, droits par groupe)
if grep -q "^  jellyfin:" "$DOCKER_COMPOSE_FILE"; then
    log "Jellyfin : comptes, bibliothèques et connexion Authelia..."
    if jellyfin_sync_all; then
        log "✓ Jellyfin configuré (bouton « Se connecter avec Authelia » sur https://jellyfin.$DOMAIN)"
    else
        warn "Configuration de Jellyfin incomplète (docker logs jellyfin)"
    fi
fi

# Sonarr/Radarr/Prowlarr : connexion unique (en-tête ajouté par Traefik),
# dossiers racine, qBittorrent, Prowlarr → *arr
[ -x "$SCRIPT_DIR/arr_setup.sh" ] && { "$SCRIPT_DIR/arr_setup.sh" --all || true; }

# Homarr partagé : tableaux de bord des utilisateurs (si la clé d'API est définie)
[ -x "$SCRIPT_DIR/homarr_provision.sh" ] && { "$SCRIPT_DIR/homarr_provision.sh" --all || true; }

[ -x "$SCRIPT_DIR/healthcheck.sh" ] && { echo ""; "$SCRIPT_DIR/healthcheck.sh" --quiet || true; }
