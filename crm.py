"""CRM « Suivi des demandes » PEB Pulse.

Tout ce qu'Odoo Online ne peut pas faire sans code Studio vit ici :
  - création (une seule fois) du modèle x_peb_demande et de ses champs ;
  - import des RDV du site en demandes et conversion automatique ;
  - réception du traceur de formulaires (POST /pebepc/crm/track).
La page /crm (vue QWeb) lit et écrit ensuite directement dans Odoo.
"""
import asyncio
import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel

from odoo_client import odoo_connect, ODOO_DB, ODOO_PASSWORD

MODEL = "x_peb_demande"
FMT = "%Y-%m-%d %H:%M:%S"
ACTIF = os.getenv("CRM_ACTIF", "1") == "1"
_LOCK = threading.Lock()          # une seule création / mise à jour de demande à la fois
_PRET = False

router = APIRouter()

# (nom, libellé, type, modèle lié)
CHAMPS = [
    ("x_name", "Nom affiché", "char", None),
    ("x_studio_email", "Email", "char", None),
    ("x_studio_emails", "Tous les emails", "char", None),
    ("x_studio_nom", "Nom", "char", None),
    ("x_studio_tel", "Téléphone", "char", None),
    ("x_studio_tel9", "Téléphone (9 derniers chiffres)", "char", None),
    ("x_studio_adresse", "Adresse du bien", "char", None),
    ("x_studio_type_client", "Type de client", "char", None),
    ("x_studio_mission", "Mission", "char", None),
    ("x_studio_intervention", "Intervention", "char", None),
    ("x_studio_message", "Message", "text", None),
    ("x_studio_payload", "Champs saisis (JSON)", "text", None),
    ("x_studio_source", "Source", "char", None),
    ("x_studio_lead_key", "Clé de session", "char", None),
    ("x_studio_soumis", "Formulaire envoyé", "boolean", None),
    ("x_studio_date", "Date de la demande", "datetime", None),
    ("x_studio_last_seen", "Dernière activité", "datetime", None),
    ("x_studio_page", "Page", "char", None),
    ("x_studio_canal", "Canal", "char", None),
    ("x_studio_referrer", "Referrer", "char", None),
    ("x_studio_landing", "Page d'arrivée", "char", None),
    ("x_studio_utm", "UTM", "char", None),
    ("x_studio_statut", "Statut", "char", None),
    ("x_studio_rdv", "RDV relié", "many2one", "calendar.event"),
    ("x_studio_events_vus", "RDV déjà traités", "char", None),
    ("x_studio_etape", "Étape manuelle", "char", None),
    ("x_studio_relance_nb", "Nombre de relances", "integer", None),
    ("x_studio_relance_date", "Dernière relance", "datetime", None),
    ("x_studio_note", "Notes", "text", None),
    ("x_studio_motif_perte", "Motif de perte", "char", None),
    ("x_studio_doublon_de", "Doublon de", "many2one", MODEL),
    ("x_studio_pas_doublon", "Ne pas regrouper", "boolean", None),
    ("x_studio_factures", "Factures reliées à la main", "many2many", "account.move"),
]


def _kw(uid, models, model, method, args, kwargs=None):
    return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, model, method, args, kwargs or {})


def ensure_schema(uid, models):
    """Crée le modèle, les champs et les droits s'ils manquent. Ne modifie jamais l'existant."""
    global _PRET
    if _PRET:
        return
    ids = _kw(uid, models, "ir.model", "search", [[["model", "=", MODEL]]])
    model_id = ids[0] if ids else _kw(uid, models, "ir.model", "create",
                                      [{"name": "Demande CRM", "model": MODEL, "state": "manual"}])
    existants = {f["name"] for f in _kw(uid, models, "ir.model.fields", "search_read",
                                        [[["model_id", "=", model_id]]], {"fields": ["name"]})}
    for nom, libelle, ttype, relation in CHAMPS:
        if nom in existants:
            continue
        vals = {"model_id": model_id, "name": nom, "field_description": libelle, "ttype": ttype, "state": "manual"}
        if relation:
            vals["relation"] = relation
        if ttype == "many2one":
            vals["on_delete"] = "set null"
        _kw(uid, models, "ir.model.fields", "create", [vals])
        logging.info(f"CRM : champ {nom} créé")
    if not _kw(uid, models, "ir.model.access", "search", [[["model_id", "=", model_id]]]):
        grp = _kw(uid, models, "ir.model.data", "search_read",
                  [[["module", "=", "base"], ["name", "=", "group_user"]]], {"fields": ["res_id"]})
        _kw(uid, models, "ir.model.access", "create", [{
            "name": "Demande CRM : utilisateurs internes", "model_id": model_id, "group_id": grp[0]["res_id"],
            "perm_read": True, "perm_write": True, "perm_create": True, "perm_unlink": False}])
    _PRET = True


