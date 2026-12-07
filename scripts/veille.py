#!/usr/bin/env python3
"""Veille — surveillance de pages web et de prix (seedbox).

Remplace Changedetection : une instance par utilisateur, derrière Traefik et
Authelia (https://changes-<user>.<domaine>), sans compte ni mot de passe propre.

  - « page » : prévient quand le texte de la page (ou de la partie choisie par
    un sélecteur CSS) change ;
  - « prix » : relève le prix (détecté tout seul ou par sélecteur CSS) et
    prévient quand il change, ou seulement sous un seuil ;
  - pages en JavaScript : rendu par le FlareSolverr de l'utilisateur (option
    par surveillance) ;
  - alertes ntfy (application ntfy sur le téléphone).

Bibliothèque standard uniquement (image python:3.x-alpine, code monté en
lecture seule). Données : $VEILLE_DATA (veille.json + textes de référence).
"""

import difflib
import hashlib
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
USER = os.environ.get("VEILLE_USER", "")
FLARESOLVERR = os.environ.get("FLARESOLVERR_URL", "")
ALLOW_PRIVATE = os.environ.get("VEILLE_ALLOW_PRIVATE", "") == "1"
DB_FILE = os.path.join(DATA_DIR, "veille.json")
SNAP_DIR = os.path.join(DATA_DIR, "textes")

MIN_INTERVAL = 5            # minutes
MAX_BYTES = 5 * 1024 * 1024
HISTORY_MAX = 50
FAILS_BEFORE_ALERT = 3
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")

LOCK = threading.RLock()
WAKE = threading.Event()
BUSY = set()                # surveillances en cours de vérification


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------
# Stockage
# --------------------------------------------------------------------------

def default_db():
    return {"settings": {"ntfy_server": "https://ntfy.sh",
                         "ntfy_topic": "veille-%s-%s" % (USER or "seedbox", secrets.token_hex(6)),
                         "ntfy_token": ""},
            "watches": []}


def load_db():
    try:
        with open(DB_FILE, encoding="utf-8") as f:
            db = json.load(f)
    except FileNotFoundError:
        db = default_db()
        save_db(db)
    except (OSError, ValueError) as e:
        log("veille.json illisible (%s) : copie en .corrompu, base neuve" % e)
        try:
            os.replace(DB_FILE, DB_FILE + ".corrompu")
        except OSError:
            pass
        db = default_db()
        save_db(db)
    db.setdefault("settings", default_db()["settings"])
    db.setdefault("watches", [])
    return db


def save_db(db):
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB_FILE)


def snap_path(wid):
    return os.path.join(SNAP_DIR, re.sub(r"[^a-z0-9]", "", wid) + ".txt")


