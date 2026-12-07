#!/usr/bin/env python3
"""Veille — surveillance de pages web, de prix et de stock (seedbox).

Remplace Changedetection. Un seul service pour tous les utilisateurs
(https://veille.<domaine>), derrière Traefik et Authelia : chacun ne voit que
ses surveillances et reçoit ses alertes sur son propre sujet ntfy.

Trois modes :
  - « zone » : une partie de la page, choisie en cliquant dessus (ou toute la
    page) ; alerte à chaque changement de son texte ;
  - « prix » : prix détecté tout seul ou dans la zone choisie ; alertes promo
    (prix barré, badge -X %), baisse, plus bas historique, seuil, réduction
    minimale ;
  - « stock » : disponible / rupture ; alerte au retour en stock.
Pages en JavaScript : rendu par un navigateur (FlareSolverr dédié), option par
surveillance.

Identité : en-tête Remote-User posé par Authelia (via Traefik), accepté
seulement avec l'en-tête secret X-Veille-Proxy ajouté par Traefik : un autre
conteneur ne peut pas se faire passer pour un utilisateur.

Bibliothèque standard uniquement (image python:3.x-alpine, code monté en
lecture seule). Données : $VEILLE_DATA/users/<utilisateur>/.
"""

import difflib
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA_DIR = os.environ.get("VEILLE_DATA", "/data")
PORT = int(os.environ.get("VEILLE_PORT", "8090"))
FLARESOLVERR = os.environ.get("FLARESOLVERR_URL", "")
PROXY_SECRET = os.environ.get("VEILLE_PROXY_SECRET", "")
ALLOW_PRIVATE = os.environ.get("VEILLE_ALLOW_PRIVATE", "") == "1"
USERS_DIR = os.path.join(DATA_DIR, "users")

MIN_INTERVAL = 5            # minutes
MAX_BYTES = 5 * 1024 * 1024
HISTORY_MAX = 50
FAILS_BEFORE_ALERT = 3
MAX_WATCHES = 200           # par utilisateur
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

LOCK = threading.RLock()
WAKE = threading.Event()
BUSY = set()                # (utilisateur, id) en cours de vérification
STORE = {}                  # utilisateur -> {"settings": …, "watches": […]}
USER_RE = re.compile(r"[a-z0-9]{1,32}")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------
# Stockage (un dossier par utilisateur)
# --------------------------------------------------------------------------

def user_dir(user):
    return os.path.join(USERS_DIR, user)


def db_file(user):
    return os.path.join(user_dir(user), "veille.json")


def default_db(user):
    return {"settings": {"ntfy_server": "https://ntfy.sh",
                         "ntfy_topic": "veille-%s-%s" % (user, secrets.token_hex(6)),
                         "ntfy_token": ""},
            "watches": []}


def load_user(user):
    os.makedirs(os.path.join(user_dir(user), "textes"), exist_ok=True)
    f = db_file(user)
    try:
        with open(f, encoding="utf-8") as fh:
            db = json.load(fh)
    except FileNotFoundError:
        db = default_db(user)
    except (OSError, ValueError) as e:
        log("%s illisible (%s) : copié en .corrompu, base neuve" % (f, e))
        try:
            os.replace(f, f + ".corrompu")
        except OSError:
            pass
        db = default_db(user)
    db.setdefault("settings", default_db(user)["settings"])
    db.setdefault("watches", [])
    return db


def get_db(user):
    """Base de l'utilisateur (créée à sa première visite)."""
    with LOCK:
        if user not in STORE:
            STORE[user] = load_user(user)
            save_user(user)
        return STORE[user]