# ── Outils ────────────────────────────────────────────────

INTERNES = [x.strip().lower() for x in os.getenv("CRM_INTERNES", "pebpulse.be,pebepc.be,pebepc.com").split(",") if x.strip()]


def interne(email):
    """Adresse de l'équipe : jamais une demande (tests, RDV encodés par l'équipe)."""
    e = (email or "").strip().lower()
    return any(e.endswith("@" + d) for d in INTERNES)


def tel9(s):
    d = re.sub(r"\D", "", s or "")
    return d[-9:] if len(d) >= 9 else ""


def email_ok(s):
    s = (s or "").strip().lower()
    return s if re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", s) else ""


def _maintenant():
    return datetime.now(timezone.utc).strftime(FMT)


def _decale(date, **delta):
    return (datetime.strptime(date, FMT) + timedelta(**delta)).strftime(FMT)


# (motif sur le nom de domaine du referrer ou utm_source, canal)
IA = [(r"chatgpt|openai", "ChatGPT"), (r"perplexity", "Perplexity"), (r"claude\.ai|anthropic", "Claude"),
      (r"gemini|bard", "Gemini"), (r"copilot|bing\.com/chat", "Copilot"), (r"mistral|deepseek|you\.com|phind", "Autre IA")]
SOCIAL = [(r"facebook|fb\.com|instagram|meta", "Facebook / Instagram"), (r"linkedin|lnkd", "LinkedIn"),
          (r"tiktok", "TikTok"), (r"youtube|youtu\.be", "YouTube"), (r"pinterest", "Pinterest"), (r"twitter|t\.co|x\.com", "X")]
MOTEURS = [(r"google", "Google (recherche naturelle)"), (r"bing", "Bing"), (r"duckduckgo", "DuckDuckGo"),
           (r"qwant", "Qwant"), (r"ecosia", "Ecosia"), (r"yahoo", "Yahoo")]


def _parse_utm(utm):
    return {k.lower(): v.lower() for k, _, v in (p.partition("=") for p in (utm or "").split("&")) if k}


def canal_de(utm="", referrer="", partenaire=""):
    """Canal d'origine : partenaire, Google Ads, IA (ChatGPT…), recherche naturelle, réseaux, email, site référent, direct."""
    if partenaire:
        return f"Partenaire : {partenaire}"
    u, r = _parse_utm(utm), (referrer or "").lower()
    src, medium = u.get("utm_source", ""), u.get("utm_medium", "")
    if "gclid" in u or "gbraid" in u or "wbraid" in u or medium in ("cpc", "ppc", "paid", "paidsearch") and "google" in src:
        return "Google Ads"
    if medium in ("cpc", "ppc", "paid", "paidsearch"):
        return f"Publicité ({src or 'autre'})"
    if "fbclid" in u or "msclkid" in u:
        return "Facebook / Instagram" if "fbclid" in u else "Bing Ads"
    for motif, nom in IA:                       # ChatGPT ajoute lui-même utm_source=chatgpt.com à ses liens
        if re.search(motif, src) or re.search(motif, r):
            return nom
    if medium in ("email", "newsletter", "mail") or src in ("email", "newsletter", "mailing"):
        return "Email"
    for motif, nom in SOCIAL:
        if re.search(motif, src) or re.search(motif, r):
            return nom
    for motif, nom in MOTEURS:
        if re.search(motif, r) or (re.search(motif, src) and not r):
            return nom
    if r and "pebpulse.be" not in r:
        host = re.sub(r"^https?://(www\.)?", "", r).split("/")[0]
        return f"Site référent : {host}"
    return "Direct"