def read_snap(wid):
    try:
        with open(snap_path(wid), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def write_snap(wid, text):
    p = snap_path(wid)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(p + ".tmp", p)


DB = None


def find_watch(wid):
    return next((w for w in DB["watches"] if w["id"] == wid), None)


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


def take_snapshot(w):
    doc = fetch_browser(w["url"]) if w.get("js") else fetch_direct(w["url"])
    root = parse_html(doc)
    page, nodes = snapshot_html(root, w["url"])
    now = time.time()
    with LOCK:
        for k in [k for k, v in SNAPSHOTS.items() if now - v[0] > 900]:
            del SNAPSHOTS[k]
        while len(SNAPSHOTS) >= 5:
            del SNAPSHOTS[min(SNAPSHOTS, key=lambda k: SNAPSHOTS[k][0])]
        token = secrets.token_hex(8)
        SNAPSHOTS[token] = (now, w["url"], root, nodes)
    return token, page


def pick(token, index, kind):
    with LOCK:
        snap = SNAPSHOTS.get(token)
    if not snap:
        raise FetchError("aperçu expiré : rouvrez la sélection")
    _, url, root, nodes = snap
    if not 0 <= index < len(nodes):
        raise FetchError("élément inconnu")
    n = nodes[index]
    sel = build_selector(root, n)
    text = node_text(n)
    out = {"selector": sel, "text": text[:2000], "tag": n.tag}
    if kind == "prix":
        out["price"] = parse_price(n.attrs.get("content") or text)
    elif kind == "stock":
        out["stock"] = stock_from_text(text)
    return out


# --------------------------------------------------------------------------
# Prix
# --------------------------------------------------------------------------

_PRICE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[   .,’']\d{3})+|\d+)(?:[.,](\d{1,2}))?(?![\d])")


def parse_price(text):
    """« 1 299,99 € », « $1,299.99 », « 12.5 » → float (premier nombre trouvé)."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    t = str(text).replace(" ", " ").strip()
    # « 12€99 » (centimes après le symbole)
    m = re.search(r"(\d+)\s*[€$£]\s*(\d{2})(?!\d)", t)
    if m:
        return float("%s.%s" % (m.group(1), m.group(2)))
    m = _PRICE.search(t)
    if not m:
        return None
    whole = re.sub(r"[   .,’']", "", m.group(1))
    dec = m.group(2)
    # « 1.299 » / « 1,299 » sans décimales : séparateur de milliers
    return float(whole + ("." + dec if dec else ""))


def _jsonld_prices(obj):
    if isinstance(obj, list):
        for x in obj:
            yield from _jsonld_prices(x)
    elif isinstance(obj, dict):
        for k in ("price", "lowPrice"):
            if k in obj and obj[k] not in (None, ""):
                yield obj[k]
        for k in ("offers", "@graph", "mainEntity", "itemOffered", "priceSpecification"):
            if k in obj:
                yield from _jsonld_prices(obj[k])


def find_price(root):
    """Prix d'un produit d'après les données structurées de la page."""
    for n in root.iter():
        if n.tag == "script" and "ld+json" in n.attrs.get("type", ""):
            raw = "".join(c.text for c in n.children if c.tag is None)
            try:
                data = json.loads(raw)
            except ValueError:
                continue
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
    pass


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
        raise FetchError("le site répond %d %s" % (e.code, e.reason))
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


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def extract(w):
    """Télécharge et extrait. Retour {text, price, how}."""
    doc = fetch_browser(w["url"]) if w.get("js") else fetch_direct(w["url"])
    root = parse_html(doc)
    sel = (w.get("selector") or "").strip()
    nodes = None
    if sel:
        try:
            nodes = select(root, sel)
        except SelectorError as e:
            raise FetchError(str(e))
        if not nodes:
            raise FetchError("le sélecteur « %s » ne trouve rien sur la page" % sel)
    if w.get("kind") == "stock":
        if nodes:
            text = "\n".join(node_text(n) for n in nodes)
            st = stock_from_text(text)
            if st is None:
                raise FetchError("état du stock non reconnu dans la zone : « %s »" % text[:80])
            return {"text": text, "price": None, "stock": st, "how": "zone « %s »" % sel}
        st, how = find_stock(root)
        if st is None:
            raise FetchError("état du stock introuvable automatiquement : choisissez la zone sur la page")
        return {"text": "", "price": None, "stock": st, "how": how}
    if w.get("kind") == "prix":
        if nodes:
            for n in nodes:
                v = parse_price(n.attrs.get("content") or node_text(n))
                if v is not None:
                    return {"text": node_text(nodes[0]), "price": v, "how": "sélecteur « %s »" % sel}
            raise FetchError("aucun prix dans ce que trouve le sélecteur : « %s »" % node_text(nodes[0])[:80])
        v, how = find_price(root)
        if v is None:
            raise FetchError("prix introuvable automatiquement : indiquez un sélecteur CSS "
                             "(clic droit sur le prix → Inspecter)")
        return {"text": "", "price": v, "how": how}
    text = "\n".join(node_text(n) for n in nodes) if nodes else node_text(root)
    if not text.strip():
        raise FetchError("page vide (contenu affiché par JavaScript ? cochez « navigateur »)")
    return {"text": text, "price": None, "how": ("sélecteur « %s »" % sel) if sel else "page entière"}


def fmt_price(v):
    if v is None:
        return "?"
    s = ("%.2f" % v).replace(".", ",")
    return s[:-3] if s.endswith(",00") else s


def summarize_diff(old, new, limit=6):
    added, removed = [], []
    for l in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if l.startswith("+++") or l.startswith("---") or l.startswith("@@"):
            continue
        (added if l.startswith("+") else removed).append(l[1:])
    out = ["+ " + l for l in added[:limit]] + ["− " + l for l in removed[:max(0, limit - len(added[:limit]))]]
    more = len(added) + len(removed) - len(out)
    if more > 0:
        out.append("(… %d ligne(s) de plus)" % more)
    return "\n".join(out) or "(changement d'espaces ou de mise en forme)"


# --------------------------------------------------------------------------
# Notifications ntfy
# --------------------------------------------------------------------------

def notify(title, message, click=None, tags=None, priority=3):
    s = DB["settings"]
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


def check_watch(wid):
    with LOCK:
        w = find_watch(wid)
        if not w or wid in BUSY:
            return
        BUSY.add(wid)
        spec = dict(w)
    try:
        try:
            res = extract(spec)
            err = None
        except FetchError as e:
            res, err = None, str(e)
        except Exception as e:      # imprévu : noté, la boucle continue
            res, err = None, "erreur inattendue : %s" % e
            log("%s : %r" % (spec["url"], e))
        alert = None
        with LOCK:
            w = find_watch(wid)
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
                    alert = _price_step(w, res["price"])
                elif w.get("kind") == "stock":
                    alert = _stock_step(w, res["stock"])
                else:
                    alert = _page_step(w, res["text"])
            save_db(DB)
        if alert:
            ok, why = notify(*alert)
            if not ok:
                log("notification non envoyée : %s" % why)
    finally:
        with LOCK:
            BUSY.discard(wid)


def _page_step(w, text):
    h = hashlib.sha256(text.encode()).hexdigest()
    old = read_snap(w["id"])
    if w.get("hash") == h and old is not None:
        return None
    write_snap(w["id"], text)
    w["hash"] = h
    w["excerpt"] = text[:300]
    if old is None:
        add_history(w, {"type": "départ", "summary": "Première lecture (%d lignes)" % len(text.splitlines())})
        return None
    summary = summarize_diff(old, text)
    add_history(w, {"type": "changement", "summary": summary})
    return ("🔔 %s a changé" % w["name"], summary, w["url"], ["bell"], 4)


def _price_step(w, price):
    old = w.get("price")
    w["price"] = price
    if old is None:
        add_history(w, {"type": "départ", "summary": "Prix relevé : %s" % fmt_price(price), "price": price})
        if w.get("threshold") not in (None, "") and price <= float(w["threshold"]):
            w["notified_price"] = price
            return ("💶 %s : %s (sous votre seuil de %s)" % (w["name"], fmt_price(price), fmt_price(float(w["threshold"]))),
                    "Prix actuel : %s" % fmt_price(price), w["url"], ["moneybag"], 4)
        return None
    if abs(price - old) < 0.005:
        return None
    down = price < old
    add_history(w, {"type": "baisse" if down else "hausse",
                    "summary": "%s → %s" % (fmt_price(old), fmt_price(price)), "price": price})
    thr = w.get("threshold")
    if thr not in (None, ""):
        thr = float(thr)
        if price > thr or w.get("notified_price") == price:
            return None
        w["notified_price"] = price
        return ("💶 %s : %s (seuil %s)" % (w["name"], fmt_price(price), fmt_price(thr)),
                "Le prix est passé de %s à %s." % (fmt_price(old), fmt_price(price)),
                w["url"], ["moneybag"], 4)
    if w.get("only_down") and not down:
        return None
    return ("%s %s : %s → %s" % ("📉" if down else "📈", w["name"], fmt_price(old), fmt_price(price)),
            "Le prix %s de %s à %s." % ("a baissé" if down else "a augmenté", fmt_price(old), fmt_price(price)),
            w["url"], ["chart_with_downwards_trend" if down else "chart_with_upwards_trend"], 4 if down else 3)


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
    if w.get("only_down"):          # « seulement le retour en stock »
        return None
    return ("❌ %s : rupture de stock" % w["name"], "Le produit n'est plus disponible.",
            w["url"], ["x"], 3)


def scheduler():
    """Vérifie les surveillances arrivées à échéance, une à la fois."""
    while True:
        due = None
        with LOCK:
            now = time.time()
            for w in sorted(DB["watches"], key=lambda x: x.get("last_check", 0)):
                if not w.get("enabled", True) or w["id"] in BUSY:
                    continue
                interval = max(MIN_INTERVAL, int(w.get("interval", 60))) * 60
                # après des échecs : un peu plus d'espacement
                if w.get("fails", 0) >= FAILS_BEFORE_ALERT:
                    interval = min(interval * 2, 24 * 3600)
                if now - w.get("last_check", 0) >= interval:
                    due = w["id"]
                    break
        if due:
            check_watch(due)
            continue
        WAKE.wait(30)
        WAKE.clear()


# --------------------------------------------------------------------------
# Validation des saisies
# --------------------------------------------------------------------------

def clean_watch(d, w=None):
    w = w if w is not None else {}
    url = str(d.get("url", w.get("url", ""))).strip()
    if not re.match(r"^https?://\S+$", url):
        raise ValueError("Adresse invalide : elle doit commencer par http:// ou https://")
    kind = d.get("kind", w.get("kind", "page"))
    if kind not in ("page", "prix", "stock"):
        raise ValueError("Type inconnu")
    sel = str(d.get("selector", w.get("selector", "")) or "").strip()
    if sel:
        try:
            parse_selector(sel)
        except SelectorError as e:
            raise ValueError(str(e))
    try:
        interval = int(d.get("interval", w.get("interval", 60)))
    except (TypeError, ValueError):
        raise ValueError("Fréquence invalide")
    if interval < MIN_INTERVAL:
        raise ValueError("Fréquence minimale : %d minutes" % MIN_INTERVAL)
    thr = d.get("threshold", w.get("threshold"))
    if thr in ("", None):
        thr = None
    else:
        thr = parse_price(thr)
        if thr is None:
            raise ValueError("Seuil de prix invalide")
    name = str(d.get("name") or w.get("name") or "").strip()[:120] \
        or urllib.parse.urlsplit(url).hostname or url
    changed_target = (url != w.get("url") or kind != w.get("kind") or sel != w.get("selector", "")
                      or bool(d.get("js", w.get("js"))) != bool(w.get("js")))
    w.update(url=url, kind=kind, selector=sel, interval=interval, threshold=thr, name=name,
             js=bool(d.get("js", w.get("js", False))),
             only_down=bool(d.get("only_down", w.get("only_down", False))),
             enabled=bool(d.get("enabled", w.get("enabled", True))))
    return w, changed_target


def reset_target(w):
    """Cible changée : nouvelle référence à la prochaine lecture."""
    for k in ("hash", "excerpt", "price", "notified_price", "how", "last_error", "stock"):
        w.pop(k, None)
    w["fails"] = 0
    w["last_check"] = 0
    try:
        os.remove(snap_path(w["id"]))
    except OSError:
        pass


def public_watch(w):
    return {k: w.get(k) for k in ("id", "name", "url", "kind", "selector", "js", "interval",
                                  "threshold", "only_down", "enabled", "last_check", "last_ok",
                                  "last_error", "fails", "price", "excerpt", "how")} | {"stock": w.get("stock", "?")} | {
        "checking": w["id"] in BUSY, "changes": sum(1 for h in w.get("history", [])
                                                    if h["type"] in ("changement", "baisse", "hausse", "dispo", "rupture"))}


# --------------------------------------------------------------------------
# Serveur web
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Veille"
    sys_version = ""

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
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline' https: http:; "
                         "img-src https: http: data:; font-src https: http: data:; media-src https: http:; "
                         "connect-src 'self'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 100000:
            raise ValueError("requête trop grosse")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ValueError("JSON invalide")

    def guard(self):
        # Anti-CSRF : en-tête qu'un formulaire d'un autre site ne peut pas poser
        if self.headers.get("X-Veille") != "1":
            self.send(403, {"error": "requête refusée"})
            return False
        return True

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.send(200, {"ok": True})
        if path in ("/", "/index.html"):
            return self.send(200, PAGE.replace("__USER__", html.escape(USER or "")).encode(),
                             "text/html; charset=utf-8")
        if path == "/api/watches":
            with LOCK:
                return self.send(200, [public_watch(w) for w in DB["watches"]])
        m = re.fullmatch(r"/api/watches/([a-z0-9]+)/history", path)
        if m:
            with LOCK:
                w = find_watch(m.group(1))
                return self.send(200, w.get("history", [])) if w else self.send(404, {"error": "introuvable"})
        if path == "/api/settings":
            with LOCK:
                s = dict(DB["settings"])
            s["ntfy_token"] = "••••" if s.get("ntfy_token") else ""
            s["browser"] = bool(FLARESOLVERR)
            return self.send(200, s)
        self.send(404, {"error": "introuvable"})

    def do_POST(self):
        if not self.guard():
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
                return self.send(200, {"ok": True, "price": res["price"], "how": res["how"],
                                       "stock": res.get("stock"),
                                       "text": res["text"][:4000],
                                       "lines": len(res["text"].splitlines())})
            if path == "/api/snapshot":
                w, _ = clean_watch(dict(d, selector=""), {})
                try:
                    token, page = take_snapshot(w)
                except FetchError as e:
                    return self.send(200, {"ok": False, "error": str(e)})
                return self.send(200, {"ok": True, "token": token, "html": page})
            if path == "/api/pick":
                try:
                    return self.send(200, dict(ok=True, **pick(str(d.get("token", "")), int(d.get("index", -1)),
                                                           d.get("kind", "page"))))
                except FetchError as e:
                    return self.send(200, {"ok": False, "error": str(e)})
            if path == "/api/watches":
                w, _ = clean_watch(d, {})
                w.update(id=secrets.token_hex(6), created=int(time.time()), last_check=0, fails=0, history=[])
                with LOCK:
                    DB["watches"].append(w)
                    save_db(DB)
                WAKE.set()
                return self.send(201, public_watch(w))
            m = re.fullmatch(r"/api/watches/([a-z0-9]+)/check", path)
            if m:
                with LOCK:
                    if not find_watch(m.group(1)):
                        return self.send(404, {"error": "introuvable"})
                threading.Thread(target=check_watch, args=(m.group(1),), daemon=True).start()
                time.sleep(0.2)
                return self.send(202, {"ok": True})
            if path == "/api/settings/test":
                ok, why = notify("✅ Veille : test", "Les alertes de la Veille arrivent bien ici.",
                                 tags=["white_check_mark"])
                return self.send(200, {"ok": ok, "error": why})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "introuvable"})

    def do_PUT(self):
        if not self.guard():
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            d = self.body()
            m = re.fullmatch(r"/api/watches/([a-z0-9]+)", path)
            if m:
                with LOCK:
                    w = find_watch(m.group(1))
                    if not w:
                        return self.send(404, {"error": "introuvable"})
                    trial = json.loads(json.dumps(w))
                    _, changed = clean_watch(d, trial)
                    w.update(trial)
                    if changed:
                        reset_target(w)
                        add_history(w, {"type": "info", "summary": "Réglages modifiés : nouvelle référence"})
                    save_db(DB)
                    out = public_watch(w)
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
                    s = DB["settings"]
                    s["ntfy_server"], s["ntfy_topic"] = server, topic
                    tok = d.get("ntfy_token")
                    if tok is not None and tok != "••••":
                        s["ntfy_token"] = str(tok).strip()
                    save_db(DB)
                return self.send(200, {"ok": True})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "introuvable"})

    def do_DELETE(self):
        if not self.guard():
            return
        m = re.fullmatch(r"/api/watches/([a-z0-9]+)", urllib.parse.urlsplit(self.path).path)
        if not m:
            return self.send(404, {"error": "introuvable"})
        with LOCK:
            w = find_watch(m.group(1))
            if not w:
                return self.send(404, {"error": "introuvable"})
            DB["watches"].remove(w)
            save_db(DB)
        try:
            os.remove(snap_path(m.group(1)))
        except OSError:
            pass
        self.send(200, {"ok": True})


PAGE = r"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Veille</title>
<style>
:root{--bg:#0f1115;--card:#181b22;--line:#2a2f3a;--txt:#e6e8ee;--mut:#9aa3b2;--acc:#4f8cff;--ok:#3fb950;--warn:#d29922;--err:#f85149}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--txt)}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;border-bottom:1px solid var(--line)}
header h1{font-size:18px;margin:0}header .sp{flex:1}
main{max-width:980px;margin:0 auto;padding:18px}
button,.btn{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font:inherit;cursor:pointer}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}button.dan{color:var(--err)}
button:disabled{opacity:.5;cursor:default}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:12px}
.w{display:grid;grid-template-columns:1fr auto;gap:6px 14px}
.w .t{font-weight:600}.w a{color:var(--mut);font-size:13px;word-break:break-all}
.w .val{font-size:22px;font-weight:700;text-align:right}
.st{font-size:13px;color:var(--mut)}.st.err{color:var(--err)}.st.ok{color:var(--ok)}
.acts{display:flex;gap:6px;flex-wrap:wrap;grid-column:1/-1}
.ex{grid-column:1/-1;white-space:pre-wrap;font-size:13px;color:var(--mut);max-height:4.5em;overflow:hidden}
.empty{text-align:center;color:var(--mut);padding:40px}
dialog{background:var(--card);color:var(--txt);border:1px solid var(--line);border-radius:14px;width:min(640px,94vw);padding:0}
dialog::backdrop{background:#0009}
dialog form{padding:18px}dialog h2{margin:0 0 12px;font-size:17px}
label{display:block;margin:10px 0 4px;font-size:13px;color:var(--mut)}
input[type=text],input[type=url],input[type=number],select{width:100%;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--txt);font:inherit}
.row{display:flex;gap:12px}.row>*{flex:1}
.chk{display:flex;align-items:center;gap:8px;margin-top:10px;color:var(--txt);font-size:14px}
.help{font-size:12px;color:var(--mut);margin-top:3px}
.foot{display:flex;gap:8px;justify-content:flex-end;margin-top:16px}
.prev{margin-top:12px;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;font-size:13px;white-space:pre-wrap;max-height:220px;overflow:auto;display:none}
.prev.err{color:var(--err)}
.hist{list-style:none;padding:0;margin:0;max-height:60vh;overflow:auto}.hist li{border-bottom:1px solid var(--line);padding:8px 0;font-size:13px}
.hist .d{color:var(--mut)}.hist pre{white-space:pre-wrap;margin:4px 0 0;font:inherit}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:9px;border:1px solid var(--line);color:var(--mut);margin-left:6px}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:var(--card);border:1px solid var(--line);padding:9px 16px;border-radius:10px;display:none}
</style></head><body>
<header><h1>🔔 Veille</h1><span class="st">__USER__</span><span class="sp"></span>
<button onclick="openSettings()">⚙️ Alertes</button><button class="pri" onclick="openEdit()">＋ Surveiller une page</button></header>
<main><div id="list"></div></main>

<dialog id="dlg"><form method="dialog" onsubmit="return false">
<h2 id="dlgTitle">Nouvelle surveillance</h2>
<label>Adresse de la page</label><input id="f_url" type="url" placeholder="https://…" required>
<div class="row"><div><label>Nom (facultatif)</label><input id="f_name" type="text" placeholder="ex. Casque Sony"></div>
<div><label>Je veux surveiller</label><select id="f_kind" onchange="kindUi()"><option value="page">Les changements de la page</option><option value="prix">Le prix</option></select></div></div>
<label>Partie de la page (sélecteur CSS, facultatif)</label><input id="f_sel" type="text" placeholder="ex. #price, .product-title, div.annonces">
<div class="help" id="selHelp">Vide : toute la page. Pour viser une partie : clic droit dessus → « Inspecter » → copiez l'id (#…) ou la classe (.…).</div>
<div class="row" id="priceRow"><div><label>Prévenir seulement sous (€, facultatif)</label><input id="f_thr" type="text" placeholder="ex. 199"></div>
<div><label class="chk" style="margin-top:30px"><input id="f_down" type="checkbox"> Seulement les baisses</label></div></div>
<div class="row"><div><label>Vérifier toutes les</label><select id="f_int">
<option value="15">15 minutes</option><option value="30">30 minutes</option><option value="60" selected>heures</option><option value="180">3 heures</option><option value="360">6 heures</option><option value="720">12 heures</option><option value="1440">jours</option></select></div>
<div><label class="chk" style="margin-top:30px" id="jsLbl"><input id="f_js" type="checkbox"> Page en JavaScript (navigateur)</label></div></div>
<div class="prev" id="prev"></div>
<div class="foot"><button type="button" onclick="preview()" id="bPrev">👁 Tester</button><span style="flex:1"></span>
<button type="button" onclick="dlg.close()">Annuler</button><button type="button" class="pri" onclick="saveWatch()" id="bSave">Enregistrer</button></div>
</form></dialog>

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
const $=id=>document.getElementById(id);let W=[],editId=null,S={};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(m,u,b){const r=await fetch(u,{method:m,headers:{'Content-Type':'application/json','X-Veille':'1'},body:b?JSON.stringify(b):undefined});
 const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||('Erreur '+r.status));return j}
function toast(t){const e=$('toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',3500)}
const price=v=>v==null?'—':v.toLocaleString('fr-FR',{minimumFractionDigits:v%1?2:0,maximumFractionDigits:2})+' €';
function ago(t){if(!t)return'jamais';const s=Date.now()/1000-t;if(s<60)return"à l'instant";if(s<3600)return'il y a '+Math.round(s/60)+' min';if(s<86400)return'il y a '+Math.round(s/3600)+' h';return new Date(t*1000).toLocaleString('fr-FR',{dateStyle:'short',timeStyle:'short'})}
function every(m){return m%1440==0?(m==1440?'chaque jour':'tous les '+m/1440+' j'):m%60==0?(m==60?'chaque heure':'toutes les '+m/60+' h'):'toutes les '+m+' min'}
async function load(){try{W=await api('GET','/api/watches')}catch(e){return}render();if(W.some(w=>w.checking))setTimeout(load,2500)}
function render(){const L=$('list');if(!W.length){L.innerHTML='<div class="card empty">Aucune surveillance.<br><br><button class="pri" onclick="openEdit()">＋ Surveiller une page</button></div>';return}
 L.innerHTML=W.map(w=>{let st;if(w.checking)st='<span class="st">⏳ vérification…</span>';else if(w.last_error)st='<span class="st err">⚠️ '+esc(w.last_error)+'</span>';
  else if(w.last_ok)st='<span class="st ok">✓ vérifiée '+ago(w.last_ok)+'</span>';else st='<span class="st">en attente de la première vérification</span>';
  const val=w.kind=='prix'?'<div class="val">'+price(w.price)+'</div>':'<div class="val" style="font-size:14px;color:var(--mut)">'+w.changes+' changement'+(w.changes>1?'s':'')+'</div>';
  return '<div class="card w"><div><div class="t">'+esc(w.name)+(w.enabled?'':'<span class="tag">en pause</span>')+(w.js?'<span class="tag">navigateur</span>':'')+(w.kind=='prix'&&w.threshold!=null?'<span class="tag">seuil '+price(w.threshold)+'</span>':'')+'</div>'
  +'<a href="'+esc(w.url)+'" target="_blank" rel="noopener noreferrer">'+esc(w.url)+'</a><div>'+st+' <span class="st">· '+every(w.interval)+(w.how?' · '+esc(w.how):'')+'</span></div></div>'+val
  +(w.kind=='page'&&w.excerpt?'<div class="ex">'+esc(w.excerpt)+'</div>':'')
  +'<div class="acts"><button onclick="checkNow(\''+w.id+'\')">↻ Vérifier</button><button onclick="hist(\''+w.id+'\')">🕘 Historique</button><button onclick="openEdit(\''+w.id+'\')">✏️ Modifier</button>'
  +'<button onclick="toggle(\''+w.id+'\')">'+(w.enabled?'⏸ Pause':'▶ Reprendre')+'</button><button class="dan" onclick="del(\''+w.id+'\')">🗑</button></div></div>'}).join('')}
function kindUi(){const p=$('f_kind').value=='prix';$('priceRow').style.display=p?'flex':'none';
 $('selHelp').innerHTML=p?'Vide : prix trouvé tout seul (fiches produit de la plupart des boutiques). Sinon : clic droit sur le prix → « Inspecter » → id (#…) ou classe (.…).':"Vide : toute la page. Pour viser une partie : clic droit dessus → « Inspecter » → copiez l'id (#…) ou la classe (.…)."}
function form(){const iv=$('f_int');return{url:$('f_url').value.trim(),name:$('f_name').value.trim(),kind:$('f_kind').value,selector:$('f_sel').value.trim(),
 threshold:$('f_thr').value.trim(),only_down:$('f_down').checked,interval:+iv.value,js:$('f_js').checked}}
function openEdit(id){editId=id||null;const w=W.find(x=>x.id==id)||{kind:'page',interval:60};$('dlgTitle').textContent=id?'Modifier':'Nouvelle surveillance';
 $('f_url').value=w.url||'';$('f_name').value=w.name||'';$('f_kind').value=w.kind;$('f_sel').value=w.selector||'';$('f_thr').value=w.threshold??'';
 $('f_down').checked=!!w.only_down;$('f_js').checked=!!w.js;const iv=$('f_int');if(![...iv.options].some(o=>+o.value==w.interval))iv.add(new Option(every(w.interval),w.interval));iv.value=w.interval;
 $('jsLbl').style.display=S.browser===false?'none':'flex';$('prev').style.display='none';kindUi();dlg.showModal()}
async function preview(){const p=$('prev');p.className='prev';p.style.display='block';p.textContent='⏳ Lecture de la page… (jusqu\'à une minute avec le navigateur)';$('bPrev').disabled=true;
 try{const r=await api('POST','/api/preview',form());if(!r.ok){p.className='prev err';p.textContent='✗ '+r.error}
  else if(r.price!=null)p.textContent='✓ Prix trouvé : '+price(r.price)+'\n('+r.how+')';
  else p.textContent='✓ Voici ce qui sera surveillé ('+r.lines+' lignes, '+r.how+') :\n\n'+r.text}
 catch(e){p.className='prev err';p.textContent='✗ '+e.message}$('bPrev').disabled=false}
async function saveWatch(){$('bSave').disabled=true;try{if(editId)await api('PUT','/api/watches/'+editId,form());else await api('POST','/api/watches',form());dlg.close();toast('Enregistré : première vérification en cours');setTimeout(load,800)}
 catch(e){toast('✗ '+e.message)}$('bSave').disabled=false}
async function checkNow(id){await api('POST','/api/watches/'+id+'/check').catch(e=>toast(e.message));load()}
async function toggle(id){const w=W.find(x=>x.id==id);await api('PUT','/api/watches/'+id,{enabled:!w.enabled}).catch(e=>toast(e.message));load()}
async function del(id){const w=W.find(x=>x.id==id);if(!confirm('Supprimer « '+w.name+' » et son historique ?'))return;await api('DELETE','/api/watches/'+id);load()}
async function hist(id){const w=W.find(x=>x.id==id);$('hTitle').textContent='Historique — '+w.name;const h=await api('GET','/api/watches/'+id+'/history');
 const ic={changement:'🔔',baisse:'📉',hausse:'📈',erreur:'⚠️',départ:'🏁',info:'ℹ️'};
 $('hist').innerHTML=h.length?h.map(e=>'<li><span class="d">'+ago(e.t)+'</span> '+(ic[e.type]||'')+' <b>'+esc(e.type)+'</b><pre>'+esc(e.summary)+'</pre></li>').join(''):'<li>Rien pour l\'instant.</li>';dlgH.showModal()}
async function openSettings(){S=await api('GET','/api/settings');$('s_srv').value=S.ntfy_server;$('s_top').value=S.ntfy_topic;$('s_tok').value=S.ntfy_token;dlgS.showModal()}
async function saveSettings(){try{await api('PUT','/api/settings',{ntfy_server:$('s_srv').value,ntfy_topic:$('s_top').value,ntfy_token:$('s_tok').value});toast('Enregistré');return true}catch(e){toast('✗ '+e.message);return false}}
async function testNtfy(){if(!await saveSettings())return;const r=await api('POST','/api/settings/test');toast(r.ok?'Test envoyé : regardez votre téléphone':'✗ '+r.error)}
api('GET','/api/settings').then(s=>S=s).catch(()=>{});load();setInterval(load,30000);
</script></body></html>"""


def main():
    global DB
    os.makedirs(SNAP_DIR, exist_ok=True)
    DB = load_db()
    threading.Thread(target=scheduler, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    log("Veille prête sur le port %d (%d surveillance(s), navigateur : %s)"
        % (PORT, len(DB["watches"]), "oui" if FLARESOLVERR else "non"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