def save_user(user):
    f = db_file(user)
    with open(f + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(STORE[user], fh, ensure_ascii=False, indent=1)
    os.replace(f + ".tmp", f)


def load_all():
    os.makedirs(USERS_DIR, exist_ok=True)
    for u in sorted(os.listdir(USERS_DIR)):
        if USER_RE.fullmatch(u) and os.path.isdir(user_dir(u)):
            STORE[u] = load_user(u)


def snap_path(user, wid):
    return os.path.join(user_dir(user), "textes", re.sub(r"[^a-z0-9]", "", wid) + ".txt")


def read_snap(user, wid):
    try:
        with open(snap_path(user, wid), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def write_snap(user, wid, text):
    p = snap_path(user, wid)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(p + ".tmp", p)


def find_watch(user, wid):
    db = STORE.get(user)
    return next((w for w in db["watches"] if w["id"] == wid), None) if db else None


# --------------------------------------------------------------------------
# HTML : arbre léger + sélecteurs CSS simples
# --------------------------------------------------------------------------

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr"}
SKIP_TEXT = {"script", "style", "noscript", "template", "svg", "head", "iframe"}
BLOCK = {"address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
         "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
         "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
         "pre", "section", "table", "tr", "td", "th", "ul", "option", "body"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text")

    def __init__(self, tag, attrs=None, parent=None, text=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent
        self.text = text            # nœud texte si tag is None

    def classes(self):
        return self.attrs.get("class", "").split()

    def iter(self):
        stack = [self]
        while stack:
            n = stack.pop()
            if n.tag is not None:
                yield n
                stack.extend(reversed(n.children))


class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k: (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, {k: (v or "") for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.children.append(Node(None, parent=self.cur, text=data))


def parse_html(doc):
    b = TreeBuilder()
    try:
        b.feed(doc)
        b.close()
    except Exception as e:          # HTML très cassé : ce qui a été lu reste
        log("HTML mal formé : %s" % e)
    return b.root


def node_text(node):
    out = []

    def walk(n):
        if n.tag is None:
            out.append(n.text)
            return
        if n.tag in SKIP_TEXT:
            return
        if n.tag in BLOCK:
            out.append("\n")
        for c in n.children:
            walk(c)
        if n.tag in BLOCK:
            out.append("\n")
    walk(node)
    lines = (re.sub(r"\s+", " ", l).strip() for l in "".join(out).split("\n"))
    return "\n".join(l for l in lines if l)


_COMPOUND = re.compile(r"""
    (?P<tag>[a-zA-Z][a-zA-Z0-9-]*|\*)?
    (?P<rest>(?:\#[\w-]+|\.[\w-]+|\[[^\]]+\]|:nth-of-type\(\d+\))*)
""", re.X)
_PART = re.compile(r":nth-of-type\((\d+)\)|\#([\w-]+)|\.([\w-]+)|\[\s*([\w:-]+)\s*(?:([*^$~|]?=)\s*(?:\"([^\"]*)\"|'([^']*)'|([^\]\s]*)))?\s*\]")


class SelectorError(ValueError):
    pass


def _parse_compound(s):
    m = _COMPOUND.fullmatch(s)
    if not m or not s:
        raise SelectorError("sélecteur non reconnu : « %s »" % s)
    tag = (m.group("tag") or "*").lower()
    ids, classes, attrs, nth = [], [], [], None
    for p in _PART.finditer(m.group("rest")):
        if p.group(1):
            nth = int(p.group(1))
        elif p.group(2):
            ids.append(p.group(2))
        elif p.group(3):
            classes.append(p.group(3))
        else:
            val = next((v for v in p.group(6, 7, 8) if v is not None), None)
            attrs.append((p.group(4).lower(), p.group(5), val))
    return tag, ids, classes, attrs, nth


def nth_of_type(n):
    i = 0
    for c in n.parent.children:
        if c.tag == n.tag:
            i += 1
        if c is n:
            return i
    return 0


def _match_compound(n, comp):
    tag, ids, classes, attrs, nth = comp
    if tag != "*" and n.tag != tag:
        return False
    if any(n.attrs.get("id") != i for i in ids):
        return False
    cl = n.classes()
    if any(c not in cl for c in classes):
        return False
    for name, op, val in attrs:
        if name not in n.attrs:
            return False
        a = n.attrs[name]
        if op is None:
            continue
        if (op == "=" and a != val) or (op == "*=" and val not in a) \
                or (op == "^=" and not a.startswith(val)) or (op == "$=" and not a.endswith(val)) \
                or (op == "~=" and val not in a.split()) \
                or (op == "|=" and not (a == val or a.startswith(val + "-"))):
            return False
    if nth is not None and (n.parent is None or nth_of_type(n) != nth):
        return False
    return True


def parse_selector(sel):
    """Liste (virgules) de chaînes [(combinateur, composé), …]."""
    groups = []
    for part in sel.split(","):
        part = part.strip()
        if not part:
            continue
        tokens = re.findall(r">|(?:[^\s>\[]|\[[^\]]*\])+", part)
        chain, comb = [], " "
        for t in tokens:
            if t == ">":
                comb = ">"
                continue
            chain.append((comb, _parse_compound(t)))
            comb = " "
        if chain:
            groups.append(chain)
    if not groups:
        raise SelectorError("sélecteur vide")
    return groups


def _match_chain(n, chain):
    comb, comp = chain[-1]
    if not _match_compound(n, comp):
        return False
    if len(chain) == 1:
        return True
    rest = chain[:-1]
    p = n.parent
    if comb == ">":
        return p is not None and p.tag != "#root" and _match_chain(p, rest)
    while p is not None and p.tag != "#root":
        if _match_chain(p, rest):
            return True
        p = p.parent
    return False


def select(root, sel):
    groups = parse_selector(sel)
    return [n for n in root.iter() if n.tag != "#root" and any(_match_chain(n, g) for g in groups)]


# --------------------------------------------------------------------------
# Sélection visuelle d'une zone
# --------------------------------------------------------------------------
# La page est relue par Veille, nettoyée (sans ses scripts) et affichée dans
# un cadre isolé (sandbox) ; chaque élément porte son numéro dans l'arbre lu
# par Veille (data-vi). Un clic renvoie ce numéro : le sélecteur est calculé
# sur cet arbre-là, celui des vérifications, donc il retrouve la même zone.

DROP_TAGS = {"script", "noscript", "iframe", "frame", "frameset", "object", "embed", "applet", "base"}
SNAPSHOTS = {}              # jeton -> (date, url, racine, éléments numérotés)

PICKER_JS = r"""<style>.__vh{outline:3px solid #ff3d7f!important;outline-offset:1px;cursor:crosshair!important;background:rgba(255,61,127,.12)!important}</style>
<script>(function(){var cur=null;function el(t){while(t&&t.nodeType!==1)t=t.parentNode;while(t&&!t.hasAttribute('data-vi'))t=t.parentElement;return t}
document.addEventListener('mouseover',function(e){var t=el(e.target);if(cur)cur.classList.remove('__vh');cur=t;if(t)t.classList.add('__vh')},true);
['click','mousedown','mouseup','submit','auxclick'].forEach(function(k){document.addEventListener(k,function(e){e.preventDefault();e.stopPropagation();
if(k==='click'){var t=el(e.target);if(t)parent.postMessage({veille:+t.getAttribute('data-vi')},'*')}},true)});
document.addEventListener('keydown',function(e){if(!cur)return;var n=null;if(e.key==='ArrowUp'||e.key==='+')n=el(cur.parentElement);
if(e.key==='Enter'){e.preventDefault();parent.postMessage({veille:+cur.getAttribute('data-vi')},'*');return}
if(n){e.preventDefault();cur.classList.remove('__vh');cur=n;cur.classList.add('__vh');parent.postMessage({veilleHover:+n.getAttribute('data-vi')},'*')}})})();</script>"""


def _attr_ok(name, val):
    if name.startswith("on") or name in ("srcdoc", "formaction", "http-equiv", "integrity", "nonce"):
        return False
    if name in ("href", "src", "action", "xlink:href", "poster", "data") and \
            re.match(r"\s*(javascript|vbscript|data:text/html)", val, re.I):
        return False
    return True


def snapshot_html(root, url):
    """HTML nettoyé et numéroté (data-vi) ; liste des éléments par numéro."""
    out, nodes = [], []

    def walk(n):
        if n.tag is None:
            out.append(html.escape(n.text, quote=False))
            return
        if n.tag in DROP_TAGS:
            return
        if n.tag == "#root":
            for c in n.children:
                walk(c)
            return
        idx = len(nodes)
        nodes.append(n)
        attrs = "".join(' %s="%s"' % (k, html.escape(v)) for k, v in n.attrs.items()
                        if re.fullmatch(r"[a-zA-Z_:][\w:.-]*", k) and _attr_ok(k.lower(), v))
        out.append("<%s%s data-vi=\"%d\">" % (n.tag, attrs, idx))
        if n.tag == "head":
            out.append('<base href="%s">' % html.escape(url))
        for c in n.children:
            walk(c)
        if n.tag not in VOID:
            out.append("</%s>" % n.tag)
    walk(root)
    doc = "".join(out)
    if "<head" not in doc:
        doc = '<base href="%s">' % html.escape(url) + doc
    return doc + PICKER_JS, nodes


_DYNAMIC = re.compile(r"\d{3,}|[a-f0-9]{8,}|^(css|sc|jsx|svelte|ng|ember)-|__|--[a-z0-9]{5,}$", re.I)
_STATE = {"active", "hover", "focus", "selected", "open", "show", "visible", "hidden",
          "is-active", "is-selected", "current", "__vh"}


def _good_classes(n):
    return [c for c in n.classes() if re.fullmatch(r"-?[A-Za-z_][\w-]*", c)
            and not _DYNAMIC.search(c) and c not in _STATE][:3]


def _segment(n, with_nth):
    seg = n.tag
    nid = n.attrs.get("id", "")
    if nid and re.fullmatch(r"[A-Za-z][\w-]*", nid) and not _DYNAMIC.search(nid):
        return seg + "#" + nid, True
    seg += "".join("." + c for c in _good_classes(n)[:2])
    if with_nth:
        same = [c for c in n.parent.children if c.tag == n.tag]
        if len(same) > 1:
            seg += ":nth-of-type(%d)" % nth_of_type(n)
    return seg, False


def build_selector(root, target):
    """Sélecteur CSS le plus simple qui désigne cet élément (et lui seul)."""
    def unique(sel):
        try:
            found = select(root, sel)
        except SelectorError:
            return False
        return len(found) == 1 and found[0] is target

    seg, is_id = _segment(target, False)
    if is_id and unique(seg):
        return seg
    cls = _good_classes(target)
    for cand in ([seg] if cls else []) + ["%s.%s" % (target.tag, c) for c in cls]:
        if unique(cand):
            return cand
    # Chemin depuis l'ancêtre le plus proche ayant un id (ou depuis body)
    parts, n = [], target
    while n is not None and n.tag not in ("#root", "html"):
        seg, is_id = _segment(n, True)
        parts.insert(0, seg)
        if is_id and unique(" > ".join(parts)) or is_id and n is not target and unique(" ".join(parts)):
            break
        if n.tag == "body":
            break
        cand = " > ".join(parts)
        if len(parts) >= 2 and unique(cand):
            return cand
        n = n.parent
    cand = " > ".join(parts)
    if unique(cand):
        return cand
    # Dernier recours : chemin complet numéroté
    parts, n = [], target
    while n is not None and n.tag not in ("#root",):
        same = [c for c in n.parent.children if c.tag == n.tag] if n.parent else [n]
        parts.insert(0, n.tag + (":nth-of-type(%d)" % nth_of_type(n) if len(same) > 1 else ""))
        n = n.parent
    return " > ".join(parts)


def take_snapshot(user, w):
    doc = fetch_page(w)
    root = parse_html(doc)
    page, nodes = snapshot_html(root, w["url"])
    now = time.time()
    with LOCK:
        for k in [k for k, v in SNAPSHOTS.items() if now - v[0] > 900]:
            del SNAPSHOTS[k]
        while len(SNAPSHOTS) >= 20:
            del SNAPSHOTS[min(SNAPSHOTS, key=lambda k: SNAPSHOTS[k][0])]
        token = secrets.token_hex(8)
        SNAPSHOTS[token] = (now, user, root, nodes)
    return token, page


def pick(user, token, index, kind):
    with LOCK:
        snap = SNAPSHOTS.get(token)
    if not snap or snap[1] != user:
        raise FetchError("aperçu expiré : rouvrez la sélection")
    _, _, root, nodes = snap
    if not 0 <= index < len(nodes):
        raise FetchError("élément inconnu")
    n = nodes[index]
    sel = build_selector(root, n)
    text = node_text(n)
    out = {"selector": sel, "text": text[:2000], "tag": n.tag}
    if kind == "prix":
        out["price"] = parse_price(n.attrs.get("content") or text)
        promo = find_promo(root, out["price"], n) if out["price"] is not None else None
        if promo:
            out["original"], out["discount"] = promo
    elif kind == "stock":
        out["stock"] = stock_from_text(text)
    return out


# --------------------------------------------------------------------------
# Stock
# --------------------------------------------------------------------------

_OUT = re.compile(r"rupture|indisponible|non disponible|plus disponible|épuisé|epuise|"
                  r"out of stock|sold out|unavailable|currently unavailable|"
                  r"victime de son succès|stock épuisé|pas en stock|plus en stock|"
                  r"me prévenir|m'avertir|notify me|bientôt (?:de retour|disponible)|back soon", re.I)
_IN = re.compile(r"en stock|in stock|disponible|available|ajouter au panier|add to (?:cart|basket|bag)|"
                 r"acheter maintenant|buy now|commander|livraison (?:gratuite|offerte|à partir)|expédié", re.I)
_SCHEMA = {"instock": True, "limitedavailability": True, "onlineonly": True, "instoreonly": True,
           "presale": True, "preorder": True, "backorder": False, "outofstock": False,
           "soldout": False, "discontinued": False}


def stock_from_text(text):
    """True (disponible), False (rupture) ou None (on ne sait pas)."""
    t = text or ""
    if _OUT.search(t):
        return False
    if _IN.search(t):
        return True
    return None


def _jsonld_availability(obj):
    if isinstance(obj, list):
        for x in obj:
            yield from _jsonld_availability(x)
    elif isinstance(obj, dict):
        if isinstance(obj.get("availability"), str):
            yield obj["availability"]
        for k in ("offers", "@graph", "mainEntity", "itemOffered"):
            if k in obj:
                yield from _jsonld_availability(obj[k])


def find_stock(root):
    """État du stock d'après les données structurées, sinon le texte de la page."""
    for n in root.iter():
        if n.tag == "script" and "ld+json" in n.attrs.get("type", ""):
            try:
                data = json.loads("".join(c.text for c in n.children if c.tag is None))
            except ValueError:
                continue
            for a in _jsonld_availability(data):
                key = a.rstrip("/").rsplit("/", 1)[-1].lower()
                if key in _SCHEMA:
                    return _SCHEMA[key], "données produit (JSON-LD)"
    for n in root.iter():
        if n.attrs.get("itemprop") == "availability":
            v = (n.attrs.get("href") or n.attrs.get("content") or "").rstrip("/").rsplit("/", 1)[-1].lower()
            if v in _SCHEMA:
                return _SCHEMA[v], "attribut itemprop=availability"
    st = stock_from_text(node_text(root))
    if st is not None:
        return st, "texte de la page (mots-clés)"
    return None, None


def fmt_stock(v):
    return {True: "disponible", False: "en rupture", None: "?"}[v]


# --------------------------------------------------------------------------
# Téléchargement
# --------------------------------------------------------------------------

class FetchError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


def check_url(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise FetchError("adresse invalide (http:// ou https:// attendu)")
    if ALLOW_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror:
        raise FetchError("nom de domaine introuvable : %s" % p.hostname)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise FetchError("adresse interne refusée (%s) : seules les pages publiques sont surveillées" % ip)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirect)


def fetch_direct(url):
    check_url(url)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7"})
    try:
        with _OPENER.open(req, timeout=30) as r:
            body = r.read(MAX_BYTES + 1)
            charset = r.headers.get_content_charset()
    except urllib.error.HTTPError as e:
        raise FetchError("le site répond %d %s" % (e.code, e.reason), e.code)
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, FetchError):
            raise reason
        raise FetchError("site injoignable : %s" % reason)
    except (TimeoutError, socket.timeout):
        raise FetchError("le site ne répond pas (30 s)")
    if len(body) > MAX_BYTES:
        raise FetchError("page trop grosse (plus de 5 Mo)")
    if not charset:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
        charset = m.group(1).decode() if m else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def fetch_browser(url):
    if not FLARESOLVERR:
        raise FetchError("rendu navigateur indisponible (FlareSolverr non configuré)")
    check_url(url)
    payload = json.dumps({"cmd": "request.get", "url": url, "maxTimeout": 60000}).encode()
    req = urllib.request.Request(FLARESOLVERR, data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("message", "")
        except ValueError:
            msg = ""
        raise FetchError("le navigateur n'a pas pu charger la page : %s" % (msg or e.code))
    except (urllib.error.URLError, TimeoutError, socket.timeout, ValueError) as e:
        raise FetchError("navigateur (FlareSolverr) injoignable : %s" % getattr(e, "reason", e))
    if data.get("status") != "ok":
        raise FetchError("le navigateur n'a pas pu charger la page : %s" % data.get("message", "?"))
    sol = data.get("solution") or {}
    status = sol.get("status") or 200
    if status >= 400:
        raise FetchError("le site répond %s" % status)
    return sol.get("response") or ""


# Codes des sites qui bloquent les robots (anti-bot, trop de requêtes) : un
# vrai navigateur passe souvent là où une simple requête est refusée
BLOCKED = (403, 429, 503)


# Pages de vérification anti-robot servies à la place du contenu (code 200
# parfois) : jamais surveillées, sinon chaque vérification « changerait »
_CHALLENGES = (
    ("Vercel", re.compile(r"Vercel Security Checkpoint", re.I)),
    ("Cloudflare", re.compile(r"<title>\s*(Just a moment|Attention Required|Un instant)", re.I)),
    ("DataDome", re.compile(r"captcha-delivery\.com|geo\.captcha-delivery", re.I)),
    ("anti-robot", re.compile(r"We're verifying your browser|Checking your browser before accessing|"
                              r"Please enable JS and disable any ad blocker", re.I)),
)


def challenge_of(doc):
    head = doc[:200000]
    for name, rx in _CHALLENGES:
        if rx.search(head):
            return name
    return None


def _blocked(name):
    return FetchError("le site bloque les robots (protection %s) : Veille ne peut pas le lire. "
                      "Cherchez un autre site qui affiche la même info (comparateur, flux RSS)" % name, 403)


def fetch_page(w):
    """Page de la surveillance : navigateur si demandé, sinon requête simple,
    puis navigateur en secours si le site bloque les robots."""
    if w.get("js"):
        doc = fetch_browser(w["url"])
    else:
        try:
            doc = fetch_direct(w["url"])
        except FetchError as e:
            if e.code not in BLOCKED or not FLARESOLVERR:
                raise
            try:
                doc = fetch_browser(w["url"])
            except FetchError as e2:
                raise FetchError("%s ; navigateur : %s" % (e, e2), e.code)
        else:
            if challenge_of(doc) and FLARESOLVERR:
                doc = fetch_browser(w["url"])
    name = challenge_of(doc)
    if name:
        raise _blocked(name)
    return doc


# --------------------------------------------------------------------------
# Prix et promotions
# --------------------------------------------------------------------------

_PRICE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[   .,’']\d{3})+|\d+)(?:[.,](\d{1,2}))?(?![\d])")


def parse_price(text):
    """« 1 299,99 € », « $1,299.99 », « 12€99 », « 12.5 » → float (premier nombre)."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    t = str(text).replace(" ", " ").replace(" ", " ").strip()
    m = re.search(r"(\d+)\s*[€$£]\s*(\d{2})(?!\d)", t)          # 12€99
    if m:
        return float("%s.%s" % (m.group(1), m.group(2)))
    m = _PRICE.search(t)
    if not m:
        return None
    whole = re.sub(r"[   .,’']", "", m.group(1))
    dec = m.group(2)
    # « 1.299 » / « 1,299 » sans décimales : séparateur de milliers
    return float(whole + ("." + dec if dec else ""))


_LIST_PRICE = re.compile(r"strikethrough|listprice|msrp|srp|regular|original|was", re.I)


def _is_list_spec(obj):
    return isinstance(obj, dict) and bool(_LIST_PRICE.search(str(obj.get("priceType", ""))))


def _jsonld(root):
    for n in root.iter():
        if n.tag == "script" and "ld+json" in n.attrs.get("type", ""):
            try:
                yield json.loads("".join(c.text for c in n.children if c.tag is None))
            except ValueError:
                continue


def _jsonld_prices(obj, list_price=False):
    """Prix de vente (list_price=False) ou prix barrés / de référence (True)."""
    if isinstance(obj, list):
        for x in obj:
            yield from _jsonld_prices(x, list_price)
    elif isinstance(obj, dict):
        if _is_list_spec(obj) == list_price:
            for k in ("price", "lowPrice"):
                if obj.get(k) not in (None, ""):
                    yield obj[k]
        for k in ("offers", "@graph", "mainEntity", "itemOffered", "priceSpecification"):
            if k in obj:
                yield from _jsonld_prices(obj[k], list_price)


def find_price(root):
    """Prix d'un produit d'après les données structurées de la page."""
    for data in _jsonld(root):
        for p in _jsonld_prices(data):
            v = parse_price(p)
            if v is not None:
                return v, "données produit (JSON-LD)"
    for n in root.iter():
        if n.tag == "meta" and (n.attrs.get("property") in ("product:price:amount", "og:price:amount")
                                or n.attrs.get("itemprop") == "price"):
            v = parse_price(n.attrs.get("content"))
            if v is not None:
                return v, "balise meta %s" % (n.attrs.get("property") or "itemprop=price")
    for n in root.iter():
        if n.attrs.get("itemprop") == "price":
            v = parse_price(n.attrs.get("content") or node_text(n))
            if v is not None:
                return v, "attribut itemprop=price"
    return None, None


# Ancien prix affiché barré, ou badge de réduction
_OLD_CLASS = re.compile(r"strike|barr[eé]|crossed|line-?through|"
                        r"(?:^|[-_\s])(?:old|was|regular|list|original|before|initial|ancien|reference|compare)"
                        r"[-_]?(?:price|prix|amount)|(?:price|prix)[-_]?(?:old|was|before|regular|list|initial|"
                        r"original|barr|strike|ref)|price--(?:old|strike|was)|compare-at", re.I)
_BADGE_CLASS = re.compile(r"discount|promo|reduc|r[ée]duction|sale|saving|remise|badge|percent|soldes|deal", re.I)
_PCT = re.compile(r"[-−–]\s?(\d{1,2})(?:[.,]\d)?\s?%")


def _scope(root, near):
    """Sous-arbre où chercher l'ancien prix : autour de la zone choisie (4
    niveaux au-dessus), sinon toute la page."""
    if near is None:
        return root
    n = near
    for _ in range(4):
        if n.parent is None or n.parent.tag in ("#root", "html", "body"):
            break
        n = n.parent
    return n


def find_promo(root, price, near=None):
    """(ancien prix, % de réduction) si la page affiche une promotion, sinon None."""
    if not price or price <= 0:
        return None
    ok = lambda v: v is not None and price * 1.01 < v <= price * 10
    for data in _jsonld(root):
        olds = [parse_price(p) for p in _jsonld_prices(data, list_price=True)]
        olds = [v for v in olds if ok(v)]
        if olds:
            old = min(olds)
            return old, round((old - price) / old * 100)
    scope = _scope(root, near)
    for n in scope.iter():
        if n is near:
            continue
        marker = n.tag in ("del", "s", "strike") or _OLD_CLASS.search(
            n.attrs.get("class", "") + " " + n.attrs.get("id", "")) or \
            "line-through" in n.attrs.get("style", "")
        if marker:
            v = parse_price(n.attrs.get("content") or node_text(n))
            if ok(v):
                return v, round((v - price) / v * 100)
    for n in scope.iter():
        if _BADGE_CLASS.search(n.attrs.get("class", "") + " " + n.attrs.get("id", "")):
            m = _PCT.search(node_text(n))
            if m and 1 <= int(m.group(1)) <= 95:
                pct = int(m.group(1))
                return round(price / (1 - pct / 100), 2), pct
    return None


def fmt_price(v):
    if v is None:
        return "?"
    s = ("%.2f" % v).replace(".", ",")
    return (s[:-3] if s.endswith(",00") else s) + " €"


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def extract(w):
    """Télécharge et extrait. Retour {text, price, original, discount, stock, how}."""
    doc = fetch_page(w)
    root = parse_html(doc)
    sel = (w.get("selector") or "").strip()
    nodes = None
    if sel:
        try:
            nodes = select(root, sel)
        except SelectorError as e:
            raise FetchError(str(e))
        if not nodes:
            raise FetchError("la zone choisie n'est plus sur la page (« %s ») : rechoisissez-la" % sel)
    res = {"text": "", "price": None, "original": None, "discount": None, "stock": None}
    kind = w.get("kind")
    if kind == "stock":
        if nodes:
            text = "\n".join(node_text(n) for n in nodes)
            st = stock_from_text(text)
            if st is None:
                raise FetchError("état du stock non reconnu dans la zone : « %s »" % text[:80])
            return dict(res, text=text, stock=st, how="zone choisie")
        st, how = find_stock(root)
        if st is None:
            raise FetchError("état du stock introuvable automatiquement : choisissez la zone sur la page")
        return dict(res, stock=st, how=how)
    if kind == "prix":
        near = None
        if nodes:
            v = None
            for n in nodes:
                v = parse_price(n.attrs.get("content") or node_text(n))
                if v is not None:
                    near = n
                    break
            if v is None:
                raise FetchError("aucun prix dans la zone choisie : « %s »" % node_text(nodes[0])[:80])
            how = "zone choisie"
        else:
            v, how = find_price(root)
            if v is None:
                raise FetchError("prix introuvable automatiquement : choisissez la zone du prix sur la page")
        promo = find_promo(root, v, near)
        if promo:
            res["original"], res["discount"] = promo
        return dict(res, price=v, how=how)
    text = "\n".join(node_text(n) for n in nodes) if nodes else node_text(root)
    if not text.strip():
        raise FetchError("zone vide (contenu affiché par JavaScript ? cochez « navigateur »)")
    return dict(res, text=text, how="zone choisie" if sel else "page entière")


def summarize_diff(old, new, limit=6):
    added, removed = [], []
    for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if l.startswith("+++") or l.startswith("---") or l.startswith("@@"):
            continue
        (added if l.startswith("+") else removed).append(l[1:])
    out = ["+ " + l for l in added[:limit]]
    out += ["− " + l for l in removed[:max(0, limit - len(out))]]
    more = len(added) + len(removed) - len(out)
    if more > 0:
        out.append("(… %d ligne(s) de plus)" % more)
    return "\n".join(out) or "(changement d'espaces ou de mise en forme)"


# --------------------------------------------------------------------------
# Notifications ntfy
# --------------------------------------------------------------------------

def notify(user, title, message, click=None, tags=None, priority=3):
    with LOCK:
        s = dict(get_db(user)["settings"])
    server = (s.get("ntfy_server") or "").rstrip("/")
    topic = (s.get("ntfy_topic") or "").strip()
    if not server or not topic:
        return False, "ntfy non configuré"
    body = {"topic": topic, "title": title[:250], "message": message[:3500], "priority": priority}
    if click:
        body["click"] = click
    if tags:
        body["tags"] = tags
    headers = {"Content-Type": "application/json"}
    if s.get("ntfy_token"):
        headers["Authorization"] = "Bearer " + s["ntfy_token"]
    req = urllib.request.Request(server, data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True, ""
    except urllib.error.HTTPError as e:
        return False, "ntfy répond %d %s" % (e.code, e.reason)
    except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
        return False, "ntfy injoignable : %s" % getattr(e, "reason", e)


# --------------------------------------------------------------------------
# Vérification
# --------------------------------------------------------------------------

def add_history(w, entry):
    entry["t"] = int(time.time())
    w.setdefault("history", []).insert(0, entry)
    del w["history"][HISTORY_MAX:]


def check_watch(user, wid):
    key = (user, wid)
    with LOCK:
        w = find_watch(user, wid)
        if not w or key in BUSY:
            return
        BUSY.add(key)
        spec = dict(w)
    try:
        try:
            res, err = extract(spec), None
        except FetchError as e:
            res, err = None, str(e)
        except Exception as e:      # imprévu : noté, la boucle continue
            res, err = None, "erreur inattendue : %s" % e
            log("%s %s : %r" % (user, spec["url"], e))
        alert = None
        with LOCK:
            w = find_watch(user, wid)
            if not w:
                return
            now = int(time.time())
            w["last_check"] = now
            if err:
                w["fails"] = w.get("fails", 0) + 1
                w["last_error"] = err
                if w["fails"] == FAILS_BEFORE_ALERT:
                    add_history(w, {"type": "erreur", "summary": err})
                    alert = ("⚠️ Veille en échec : %s" % w["name"],
                             "%d vérifications de suite ont échoué.\n%s" % (w["fails"], err),
                             w["url"], ["warning"], 3)
            else:
                if w.get("fails", 0) >= FAILS_BEFORE_ALERT:
                    add_history(w, {"type": "info", "summary": "Fonctionne de nouveau"})
                w["fails"] = 0
                w["last_error"] = ""
                w["last_ok"] = now
                w["how"] = res["how"]
                if w.get("kind") == "prix":
                    alert = _price_step(w, res)
                elif w.get("kind") == "stock":
                    alert = _stock_step(w, res["stock"])
                else:
                    alert = _zone_step(user, w, res["text"])
            save_user(user)
        if alert:
            ok, why = notify(user, *alert)
            if not ok:
                log("%s : notification non envoyée (%s)" % (user, why))
    finally:
        with LOCK:
            BUSY.discard(key)


def _zone_step(user, w, text):
    h = hashlib.sha256(text.encode()).hexdigest()
    old = read_snap(user, w["id"])
    if w.get("hash") == h and old is not None:
        return None
    write_snap(user, w["id"], text)
    w["hash"] = h
    w["excerpt"] = text[:300]
    if old is None:
        add_history(w, {"type": "départ", "summary": "Première lecture :\n" + text[:300]})
        return None
    summary = summarize_diff(old, text)
    add_history(w, {"type": "changement", "summary": summary})
    return ("🔔 %s a changé" % w["name"], summary, w["url"], ["bell"], 4)


def _pct(a, b):
    """Baisse de a vers b, en % de a."""
    return round((a - b) / a * 100) if a else 0


def _price_step(w, res):
    price, orig, disc = res["price"], res["original"], res["discount"]
    old, old_disc, low = w.get("price"), w.get("discount"), w.get("lowest")
    w.update(price=price, original=orig, discount=disc)
    w["lowest"] = price if low is None else min(low, price)
    thr = w.get("threshold")
    mind = w.get("min_discount") or 0
    promo_txt = " (au lieu de %s, -%d %%)" % (fmt_price(orig), disc) if disc else ""

    if old is None:                 # première lecture : référence
        add_history(w, {"type": "départ", "price": price,
                        "summary": "Prix relevé : %s%s" % (fmt_price(price), promo_txt)})
        reasons = []
        if disc and w.get("notify_promo", True) and disc >= mind:
            reasons.append(("promo", "🏷️", "En promo : %s%s" % (fmt_price(price), promo_txt)))
        if thr is not None and price <= thr:
            reasons.append(("seuil", "💶", "Sous votre seuil de %s : %s" % (fmt_price(thr), fmt_price(price))))
    else:
        reasons = []
        if abs(price - old) >= 0.005:
            down = price < old
            add_history(w, {"type": "baisse" if down else "hausse", "price": price,
                            "summary": "%s → %s%s" % (fmt_price(old), fmt_price(price), promo_txt)})
        if disc and not old_disc:
            add_history(w, {"type": "promo", "price": price,
                            "summary": "Promo : %s%s" % (fmt_price(price), promo_txt)})
        elif old_disc and not disc:
            add_history(w, {"type": "info", "summary": "Fin de la promo (%s)" % fmt_price(price)})
        # Promo affichée par la boutique : nouvelle, ou plus forte
        if disc and w.get("notify_promo", True) and disc >= mind and \
                (not old_disc or disc > old_disc or price < old - 0.005):
            reasons.append(("promo", "🏷️", "En promo : %s%s" % (fmt_price(price), promo_txt)))
        # Toute baisse depuis la dernière vérification
        if price < old - 0.005 and w.get("notify_drop", True) and _pct(old, price) >= mind:
            reasons.append(("baisse", "📉", "Baisse : %s → %s (-%s, -%d %%)"
                            % (fmt_price(old), fmt_price(price), fmt_price(old - price), _pct(old, price))))
        # Plus bas depuis le début de la surveillance
        if low is not None and price < low - 0.005 and w.get("notify_low", False):
            reasons.append(("plus bas", "🏆", "Plus bas jamais vu : %s (précédent : %s)"
                            % (fmt_price(price), fmt_price(low))))
        if thr is not None and price <= thr and w.get("notified_price") != price:
            reasons.append(("seuil", "💶", "Sous votre seuil de %s : %s" % (fmt_price(thr), fmt_price(price))))
    # Seuil : filtre de toutes les alertes de prix
    if thr is not None and price > thr:
        reasons = []
    if not reasons:
        return None
    w["notified_price"] = price
    icon = reasons[0][1]
    title = "%s %s : %s%s" % (icon, w["name"], fmt_price(price), " (-%d %%)" % disc if disc else "")
    return (title, "\n".join(r[2] for r in reasons), w["url"], ["moneybag"], 4)


def _stock_step(w, st):
    old = w.get("stock", "?")
    w["stock"] = st
    if old == "?":
        add_history(w, {"type": "départ", "summary": "Stock : %s" % fmt_stock(st)})
        return None
    if old == st:
        return None
    add_history(w, {"type": "dispo" if st else "rupture",
                    "summary": "%s → %s" % (fmt_stock(old), fmt_stock(st))})
    if st:
        return ("✅ %s est disponible !" % w["name"], "Le produit est de nouveau en stock.",
                w["url"], ["white_check_mark"], 5)
    if w.get("stock_back_only", True):
        return None
    return ("❌ %s : rupture de stock" % w["name"], "Le produit n'est plus disponible.",
            w["url"], ["x"], 3)


def scheduler():
    """Vérifie les surveillances arrivées à échéance, une à la fois."""
    while True:
        due = None
        with LOCK:
            now = time.time()
            todo = [(w.get("last_check", 0), u, w) for u, db in STORE.items() for w in db["watches"]]
            for last, u, w in sorted(todo, key=lambda x: x[0]):
                if not w.get("enabled", True) or (u, w["id"]) in BUSY:
                    continue
                interval = max(MIN_INTERVAL, int(w.get("interval", 60))) * 60
                if w.get("fails", 0) >= FAILS_BEFORE_ALERT:      # en échec : espacé
                    interval = min(interval * 2, 24 * 3600)
                if now - last >= interval:
                    due = (u, w["id"])
                    break
        if due:
            check_watch(*due)
            continue
        WAKE.wait(30)
        WAKE.clear()


# --------------------------------------------------------------------------
# Validation des saisies
# --------------------------------------------------------------------------

def _num(v, what, lo=None, hi=None):
    if v in ("", None):
        return None
    x = parse_price(v)
    if x is None or (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ValueError("%s invalide" % what)
    return x


def clean_watch(d, w=None):
    w = w if w is not None else {}
    g = lambda k, default=None: d.get(k, w.get(k, default))
    url = str(g("url", "")).strip()
    if not re.match(r"^https?://\S+$", url) or len(url) > 2000:
        raise ValueError("Adresse invalide : elle doit commencer par http:// ou https://")
    kind = g("kind", "page")
    if kind not in ("page", "prix", "stock"):
        raise ValueError("Mode inconnu")
    sel = str(g("selector", "") or "").strip()[:500]
    if sel:
        try:
            parse_selector(sel)
        except SelectorError as e:
            raise ValueError(str(e))
    try:
        interval = int(g("interval", 60))
    except (TypeError, ValueError):
        raise ValueError("Fréquence invalide")
    if interval < MIN_INTERVAL:
        raise ValueError("Fréquence minimale : %d minutes" % MIN_INTERVAL)
    md = _num(g("min_discount"), "Réduction minimale", 1, 95)
    name = str(g("name") or "").strip()[:120] or urllib.parse.urlsplit(url).hostname or url
    changed = (url != w.get("url") or kind != w.get("kind") or sel != w.get("selector", "")
               or bool(g("js", False)) != bool(w.get("js")))
    w.update(url=url, kind=kind, selector=sel, interval=interval, name=name,
             threshold=_num(g("threshold"), "Seuil de prix", 0),
             min_discount=int(md) if md else None,
             js=bool(g("js", False)), enabled=bool(g("enabled", True)),
             notify_promo=bool(g("notify_promo", True)), notify_drop=bool(g("notify_drop", True)),
             notify_low=bool(g("notify_low", False)), stock_back_only=bool(g("stock_back_only", True)))
    return w, changed


def reset_target(user, w):
    """Cible changée : nouvelle référence à la prochaine lecture."""
    for k in ("hash", "excerpt", "price", "original", "discount", "lowest", "notified_price",
              "how", "last_error", "stock"):
        w.pop(k, None)
    w["fails"] = 0
    w["last_check"] = 0
    try:
        os.remove(snap_path(user, w["id"]))
    except OSError:
        pass


PUBLIC = ("id", "name", "url", "kind", "selector", "js", "interval", "threshold", "min_discount",
          "notify_promo", "notify_drop", "notify_low", "stock_back_only", "enabled", "last_check",
          "last_ok", "last_error", "fails", "price", "original", "discount", "lowest", "excerpt", "how")


def public_watch(user, w):
    out = {k: w.get(k) for k in PUBLIC}
    out["stock"] = w.get("stock", "?")
    out["checking"] = (user, w["id"]) in BUSY
    out["changes"] = sum(1 for h in w.get("history", [])
                         if h["type"] in ("changement", "baisse", "promo", "dispo", "rupture"))
    return out


# --------------------------------------------------------------------------
# Serveur web
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Veille"
    sys_version = ""
    user = None

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        # La page affichée dans le cadre de sélection (srcdoc) hérite de cette
        # politique : ses images et styles externes doivent rester permis ;
        # ses propres scripts sont retirés par Veille.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline' https: http:; "
                         "img-src https: http: data:; font-src https: http: data:; media-src https: http:; "
                         "connect-src 'self'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def identify(self):
        """Utilisateur Authelia ; None (réponse envoyée) si la requête n'est pas
        passée par Traefik + Authelia."""
        if PROXY_SECRET and not hmac.compare_digest(self.headers.get("X-Veille-Proxy", ""), PROXY_SECRET):
            self.send(403, {"error": "accès direct refusé : passez par https://veille.<domaine>"})
            return None
        u = (self.headers.get("Remote-User") or "").strip().lower()
        if not USER_RE.fullmatch(u):
            self.send(401, {"error": "utilisateur inconnu (connexion Authelia requise)"})
            return None
        get_db(u)
        return u

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 100000:
            raise ValueError("requête trop grosse")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ValueError("JSON invalide")

    def mutating(self):
        # Anti-CSRF : en-tête qu'un formulaire d'un autre site ne peut pas poser
        if self.headers.get("X-Veille") != "1":
            self.send(403, {"error": "requête refusée"})
            return False
        return True

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.send(200, {"ok": True})
        u = self.identify()
        if not u:
            return
        if path in ("/", "/index.html"):
            return self.send(200, PAGE.replace("__USER__", html.escape(u)).encode(), "text/html; charset=utf-8")
        if path == "/api/watches":
            with LOCK:
                return self.send(200, [public_watch(u, w) for w in STORE[u]["watches"]])
        m = re.fullmatch(r"/api/watches/([a-z0-9]+)/history", path)
        if m:
            with LOCK:
                w = find_watch(u, m.group(1))
                return self.send(200, w.get("history", [])) if w else self.send(404, {"error": "introuvable"})
        if path == "/api/settings":
            with LOCK:
                s = dict(STORE[u]["settings"])
            s["ntfy_token"] = "••••" if s.get("ntfy_token") else ""
            s["browser"] = bool(FLARESOLVERR)
            return self.send(200, s)
        self.send(404, {"error": "introuvable"})

    def do_POST(self):
        u = self.identify()
        if not u or not self.mutating():
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            d = self.body()
            if path == "/api/preview":
                w, _ = clean_watch(d, {})
                try:
                    res = extract(w)
                except FetchError as e:
                    return self.send(200, {"ok": False, "error": str(e)})
                return self.send(200, {"ok": True, "how": res["how"], "price": res["price"],
                                       "original": res["original"], "discount": res["discount"],
                                       "stock": res["stock"], "text": res["text"][:4000],
                                       "lines": len(res["text"].splitlines())})
            if path == "/api/snapshot":
                w, _ = clean_watch(dict(d, selector=""), {})
                try:
                    token, page = take_snapshot(u, w)
                except FetchError as e:
                    return self.send(200, {"ok": False, "error": str(e)})
                return self.send(200, {"ok": True, "token": token, "html": page})
            if path == "/api/pick":
                try:
                    return self.send(200, dict(ok=True, **pick(u, str(d.get("token", "")),
                                                               int(d.get("index", -1)), d.get("kind", "page"))))
                except FetchError as e:
                    return self.send(200, {"ok": False, "error": str(e)})
            if path == "/api/watches":
                w, _ = clean_watch(d, {})
                w.update(id=secrets.token_hex(6), created=int(time.time()), last_check=0, fails=0, history=[])
                with LOCK:
                    if len(STORE[u]["watches"]) >= MAX_WATCHES:
                        raise ValueError("Limite de %d surveillances atteinte" % MAX_WATCHES)
                    STORE[u]["watches"].append(w)
                    save_user(u)
                    out = public_watch(u, w)
                WAKE.set()
                return self.send(201, out)
            m = re.fullmatch(r"/api/watches/([a-z0-9]+)/check", path)
            if m:
                with LOCK:
                    if not find_watch(u, m.group(1)):
                        return self.send(404, {"error": "introuvable"})
                threading.Thread(target=check_watch, args=(u, m.group(1)), daemon=True).start()
                time.sleep(0.2)
                return self.send(202, {"ok": True})
            if path == "/api/settings/test":
                ok, why = notify(u, "✅ Veille : test", "Les alertes de la Veille arrivent bien ici.",
                                 tags=["white_check_mark"])
                return self.send(200, {"ok": ok, "error": why})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "introuvable"})

    def do_PUT(self):
        u = self.identify()
        if not u or not self.mutating():
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            d = self.body()
            m = re.fullmatch(r"/api/watches/([a-z0-9]+)", path)
            if m:
                with LOCK:
                    w = find_watch(u, m.group(1))
                    if not w:
                        return self.send(404, {"error": "introuvable"})
                    trial = json.loads(json.dumps(w))
                    _, changed = clean_watch(d, trial)
                    w.update(trial)
                    if changed:
                        reset_target(u, w)
                        add_history(w, {"type": "info", "summary": "Réglages modifiés : nouvelle référence"})
                    save_user(u)
                    out = public_watch(u, w)
                WAKE.set()
                return self.send(200, out)
            if path == "/api/settings":
                server = str(d.get("ntfy_server", "")).strip().rstrip("/") or "https://ntfy.sh"
                topic = str(d.get("ntfy_topic", "")).strip()
                if not re.match(r"^https?://\S+$", server):
                    raise ValueError("Serveur ntfy invalide")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
                    raise ValueError("Sujet ntfy invalide (lettres, chiffres, - et _ ; 64 au plus)")
                with LOCK:
                    s = STORE[u]["settings"]
                    s["ntfy_server"], s["ntfy_topic"] = server, topic
                    tok = d.get("ntfy_token")
                    if tok is not None and tok != "••••":
                        s["ntfy_token"] = str(tok).strip()
                    save_user(u)
                return self.send(200, {"ok": True})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "introuvable"})

    def do_DELETE(self):
        u = self.identify()
        if not u or not self.mutating():
            return
        m = re.fullmatch(r"/api/watches/([a-z0-9]+)", urllib.parse.urlsplit(self.path).path)
        if not m:
            return self.send(404, {"error": "introuvable"})
        with LOCK:
            w = find_watch(u, m.group(1))
            if not w:
                return self.send(404, {"error": "introuvable"})
            STORE[u]["watches"].remove(w)
            save_user(u)
        try:
            os.remove(snap_path(u, m.group(1)))
        except OSError:
            pass
        self.send(200, {"ok": True})


PAGE = r"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Veille</title>
<style>
:root{--bg:#0f1115;--card:#181b22;--line:#2a2f3a;--txt:#e6e8ee;--mut:#9aa3b2;--acc:#4f8cff;--ok:#3fb950;--warn:#d29922;--err:#f85149;--promo:#ff7b3d}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--txt)}
header{display:flex;align-items:center;gap:10px;padding:12px 18px;border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:18px;margin:0}header .sp{flex:1}
main{max-width:980px;margin:0 auto;padding:16px}
button{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font:inherit;cursor:pointer}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}button.dan{color:var(--err)}button:disabled{opacity:.5;cursor:default}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:12px}
.w{display:grid;grid-template-columns:1fr auto;gap:6px 14px}
.w .t{font-weight:600}.w a{color:var(--mut);font-size:13px;word-break:break-all}
.val{font-size:22px;font-weight:700;text-align:right;white-space:nowrap}.val small{display:block;font-size:12px;font-weight:400;color:var(--mut)}
.st{font-size:13px;color:var(--mut)}.st.err{color:var(--err)}.st.ok{color:var(--ok)}
.acts{display:flex;gap:6px;flex-wrap:wrap;grid-column:1/-1}
.ex{grid-column:1/-1;white-space:pre-wrap;font-size:13px;color:var(--mut);max-height:4.5em;overflow:hidden}
.empty{text-align:center;color:var(--mut);padding:40px}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:9px;border:1px solid var(--line);color:var(--mut);margin-left:6px;font-weight:400}
.tag.promo{border-color:var(--promo);color:var(--promo)}
s.old{color:var(--mut);font-weight:400;font-size:14px;margin-right:6px}
dialog{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:14px;width:min(660px,95vw);padding:0}
dialog.big{width:96vw;height:92vh;max-width:none;max-height:none}
dialog::backdrop{background:#0009}
dialog form{padding:18px}dialog h2{margin:0 0 12px;font-size:17px}
label{display:block;margin:10px 0 4px;font-size:13px;color:var(--mut)}
input[type=text],input[type=url],select{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--txt);font:inherit}
.row{display:flex;gap:12px;flex-wrap:wrap}.row>*{flex:1;min-width:180px}
.chk{display:flex;align-items:center;gap:8px;margin-top:8px;color:var(--txt);font-size:14px}
.help{font-size:12px;color:var(--mut);margin-top:3px}
.modes{display:flex;gap:8px;margin:4px 0}.modes label{flex:1;margin:0;border:1px solid var(--line);border-radius:10px;padding:10px;cursor:pointer;color:var(--txt);font-size:14px}
.modes input{display:none}.modes label:has(input:checked){border-color:var(--acc);background:#4f8cff1a}.modes small{display:block;color:var(--mut);font-size:12px}
.zone{display:flex;gap:8px;align-items:center}.zone input{flex:1}
.box{margin-top:10px;border:1px solid var(--line);border-radius:10px;padding:4px 12px 10px}
.foot{display:flex;gap:8px;justify-content:flex-end;margin-top:16px;flex-wrap:wrap}
.prev{margin-top:12px;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;font-size:13px;white-space:pre-wrap;max-height:220px;overflow:auto;display:none}
.prev.err{color:var(--err)}
.hist{list-style:none;padding:0;margin:0;max-height:60vh;overflow:auto}.hist li{border-bottom:1px solid var(--line);padding:8px 0;font-size:13px}
.hist .d{color:var(--mut)}.hist pre{white-space:pre-wrap;margin:4px 0 0;font:inherit}
#pickWrap{display:flex;flex-direction:column;height:100%}#pickBar{padding:10px 14px;display:flex;gap:10px;align-items:center;border-bottom:1px solid var(--line);flex-wrap:wrap}
#pickBar .info{flex:1;font-size:13px;color:var(--mut);min-width:200px}#pickFrame{flex:1;border:0;background:#fff;width:100%}
#pickSel{font-size:13px;max-height:80px;overflow:auto;white-space:pre-wrap}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:var(--card);border:1px solid var(--line);padding:9px 16px;border-radius:10px;display:none;z-index:10}
</style></head><body>
<header><h1>🔔 Veille</h1><span class="st">👤 __USER__</span><span class="sp"></span>
<button onclick="openSettings()">⚙️ Alertes</button><button class="pri" onclick="openEdit()">＋ Nouvelle surveillance</button></header>
<main><div id="list"></div></main>

<dialog id="dlg"><form method="dialog" onsubmit="return false">
<h2 id="dlgTitle">Nouvelle surveillance</h2>
<label>Adresse de la page</label><input id="f_url" type="url" placeholder="https://…">
<label>Je surveille</label>
<div class="modes">
<label><input type="radio" name="kind" value="page" onchange="kindUi()" checked>🔔 Une zone<small>alerte à chaque changement</small></label>
<label><input type="radio" name="kind" value="prix" onchange="kindUi()">💶 Le prix<small>promos, baisses, seuil</small></label>
<label><input type="radio" name="kind" value="stock" onchange="kindUi()">📦 Le stock<small>retour en stock</small></label></div>
<label id="zoneLbl">Zone de la page</label>
<div class="zone"><input id="f_sel" type="text" placeholder="toute la page"><button type="button" onclick="openPicker()">🎯 Choisir sur la page</button></div>
<div class="help" id="zoneHelp"></div>
<div class="box" id="priceBox"><label>Me prévenir quand…</label>
<label class="chk"><input id="f_promo" type="checkbox" checked> 🏷️ la boutique affiche une promo (prix barré, « -X % »)</label>
<label class="chk"><input id="f_drop" type="checkbox" checked> 📉 le prix baisse</label>
<label class="chk"><input id="f_low" type="checkbox"> 🏆 le prix atteint son plus bas</label>
<div class="row"><div><label>Réduction minimale (%)</label><input id="f_min" type="text" placeholder="ex. 20 (facultatif)"></div>
<div><label>Seulement sous (€)</label><input id="f_thr" type="text" placeholder="ex. 199 (facultatif)"></div></div></div>
<div class="box" id="stockBox"><label class="chk"><input id="f_back" type="checkbox" checked> Seulement le retour en stock (pas les ruptures)</label></div>
<div class="row"><div><label>Nom</label><input id="f_name" type="text" placeholder="ex. Casque Sony (facultatif)"></div>
<div><label>Vérifier</label><select id="f_int"><option value="15">toutes les 15 min</option><option value="30">toutes les 30 min</option>
<option value="60" selected>chaque heure</option><option value="180">toutes les 3 h</option><option value="360">toutes les 6 h</option><option value="720">toutes les 12 h</option><option value="1440">chaque jour</option></select></div></div>
<label class="chk" id="jsLbl"><input id="f_js" type="checkbox"> Page en JavaScript (lue par un navigateur, plus lent)</label>
<div class="prev" id="prev"></div>
<div class="foot"><button type="button" onclick="preview()" id="bPrev">👁 Tester</button><span style="flex:1"></span>
<button type="button" onclick="dlg.close()">Annuler</button><button type="button" class="pri" onclick="saveWatch()" id="bSave">Enregistrer</button></div>
</form></dialog>

<dialog id="dlgP" class="big"><div id="pickWrap">
<div id="pickBar"><div class="info"><b>Cliquez sur la zone à surveiller.</b> Survolez pour voir la zone ; touche ↑ pour l'agrandir puis Entrée.<div id="pickSel"></div></div>
<button onclick="dlgP.close()">Annuler</button><button class="pri" id="bUse" onclick="usePick()" disabled>Utiliser cette zone</button></div>
<iframe id="pickFrame" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe></div></dialog>

<dialog id="dlgS"><form method="dialog" onsubmit="return false">
<h2>Alertes sur le téléphone (ntfy)</h2>
<div class="help" style="font-size:13px">1. Installez l'application <b>ntfy</b> (Android / iPhone).<br>2. Dans l'appli : « + » → abonnez-vous au <b>sujet</b> ci-dessous (même serveur).<br>3. Cliquez « Envoyer un test ». Gardez le sujet secret : qui le connaît reçoit vos alertes.</div>
<label>Serveur</label><input id="s_srv" type="url">
<label>Sujet</label><input id="s_top" type="text">
<label>Jeton d'accès (facultatif, serveur privé)</label><input id="s_tok" type="text" placeholder="tk_…">
<div class="foot"><button type="button" onclick="testNtfy()">📨 Envoyer un test</button><span style="flex:1"></span>
<button type="button" onclick="dlgS.close()">Fermer</button><button type="button" class="pri" onclick="saveSettings()">Enregistrer</button></div>
</form></dialog>

<dialog id="dlgH"><form method="dialog" onsubmit="return false"><h2 id="hTitle">Historique</h2><ul class="hist" id="hist"></ul>
<div class="foot"><button onclick="dlgH.close()">Fermer</button></div></form></dialog>
<div id="toast"></div>

<script>
const $=id=>document.getElementById(id);let W=[],editId=null,S={},pickTok=null,picked=null;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(m,u,b){const r=await fetch(u,{method:m,headers:{'Content-Type':'application/json','X-Veille':'1'},body:b?JSON.stringify(b):undefined});
 const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||('Erreur '+r.status));return j}
function toast(t){const e=$('toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',4000)}
const price=v=>v==null?'—':v.toLocaleString('fr-FR',{minimumFractionDigits:v%1?2:0,maximumFractionDigits:2})+' €';
const stock=v=>v===true?'✅ Disponible':v===false?'❌ Rupture':'—';
function ago(t){if(!t)return'jamais';const s=Date.now()/1000-t;if(s<60)return"à l'instant";if(s<3600)return'il y a '+Math.round(s/60)+' min';if(s<86400)return'il y a '+Math.round(s/3600)+' h';return new Date(t*1000).toLocaleString('fr-FR',{dateStyle:'short',timeStyle:'short'})}
function every(m){return m%1440==0?(m==1440?'chaque jour':'tous les '+m/1440+' j'):m%60==0?(m==60?'chaque heure':'toutes les '+m/60+' h'):'toutes les '+m+' min'}
const kind=()=>document.querySelector('input[name=kind]:checked').value;
async function load(){try{W=await api('GET','/api/watches')}catch(e){$('list').innerHTML='<div class="card empty">'+esc(e.message)+'</div>';return}render();if(W.some(w=>w.checking))setTimeout(load,2500)}
function render(){const L=$('list');if(!W.length){L.innerHTML='<div class="card empty">Aucune surveillance pour l\'instant.<br><br><button class="pri" onclick="openEdit()">＋ Nouvelle surveillance</button></div>';return}
 L.innerHTML=W.map(w=>{let st;if(w.checking)st='<span class="st">⏳ vérification…</span>';else if(w.last_error)st='<span class="st err">⚠️ '+esc(w.last_error)+'</span>';
  else if(w.last_ok)st='<span class="st ok">✓ vérifiée '+ago(w.last_ok)+'</span>';else st='<span class="st">en attente de la première vérification</span>';
  let val;if(w.kind=='prix')val='<div class="val">'+(w.discount?'<s class="old">'+price(w.original)+'</s>':'')+price(w.price)+(w.lowest!=null&&w.lowest<w.price?'<small>plus bas : '+price(w.lowest)+'</small>':'')+'</div>';
  else if(w.kind=='stock')val='<div class="val" style="font-size:16px">'+stock(w.stock===true?true:w.stock===false?false:null)+'</div>';
  else val='<div class="val" style="font-size:14px;color:var(--mut)">'+w.changes+' changement'+(w.changes>1?'s':'')+'</div>';
  const tags=(w.enabled?'':'<span class="tag">en pause</span>')+(w.discount?'<span class="tag promo">PROMO -'+w.discount+' %</span>':'')+(w.js?'<span class="tag">navigateur</span>':'')+(w.kind=='prix'&&w.threshold!=null?'<span class="tag">sous '+price(w.threshold)+'</span>':'');
  return '<div class="card w"><div><div class="t">'+esc(w.name)+tags+'</div><a href="'+esc(w.url)+'" target="_blank" rel="noopener noreferrer">'+esc(w.url)+'</a>'
  +'<div>'+st+' <span class="st">· '+every(w.interval)+(w.how?' · '+esc(w.how):'')+'</span></div></div>'+val
  +(w.kind=='page'&&w.excerpt?'<div class="ex">'+esc(w.excerpt)+'</div>':'')
  +'<div class="acts"><button onclick="checkNow(\''+w.id+'\')">↻ Vérifier</button><button onclick="hist(\''+w.id+'\')">🕘 Historique</button><button onclick="openEdit(\''+w.id+'\')">✏️ Modifier</button>'
  +'<button onclick="toggle(\''+w.id+'\')">'+(w.enabled?'⏸ Pause':'▶ Reprendre')+'</button><button class="dan" onclick="del(\''+w.id+'\')">🗑</button></div></div>'}).join('')}
function kindUi(){const k=kind();$('priceBox').style.display=k=='prix'?'block':'none';$('stockBox').style.display=k=='stock'?'block':'none';
 $('zoneLbl').textContent=k=='prix'?'Zone du prix':k=='stock'?'Zone qui indique le stock':'Zone de la page';
 $('f_sel').placeholder=k=='page'?'toute la page':'détection automatique';
 $('zoneHelp').textContent=k=='page'?'Vide : toute la page. « Choisir sur la page » : cliquez sur la partie à surveiller.':'Vide : trouvé tout seul sur la plupart des boutiques. Sinon, choisissez la zone sur la page.'}
function form(){return{url:$('f_url').value.trim(),name:$('f_name').value.trim(),kind:kind(),selector:$('f_sel').value.trim(),
 notify_promo:$('f_promo').checked,notify_drop:$('f_drop').checked,notify_low:$('f_low').checked,min_discount:$('f_min').value.trim(),threshold:$('f_thr').value.trim(),
 stock_back_only:$('f_back').checked,interval:+$('f_int').value,js:$('f_js').checked}}
function openEdit(id){editId=id||null;const w=W.find(x=>x.id==id)||{kind:'page',interval:60,notify_promo:true,notify_drop:true,stock_back_only:true};
 $('dlgTitle').textContent=id?'Modifier':'Nouvelle surveillance';$('f_url').value=w.url||'';$('f_name').value=w.name||'';
 document.querySelector('input[name=kind][value='+w.kind+']').checked=true;$('f_sel').value=w.selector||'';
 $('f_promo').checked=w.notify_promo!==false;$('f_drop').checked=w.notify_drop!==false;$('f_low').checked=!!w.notify_low;$('f_min').value=w.min_discount??'';$('f_thr').value=w.threshold??'';
 $('f_back').checked=w.stock_back_only!==false;$('f_js').checked=!!w.js;const iv=$('f_int');if(![...iv.options].some(o=>+o.value==w.interval))iv.add(new Option(every(w.interval),w.interval));iv.value=w.interval;
 $('jsLbl').style.display=S.browser===false?'none':'flex';$('prev').style.display='none';kindUi();dlg.showModal()}
async function preview(){const p=$('prev');p.className='prev';p.style.display='block';p.textContent='⏳ Lecture de la page… (jusqu\'à une minute avec le navigateur)';$('bPrev').disabled=true;
 try{const r=await api('POST','/api/preview',form());if(!r.ok){p.className='prev err';p.textContent='✗ '+r.error}
  else if(r.price!=null)p.textContent='✓ Prix trouvé : '+price(r.price)+(r.discount?'\n🏷️ Promo : au lieu de '+price(r.original)+' (-'+r.discount+' %)':'\nPas de promo affichée en ce moment')+'\n('+r.how+')';
  else if(r.stock!=null)p.textContent='✓ Stock : '+stock(r.stock)+'\n('+r.how+')';
  else p.textContent='✓ Voici ce qui sera surveillé ('+r.lines+' lignes, '+r.how+') :\n\n'+r.text}
 catch(e){p.className='prev err';p.textContent='✗ '+e.message}$('bPrev').disabled=false}
async function openPicker(){const f=form();if(!/^https?:\/\//.test(f.url)){toast('Indiquez d\'abord l\'adresse de la page');return}
 picked=null;$('bUse').disabled=true;$('pickSel').textContent='⏳ Chargement de la page…';$('pickFrame').srcdoc='';dlgP.showModal();
 try{const r=await api('POST','/api/snapshot',f);if(!r.ok){$('pickSel').textContent='✗ '+r.error;return}pickTok=r.token;$('pickSel').textContent='';$('pickFrame').srcdoc=r.html}
 catch(e){$('pickSel').textContent='✗ '+e.message}}
window.addEventListener('message',async e=>{if(e.source!==$('pickFrame').contentWindow||!e.data||e.data.veille==null)return;
 $('pickSel').textContent='⏳';try{const r=await api('POST','/api/pick',{token:pickTok,index:e.data.veille,kind:kind()});
  if(!r.ok){$('pickSel').textContent='✗ '+r.error;return}picked=r;$('bUse').disabled=false;
  let t=r.text||'(zone sans texte)';if(kind()=='prix')t=(r.price!=null?'Prix : '+price(r.price)+(r.discount?' (promo -'+r.discount+' %, au lieu de '+price(r.original)+')':''):'⚠️ pas de prix dans cette zone')+'\n'+t;
  if(kind()=='stock')t=(r.stock!=null?'Stock : '+stock(r.stock):'⚠️ état du stock non reconnu ici')+'\n'+t;
  $('pickSel').textContent='Zone choisie : '+t.slice(0,300)}catch(err){$('pickSel').textContent='✗ '+err.message}});
function usePick(){if(!picked)return;$('f_sel').value=picked.selector;dlgP.close();preview()}
async function saveWatch(){$('bSave').disabled=true;try{if(editId)await api('PUT','/api/watches/'+editId,form());else await api('POST','/api/watches',form());dlg.close();toast('Enregistré : première vérification en cours');setTimeout(load,800)}
 catch(e){toast('✗ '+e.message)}$('bSave').disabled=false}
async function checkNow(id){await api('POST','/api/watches/'+id+'/check').catch(e=>toast(e.message));load()}
async function toggle(id){const w=W.find(x=>x.id==id);await api('PUT','/api/watches/'+id,{enabled:!w.enabled}).catch(e=>toast(e.message));load()}
async function del(id){const w=W.find(x=>x.id==id);if(!confirm('Supprimer « '+w.name+' » et son historique ?'))return;await api('DELETE','/api/watches/'+id);load()}
async function hist(id){const w=W.find(x=>x.id==id);$('hTitle').textContent='Historique — '+w.name;const h=await api('GET','/api/watches/'+id+'/history');
 const ic={changement:'🔔',baisse:'📉',hausse:'📈',promo:'🏷️',erreur:'⚠️',départ:'🏁',info:'ℹ️',dispo:'✅',rupture:'❌'};
 $('hist').innerHTML=h.length?h.map(e=>'<li><span class="d">'+ago(e.t)+'</span> '+(ic[e.type]||'')+' <b>'+esc(e.type)+'</b><pre>'+esc(e.summary)+'</pre></li>').join(''):'<li>Rien pour l\'instant.</li>';dlgH.showModal()}
async function openSettings(){S=await api('GET','/api/settings');$('s_srv').value=S.ntfy_server;$('s_top').value=S.ntfy_topic;$('s_tok').value=S.ntfy_token;dlgS.showModal()}
async function saveSettings(){try{await api('PUT','/api/settings',{ntfy_server:$('s_srv').value,ntfy_topic:$('s_top').value,ntfy_token:$('s_tok').value});toast('Enregistré');return true}catch(e){toast('✗ '+e.message);return false}}
async function testNtfy(){if(!await saveSettings())return;const r=await api('POST','/api/settings/test');toast(r.ok?'Test envoyé : regardez votre téléphone':'✗ '+r.error)}
api('GET','/api/settings').then(s=>S=s).catch(()=>{});load();setInterval(load,30000);
</script></body></html>"""


def main():
    load_all()
    threading.Thread(target=scheduler, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    n = sum(len(db["watches"]) for db in STORE.values())
    log("Veille prête sur le port %d : %d utilisateur(s), %d surveillance(s), navigateur : %s%s"
        % (PORT, len(STORE), n, "oui" if FLARESOLVERR else "non",
           "" if PROXY_SECRET else " — ATTENTION : VEILLE_PROXY_SECRET absent"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