def _bloc(infos, titre):
    """Lignes d'une section (MANDATAIRE, FACTURATION…) des informations du RDV."""
    m = re.search(rf"^{titre}[ \t]*\n((?:.+\n?)*)", infos or "", re.M)
    return m.group(1) if m else ""


def _val(label, texte):
    m = re.search(rf"^{label}[ \t]*:[ \t]*(.*)$", texte or "", re.M)
    return m.group(1).strip() if m else ""


def _chercher(uid, models, email, t9, extra):
    """Demandes (hors doublons) ayant le même email ou le même téléphone."""
    ident = []
    if email:
        ident.append(["x_studio_email", "=ilike", email])
    if t9:
        ident.append(["x_studio_tel9", "=", t9])
    if not ident:
        return []
    dom = [["x_studio_doublon_de", "=", False]] + extra + (["|"] if len(ident) == 2 else []) + ident
    return _kw(uid, models, MODEL, "search_read", [dom], {
        "fields": ["id", "x_studio_adresse", "x_studio_soumis", "x_studio_rdv", "x_studio_events_vus",
                   "x_studio_source", "x_studio_date", "x_studio_canal", "x_studio_nom", "x_studio_mission", "x_studio_etape",
                   "x_studio_lead_key", "x_studio_message"],
        "order": "x_studio_date desc", "limit": 20})


# ── RDV → demande (import, immeubles, conversion automatique) ──

EV_FIELDS = ["id", "name", "create_date", "x_studio_adresse_du_bien",
             "x_studio_informations_sur_le_bien", "x_studio_facture_liee"]


def traiter_event(uid, models, ev, partenaire="", prov=None):
    infos = ev.get("x_studio_informations_sur_le_bien") or ""
    mand = _bloc(infos, "MANDATAIRE")
    if not mand:
        return None                                   # RDV encodé à la main : pas une demande du site
    marque = f",{ev['id']},"
    if _kw(uid, models, MODEL, "search_count", [[["x_studio_events_vus", "like", marque]]]):
        return None                                   # déjà traité (même si délié depuis)

    nom, email, tel = _val("Nom", mand), email_ok(_val("Email", mand)), _val("Tel", mand)
    if interne(email):
        return None
    adresse = ev.get("x_studio_adresse_du_bien") or ""
    cree = (ev.get("create_date") or _maintenant())[:19]
    facture = ev.get("x_studio_facture_liee")
    partenaire = partenaire or _val("Source", infos)
    mission = ("Certificat électrique" if "SERVICE : Certificat Electrique" in infos
               else "PEB + électrique" if "SERVICE : PEB + Certificat" in infos else "Certificat PEB")
    complet = {"x_studio_soumis": True, "x_studio_rdv": ev["id"], "x_studio_statut": "converti",
               "x_studio_adresse": adresse, "x_studio_mission": mission}

    cands = _chercher(uid, models, email, tel9(tel), [["x_studio_date", "<=", _decale(cree, hours=2)],
                                                      ["x_studio_date", ">=", _decale(cree, days=-90)]])
    # 1) Immeuble : autre appartement de la même commande (même personne, même adresse, à 1 h près)
    for c in cands:
        if c["x_studio_rdv"] and c.get("x_studio_adresse") == adresse and c["x_studio_date"] >= _decale(cree, hours=-1):
            vals = {"x_studio_events_vus": (c.get("x_studio_events_vus") or ",") + f"{ev['id']},"}
            if facture:
                vals["x_studio_factures"] = [[4, facture[0]]]
            _kw(uid, models, MODEL, "write", [[c["id"]], vals])
            return c["id"]
    # 2) Conversion : demande existante sans RDV
    for c in cands:
        if not c["x_studio_rdv"]:
            vals = dict(complet, x_studio_events_vus=(c.get("x_studio_events_vus") or ",") + f"{ev['id']},")
            if c.get("x_studio_mission"):            # le service choisi dans le formulaire de contact prime
                vals.pop("x_studio_mission")
            if not c.get("x_studio_nom") and nom:
                vals.update(x_studio_nom=nom, x_name=nom)
            if partenaire:
                vals["x_studio_canal"] = canal_de(partenaire=partenaire)
            _kw(uid, models, MODEL, "write", [[c["id"]], vals])
            return c["id"]
    # 3) Nouvelle demande
    societe = _val("TVA", _bloc(infos, "FACTURATION"))
    prov = prov or {}
    canal = (canal_de(partenaire=partenaire) if partenaire
             else canal_de(prov.get("utm", ""), prov.get("referrer", "")) if (prov.get("landing") or prov.get("utm") or prov.get("referrer"))
             else "Inconnu")
    return _kw(uid, models, MODEL, "create", [dict(
        complet, x_name=nom or email, x_studio_nom=nom, x_studio_email=email, x_studio_emails=email,
        x_studio_tel=tel, x_studio_tel9=tel9(tel), x_studio_source="rdv", x_studio_date=cree,
        x_studio_last_seen=cree, x_studio_type_client="Entreprise" if societe else "Particulier",
        x_studio_message=_bloc(infos, "COMMENTAIRE CLIENT").strip(),
        x_studio_canal=canal, x_studio_utm=(prov.get("utm") or "")[:300], x_studio_referrer=(prov.get("referrer") or "")[:300],
        x_studio_landing=(prov.get("landing") or "")[:300], x_studio_events_vus=marque)])


def apres_rdv(event_id, utm="", referrer="", landing=""):
    """Appelé par /pebepc/rdv/submit, en arrière-plan : ne doit jamais bloquer une réservation."""
    if not (ACTIF and event_id):
        return

    def travail():
        try:
            uid, models = odoo_connect()
            with _LOCK:
                ensure_schema(uid, models)
                ev = _kw(uid, models, "calendar.event", "read", [[event_id]], {"fields": EV_FIELDS})
                if ev:
                    traiter_event(uid, models, ev[0], prov={"utm": utm, "referrer": referrer, "landing": landing})
        except Exception as e:
            logging.warning(f"CRM apres_rdv {event_id}: {e}")

    threading.Thread(target=travail, daemon=True).start()


def synchroniser():
    """Rattrapage : RDV du site des 365 derniers jours qui n'ont pas encore de demande."""
    uid, models = odoo_connect()
    with _LOCK:
        ensure_schema(uid, models)
        vus = set()
        for d in _kw(uid, models, MODEL, "search_read", [[["x_studio_events_vus", "!=", False]]],
                     {"fields": ["x_studio_events_vus"]}):
            vus.update(int(x) for x in d["x_studio_events_vus"].split(",") if x)
    depuis = (datetime.now(timezone.utc) - timedelta(days=365)).strftime(FMT)
    evs = _kw(uid, models, "calendar.event", "search_read",
              [[["create_date", ">=", depuis], ["x_studio_informations_sur_le_bien", "ilike", "MANDATAIRE"],
                "|", ["active", "=", True], ["active", "=", False]]],
              {"fields": EV_FIELDS, "order": "create_date asc", "limit": 3000, "context": {"active_test": False}})
    n = 0
    for ev in evs:
        if ev["id"] in vus:
            continue
        try:
            with _LOCK:
                n += bool(traiter_event(uid, models, ev))
        except Exception as e:
            logging.warning(f"CRM event {ev['id']}: {e}")
    try:
        c = importer_contacts(uid, models)
        logging.info(f"CRM : {c} message(s) du formulaire de contact importé(s)")
    except Exception as e:                               # e-mails non lisibles : les RDV restent synchronisés
        logging.warning(f"CRM messages de contact: {e}")
    return n


# ── Messages du formulaire de contact (e-mails mail.mail créés par le site) ──
# Récupère l'historique et rattrape les visiteurs dont le traceur est bloqué.

_MAILS_LUS = False
BOITE = os.getenv("CRM_BOITE_CONTACT", "info@pebpulse.be")
CLES_MAIL = re.compile(r"^(name|phone|company|description|Type de client|Type de mission|Autre service|Adresse du bien|email_from)[ \t]*:[ \t]*(.*)$", re.I)


def lire_mail(corps):
    """« clé : valeur » par ligne ; une ligne sans clé connue prolonge la précédente (message sur plusieurs lignes)."""
    texte = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>|</p>|</div>", "\n", corps or "", flags=re.I)))
    champs, cle = {}, None
    for ligne in texte.splitlines():
        ligne = ligne.replace("\xa0", " ").strip()
        m = CLES_MAIL.match(ligne)
        if m:
            cle = m.group(1)
            champs[cle] = m.group(2).strip()
        elif re.match(r"^_{5,}$", ligne):                 # séparateur des métadonnées ajoutées par Odoo
            cle = None
        elif cle == "description" and ligne:
            champs[cle] += "\n" + ligne
    return champs


def importer_contacts(uid, models):
    global _MAILS_LUS
    depuis = (datetime.now(timezone.utc) - timedelta(days=2 if _MAILS_LUS else 365)).strftime(FMT)
    mails = _kw(uid, models, "mail.mail", "search_read",
                [[["email_to", "ilike", BOITE], ["create_date", ">=", depuis]]],
                {"fields": ["subject", "body_html", "reply_to", "create_date"], "order": "create_date asc", "limit": 2000})
    n = 0
    for m in mails:
        try:
            with _LOCK:
                n += bool(importer_mail(uid, models, m))
        except Exception as e:
            logging.warning(f"CRM mail {m['id']}: {e}")
    _MAILS_LUS = True
    return n


def importer_mail(uid, models, m):
    champs = lire_mail(m.get("body_html"))
    if len(champs) < 2 or "name" not in {k.lower() for k in champs}:
        return False                                      # autre e-mail envoyé à la même boîte
    adr = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", m.get("reply_to") or "")
    if adr:
        champs["email_from"] = adr.group(0)
    d = lire_champs(champs)
    t9, quand, cle = tel9(d["tel"]), m["create_date"][:19], f"mail-{m['id']}"
    if not (d["email"] or t9) or interne(d["email"]):
        return False
    if _kw(uid, models, MODEL, "search_count", [[["x_studio_lead_key", "=", cle]]]):
        return False
    vals = {"x_studio_soumis": True}
    for champ, v in (("x_studio_type_client", d["type_client"]), ("x_studio_mission", d["mission"]), ("x_studio_message", d["message"])):
        if v:
            vals[champ] = v
    # 1) Déjà suivie par le traceur : on marque seulement l'envoi
    for c in _chercher(uid, models, d["email"], t9, [["x_studio_source", "=", "contact"],
                       ["x_studio_date", ">=", _decale(quand, days=-7)], ["x_studio_date", "<=", _decale(quand, days=1)]]):
        if not c["x_studio_soumis"]:
            _kw(uid, models, MODEL, "write", [[c["id"]], vals])
        return False
    # 2) A réservé en ligne ensuite : la même carte devient une demande de contact convertie
    suite = [c for c in _chercher(uid, models, d["email"], t9, [["x_studio_source", "=", "rdv"],
             ["x_studio_date", ">=", quand], ["x_studio_date", "<=", _decale(quand, days=90)]]) if c["x_studio_rdv"]]
    if suite:
        c = suite[-1]
        maj = {"x_studio_source": "contact", "x_studio_date": quand}
        if not c.get("x_studio_message") and d["message"]:
            maj["x_studio_message"] = d["message"]
        if not c.get("x_studio_lead_key"):
            maj["x_studio_lead_key"] = cle
        _kw(uid, models, MODEL, "write", [[c["id"]], maj])
        return True
    # 3) Nouvelle demande
    vals.update(x_name=d["nom"] or d["email"] or d["tel"], x_studio_nom=d["nom"], x_studio_email=d["email"], x_studio_emails=d["email"],
                x_studio_tel=d["tel"], x_studio_tel9=t9, x_studio_adresse=d["adresse"], x_studio_lead_key=cle,
                x_studio_date=quand, x_studio_last_seen=quand, x_studio_statut="ouvert", x_studio_source="contact",
                x_studio_page="/contactus", x_studio_canal="Inconnu", x_studio_payload=json.dumps(d["brut"], ensure_ascii=False))
    _kw(uid, models, MODEL, "create", [vals])
    return True


async def boucle():
    if not ACTIF:
        return
    await asyncio.sleep(60)
    while True:
        try:
            n = await asyncio.to_thread(synchroniser)
            logging.info(f"CRM : {n} RDV rattaché(s) à une demande")
        except Exception as e:
            logging.error(f"CRM synchronisation: {e}")
        await asyncio.sleep(600)


# ── Traceur de formulaires (public) ───────────────────────

class Trace(BaseModel):
    key: str
    source: str = "contact"
    page: str = ""
    soumis: bool = False
    champs: dict = {}
    utm: str = ""
    referrer: str = ""
    landing: str = ""
    lead: int = 0          # demande du CRM à l'origine d'un formulaire pré-rempli (bouton « Prendre RDV »)


_HITS = {}


def _trop(ip):
    """Limite simple : 30 envois par minute et par adresse, 300 au total."""
    now = time.time()
    for k in [k for k, v in _HITS.items() if now - v[-1] > 60]:
        del _HITS[k]
    for k, maxi in ((ip, 30), ("*", 300)):
        v = [t for t in _HITS.get(k, []) if now - t < 60]
        if len(v) >= maxi:
            return True
        _HITS[k] = v + [now]
    return False


def lire_champs(champs):
    """Reconnaît email, téléphone, nom, adresse et message quel que soit le nom des champs."""
    c = {str(k)[:60]: str(v).strip()[:1000] for k, v in list(champs.items())[:40] if str(v).strip()}

    def prem(motif, sauf=r"(?!)"):
        return next((v for k, v in c.items() if re.search(motif, k, re.I) and not re.search(sauf, k, re.I)), "")

    autres = r"contact|fact|place|cle|clé|partner_name|company"
    email = email_ok(prem(r"mail", autres)) or email_ok(prem(r"mail"))
    tel = prem(r"tel|tél|phone|gsm", autres) or prem(r"tel|tél|phone|gsm")
    nom = " ".join(x for x in (prem(r"pr[eé]nom|first", autres),
                               prem(r"(^|[^é])nom|name", autres + r"|pr[eé]nom|first|user|file")) if x)
    rue = prem(r"rue|street|adresse|address", autres + r"|mail")
    ville = " ".join(x for x in (prem(r"(^|_|-)(cp|zip)($|_|-)|postal", autres),
                                 prem(r"ville|city|commune", autres)) if x)
    mission = prem(r"type de mission|^service|^mission")
    autre = prem(r"autre service|pr[eé]cisez")
    societe = prem(r"^(company|soci[eé]t[eé]|entreprise)$")
    if autre and (not mission or mission.lower().startswith("autre")):
        mission = f"Autre : {autre}"
    return {"type_client": prem(r"type de client"), "mission": mission, "intervention": prem(r"intervention"),
            "email": email, "tel": tel, "nom": nom, "adresse": ", ".join(x for x in (rue, ville) if x),
            "message": " — ".join(x for x in (prem(r"subject|sujet|objet"), prem(r"message|description|comment|question|infos"),
                                                              f"Société : {societe}" if societe else "") if x), "brut": c}


def enregistrer_trace(uid, models, t):
    d = lire_champs(t.champs)
    if interne(d["email"]):
        return False
    t9 = tel9(d["tel"])
    key = re.sub(r"[^A-Za-z0-9\-]", "", t.key)[:64]
    if len(key) < 8:
        return False
    now = _maintenant()
    champs = ["id", "x_studio_soumis", "x_studio_rdv", "x_studio_date"]
    existant = _kw(uid, models, MODEL, "search_read", [[["x_studio_lead_key", "=", key]]],
                   {"fields": champs, "limit": 1})
    par_cle = bool(existant)
    if not existant and t.lead and d["email"]:       # formulaire ouvert depuis la fiche d'une demande : on la complète
        fiche = _kw(uid, models, MODEL, "read", [[t.lead]], {"fields": ["id", "x_studio_email", "x_studio_soumis", "x_studio_rdv", "x_studio_date"]})
        if fiche and (fiche[0].get("x_studio_email") or "").lower() == d["email"]:
            existant, par_cle = fiche, True
    if not existant and (d["email"] or t9):
        source = "rdv" if t.source == "rdv" else "contact"
        # Après un envoi, une nouvelle session ne crée pas de deuxième demande (24 h) ;
        # une saisie reprise complète la demande abandonnée des 7 derniers jours.
        recents = _chercher(uid, models, d["email"], t9, [["x_studio_source", "=", source],
                            ["x_studio_date", ">=", _decale(now, days=-7)]])
        envoyes = [c for c in recents if c["x_studio_soumis"] and c["x_studio_date"] >= _decale(now, days=-1)]
        if envoyes and not t.soumis:
            _kw(uid, models, MODEL, "write", [[envoyes[0]["id"]], {"x_studio_last_seen": now}])
            return True
        existant = envoyes[:1] or [c for c in recents if not c["x_studio_soumis"]][:1]
    if not existant and not (d["email"] or t9):
        return False

    vals = {"x_studio_last_seen": now}
    for champ, v in (("x_studio_type_client", d["type_client"]), ("x_studio_mission", d["mission"]),
                     ("x_studio_intervention", d["intervention"]), ("x_studio_nom", d["nom"]), ("x_studio_email", d["email"]), ("x_studio_emails", d["email"]),
                     ("x_studio_tel", d["tel"]), ("x_studio_tel9", t9), ("x_studio_adresse", d["adresse"]),
                     ("x_studio_message", d["message"])):
        if v:
            vals[champ] = v
    if d["nom"] or d["email"]:
        vals["x_name"] = d["nom"] or d["email"]
    if d["brut"]:
        vals["x_studio_payload"] = json.dumps(d["brut"], ensure_ascii=False)
    if t.utm or t.referrer:
        vals.update(x_studio_utm=t.utm[:300], x_studio_referrer=t.referrer[:300],
                    x_studio_landing=t.landing[:300])
    if t.utm or t.referrer or t.landing:
        vals["x_studio_canal"] = canal_de(t.utm, t.referrer)
    if t.soumis:
        vals["x_studio_soumis"] = True

    if existant:
        e = existant[0]
        if e["x_studio_soumis"] and not t.soumis:      # ne jamais écraser une demande envoyée
            vals = {"x_studio_last_seen": now}
        elif e["x_studio_soumis"] and not par_cle:     # retrouvée par email : on ne touche qu'à la provenance
            vals = {k: v for k, v in vals.items()
                    if k in ("x_studio_last_seen", "x_studio_canal", "x_studio_utm", "x_studio_referrer", "x_studio_landing")}
        if str(vals.get("x_studio_canal", "")) and e.get("x_studio_rdv"):
            partenaire = _kw(uid, models, MODEL, "read", [[e["id"]]], {"fields": ["x_studio_canal"]})
            if str(partenaire[0].get("x_studio_canal") or "").startswith("Partenaire"):
                del vals["x_studio_canal"]
        _kw(uid, models, MODEL, "write", [[e["id"]], vals])
    else:
        vals.update(x_studio_lead_key=key, x_studio_date=now, x_studio_statut="ouvert",
                    x_studio_source="rdv" if t.source == "rdv" else "contact", x_studio_page=t.page[:200])
        _kw(uid, models, MODEL, "create", [vals])
    return True


@router.post("/pebepc/crm/track")
def track(t: Trace, request: Request):
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
    if not ACTIF or _trop(ip):
        return {"ok": False}
    d = lire_champs(t.champs)
    if not (d["email"] or tel9(d["tel"]) or t.soumis):
        return {"ok": False}                           # rien d'identifiant : on n'interroge pas Odoo
    try:
        uid, models = odoo_connect()
        with _LOCK:
            ensure_schema(uid, models)
            return {"ok": enregistrer_trace(uid, models, t)}
    except Exception as e:
        logging.warning(f"CRM track: {e}")
        return {"ok": False}
