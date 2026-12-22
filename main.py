import os
import logging
import secrets
import re
import base64
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Form, UploadFile, File, Query, Header
from datetime import datetime, timedelta, timezone
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel
from typing import Optional, List

from odoo_client import odoo_connect, get_mission_info, ODOO_DB, ODOO_USER, ODOO_PASSWORD, EXPERT_NAME, SENDER_NAME, SENDER_EMAIL, SENDER_TITLE, SITE_URL
from mcp_server import mcp
import travel
import crm

logging.basicConfig(level=logging.INFO)

MCP_API_KEY = os.getenv("MCP_API_KEY", "")
mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_payment_loop())   # rapport définitif : e-mails « prêt », rappels, envoi au paiement
    crm_task = asyncio.create_task(crm.boucle())  # CRM : RDV du site -> demandes
    async with mcp.session_manager.run():
        yield
    task.cancel()
    crm_task.cancel()


class MCPAuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            headers = dict(scope["headers"])
            auth = headers.get(b"authorization", b"").decode()
            if not MCP_API_KEY or auth != f"Bearer {MCP_API_KEY}":
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = FastAPI(lifespan=lifespan)

class PartnerAwareCORS(CORSMiddleware):
    """CORS standard, sauf pour /pebepc/partner/* (appels serveur à serveur uniquement)."""
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/pebepc/partner"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


app.add_middleware(
    PartnerAwareCORS,
    # "*" autorise déjà toutes les origines ; les sites partenaires sont listés pour le jour où on restreint
    allow_origins=["*", "https://berex-barnes.odoo.com"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(MCPAuthMiddleware)
app.include_router(crm.router)   # CRM : traceur de formulaires

RAILWAY_URL = os.getenv("RAILWAY_URL", "https://web-production-5789.up.railway.app")


# Signature commune des e-mails envoyés aux clients
SIGNATURE_HTML = (
    f'<p style="color:#8a9bb5;font-size:0.78rem;">{SENDER_NAME} - {SENDER_TITLE}<br/>'
    f'<a href="mailto:{SENDER_EMAIL}" style="color:#1B3A8C;">{SENDER_EMAIL}</a></p>'
)


def send_odoo_mail(uid, models, email_to, subject, body_html):
    try:
        mail_id = models.execute_kw(
            ODOO_DB, uid, ODOO_PASSWORD,
            "mail.mail", "create",
            [{
                "subject":    subject,
                "body_html":  body_html,
                "email_to":   email_to,
                "email_from": f'"{SENDER_NAME}" <{SENDER_EMAIL}>',
                "reply_to":   SENDER_EMAIL,
                "auto_delete": True
            }]
        )
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "mail.mail", "send", [[mail_id]])
        logging.info(f"Mail envoye a {email_to}")
        return True
    except Exception as e:
        logging.error(f"Erreur envoi mail: {e}")
        return False


# ── MODELES ────────────────────────────────────────────────

class TakenSlotsRequest(BaseModel):
    start: str
    stop: str
    # Filtre experte (facultatif) : région du bien ("bruxelles", "wallonie", "flandre") ou code postal,
    # type de bien. Sans ces champs, comportement d'avant (tous les RDV bloquent).
    region: Optional[str] = ""
    cp: Optional[str] = ""
    type_bien: Optional[str] = ""


class NearbySlotsRequest(BaseModel):
    start: str
    stop: str
    rue: str
    cp: Optional[str] = ""
    ville: Optional[str] = ""
    region: Optional[str] = ""
    type_bien: Optional[str] = ""


class SubmitRequest(BaseModel):
    prenom: str
    nom: str
    email: str
    tel: str
    type_bien: str
    superficie: str
    prix: float = 0
    rue: str
    boite: Optional[str] = ""
    cp: str
    ville: str
    creneau_label: str
    start_utc: str
    stop_utc: str
    gestion_type: Optional[str] = ""
    contact_place_nom: Optional[str] = ""
    contact_place_email: Optional[str] = ""
    contact_place_tel: Optional[str] = ""
    fact_type: Optional[str] = "Particulier"
    fact_nom: Optional[str] = ""
    fact_addr: Optional[str] = ""
    fact_email: Optional[str] = ""
    fact_tva: Optional[str] = ""
    # type_service: "peb" (défaut), "electrique" (pas de calendar.event), "pack" (PEB+Élec)
    type_service: Optional[str] = "peb"
    # express: True = livraison urgente, badge ⚡ dans le dashboard
    express: Optional[bool] = False
    # source: partenaire apporteur (ex. "BNP", "BNP - CertElec"), exposé à Berex
    source: Optional[str] = ""
    # expert_id: experte choisie par le formulaire (id res.users ou res.partner de Charlotte/Emma)
    expert_id: Optional[int] = None
    # Personne sur place, clé à aller chercher, commentaire du client (affichés dans le dashboard)
    sur_place_prenom: Optional[str] = ""
    sur_place_nom: Optional[str] = ""
    sur_place_tel: Optional[str] = ""
    cle: Optional[bool] = False
    cle_adresse: Optional[str] = ""
    infos_supp: Optional[str] = ""
    # Commande sans créneau (ex. certificat électrique) : disponibilités en texte libre
    disponibilites: Optional[str] = ""
    # Provenance du visiteur, ajoutée par le traceur du site (CRM) : voir crm.py
    crm_utm: Optional[str] = ""
    crm_referrer: Optional[str] = ""
    crm_landing: Optional[str] = ""


class RefuseRequest(BaseModel):
    remarques: Optional[str] = ""


class ChatRequest(BaseModel):
    message: str


# ── PARTENAIRE (libellé lisible à partir de la source) ─────

PARTNER_LABELS = [
    ("PORTAIL BEREX",   "Portail Berex"),
    ("LATOUR & PETIT",  "Latour & Petit"),
    ("HERMANS",         "Hermans"),
    ("FMIB",            "FMIB"),
    ("BNP",             "BNP"),
    ("BARNES",          "Barnes"),
]


def partner_label(source):
    """'BNP - CertElec' -> 'BNP', 'LATOUR & PETIT' -> 'Latour & Petit', '' -> ''."""
    src = (source or "").strip()
    if not src:
        return ""
    src = re.sub(r"\s*-\s*CertElec\s*$", "", src, flags=re.IGNORECASE).strip()
    up = src.upper()
    for prefix, label in PARTNER_LABELS:
        if up.startswith(prefix):
            return label
    return src


# ── ENDPOINTS RDV ──────────────────────────────────────────

@app.get("/")
def root():
    return {"status": "ok", "service": "pebepc-rdv-api"}


# ── CONGÉS DES EXPERTES (événements "INDISPO — …" créés par le dashboard) ──

EXPERTS_CONFIG_KEY = "peb_pulse.experts_config"


def _blocked_days(uid, models, day_from, day_to):
    """Jours (AAAA-MM-JJ) entre day_from et day_to où AUCUNE experte active n'est disponible
    (congé INDISPO, experte désactivée, ou hors de ses dates de début/fin)."""
    import json
    from datetime import date as _date
    cfg = {}
    try:
        rows = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.config_parameter", "search_read",
            [[["key", "=", EXPERTS_CONFIG_KEY]]], {"fields": ["value"], "limit": 1})
        if rows and rows[0].get("value"):
            cfg = json.loads(rows[0]["value"])
    except Exception as e:
        logging.error(f"experts_config illisible: {e}")

    leaves = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
        [[["name", "=ilike", "INDISPO%"], ["active", "=", True],
          ["start", "<=", day_to + " 23:59:59"], ["stop", ">=", day_from + " 00:00:00"]]],
        {"fields": ["user_id", "allday", "start_date", "stop_date", "start", "stop"], "limit": 1000})
    off = {}
    for ev in leaves or []:
        if not ev.get("user_id"):
            continue
        u = ev["user_id"][0]
        d1 = (ev.get("start_date") if ev.get("allday") else None) or (ev.get("start") or "")[:10]
        d2 = (ev.get("stop_date") if ev.get("allday") else None) or (ev.get("stop") or "")[:10] or d1
        if d1:
            off.setdefault(u, []).append((d1, d2))

    # Même liste d'expertes que le dashboard (Charlotte et Emma)
    logins = ["charlotte@pebpulse.be", "emma@pebpulse.be"]
    users = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.users", "search_read",
        [["&", ["share", "=", False], "|", "|", "|", ["login", "in", logins], ["email", "in", logins],
          ["name", "ilike", "Charlotte"], ["name", "ilike", "Emma"]]],
        {"fields": ["id"]})
    experts = {}
    for u in users or []:
        c = (cfg or {}).get(str(u["id"])) or {}
        if c.get("active", True) is not False:
            experts[u["id"]] = c
    logging.info(f"blocked_days: expertes={list(experts)} conges={ {k: v for k, v in off.items()} }")
    if not experts:
        return []

    def dispo(u, c, k):
        if c.get("start") and k < c["start"]:
            return False
        if c.get("end") and k > c["end"]:
            return False
        return not any(a <= k <= b for a, b in off.get(u, []))

    out = []
    d = _date.fromisoformat(day_from)
    end = _date.fromisoformat(day_to)
    while d <= end:
        k = d.isoformat()
        if not any(dispo(u, c, k) for u, c in experts.items()):
            out.append(k)
        d += timedelta(days=1)
    return out


# ── EXPERTES : chargement, attribution, nom ────────────────

EXPERT_LOGINS = ["charlotte@pebpulse.be", "emma@pebpulse.be"]
UNASSIGNED_EXPERT = "À attribuer"


def _load_experts(uid, models):
    """Expertes connues (Charlotte, Emma), jamais le compte technique.
    Retourne {user_id: {"name", "partner_id", "cfg"}}."""
    import json
    cfg = {}
    try:
        rows = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.config_parameter", "search_read",
            [[["key", "=", EXPERTS_CONFIG_KEY]]], {"fields": ["value"], "limit": 1})
        if rows and rows[0].get("value"):
            cfg = json.loads(rows[0]["value"]) or {}
    except Exception as e:
        logging.error(f"experts_config illisible: {e}")
    users = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.users", "search_read",
        [["&", ["share", "=", False], "|", "|", "|", ["login", "in", EXPERT_LOGINS], ["email", "in", EXPERT_LOGINS],
          ["name", "ilike", "Charlotte"], ["name", "ilike", "Emma"]]],
        {"fields": ["id", "name", "login", "partner_id"]})
    out = {}
    for u in users or []:
        if u["id"] == uid or (u.get("login") or "").lower() == (ODOO_USER or "").lower():
            continue  # compte technique (organisateur API) : jamais une experte
        out[u["id"]] = {
            "name": u["name"],
            "partner_id": u["partner_id"][0] if u.get("partner_id") else None,
            "cfg": cfg.get(str(u["id"])) or {},
        }
    return out


def _region_from_cp(cp):
    try:
        n = int(str(cp).strip()[:4])
    except ValueError:
        return ""
    if 1000 <= n <= 1299:
        return "bruxelles"
    if 1300 <= n <= 1499 or 4000 <= n <= 7999:
        return "wallonie"
    return "flandre"


ATTRIB_MARGE_MIN = 15   # minutes de déplacement autour d'un RDV pour juger une experte libre


def _expert_load(uid, models, u_id, partner_id, start, stop):
    """Nombre de RDV / congés de l'experte (organisatrice ou participante) qui chevauchent [start, stop]."""
    dom = [["start", "<", stop], ["stop", ">", start], ["active", "=", True]]
    if partner_id:
        dom += ["|", ["user_id", "=", u_id], ["partner_ids", "in", [partner_id]]]
    else:
        dom += [["user_id", "=", u_id]]
    return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_count", [dom])


def _pick_expert(uid, models, experts, req):
    """Experte pour le RDV (reprend l'ancienne action Odoo 781) :
    1. celle du formulaire (expert_id) si elle est indiquée ;
    2. sinon les expertes compatibles (active, région, type de bien, période de disponibilité, pas en congé) ;
    3. parmi elles, les libres sur le créneau (marge de déplacement comprise) ;
    4. la moins chargée ce jour-là puis cette semaine ; égalité : alternance ;
    5. aucune libre : la compatible la moins chargée, avec une note « à vérifier ».
    Retourne (user_id ou None, note pour l'historique du RDV)."""
    if req.expert_id:
        for u_id, e in experts.items():
            if req.expert_id in (u_id, e["partner_id"]):
                return u_id, f"Experte choisie dans le formulaire : {e['name']}."
        logging.warning(f"submit_rdv: expert_id {req.expert_id} inconnu, attribution automatique")
    if not experts:
        return None, "⚠ Attribution impossible : aucune experte trouvée dans Odoo."
    day = (req.start_utc or "")[:10]
    region = _region_from_cp(req.cp)
    type_bien = (req.type_bien or "").lower()
    detail = f"région : {region or 'inconnue'}, bien : {req.type_bien or 'inconnu'}"

    blocked = set()
    try:
        blocked = set(_blocked_days_by_expert(uid, models, day).get("off", []))
    except Exception as e:
        logging.warning(f"_pick_expert conges: {e}")

    compatibles = []
    for u_id, e in experts.items():
        c = e["cfg"]
        if c.get("active", True) is False or u_id in blocked:
            continue
        if c.get("start") and day < c["start"]:
            continue
        if c.get("end") and day > c["end"]:
            continue
        regions = [str(r).lower() for r in (c.get("regions") or [])]
        if regions and region and region not in regions:
            continue
        types = [str(t).lower() for t in (c.get("biens") or c.get("types") or [])]
        if types and type_bien and not any(t in type_bien for t in types):
            continue
        compatibles.append(u_id)
    note_compat = ""
    if not compatibles:
        compatibles = list(experts)
        note_compat = f"⚠ Aucune experte ne couvre ce RDV ({detail}) d'après l'onglet Expertes. "

    fmt = "%Y-%m-%d %H:%M:%S"
    try:
        start = datetime.strptime(req.start_utc[:19], fmt)
        stop = datetime.strptime(req.stop_utc[:19], fmt)
    except Exception:
        return None, "⚠ Attribution impossible : horaire du RDV illisible."
    marge = timedelta(minutes=ATTRIB_MARGE_MIN)
    jour = start.replace(hour=0, minute=0, second=0)
    lundi = jour - timedelta(days=jour.weekday())
    ordre = sorted(experts)
    alternance = int(start.timestamp() // 60)   # change à chaque RDV : pas de priorité fixe

    def load(u_id, a, b):
        try:
            return _expert_load(uid, models, u_id, experts[u_id]["partner_id"], a.strftime(fmt), b.strftime(fmt))
        except Exception as e:
            logging.warning(f"_pick_expert charge {u_id}: {e}")
            return 0

    libres = [u for u in compatibles if not load(u, start - marge, stop + marge)]

    def charge(u_id):
        return (load(u_id, jour, jour + timedelta(days=1)),
                load(u_id, lundi, lundi + timedelta(days=7)),
                (ordre.index(u_id) + alternance) % len(ordre))

    choisie = sorted(libres or compatibles, key=charge)[0]
    nom = experts[choisie]["name"]
    if libres:
        noms = ", ".join(experts[u]["name"] for u in libres)
        return choisie, f"{note_compat}Experte attribuée automatiquement : {nom} ({detail} ; libres et compatibles : {noms})."
    return choisie, f"{note_compat}⚠ Aucune experte compatible libre sur ce créneau ({detail}) : RDV attribué à {nom}, à vérifier."


def _blocked_days_by_expert(uid, models, day):
    """Expertes en congé (INDISPO) le jour donné : {"off": [user_id, ...]}."""
    leaves = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
        [[["name", "=ilike", "INDISPO%"], ["active", "=", True],
          ["start", "<=", day + " 23:59:59"], ["stop", ">=", day + " 00:00:00"]]],
        {"fields": ["user_id"], "limit": 200})
    return {"off": [ev["user_id"][0] for ev in leaves or [] if ev.get("user_id")]}


def _expert_name(ev, experts):
    """Nom de l'experte d'un RDV : user_id si c'est une experte, sinon participante experte."""
    u = ev.get("user_id")
    if isinstance(u, (list, tuple)) and u and u[0] in experts:
        return experts[u[0]]["name"]
    pids = set(ev.get("partner_ids") or [])
    for e in experts.values():
        if e["partner_id"] in pids:
            return e["name"]
    return UNASSIGNED_EXPERT


def _expert_partner_ids(uid, models):
    try:
        return {e["partner_id"] for e in _load_experts(uid, models).values() if e["partner_id"]}
    except Exception as e:
        logging.warning(f"_expert_partner_ids: {e}")
        return set()


# ── CRÉNEAUX SELON LA RÉGION : seules les expertes qui couvrent la région comptent ──

_REGION_ALIASES = {"bruxelles": "bruxelles", "brussels": "bruxelles", "bxl": "bruxelles",
                   "wallonie": "wallonie", "flandre": "flandre", "flandres": "flandre", "vlaanderen": "flandre"}


def _norm_region(region, cp=""):
    r = (region or "").strip().lower()
    for k, v in _REGION_ALIASES.items():
        if k in r:
            return v
    return _region_from_cp(cp) if (cp or "").strip() else ""


def _compatible_experts(experts, region, type_bien):
    """Expertes actives qui couvrent la région et acceptent le type de bien."""
    tb = (type_bien or "").lower()
    out = {}
    for u_id, e in experts.items():
        c = e["cfg"]
        if c.get("active", True) is False:
            continue
        regions = [str(r).lower() for r in (c.get("regions") or [])]
        if region and "regions" in c and region not in regions:
            continue
        biens = [str(b).lower() for b in (c.get("biens") or [])]
        if tb and biens and not any(b in tb for b in biens):
            continue
        out[u_id] = e
    return out


def _slots_for_region(uid, models, start, stop, region, type_bien):
    """Plages où AUCUNE experte compatible n'est libre (RDV, congé ou hors de ses dates).
    Un RDV sans experte attribuée bloque tout le monde (prudence)."""
    from datetime import date as _date
    experts = _load_experts(uid, models)
    comp = _compatible_experts(experts, region, type_bien)
    day_from, day_to = start[:10], stop[:10]

    def full_day(k):
        return (k + " 00:00:00", k + " 23:59:59")

    days = []
    d = _date.fromisoformat(day_from)
    while d <= _date.fromisoformat(day_to):
        days.append(d.isoformat()); d += timedelta(days=1)

    if not comp:
        logging.info(f"taken_slots: aucune experte pour region={region} bien={type_bien}")
        return [full_day(k) for k in days]

    events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
        [[["start", "<", stop], ["stop", ">", start], ["active", "=", True]]],
        {"fields": ["name", "start", "stop", "user_id", "partner_ids", "allday", "start_date", "stop_date"], "limit": 1000}) or []
    partner_of = {e["partner_id"]: u for u, e in experts.items() if e["partner_id"]}

    busy = {u: [] for u in comp}
    for ev in events:
        name = (ev.get("name") or "").upper()
        u = ev.get("user_id")
        u = u[0] if isinstance(u, (list, tuple)) and u else None
        owners = set()
        if u in experts:
            owners.add(u)
        owners |= {partner_of[p] for p in (ev.get("partner_ids") or []) if p in partner_of}
        if name.startswith("INDISPO"):
            d1 = (ev.get("start_date") if ev.get("allday") else None) or (ev.get("start") or "")[:10]
            d2 = (ev.get("stop_date") if ev.get("allday") else None) or (ev.get("stop") or "")[:10] or d1
            iv = (d1 + " 00:00:00", d2 + " 23:59:59")
            targets = owners
        else:
            iv = (ev["start"], ev["stop"])
            targets = owners if owners else set(comp)  # RDV non attribué : bloque tout le monde
        for t in targets:
            if t in busy:
                busy[t].append(iv)
    for u_id, e in comp.items():
        c = e["cfg"]
        for k in days:
            if (c.get("start") and k < c["start"]) or (c.get("end") and k > c["end"]):
                busy[u_id].append(full_day(k))

    # Intersection : plage bloquée si toutes les expertes compatibles sont occupées
    pts = sorted({p for ivs in busy.values() for iv in ivs for p in iv})
    out = []
    for a, b in zip(pts, pts[1:]):
        if all(any(s0 <= a and b <= s1 for s0, s1 in busy[u]) for u in comp):
            if out and out[-1][1] == a:
                out[-1] = (out[-1][0], b)
            else:
                out.append((a, b))
    logging.info(f"taken_slots region={region} bien={type_bien}: expertes={[e['name'] for e in comp.values()]} bloques={len(out)}")
    return out


@app.post("/pebepc/rdv/taken_slots")
def taken_slots(req: TakenSlotsRequest):
    region = _norm_region(req.region, req.cp)
    if region:
        try:
            uid, models = odoo_connect()
            return {"region": region, "slots": [{"start": a, "stop": b, "expertEmail": ODOO_USER}
                    for a, b in _slots_for_region(uid, models, req.start, req.stop, region, req.type_bien)]}
        except Exception as e:
            logging.error(f"taken_slots region error: {e}")
            # repli : comportement habituel ci-dessous
    try:
        uid, models = odoo_connect()
        # Chevauchement avec la période demandée (et plus "contenu dans") : un événement
        # qui déborde de la semaine doit quand même bloquer ses créneaux.
        # Expertes + experte de chaque RDV / congé : la page décide elle-même, créneau par créneau,
        # s'il reste une experte compatible (région, bien, service, dates) et libre.
        try:
            experts = _load_experts(uid, models)
        except Exception as e:
            logging.error(f"taken_slots experts: {e}")
            experts = {}
        partner_of = {e["partner_id"]: u for u, e in experts.items() if e["partner_id"]}

        def owner(ev):
            u = ev.get("user_id")
            u = u[0] if isinstance(u, (list, tuple)) and u else None
            if u in experts:
                return u
            for p in ev.get("partner_ids") or []:
                if p in partner_of:
                    return partner_of[p]
            return None  # non attribué : bloque toutes les expertes

        events = models.execute_kw(
            ODOO_DB, uid, ODOO_PASSWORD,
            "calendar.event", "search_read",
            [[["start", "<", req.stop], ["stop", ">", req.start], ["active", "=", True]]],
            {"fields": ["name", "start", "stop", "user_id", "partner_ids", "allday", "start_date", "stop_date"], "limit": 1000}
        ) or []
        slots = []
        for ev in events:
            if (ev.get("name") or "").upper().startswith("INDISPO"):
                o = owner(ev)
                if o is None:
                    continue
                d1 = (ev.get("start_date") if ev.get("allday") else None) or (ev.get("start") or "")[:10]
                d2 = (ev.get("stop_date") if ev.get("allday") else None) or (ev.get("stop") or "")[:10] or d1
                slots.append({"start": d1 + " 00:00:00", "stop": d2 + " 23:59:59", "expertEmail": ODOO_USER,
                              "expert_id": o, "indispo": True})
            else:
                slots.append({"start": ev["start"], "stop": ev["stop"], "expertEmail": ODOO_USER, "expert_id": owner(ev)})
        if experts:
            liste = []
            for u, e in experts.items():
                c = e["cfg"]
                liste.append({"id": u, "name": e["name"], "active": c.get("active", True) is not False,
                              "services": c.get("services") or [], "biens": c.get("biens") or [],
                              "regions": c.get("regions") or [], "start": c.get("start") or "",
                              "end": c.get("end") or "", "priority": c.get("priority") or 99})
            logging.info(f"taken_slots: {len(slots)} RDV/conges, expertes={[x['name'] for x in liste]}")
            return {"slots": slots, "experts": liste}
        # Congés : jour bloqué seulement si plus aucune experte n'est disponible
        try:
            for k in _blocked_days(uid, models, req.start[:10], req.stop[:10]):
                # Un créneau de 30 min toutes les 30 min : la page grise créneau par créneau
                for m in range(0, 24 * 60, 30):
                    t1 = f"{k} {m // 60:02d}:{m % 60:02d}:00"
                    m2 = m + 30
                    t2 = f"{k} {m2 // 60:02d}:{m2 % 60:02d}:00" if m2 < 1440 else f"{k} 23:59:59"
                    slots.append({"start": t1, "stop": t2, "expertEmail": ODOO_USER, "indispo": True})
        except Exception as e:
            logging.error(f"taken_slots conges error: {e}")
        logging.info(f"taken_slots: {len(slots)} creneaux bloques")
        return {"slots": slots}
    except Exception as e:
        logging.error(f"taken_slots error: {e}")
        return {"slots": []}


@app.get("/pebepc/rdv/unavailable_days")
def unavailable_days(days: int = 120):
    """Contrôle : jours où aucune experte n'est disponible."""
    try:
        uid, models = odoo_connect()
        today = datetime.now().date()
        return {"days": _blocked_days(uid, models, today.isoformat(), (today + timedelta(days=days)).isoformat())}
    except Exception as e:
        logging.error(f"unavailable_days error: {e}")
        return {"days": [], "error": str(e)}


@app.post("/pebepc/rdv/nearby_slots")
def nearby_slots(req: NearbySlotsRequest):
    """Rendez-vous de la période + temps de trajet (minutes) entre chacun et l'adresse du client.

    Réponse : {"ok": bool, "client_found": bool, "slots": [{"start", "stop", "travel"}]}
    travel = None si l'adresse du rendez-vous est inconnue ou introuvable.
    ok = False si le calcul des trajets n'est pas disponible (pas de clé ORS, service en panne) :
    la page garde alors la marge fixe habituelle.
    """
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(
            ODOO_DB, uid, ODOO_PASSWORD,
            "calendar.event", "search_read",
            [[["start", ">=", req.start], ["stop", "<=", req.stop], ["active", "=", True]]],
            {"fields": ["start", "stop", "name", "location", "x_studio_adresse_du_bien", "user_id", "partner_ids"], "limit": 500}
        ) or []
        region = _norm_region(req.region, req.cp)
        if region:
            try:
                experts = _load_experts(uid, models)
                comp = _compatible_experts(experts, region, req.type_bien)
                cpids = {e["partner_id"] for e in comp.values() if e["partner_id"]}
                apids = {e["partner_id"] for e in experts.values() if e["partner_id"]}

                def garde(ev):
                    u = ev.get("user_id")
                    u = u[0] if isinstance(u, (list, tuple)) and u else None
                    pids = set(ev.get("partner_ids") or [])
                    if u in comp or pids & cpids:
                        return True
                    return not (u in experts or pids & apids)  # non attribué : garde
                events = [ev for ev in events if garde(ev)]
            except Exception as e:
                logging.warning(f"nearby_slots filtre region: {e}")
    except Exception as e:
        logging.error(f"nearby_slots odoo: {e}")
        return {"ok": False, "client_found": False, "slots": []}

    slots = [{"start": e["start"], "stop": e["stop"], "travel": None} for e in events]
    if not travel.enabled():
        return {"ok": False, "client_found": False, "slots": slots}

    client_addr = f"{req.rue}, {(req.cp or '').strip()} {(req.ville or '').strip()}, Belgique"
    client = travel.geocode(client_addr)
    if client is None:
        logging.info(f"nearby_slots: adresse client introuvable ({client_addr})")
        return {"ok": False, "client_found": False, "slots": slots}

    # Géocodage des rendez-vous (mis en cache) puis un seul calcul de matrice
    points, idx = [], []
    for i, ev in enumerate(events):
        coords = travel.geocode(travel.event_address(ev))
        if coords is not None:
            idx.append(i)
            points.append(coords)
    durations = travel.durations_from(client, points)
    if durations is None:
        return {"ok": False, "client_found": True, "slots": slots}
    for i, d in zip(idx, durations):
        slots[i]["travel"] = d
    logging.info(f"nearby_slots: {len(events)} RDV, {len(points)} localisés")
    return {"ok": True, "client_found": True, "slots": slots}


def _attrib_note(models, uid, event_id, note):
    """Note d'attribution de l'experte dans l'historique du RDV."""
    if not (event_id and note):
        return
    try:
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "message_post", [[event_id]],
            {"body": note, "message_type": "comment", "subtype_xmlid": "mail.mt_note"})
    except Exception as e:
        logging.warning(f"_attrib_note {event_id}: {e}")


def _write_partenaire(models, uid, event_id, partenaire):
    if not (event_id and partenaire):
        return
    try:
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write",
            [[event_id], {"x_studio_partenaire": partenaire}])
    except Exception as e:
        logging.warning(f"x_studio_partenaire (champ a creer dans Odoo Studio ?): {e}")


def _write_sur_place(models, uid, event_id, req):
    """Champs Studio du dashboard : personne sur place, clé, note interne (commentaire du client)."""
    if not event_id:
        return
    vals = {
        "x_studio_sur_place_prenom": (req.sur_place_prenom or "").strip() or False,
        "x_studio_sur_place_nom":    (req.sur_place_nom or "").strip() or False,
        "x_studio_sur_place_tel":    (req.sur_place_tel or "").strip() or False,
        "x_studio_cle":              bool(req.cle),
        "x_studio_cle_adresse":      (req.cle_adresse or "").strip() or False,
    }
    if (req.infos_supp or "").strip():
        vals["x_studio_note_interne"] = "Commentaire du client : " + req.infos_supp.strip()
    try:
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], vals])
    except Exception as e:
        logging.warning(f"Champs sur place / cle / note interne (a creer dans Odoo Studio ?): {e}")


def _sur_place_html(req):
    """Bloc ajouté à l'e-mail interne : personne sur place, clé, commentaire du client."""
    import html as _h
    rows = []
    sp = " ".join(x for x in [(req.sur_place_prenom or "").strip(), (req.sur_place_nom or "").strip()] if x)
    if sp or req.sur_place_tel:
        rows.append(f"<b>Personne sur place :</b> {_h.escape(sp or '—')}" + (f" — {_h.escape(req.sur_place_tel)}" if req.sur_place_tel else ""))
    if req.cle:
        rows.append(f"<b>🔑 Clé à aller chercher :</b> {_h.escape(req.cle_adresse or 'adresse non précisée')}")
    if (req.infos_supp or "").strip():
        rows.append(f"<b>Commentaire du client :</b> {_h.escape(req.infos_supp.strip())}")
    if not rows:
        return ""
    return ('<div style="background:#f3e8ff;border:1px solid #c4b5fd;padding:12px;border-radius:8px;margin-top:8px;color:#4c1d95;line-height:1.6;">'
            + "<br/>".join(rows) + "</div>")


@app.post("/pebepc/rdv/submit")
def submit_rdv(req: SubmitRequest):
    try:
        svc = (req.type_service or "peb").lower()
        is_elec_only = svc == "electrique"
        is_pack = svc == "pack"
        is_express = bool(req.express)
        logging.info(f"submit_rdv: {req.prenom} {req.nom} / svc={svc} express={is_express}")
        uid, models = odoo_connect()

        # Commande sans créneau : RDV « À PLANIFIER » posé tôt le matin du jour de la commande
        # (hors des créneaux proposés), l'équipe fixe ensuite la date depuis le dashboard.
        a_planifier = not (req.start_utc or "").strip()
        if a_planifier:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            req.start_utc, req.stop_utc = f"{today} 05:00:00", f"{today} 05:30:00"
        plan_prefix = "À PLANIFIER — " if a_planifier else ""

        def find_or_create_partner(email, name, phone=""):
            existing = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
                [[["email", "=ilike", email.strip()]]],
                {"fields": ["id", "name", "phone"], "order": "id asc", "limit": 1})
            if existing:
                pid = existing[0]["id"]
                updates = {}
                if name and not existing[0].get("name"): updates["name"] = name
                if phone and not existing[0].get("phone"): updates["phone"] = phone
                if updates:
                    models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "write", [[pid], updates])
                return pid
            return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "create",
                [{"name": name, "email": email.strip().lower(), "phone": phone}])

        client_id = find_or_create_partner(req.email, f"{req.prenom} {req.nom}", req.tel)

        # ── Client de la facture ──
        # Particulier : une PERSONNE au nom indiqué (jamais la société qui partage la même adresse e-mail).
        # Société : la société (recherche par n° TVA, puis par nom), créée si besoin.
        def _norm(x):
            return " ".join(str(x or "").lower().split())

        def find_or_create_person(email, name, phone="", street=""):
            email = (email or "").strip()
            cands = []
            if email:
                cands = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
                    [[["email", "=ilike", email], ["is_company", "=", False]]],
                    {"fields": ["id", "name", "phone", "street"], "order": "id asc", "limit": 50})
            pick = next((c for c in cands if _norm(c.get("name")) == _norm(name)), None)
            if pick:
                upd = {}
                if phone and not pick.get("phone"): upd["phone"] = phone
                if street and not pick.get("street"): upd["street"] = street
                if upd:
                    models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "write", [[pick["id"]], upd])
                return pick["id"]
            vals = {"name": name or email, "is_company": False, "phone": phone or False, "street": street or False}
            if email: vals["email"] = email.lower()
            return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "create", [vals])

        def find_or_create_company(name, vat, email="", street=""):
            vat_n = (vat or "").replace(" ", "").replace(".", "").upper()
            found = []
            if vat_n:
                found = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
                    [[["vat", "=ilike", vat_n], ["is_company", "=", True]]], {"fields": ["id"], "limit": 1})
            if not found and name:
                found = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
                    [[["name", "=ilike", name.strip()], ["is_company", "=", True]]], {"fields": ["id"], "limit": 1})
            if found:
                return found[0]["id"]
            vals = {"name": name or email, "is_company": True, "email": (email or "").lower() or False, "street": street or False}
            try:
                return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "create", [dict(vals, vat=vat_n or False)])
            except Exception as e:
                # N° TVA refusé par le contrôle Odoo : société créée sans TVA, le numéro est gardé en note
                logging.warning(f"TVA refusee ({vat_n}): {e}")
                return models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "create",
                    [dict(vals, comment=f"TVA indiquée : {vat}")])

        # Demandeur (participant du RDV) : lui aussi une personne, pas la société qui partage son e-mail
        try:
            client_id = find_or_create_person(req.email, f"{req.prenom} {req.nom}", req.tel)
        except Exception as e:
            logging.warning(f"Demandeur: {e}")

        invoice_partner_id = client_id
        try:
            if (req.fact_type or "").lower().startswith("soci"):
                invoice_partner_id = find_or_create_company(req.fact_nom, req.fact_tva, req.fact_email or req.email, req.fact_addr)
            else:
                invoice_partner_id = find_or_create_person(req.fact_email or req.email,
                    (req.fact_nom or f"{req.prenom} {req.nom}").strip(), req.tel, req.fact_addr)
        except Exception as e:
            logging.warning(f"Client facture: {e}")

        # Experte qui réalise la visite (jamais le compte technique qui crée l'événement)
        experts, expert_user_id, attrib_note = {}, None, ""
        try:
            experts = _load_experts(uid, models)
            if a_planifier:
                attrib_note = "Commande sans créneau : date et experte à fixer depuis le dashboard." + (f" Disponibilités : {req.disponibilites.strip()}" if (req.disponibilites or "").strip() else "")
            else:
                expert_user_id, attrib_note = _pick_expert(uid, models, experts, req)
        except Exception as e:
            logging.warning(f"Attribution experte: {e}")
        expert_partner_id = experts[expert_user_id]["partner_id"] if expert_user_id else None
        expert_vals = {"user_id": expert_user_id} if expert_user_id else {}
        logging.info(f"submit_rdv: experte={experts.get(expert_user_id, {}).get('name', UNASSIGNED_EXPERT)}")
        adresse = req.rue + (f", {req.boite}" if req.boite else "") + f", {req.cp} {req.ville}"

        gestion = req.gestion_type or ""
        x_infos = "AGENCE\n" if gestion == "Agence" else "PROPRIETAIRE\n"
        if req.contact_place_nom:   x_infos += f"Nom : {req.contact_place_nom}\n"
        if req.contact_place_tel:   x_infos += f"Tel : {req.contact_place_tel}\n"
        if req.contact_place_email: x_infos += f"Email : {req.contact_place_email}\n"
        if req.sur_place_prenom or req.sur_place_nom or req.sur_place_tel:
            x_infos += f"\nPERSONNE SUR PLACE\nPrénom : {req.sur_place_prenom or ''}\nNom : {req.sur_place_nom or ''}\nTél : {req.sur_place_tel or ''}\n"
        if req.cle:
            x_infos += f"\nClé à aller chercher : Oui\nAdresse de la clé : {req.cle_adresse or ''}\n"
        if (req.infos_supp or "").strip():
            x_infos += f"\nCOMMENTAIRE CLIENT\n{req.infos_supp.strip()}\n"
        x_infos += f"\nBIEN\nType : {req.type_bien}\nSuperficie : {req.superficie}"
        x_infos += f"\n\nMANDATAIRE\nNom : {req.prenom} {req.nom}\nTel : {req.tel}\nEmail : {req.email}"
        if req.fact_email or req.fact_nom or req.fact_tva:
            x_infos += "\n\nFACTURATION"
            if req.fact_nom:   x_infos += f"\nNom : {req.fact_nom}"
            if req.fact_email: x_infos += f"\nEmail : {req.fact_email}"
            if req.fact_tva:   x_infos += f"\nTVA : {req.fact_tva}"
        if (req.disponibilites or "").strip():
            x_infos += f"\n\nDisponibilités : {' '.join(req.disponibilites.split())}"
        if is_express:
            x_infos += "\n\nEXPRESS : Oui"
        if is_pack:
            x_infos += "\n\nSERVICE : PEB + Certificat Electrique"
        elif is_elec_only:
            x_infos += "\n\nSERVICE : Certificat Electrique"
        source = (req.source or "").strip()
        partenaire = partner_label(source)
        partner_prefix = f"[{partenaire}] " if partenaire else ""
        partner_tag = f" [{partenaire}]" if partenaire else ""
        if source:
            x_infos += f"\n\nSource : {source}"

        # ── Facture (tous les services) ──
        invoice_id = None
        if req.prix and req.prix > 0:
            try:
                htva = round(req.prix / 1.21, 2)
                taxes = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "account.tax", "search_read",
                    [[["amount", "=", 21], ["type_tax_use", "=", "sale"], ["active", "=", True]]], {"fields": ["id"], "limit": 1})
                tax_ids = [[4, taxes[0]["id"]]] if taxes else []
                if is_elec_only:
                    inv_label = f"Certificat Electrique — {req.type_bien} {req.superficie} — {adresse}"
                elif is_pack:
                    inv_label = f"Pack PEB + Certificat Electrique — {req.type_bien} {req.superficie} — {adresse}"
                else:
                    express_tag = "EXPRESS " if is_express else ""
                    inv_label = f"Certification PEB {express_tag}— {req.type_bien} {req.superficie} — {adresse}"
                invoice_id = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "account.move", "create", [{
                    "move_type": "out_invoice", "partner_id": invoice_partner_id,
                    "invoice_line_ids": [[0, 0, {"name": inv_label, "quantity": 1, "price_unit": htva, "tax_ids": tax_ids}]]
                }])
            except Exception as e:
                logging.warning(f"Creation facture: {e}")

        # ── CERTIFICAT ELECTRIQUE SEUL : pas de calendar.event ──
        if is_elec_only:
            express_tag = " ⚡ EXPRESS" if is_express else ""
            subject_expert = f"{partner_prefix}Nouvelle demande Certificat Electrique{express_tag} - {req.prenom} {req.nom}"
            body_expert = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#F59E0B,#FBBF24);padding:24px 28px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.2rem;margin:0;">Nouvelle demande : Certificat Electrique{express_tag}</h1>
    </div>
    <div style="background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;"><strong>{req.prenom} {req.nom}</strong> a soumis une demande.</p>
        <table style="width:100%;border-collapse:collapse;margin:16px 0;">
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Nom</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.prenom} {req.nom}</td></tr>
            <tr style="background:#f4f6fb;"><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Email</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.email}</td></tr>
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Tel</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.tel}</td></tr>
            <tr style="background:#f4f6fb;"><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Adresse</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{adresse}</td></tr>
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Type de bien</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.type_bien} - {req.superficie}</td></tr>
            <tr style="background:#f4f6fb;"><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Creneau souhaite</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.creneau_label}</td></tr>
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Prix TTC</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.prix} €</td></tr>
            {f'<tr style="background:#fff8e7;"><td style="padding:8px;color:#92610a;font-size:0.82rem;font-weight:800;text-transform:uppercase;">Facturation</td><td style="padding:8px;color:#92610a;font-weight:700;">{req.fact_nom or req.prenom+" "+req.nom} — TVA: {req.fact_tva or "/"}</td></tr>' if req.fact_tva else ''}
        </table>
        {f'<div style="background:#fff8e7;padding:12px;border-radius:8px;margin-top:8px;"><b style="color:#92610a;">Contact sur place :</b> {req.contact_place_nom} — {req.contact_place_tel} — {req.contact_place_email}</div>' if req.contact_place_email else ''}
        {_sur_place_html(req)}
    </div>
</div>"""
            send_odoo_mail(uid, models, ODOO_USER, subject_expert, body_expert)

            # Confirmation client
            send_odoo_mail(uid, models, req.email,
                "Réception de votre demande — Certificat Électrique",
                f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#F59E0B,#FBBF24);padding:24px 28px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.2rem;margin:0;">Demande reçue !</h1>
    </div>
    <div style="background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;">Bonjour <strong>{req.prenom} {req.nom}</strong>,</p>
        <p style="color:#374151;">Nous avons bien reçu votre demande de Certificat Electrique pour :</p>
        <p style="background:#f4f6fb;padding:12px;border-radius:8px;color:#1B3A8C;font-weight:bold;">{adresse}</p>
        <p style="color:#374151;">Vous recevrez un <strong>e-mail de confirmation</strong> dès que votre rendez-vous aura été validé par notre équipe.</p>
        <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;"/>
        {SIGNATURE_HTML}
    </div>
</div>""")

            # calendar.event aussi pour l'électrique seul (suivi dashboard + partenaires)
            event_id = None
            try:
                partner_ids = [client_id] if client_id else []
                if expert_partner_id and expert_partner_id not in partner_ids: partner_ids.append(expert_partner_id)
                if req.contact_place_email:
                    place_id = find_or_create_partner(req.contact_place_email, req.contact_place_nom or req.contact_place_email, req.contact_place_tel)
                    if place_id not in partner_ids: partner_ids.append(place_id)
                express_prefix = "⚡ EXPRESS — " if is_express else ""
                event_id = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "create", [{
                    "name": f"{plan_prefix}{partner_prefix}{express_prefix}Certificat Electrique — {req.type_bien} {req.superficie} — {adresse}",
                    "start": req.start_utc, "stop": req.stop_utc,
                    "description": f"Creneau : {req.creneau_label}\nAdresse : {adresse}\n\n{x_infos}",
                    "partner_ids": [[6, 0, partner_ids]],
                    "privacy": "confidential",
                    **expert_vals,
                }], {"context": {"no_mail_to_attendees": True}})
                vals = {"x_studio_adresse_du_bien": adresse, "x_studio_informations_sur_le_bien": x_infos}
                if invoice_id: vals["x_studio_facture_liee"] = invoice_id
                models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], vals])
                _write_partenaire(models, uid, event_id, partenaire)
                _write_sur_place(models, uid, event_id, req)
                _attrib_note(models, uid, event_id, attrib_note)
                crm.apres_rdv(event_id, req.crm_utm or '', req.crm_referrer or '', req.crm_landing or '')
            except Exception as e:
                logging.warning(f"Event certificat electrique: {e}")

            return {"success": True, "event_id": event_id, "invoice_id": invoice_id}

        # ── PEB ou PACK : création du calendar.event ──
        place_id = None
        if req.contact_place_email:
            place_id = find_or_create_partner(req.contact_place_email, req.contact_place_nom or req.contact_place_email, req.contact_place_tel)

        partner_ids = [client_id] if client_id else []
        if expert_partner_id and expert_partner_id not in partner_ids: partner_ids.append(expert_partner_id)
        if place_id and place_id not in partner_ids: partner_ids.append(place_id)

        express_prefix = "⚡ EXPRESS — " if is_express else ""
        pack_suffix = " [PEB + Élec]" if is_pack else ""
        event_name = f"{plan_prefix}{partner_prefix}{express_prefix}PEB{pack_suffix} — {req.type_bien} {req.superficie} — {adresse}"

        event_id = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "create", [{
            "name": event_name,
            "start": req.start_utc, "stop": req.stop_utc,
            "description": f"Creneau : {req.creneau_label}\nAdresse : {adresse}\n\n{x_infos}",
            "partner_ids": [[6, 0, partner_ids]],
            "privacy": "confidential",
            **expert_vals,
        }], {"context": {"no_mail_to_attendees": True}})

        try:
            models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], {
                "x_studio_adresse_du_bien": adresse,
                "x_studio_informations_sur_le_bien": x_infos
            }])
        except Exception as e:
            logging.warning(f"Champs studio event: {e}")

        _write_partenaire(models, uid, event_id, partenaire)
        _write_sur_place(models, uid, event_id, req)
        _attrib_note(models, uid, event_id, attrib_note)

        if invoice_id:
            try:
                models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], {"x_studio_facture_liee": invoice_id}])
            except Exception as e:
                logging.warning(f"Lien facture event: {e}")
        crm.apres_rdv(event_id, req.crm_utm or '', req.crm_referrer or '', req.crm_landing or '')

        # ── Mail notification Armine ──
        express_label = " ⚡ EXPRESS" if is_express else ""
        pack_label = " [PEB + Élec]" if is_pack else ""
        subject_expert = f"{partner_prefix}Nouveau RDV PEB{pack_label}{express_label} - {req.prenom} {req.nom}"
        header_color = "#DC2626,#EF4444" if is_express else ("135,#1B3A8C,#3B82F6" if not is_pack else "135,#7C3AED,#A78BFA")
        body_expert = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,{'#DC2626,#EF4444' if is_express else ('#7C3AED,#A78BFA' if is_pack else '#1B3A8C,#3B82F6')});padding:24px 28px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.2rem;margin:0;">{'⚡ URGENT — ' if is_express else ''}Nouveau RDV PEB{pack_label} enregistré</h1>
    </div>
    <div style="background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        {'<div style="background:#fef2f2;border:1.5px solid #fecaca;border-radius:8px;padding:12px;margin-bottom:16px;color:#DC2626;font-weight:800;font-size:0.95rem;">⚡ Livraison EXPRESS demandée — À traiter en priorité !</div>' if is_express else ''}
        <p style="color:#374151;"><strong>{req.prenom} {req.nom}</strong> vient de prendre un RDV.</p>
        <table style="width:100%;border-collapse:collapse;margin:16px 0;">
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Type</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.type_bien} - {req.superficie}</td></tr>
            <tr style="background:#f4f6fb;"><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Adresse</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{adresse}</td></tr>
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Creneau</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.creneau_label}</td></tr>
            <tr style="background:#f4f6fb;"><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Tel</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.tel}</td></tr>
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Email</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.email}</td></tr>
        </table>
        {_sur_place_html(req)}
        <div style="text-align:center;margin:20px 0;">
            <a href="{SITE_URL}/peb-dashboard" style="background:#1B3A8C;color:#fff;padding:12px 28px;border-radius:999px;text-decoration:none;font-weight:bold;">Voir le dashboard</a>
        </div>
    </div>
</div>"""
        send_odoo_mail(uid, models, ODOO_USER, subject_expert, body_expert)

        # ── Mail confirmation client ──
        service_label = "Pack PEB + Certificat Electrique" if is_pack else "certification PEB"
        subject_client = f"Réception de votre demande — {service_label}"
        body_client = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,{'#DC2626,#EF4444' if is_express else '#1B3A8C,#3B82F6'});padding:24px 28px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.2rem;margin:0;">{'⚡ ' if is_express else ''}Votre demande de RDV a bien été enregistrée</h1>
    </div>
    <div style="background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;">Bonjour <strong>{req.prenom} {req.nom}</strong>,</p>
        <p style="color:#374151;">Nous avons bien reçu votre demande de RDV pour la {service_label} du bien situé au :</p>
        <p style="background:#f4f6fb;padding:12px;border-radius:8px;color:#1B3A8C;font-weight:bold;">{adresse}</p>
        {'<p style="background:#fef2f2;padding:10px;border-radius:8px;color:#DC2626;font-weight:700;">⚡ Votre demande express sera traitée en priorité.</p>' if is_express else ''}
        <table style="width:100%;border-collapse:collapse;margin:16px 0;">
            <tr><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Type de bien</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.type_bien} - {req.superficie}</td></tr>
            <tr style="background:#f4f6fb;"><td style="padding:8px;color:#8a9bb5;font-size:0.82rem;font-weight:700;text-transform:uppercase;">Créneau souhaité</td><td style="padding:8px;color:#1B3A8C;font-weight:700;">{req.creneau_label}</td></tr>
        </table>
        <p style="color:#374151;">Vous recevrez un <strong>e-mail de confirmation</strong> dès que votre rendez-vous aura été validé par notre équipe.</p>
        <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;"/>
        {SIGNATURE_HTML}
    </div>
</div>"""
        send_odoo_mail(uid, models, req.email, subject_client, body_client)

        return {"success": True, "event_id": event_id, "invoice_id": invoice_id}

    except Exception as e:
        logging.error(f"submit_rdv error: {e}")
        return {"success": False, "error": str(e)}


# ── PARTENAIRES (Berex, serveur à serveur) ─────────────────

BEREX_PARTNER_KEY = os.getenv("BEREX_PARTNER_KEY", "")


class PartnerMissionsRequest(BaseModel):
    source: str


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _infos_emails(infos):
    """E-mail du demandeur (bloc MANDATAIRE) et toutes les adresses des infos du RDV, en minuscules, sans doublon."""
    infos = infos or ""
    mand = infos.split("MANDATAIRE")
    req_email = ""
    if len(mand) > 1:
        m = EMAIL_RE.search(_infos_value("Email", mand[1].split("\n\n")[0] if "\n\n" in mand[1] else mand[1]))
        req_email = m.group(0).lower() if m else ""
    emails = []
    for e in EMAIL_RE.findall(infos):
        e = e.lower()
        if e not in emails:
            emails.append(e)
    if req_email:  # le demandeur en premier
        emails = [req_email] + [e for e in emails if e != req_email]
    return req_email, emails


def _infos_value(label, text):
    m = re.search(rf"{label}\s*:\s*(.+)", text or "")
    return m.group(1).strip() if m else ""


def _invoice_info(ev, invoices):
    link = ev.get("x_studio_facture_liee")
    inv = invoices.get(link[0]) if isinstance(link, (list, tuple)) and link else None
    if not inv or inv.get("state") == "cancel":
        return {"invoice_state": "none", "invoice_amount": 0.0, "invoice_url": ""}
    paid = inv.get("payment_state") in ("paid", "in_payment")
    url = ""
    if inv.get("access_url"):
        url = f"{SITE_URL}{inv['access_url']}"
        if inv.get("access_token"):
            url += f"?access_token={inv['access_token']}"
    return {
        "invoice_state": "paid" if paid else "unpaid",
        "invoice_amount": float(inv.get("amount_residual") or 0.0),
        "invoice_url": url,
    }


@app.post("/pebepc/partner/missions")
def partner_missions(req: PartnerMissionsRequest, x_berex_key: Optional[str] = Header(default=None, alias="X-Berex-Key")):
    expected = (os.getenv("BEREX_PARTNER_KEY") or "").strip().strip('"').strip("'")
    given = (x_berex_key or "").strip()
    if not expected or not given or not secrets.compare_digest(given, expected):
        logging.warning(f"partner_missions 401: env_set={bool(expected)} env_len={len(expected)} header_len={len(given)}")
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    src = (req.source or "").strip()
    if not src:
        return {"missions": []}
    try:
        uid, models = odoo_connect()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        since = (now - timedelta(days=365)).strftime("%Y-%m-%d %H:%M:%S")
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["start", ">=", since],
              ["x_studio_informations_sur_le_bien", "ilike", f"Source : {src}"],
              "|", ["active", "=", True], ["active", "=", False]]],
            {"fields": ["id", "name", "start", "active", "x_studio_adresse_du_bien",
                        "x_studio_informations_sur_le_bien", "x_studio_statut_draft",
                        "x_studio_client_token", "x_studio_pdf_definitif",
                        "x_studio_facture_liee", "user_id", "partner_ids"],
             "order": "start desc", "limit": 1000,
             # bin_size : renvoie la taille du PDF au lieu du fichier entier
             "context": {"active_test": False, "bin_size": True}})

        try:
            experts = _load_experts(uid, models)
        except Exception as e:
            logging.warning(f"partner_missions expertes: {e}")
            experts = {}

        # Factures liées (lecture groupée)
        inv_ids = list({ev["x_studio_facture_liee"][0] for ev in (events or [])
                        if isinstance(ev.get("x_studio_facture_liee"), (list, tuple)) and ev["x_studio_facture_liee"]})
        invoices = {}
        if inv_ids:
            try:
                for inv in models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "account.move", "read", [inv_ids],
                        {"fields": ["id", "state", "payment_state", "amount_residual", "access_url", "access_token"]}):
                    if not inv.get("access_token"):
                        # jeton portail manquant : on le crée pour avoir un lien valide
                        tok = secrets.token_urlsafe(24)
                        try:
                            models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "account.move", "write",
                                [[inv["id"]], {"access_token": tok}])
                            inv["access_token"] = tok
                        except Exception as e:
                            logging.warning(f"access_token facture {inv['id']}: {e}")
                    invoices[inv["id"]] = inv
            except Exception as e:
                logging.warning(f"partner_missions factures: {e}")

        missions = []
        for ev in (events or []):
            infos = ev.get("x_studio_informations_sur_le_bien") or ""
            ev_source = _infos_value("Source", infos)
            if not (ev_source == src or ev_source.startswith(src)):
                continue
            name = ev.get("name") or ""
            service = _infos_value("SERVICE", infos)
            if "PEB + Certificat" in service or "[PEB + Él" in name or "[PEB + El" in name:
                mtype, label = "peb", "Certificat PEB + électrique"
            elif service == "Certificat Electrique":
                mtype, label = "elec", "Certificat électrique"
            else:
                mtype, label = "peb", "Certificat PEB"

            mand = infos.split("MANDATAIRE")
            requester = _infos_value("Nom", mand[1]) if len(mand) > 1 else ""
            req_email, emails = _infos_emails(infos)

            start = ev.get("start") or ""
            token = ev.get("x_studio_client_token") or ""
            report_url = ""
            peb_status = ev.get("x_studio_statut_draft") or ""
            if not isinstance(peb_status, str):
                peb_status = ""
            if not ev.get("active", True):
                status = "cancelled"
            elif peb_status == "closed":
                status = "report"
                if token:
                    report_url = f"{RAILWAY_URL}/pebepc/mission/{token}/pdf/final"
            else:
                try:
                    future = datetime.strptime(start, "%Y-%m-%d %H:%M:%S") > now
                except ValueError:
                    future = False
                status = "planned" if future else "done"

            missions.append({
                "type": mtype,
                "label": label,
                "ref": str(ev["id"]),
                "address": ev.get("x_studio_adresse_du_bien") or "",
                "date_start": start,
                "status": status,
                "expert": _expert_name(ev, experts),
                "requester": requester,
                "requester_email": req_email,
                "emails": emails,
                "report_url": report_url,
                "peb_status": peb_status,
                "client_token": token,
                "has_final_pdf": bool(ev.get("x_studio_pdf_definitif")),
                **_invoice_info(ev, invoices),
            })
            if len(missions) >= 300:
                break
        return {"missions": missions}
    except Exception as e:
        logging.error(f"partner_missions error: {e}")
        return JSONResponse({"error": "internal_error"}, status_code=500)


# ── DASHBOARD / WORKFLOW CLIENT ────────────────────────────

@app.post("/pebepc/dashboard/send_draft")
async def send_draft(
    event_id: int = Form(...),
    pdf: UploadFile = File(...),
    unit: int = Form(0),            # n° du bien / de l'appartement (0 = mission entière)
    unit_label: str = Form("")      # ex. « Bien 2 (Maison < 180 m²) » ou « Appartement 3 »
):
    try:
        uid, models = odoo_connect()
        # Lien client stable : on garde le token existant, pour que les liens des autres biens restent valables
        cur = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_client_token"]})
        token = (cur[0].get("x_studio_client_token") if cur else "") or secrets.token_urlsafe(24)
        logging.info(f"send_draft: event_id={event_id}, token={token}, fichier={pdf.filename}")

        pdf_bytes = await pdf.read()
        pdf_b64   = base64.b64encode(pdf_bytes).decode("utf-8")

        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], {
            "x_studio_client_token":   token,
            "x_studio_statut_draft":   "draft_sent",
            "x_studio_pdf_provisoire": pdf_b64
        }])
        logging.info("PDF provisoire + token ecrits dans Odoo")

        infos        = get_mission_info(uid, models, event_id)
        client_email = infos.get("email", "")
        client_nom   = infos.get("nom", "le mandataire")
        adresse      = infos.get("adresse", "")
        client_link  = f"{SITE_URL}/peb-pulse-token?token={token}" + (f"&bien={unit}" if unit else "")

        _hist(uid, models, event_id, "draft_sent", "📤 Rapport provisoire envoyé au client" + (f" ({unit_label})" if unit_label else "") + ("" if client_email else " (pas d'e-mail client trouvé)"))
        if client_email:
            subject   = "Votre PEB provisoire est disponible" + (f" — {unit_label}" if unit_label else "")
            body_html = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#1B3A8C,#3B82F6);padding:28px 32px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.4rem;margin:0;">Votre PEB provisoire est pret</h1>
    </div>
    <div style="background:#fff;padding:28px 32px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;">Bonjour <strong>{client_nom}</strong>,</p>
        <p style="color:#374151;">Votre certificat PEB provisoire{(" (" + unit_label + ")") if unit_label else ""} pour le bien situe au :</p>
        <p style="background:#f4f6fb;padding:12px;border-radius:8px;color:#1B3A8C;font-weight:bold;">{adresse}</p>
        <p style="color:#374151;">est maintenant disponible.</p>
        <div style="text-align:center;margin:28px 0;">
    <a href="{client_link}" style="background:#1B3A8C;color:#fff;padding:14px 20px;border-radius:12px;text-decoration:none;font-weight:bold;font-size:0.95rem;display:inline-block;max-width:90%;word-break:break-word;">Consulter mon PEB provisoire</a>
</div>
        <p style="color:#8a9bb5;font-size:0.82rem;">Lien : <a href="{client_link}" style="color:#1B3A8C;">{client_link}</a></p>
        <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;"/>
        {SIGNATURE_HTML}
    </div>
</div>"""
            send_odoo_mail(uid, models, client_email, subject, body_html)

        return {"success": True, "token": token, "mail_sent": bool(client_email)}

    except Exception as e:
        logging.error(f"send_draft error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/dashboard/send_final")
async def send_final(
    event_id: int = Form(...),
    pdf: UploadFile = File(...),
    unit: int = Form(0),
    unit_label: str = Form("")
):
    try:
        uid, models = odoo_connect()
        logging.info(f"send_final: event_id={event_id}, fichier={pdf.filename}")

        pdf_bytes = await pdf.read()
        pdf_b64   = base64.b64encode(pdf_bytes).decode("utf-8")

        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], {"x_studio_pdf_definitif": pdf_b64}])
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], {"x_studio_statut_draft": "closed"}])
        logging.info("PDF definitif + statut closed ecrits dans Odoo")

        infos        = get_mission_info(uid, models, event_id)
        client_email = infos.get("email", "")
        client_nom   = infos.get("nom", "le mandataire")
        adresse      = infos.get("adresse", "")

        token_ev = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_client_token"]})
        token    = token_ev[0].get("x_studio_client_token", "") if token_ev else ""
        pdf_link = (f"{SITE_URL}/peb-pulse-token?token={token}" + (f"&bien={unit}" if unit else "")) if token else ""

        if client_email:
            subject   = "Votre certificat PEB definitif est disponible" + (f" — {unit_label}" if unit_label else "")
            body_html = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#059669,#10B981);padding:28px 32px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.4rem;margin:0;">Votre certificat PEB definitif est pret</h1>
    </div>
    <div style="background:#fff;padding:28px 32px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;">Bonjour <strong>{client_nom}</strong>,</p>
        <p style="color:#374151;">Votre certificat PEB <strong>definitif</strong> pour le bien situe au :</p>
        <p style="background:#f0fdf4;padding:12px;border-radius:8px;color:#16a34a;font-weight:bold;">{adresse}</p>
        {"<div style='text-align:center;margin:28px 0;'><a href='" + pdf_link + "' style='background:#10B981;color:#fff;padding:14px 20px;border-radius:12px;text-decoration:none;font-weight:bold;font-size:0.95rem;display:inline-block;max-width:90%;word-break:break-word;'>Telecharger mon certificat PEB</a></div>" if pdf_link else ""}
        <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;"/>
        {SIGNATURE_HTML}
    </div>
</div>"""
            send_odoo_mail(uid, models, client_email, subject, body_html)
            _pp_mark(uid, models, event_id, "paye", "📤 Rapport définitif envoyé au client" + (f" ({unit_label})" if unit_label else "") + ".")

        return {"success": True, "mail_sent": bool(client_email)}

    except Exception as e:
        logging.error(f"send_final error: {e}")
        return {"success": False, "error": str(e)}


# ── SERVIR LES PDFs ────────────────────────────────────────

@app.get("/pebepc/mission/{token}/pdf")
def get_pdf_provisoire(token: str):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id", "name", "x_studio_pdf_provisoire"], "limit": 1})
        if not events:
            return Response(content=b"Mission introuvable", status_code=404)
        ev      = events[0]
        pdf_b64 = ev.get("x_studio_pdf_provisoire")
        if not pdf_b64:
            return Response(content=b"Aucun PDF provisoire disponible", status_code=404)
        pdf_bytes = base64.b64decode(pdf_b64)
        return Response(content=pdf_bytes, media_type="application/pdf",
            headers={"Content-Disposition": f"inline; filename=\"PEB_provisoire_{ev['id']}.pdf\"", "Access-Control-Allow-Origin": "*"})
    except Exception as e:
        logging.error(f"get_pdf_provisoire error: {e}")
        return Response(content=str(e).encode(), status_code=500)


@app.get("/pebepc/mission/{token}/pdf/final")
def get_pdf_definitif(token: str):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id", "name", "x_studio_pdf_definitif", "x_studio_facture_liee"], "limit": 1})
        if not events:
            return Response(content=b"Mission introuvable", status_code=404)
        ev      = events[0]
        if not _pp_paid(uid, models, ev)["paid"]:
            return _pp_locked_page(token)
        pdf_b64 = ev.get("x_studio_pdf_definitif")
        if not pdf_b64:
            return Response(content="Aucun PDF definitif disponible".encode(), status_code=404)
        pdf_bytes = base64.b64decode(pdf_b64)
        return Response(content=pdf_bytes, media_type="application/pdf",
            headers={"Content-Disposition": f"inline; filename=\"PEB_definitif_{ev['id']}.pdf\"", "Access-Control-Allow-Origin": "*"})
    except Exception as e:
        logging.error(f"get_pdf_definitif error: {e}")
        return Response(content=str(e).encode(), status_code=500)


# ── MISSION CLIENT ─────────────────────────────────────────

@app.get("/pebepc/mission/{token}")
def get_mission(token: str):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id", "name", "start", "x_studio_adresse_du_bien",
                        "x_studio_informations_sur_le_bien", "x_studio_statut_draft",
                        "x_studio_remarques_client", "x_studio_pdf_provisoire"], "limit": 1})
        if not events:
            return {"success": False, "error": "Mission introuvable"}
        ev    = events[0]
        infos = ev.get("x_studio_informations_sur_le_bien", "") or ""
        type_bien = superficie = client_nom = ""
        tm = re.search(r"Type\s*:\s*(.+)", infos)
        if tm: type_bien = tm.group(1).strip()
        sm = re.search(r"Superficie\s*:\s*(.+)", infos)
        if sm: superficie = sm.group(1).strip()
        mand = infos.split("MANDATAIRE")
        if len(mand) > 1:
            nm = re.search(r"Nom\s*:\s*(.+)", mand[1])
            if nm: client_nom = nm.group(1).strip()
        return {
            "success": True,
            "mission": {
                "id":         ev["id"],
                "name":       ev["name"],
                "start":      ev.get("start", ""),
                "adresse":    ev.get("x_studio_adresse_du_bien", ""),
                "type_bien":  type_bien,
                "superficie": superficie,
                "client_nom": client_nom,
                "statut":     str(ev.get("x_studio_statut_draft") or "false"),
                "remarques":  ev.get("x_studio_remarques_client", "") or "",
                "has_pdf":    bool(ev.get("x_studio_pdf_provisoire"))
            }
        }
    except Exception as e:
        logging.error(f"get_mission error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/mission/{token}/accept")
def accept_mission(token: str):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id"], "limit": 1})
        if not events:
            return {"success": False, "error": "Mission introuvable"}
        event_id = events[0]["id"]
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write",
            [[event_id], {"x_studio_statut_draft": "draft_accepted"}])

        infos      = get_mission_info(uid, models, event_id)
        adresse    = infos.get("adresse", "")
        client_nom = infos.get("nom", "Le client")
        subject    = "PEB provisoire accepte par le client"
        body_html  = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#059669,#10B981);padding:24px 28px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.2rem;margin:0;">Le client a accepte le PEB provisoire</h1>
    </div>
    <div style="background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;"><strong>{client_nom}</strong> a accepte le PEB provisoire pour :</p>
        <p style="background:#f0fdf4;padding:12px;border-radius:8px;color:#16a34a;font-weight:bold;">{adresse}</p>
        <p style="color:#374151;">Vous pouvez maintenant envoyer le PEB definitif depuis le dashboard.</p>
        <div style="text-align:center;margin:20px 0;">
            <a href="{SITE_URL}/peb-dashboard" style="background:#1B3A8C;color:#fff;padding:12px 28px;border-radius:999px;text-decoration:none;font-weight:bold;">Voir le dashboard</a>
        </div>
    </div>
</div>"""
        send_odoo_mail(uid, models, ODOO_USER, subject, body_html)
        _hist(uid, models, event_id, "accepted", "✅ Rapport provisoire validé par le client")
        logging.info(f"Mission {event_id} acceptee")
        return {"success": True}
    except Exception as e:
        logging.error(f"accept_mission error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/mission/{token}/refuse")
def refuse_mission(token: str, req: RefuseRequest):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id"], "limit": 1})
        if not events:
            return {"success": False, "error": "Mission introuvable"}
        event_id = events[0]["id"]
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write",
            [[event_id], {
                "x_studio_statut_draft":     "draft_refused",
                "x_studio_remarques_client": req.remarques or ""
            }])

        infos      = get_mission_info(uid, models, event_id)
        adresse    = infos.get("adresse", "")
        client_nom = infos.get("nom", "Le client")
        remarques  = req.remarques or "Aucune remarque fournie."
        subject    = "PEB provisoire refuse par le client"
        body_html  = f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#DC2626,#EF4444);padding:24px 28px;border-radius:12px 12px 0 0;">
        <h1 style="color:#fff;font-size:1.2rem;margin:0;">Le client a refuse le PEB provisoire</h1>
    </div>
    <div style="background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;"><strong>{client_nom}</strong> a refuse le PEB provisoire pour :</p>
        <p style="background:#fef2f2;padding:12px;border-radius:8px;color:#dc2626;font-weight:bold;">{adresse}</p>
        <p style="color:#374151;font-weight:700;">Remarques du client :</p>
        <p style="background:#fff8e7;padding:12px;border-radius:8px;color:#92610a;border:1px solid #f9ca66;">{remarques}</p>
        <p style="color:#374151;">Apportez les corrections et renvoyez un nouveau PEB provisoire.</p>
        <div style="text-align:center;margin:20px 0;">
            <a href="{SITE_URL}/peb-dashboard" style="background:#1B3A8C;color:#fff;padding:12px 28px;border-radius:999px;text-decoration:none;font-weight:bold;">Voir le dashboard</a>
        </div>
    </div>
</div>"""
        send_odoo_mail(uid, models, ODOO_USER, subject, body_html)
        _hist(uid, models, event_id, "refused", "❌ Rapport provisoire refusé par le client — remarques : " + (req.remarques or "aucune"))
        logging.info(f"Mission {event_id} refusee")
        return {"success": True}
    except Exception as e:
        logging.error(f"refuse_mission error: {e}")
        return {"success": False, "error": str(e)}


# ── CHAT CLIENT ────────────────────────────────────────────

CHARLOTTE_PARTNER_ID = 12  # res.partner id de Charlotte


@app.get("/pebepc/chat/{token}")
def get_chat(token: str):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id"], "limit": 1})
        if not events:
            return {"success": False, "error": "Mission introuvable"}
        event_id = events[0]["id"]

        msgs = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "mail.message", "search_read",
            [[["model", "=", "calendar.event"], ["res_id", "=", event_id],
              ["message_type", "in", ["comment", "email"]]]],
            {"fields": ["id", "author_id", "body", "date"], "order": "date asc", "limit": 100})

        staff = _expert_partner_ids(uid, models) | {CHARLOTTE_PARTNER_ID}
        result = []
        for msg in (msgs or []):
            aid = msg.get("author_id")
            result.append({
                "id":        msg["id"],
                "author":    aid[1] if aid else "Inconnu",
                "is_expert": bool(aid and aid[0] in staff),
                "body":      msg.get("body", ""),
                "date":      msg.get("date", "")
            })
        return {"success": True, "messages": result}
    except Exception as e:
        logging.error(f"get_chat error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/chat/{token}")
def post_chat(token: str, req: ChatRequest):
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id", "partner_ids"], "limit": 1})
        if not events:
            return {"success": False, "error": "Mission introuvable"}
        event_id    = events[0]["id"]
        partner_ids = events[0].get("partner_ids", [])

        # Partenaire client = premier partenaire qui n'est pas Charlotte
        staff = _expert_partner_ids(uid, models) | {CHARLOTTE_PARTNER_ID}
        client_partner_id = next((p for p in partner_ids if p not in staff), None)

        kwargs = {"body": req.message, "message_type": "comment", "subtype_xmlid": "mail.mt_comment"}
        if client_partner_id:
            kwargs["author_id"] = client_partner_id

        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "message_post",
            [[event_id]], kwargs)
        return {"success": True}
    except Exception as e:
        logging.error(f"post_chat error: {e}")
        return {"success": False, "error": str(e)}


# ── AUTH CLIENT ────────────────────────────────────────────

import hashlib, secrets as _secrets

def _hash_pwd(password: str, salt: str) -> str:
    return hashlib.sha256((salt + password).encode()).hexdigest()


@app.get("/pebepc/client/check-email")
def check_email(email: str):
    try:
        if not email or "@" not in email:
            return {"success": False, "error": "Email invalide"}
        uid, models = odoo_connect()
        partners = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
            [[["email", "=ilike", email.strip()], ["active", "=", True]]],
            {"fields": ["id", "name", "x_client_pwd_hash"], "order": "id asc", "limit": 1})
        if not partners:
            return {"success": False, "error": "Aucun dossier PEB associé à cet email."}
        has_password = bool(partners[0].get("x_client_pwd_hash"))
        return {"success": True, "has_password": has_password}
    except Exception as e:
        logging.error(f"check_email error: {e}")
        return {"success": False, "error": str(e)}


class AuthRequest(BaseModel):
    email: str
    password: str


@app.post("/pebepc/client/login")
def client_login(req: AuthRequest):
    try:
        uid, models = odoo_connect()
        partners = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
            [[["email", "=ilike", req.email.strip()], ["active", "=", True]]],
            {"fields": ["id", "name", "x_client_pwd_hash"], "order": "id asc", "limit": 1})
        if not partners:
            return {"success": False, "error": "Email introuvable."}
        partner = partners[0]
        stored = partner.get("x_client_pwd_hash") or ""
        if not stored:
            return {"success": False, "error": "Aucun mot de passe défini. Créez-en un d'abord."}
        try:
            salt, hashed = stored.split(":", 1)
        except ValueError:
            return {"success": False, "error": "Données corrompues, contactez le support."}
        if _hash_pwd(req.password, salt) != hashed:
            return {"success": False, "error": "Mot de passe incorrect."}
        # Retourner les missions
        partner_ids_all = [p["id"] for p in models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
            [[["email", "=ilike", req.email.strip()], ["active", "=", True]]],
            {"fields": ["id"], "limit": 10})]
        missions = _fetch_missions(uid, models, partner_ids_all)
        return {"success": True, "name": partner["name"], "missions": missions}
    except Exception as e:
        logging.error(f"client_login error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/client/set-password")
def client_set_password(req: AuthRequest):
    try:
        if len(req.password) < 6:
            return {"success": False, "error": "Mot de passe trop court (min. 6 caractères)."}
        uid, models = odoo_connect()
        partners = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
            [[["email", "=ilike", req.email.strip()], ["active", "=", True]]],
            {"fields": ["id", "name", "x_client_pwd_hash"], "order": "id asc", "limit": 1})
        if not partners:
            return {"success": False, "error": "Email introuvable."}
        partner = partners[0]
        if partner.get("x_client_pwd_hash"):
            return {"success": False, "error": "Un mot de passe existe déjà. Utilisez la connexion normale."}
        salt = _secrets.token_hex(16)
        hashed = _hash_pwd(req.password, salt)
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "write",
            [[partner["id"]], {"x_client_pwd_hash": salt + ":" + hashed}])
        partner_ids_all = [p["id"] for p in models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
            [[["email", "=ilike", req.email.strip()], ["active", "=", True]]],
            {"fields": ["id"], "limit": 10})]
        missions = _fetch_missions(uid, models, partner_ids_all)
        return {"success": True, "name": partner["name"], "missions": missions}
    except Exception as e:
        logging.error(f"client_set_password error: {e}")
        return {"success": False, "error": str(e)}


def _fetch_missions(uid, models, partner_ids):
    events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
        [[["partner_ids", "in", partner_ids], ["active", "=", True]]],
        {"fields": ["id", "name", "start", "x_studio_adresse_du_bien",
                    "x_studio_informations_sur_le_bien", "x_studio_statut_draft",
                    "x_studio_client_token", "x_studio_pdf_provisoire",
                    "x_studio_pdf_definitif"],
         "order": "start desc", "limit": 50})
    statut_map = {
        "false":          {"label": "En attente",       "color": "#3B82F6"},
        "none":           {"label": "En attente",       "color": "#3B82F6"},
        "draft_sent":     {"label": "PEB provisoire",   "color": "#F59E0B"},
        "draft_refused":  {"label": "PEB refusé",       "color": "#EF4444"},
        "draft_accepted": {"label": "PEB accepté",      "color": "#10B981"},
        "closed":         {"label": "Dossier clôturé",  "color": "#6B7280"},
    }
    missions = []
    for ev in (events or []):
        infos = ev.get("x_studio_informations_sur_le_bien", "") or ""
        name = ev.get("name", "") or ""
        type_bien = superficie = ""
        tm = re.search(r"Type\s*:\s*(.+)", infos)
        if tm: type_bien = tm.group(1).strip()
        sm = re.search(r"Superficie\s*:\s*(.+)", infos)
        if sm: superficie = sm.group(1).strip()
        statut_raw = str(ev.get("x_studio_statut_draft") or "false")
        si = statut_map.get(statut_raw, {"label": statut_raw, "color": "#6B7280"})
        is_express = "EXPRESS" in name or "EXPRESS : Oui" in infos or "EXPRESS" in infos
        if "PEB + Certificat" in infos or "[PEB + Él" in name or "[PEB + El" in name:
            type_service = "pack"
        elif "Certificat Electrique" in infos and "PEB" not in infos.split("SERVICE")[-1]:
            type_service = "electrique"
        else:
            type_service = "peb"
        missions.append({
            "id": ev["id"], "name": name,
            "start": ev.get("start", ""),
            "adresse": ev.get("x_studio_adresse_du_bien", "") or "",
            "type_bien": type_bien, "superficie": superficie,
            "statut": statut_raw, "statut_label": si["label"], "statut_color": si["color"],
            "token": ev.get("x_studio_client_token") or "",
            "has_pdf": bool(ev.get("x_studio_pdf_provisoire")),
            "has_pdf_final": bool(ev.get("x_studio_pdf_definitif")),
            "express": is_express,
            "type_service": type_service,
        })
    return missions


# ── DASHBOARD CLIENT ───────────────────────────────────────

@app.get("/pebepc/client/missions")
def get_client_missions(email: str):
    try:
        if not email or "@" not in email:
            return {"success": False, "error": "Email invalide"}
        uid, models = odoo_connect()

        # Find partner by email
        partners = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "res.partner", "search_read",
            [[["email", "=ilike", email.strip()]]],
            {"fields": ["id", "name"], "limit": 5})
        if not partners:
            return {"success": True, "client_name": "", "missions": []}

        partner_ids = [p["id"] for p in partners]
        client_name = partners[0]["name"]

        # Find all events where this partner is attendee
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["partner_ids", "in", partner_ids], ["active", "=", True]]],
            {"fields": ["id", "name", "start", "x_studio_adresse_du_bien",
                        "x_studio_informations_sur_le_bien", "x_studio_statut_draft",
                        "x_studio_client_token", "x_studio_pdf_provisoire",
                        "x_studio_pdf_definitif"],
             "order": "start desc", "limit": 50})

        missions = []
        for ev in (events or []):
            infos     = ev.get("x_studio_informations_sur_le_bien", "") or ""
            type_bien = superficie = ""
            tm = re.search(r"Type\s*:\s*(.+)", infos)
            if tm: type_bien = tm.group(1).strip()
            sm = re.search(r"Superficie\s*:\s*(.+)", infos)
            if sm: superficie = sm.group(1).strip()

            statut_raw = str(ev.get("x_studio_statut_draft") or "false")
            statut_map = {
                "false":          {"label": "En attente",        "color": "#3B82F6"},
                "none":           {"label": "En attente",        "color": "#3B82F6"},
                "draft_sent":     {"label": "PEB provisoire",    "color": "#F59E0B"},
                "draft_refused":  {"label": "PEB refusé",        "color": "#EF4444"},
                "draft_accepted": {"label": "PEB accepté",       "color": "#10B981"},
                "closed":         {"label": "Dossier clôturé",   "color": "#6B7280"},
            }
            statut_info = statut_map.get(statut_raw, {"label": statut_raw, "color": "#6B7280"})

            token = ev.get("x_studio_client_token") or ""
            missions.append({
                "id":         ev["id"],
                "name":       ev["name"],
                "start":      ev.get("start", ""),
                "adresse":    ev.get("x_studio_adresse_du_bien", "") or "",
                "type_bien":  type_bien,
                "superficie": superficie,
                "statut":     statut_raw,
                "statut_label": statut_info["label"],
                "statut_color": statut_info["color"],
                "token":      token,
                "has_pdf":    bool(ev.get("x_studio_pdf_provisoire")),
                "has_pdf_final": bool(ev.get("x_studio_pdf_definitif")),
            })

        return {"success": True, "client_name": client_name, "missions": missions}
    except Exception as e:
        logging.error(f"get_client_missions error: {e}")
        return {"success": False, "error": str(e)}


# ── DOCUMENTS MISSION ─────────────────────────────────────

ALLOWED_MIME = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/heic": "heic",
    "image/heif": "heif",
    "image/webp": "webp",
}
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 Mo


def _get_event_id_by_token(uid, models, token):
    events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
        [[["x_studio_client_token", "=", token], ["active", "=", True]]],
        {"fields": ["id"], "limit": 1})
    return events[0]["id"] if events else None


_UNIT_RE = re.compile(r"PEB\s+(provisoire|d[ée]finitif)\s*-\s*(Bien|Appartement)\s*(\d+)\s*(?:\((.*)\))?", re.I)


@app.get("/pebepc/mission/{token}/units")
def list_units(token: str):
    """PDF envoyés bien par bien (ou appartement par appartement) : le plus récent de chaque type."""
    try:
        uid, models = odoo_connect()
        event_id = _get_event_id_by_token(uid, models, token)
        if not event_id:
            return {"success": False, "error": "Mission introuvable"}
        atts = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.attachment", "search_read",
            [[["res_model", "=", "calendar.event"], ["res_id", "=", event_id], ["mimetype", "=", "application/pdf"]]],
            {"fields": ["id", "name", "create_date"], "order": "create_date asc", "limit": 300})
        units = {}
        for a in atts:
            m = _UNIT_RE.search(a.get("name") or "")
            if not m:
                continue
            n = int(m.group(3))
            u = units.setdefault(n, {"n": n, "label": f"{m.group(2).capitalize()} {n}", "detail": "", "prov": None, "def": None})
            if m.group(4):
                u["detail"] = m.group(4).strip()
            kind = "prov" if m.group(1).lower().startswith("prov") else "def"
            u[kind] = {"id": a["id"], "date": a.get("create_date", "")}
        ev = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_facture_liee"]})
        pay = _pp_paid(uid, models, ev[0]) if ev else {"paid": True, "url": "", "amount": 0}
        return {"success": True, "units": [units[k] for k in sorted(units)],
                "final_paid": pay["paid"], "pay_url": pay["url"], "amount_due": pay["amount"]}
    except Exception as e:
        logging.error(f"list_units error: {e}")
        return {"success": False, "error": str(e)}


@app.get("/pebepc/mission/{token}/documents")
def list_documents(token: str):
    try:
        uid, models = odoo_connect()
        event_id = _get_event_id_by_token(uid, models, token)
        if not event_id:
            return {"success": False, "error": "Mission introuvable"}
        atts = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.attachment", "search_read",
            [[["res_model", "=", "calendar.event"], ["res_id", "=", event_id]]],
            {"fields": ["id", "name", "mimetype", "file_size", "create_date", "create_uid"],
             "order": "create_date desc", "limit": 100})
        docs = []
        ev = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_facture_liee"]})
        final_locked = bool(ev) and not _pp_paid(uid, models, ev[0])["paid"]
        for a in atts:
            nm = (a.get("name") or "").lower()
            mt = (a.get("mimetype") or "").lower()
            # Pas les invitations agenda d'Odoo (.ics)
            if nm.endswith(".ics") or "calendar" in mt:
                continue
            # Rapport définitif masqué tant que la facture n'est pas payée
            if final_locked and re.match(r"\s*peb\s+d[ée]finitif", nm):
                continue
            cu = a.get("create_uid")
            author = cu[1] if (cu and isinstance(cu, list)) else ""
            docs.append({
                "id": a["id"],
                "name": a["name"] or "",
                "mimetype": a.get("mimetype", ""),
                "size": a.get("file_size", 0),
                "date": a.get("create_date", ""),
                "author": author,
            })
        return {"success": True, "documents": docs}
    except Exception as e:
        logging.error(f"list_documents error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/mission/{token}/documents")
async def upload_document(token: str, file: UploadFile = File(...), author: str = Form(default="")):
    try:
        mime = (file.content_type or "").split(";")[0].strip()
        if mime not in ALLOWED_MIME:
            return {"success": False, "error": f"Type non autorisé ({mime}). Utilisez PDF, JPG, PNG ou HEIC."}
        data = await file.read()
        if not data:
            return {"success": False, "error": "Fichier vide."}
        if len(data) > MAX_FILE_SIZE:
            return {"success": False, "error": "Fichier trop grand (max 20 Mo)."}
        uid, models = odoo_connect()
        event_id = _get_event_id_by_token(uid, models, token)
        if not event_id:
            return {"success": False, "error": "Mission introuvable"}
        att_id = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.attachment", "create", [{
            "name": file.filename or f"document.{ALLOWED_MIME.get(mime, 'bin')}",
            "res_model": "calendar.event",
            "res_id": event_id,
            "datas": base64.b64encode(data).decode(),
            "mimetype": mime,
            "description": f"Chargé par {author}" if author else "Chargé via portail client",
        }])
        return {"success": True, "id": att_id, "name": file.filename}
    except Exception as e:
        logging.error(f"upload_document error: {e}")
        return {"success": False, "error": str(e)}


def _content_disposition(kind, fname):
    """En-tête de téléchargement compatible avec les noms accentués / tirets (– é ²…) : nom ASCII + nom UTF-8."""
    import unicodedata
    from urllib.parse import quote
    ascii_name = unicodedata.normalize("NFKD", fname).encode("ascii", "ignore").decode("ascii")
    ascii_name = re.sub(r'[^A-Za-z0-9._ ()-]+', "_", ascii_name).strip() or "document.pdf"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(fname, safe='')}"


@app.get("/pebepc/mission/{token}/documents/{attachment_id}")
def download_document(token: str, attachment_id: int, inline: int = 0):
    try:
        uid, models = odoo_connect()
        event_id = _get_event_id_by_token(uid, models, token)
        if not event_id:
            return Response(content=b"Mission introuvable", status_code=404)
        atts = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.attachment", "search_read",
            [[["id", "=", attachment_id], ["res_model", "=", "calendar.event"], ["res_id", "=", event_id]]],
            {"fields": ["id", "name", "mimetype", "datas"]})
        if not atts:
            return Response(content=b"Document introuvable", status_code=404)
        a = atts[0]
        if re.match(r"\s*peb\s+d[ée]finitif", a.get("name") or "", re.I):
            ev = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_facture_liee"]})
            if ev and not _pp_paid(uid, models, ev[0])["paid"]:
                return _pp_locked_page(token)
        raw = a.get("datas")
        if not raw:
            return Response(content=b"Document vide", status_code=404)
        fname = a.get("name") or "document"
        return Response(
            content=base64.b64decode(raw),
            media_type=a.get("mimetype", "application/octet-stream"),
            headers={"Content-Disposition": _content_disposition("inline" if inline else "attachment", fname),
                     "Access-Control-Allow-Origin": "*"},
        )
    except Exception as e:
        logging.error(f"download_document error: {e}")
        return Response(content=str(e).encode(), status_code=500)


# ── VUE EXPERT ─────────────────────────────────────────────

@app.get("/pebepc/expert/mission/{token}")
def get_expert_mission(token: str):
    """Full mission details for the expert view (not exposed to clients)."""
    try:
        uid, models = odoo_connect()
        events = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read",
            [[["x_studio_client_token", "=", token], ["active", "=", True]]],
            {"fields": ["id", "name", "start", "stop",
                        "x_studio_adresse_du_bien", "x_studio_informations_sur_le_bien",
                        "x_studio_statut_draft", "x_studio_remarques_client",
                        "x_studio_pdf_provisoire", "x_studio_pdf_definitif",
                        "partner_ids"], "limit": 1})
        if not events:
            return {"success": False, "error": "Mission introuvable"}
        ev    = events[0]
        infos = ev.get("x_studio_informations_sur_le_bien", "") or ""
        name  = ev.get("name", "") or ""

        # Parse fields from x_infos
        def _field(label, text):
            m = re.search(rf"{label}\s*:\s*(.+)", text)
            return m.group(1).strip() if m else ""

        type_bien  = _field("Type", infos)
        superficie = _field("Superficie", infos)

        mand_section = infos.split("MANDATAIRE")[1] if "MANDATAIRE" in infos else ""
        client_nom   = _field("Nom", mand_section)
        client_tel   = _field("Tel", mand_section)
        client_email = _field("Email", mand_section)

        # Contact place (agence / propriétaire)
        gestion = "Agence" if infos.startswith("AGENCE") else "Propriétaire"
        bien_section   = infos.split("\nBIEN")[0] if "\nBIEN" in infos else ""
        place_nom  = _field("Nom", bien_section)
        place_tel  = _field("Tel", bien_section)
        place_email = _field("Email", bien_section)

        is_express = "EXPRESS" in name or "EXPRESS" in infos
        if "[PEB + Él" in name or "PEB + Certificat" in infos:
            type_service = "pack"
        elif "Certificat Electrique" in infos and "PEB + Certificat" not in infos:
            type_service = "electrique"
        else:
            type_service = "peb"

        statut_map = {
            "false": "En attente", "none": "En attente",
            "draft_sent": "PEB provisoire", "draft_refused": "PEB refusé",
            "draft_accepted": "PEB accepté", "closed": "Dossier clôturé",
        }
        statut_raw = str(ev.get("x_studio_statut_draft") or "false")

        # Retrieve attachments for this event
        attachments = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.attachment", "search_read",
            [[["res_model", "=", "calendar.event"], ["res_id", "=", ev["id"]]]],
            {"fields": ["id", "name", "mimetype", "file_size", "create_date", "create_uid"],
             "order": "create_date desc", "limit": 50})

        docs = [{
            "id": a["id"],
            "name": a["name"],
            "mimetype": a.get("mimetype", ""),
            "size": a.get("file_size", 0),
            "date": a.get("create_date", ""),
            "author": a["create_uid"][1] if isinstance(a.get("create_uid"), (list, tuple)) else "",
        } for a in (attachments or [])]

        return {
            "success": True,
            "mission": {
                "id":           ev["id"],
                "name":         name,
                "start":        ev.get("start", ""),
                "stop":         ev.get("stop", ""),
                "adresse":      ev.get("x_studio_adresse_du_bien", "") or "",
                "type_bien":    type_bien,
                "superficie":   superficie,
                "gestion":      gestion,
                "client_nom":   client_nom,
                "client_tel":   client_tel,
                "client_email": client_email,
                "place_nom":    place_nom,
                "place_tel":    place_tel,
                "place_email":  place_email,
                "statut":       statut_raw,
                "statut_label": statut_map.get(statut_raw, statut_raw),
                "remarques":    ev.get("x_studio_remarques_client", "") or "",
                "has_pdf":      bool(ev.get("x_studio_pdf_provisoire")),
                "has_pdf_final": bool(ev.get("x_studio_pdf_definitif")),
                "express":      is_express,
                "type_service": type_service,
                "infos_raw":    infos,
            },
            "documents": docs,
        }
    except Exception as e:
        logging.error(f"get_expert_mission error: {e}")
        return {"success": False, "error": str(e)}


# ── Hub admin auth ────────────────────────────────────────────
import jwt as _jwt, datetime as _dt

HUB_TOKEN          = "pebepc_hub_2025_xK9m"
HUB_ADMIN_EMAIL    = os.environ.get("HUB_ADMIN_EMAIL", "")
HUB_ADMIN_PASSWORD = os.environ.get("HUB_ADMIN_PASSWORD", "")
JWT_SECRET         = os.environ.get("JWT_SECRET", "peb-pulse-secret")


class AdminLoginRequest(BaseModel):
    email: str
    password: str


@app.post("/api/auth/login")
def admin_login(body: AdminLoginRequest):
    if body.email != HUB_ADMIN_EMAIL or body.password != HUB_ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Identifiants incorrects")
    token = _jwt.encode(
        {"sub": body.email, "exp": _dt.datetime.utcnow() + _dt.timedelta(hours=24)},
        JWT_SECRET, algorithm="HS256"
    )
    return {"token": token, "email": body.email}


def _make_admin_jwt() -> str:
    """Génère un JWT admin côté serveur — les credentials ne quittent jamais Python."""
    return _jwt.encode(
        {"sub": HUB_ADMIN_EMAIL, "exp": _dt.datetime.utcnow() + _dt.timedelta(hours=24)},
        JWT_SECRET, algorithm="HS256"
    )


@app.get("/hub/login", response_class=HTMLResponse)
def hub_login(token: str = Query(...)):
    if token != HUB_TOKEN:
        return RedirectResponse(url=f"{SITE_URL}/web/login", status_code=302)
    jwt_token = _make_admin_jwt()
    return HTMLResponse(content=f"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8"/>
  <title>Connexion...</title>
  <style>
    body{{font-family:system-ui,sans-serif;display:flex;flex-direction:column;align-items:center;
         justify-content:center;height:100vh;margin:0;background:#0E2949;color:#fff;gap:14px;}}
    .dot{{width:10px;height:10px;border-radius:50%;background:#ED6C23;animation:p 1.2s infinite;}}
    @keyframes p{{0%,100%{{opacity:.3}}50%{{opacity:1}}}}
    p{{font-size:1rem;opacity:.75;}}
  </style>
</head>
<body>
  <div class="dot"></div>
  <p>Connexion en cours...</p>
  <script>
    localStorage.setItem('peb_token', {repr(jwt_token)});
    localStorage.setItem('peb_user', JSON.stringify({{email: {repr(HUB_ADMIN_EMAIL)}}}));
    window.location.href = '{SITE_URL}';
  </script>
</body>
</html>""")


# ── MCP (monté en dernier pour ne pas intercepter les routes ci-dessus) ──

# ══ RAPPORT DÉFINITIF : DISPONIBLE APRÈS PAIEMENT ═══════════════════════════
# Toutes les heures : missions clôturées avec PDF définitif et facture liée.
#  - non payée : e-mail « rapport prêt, disponible après paiement » (une fois), puis
#    3 rappels maximum, un tous les 5 jours ouvrables (copie à Charlotte), puis alerte à Charlotte ;
#  - payée (après l'e-mail « prêt ») : e-mail « votre rapport est disponible ».
# Le suivi est noté dans l'historique de la mission avec des repères [pp:...].
PP_MAX_RAPPELS = 3
PP_JOURS_OUVRABLES = 5
PP_CC = "charlotte@pebpulse.be"
PP_RECUL_JOURS = 120   # dossiers clôturés pris en compte (RDV des 120 derniers jours)


def _pp_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Brussels"))
    except Exception:
        return datetime.now(timezone.utc) + timedelta(hours=1)


def _pp_jours_ouvrables(depuis, jusqua):
    """Nombre de jours ouvrables (lun.–ven.) après `depuis`, jusqu'à `jusqua` inclus (dates)."""
    n, d = 0, depuis
    while d < jusqua:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _pp_paid(uid, models, ev):
    """État de la facture liée : payée ?, lien de paiement (portail) et montant dû."""
    link = ev.get("x_studio_facture_liee")
    if not (isinstance(link, (list, tuple)) and link):
        return {"paid": True, "url": "", "amount": 0, "posted": False, "none": True}
    inv = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "account.move", "read", [[link[0]]],
        {"fields": ["id", "state", "payment_state", "amount_residual", "access_url", "access_token"]})
    if not inv or inv[0].get("state") == "cancel":
        return {"paid": True, "url": "", "amount": 0, "posted": False, "none": True}
    inv = inv[0]
    paid = inv.get("payment_state") in ("paid", "in_payment", "reversed")
    url = ""
    if inv.get("state") == "posted" and inv.get("access_url"):
        tok = inv.get("access_token")
        if not tok:
            tok = secrets.token_urlsafe(24)
            try:
                models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "account.move", "write", [[inv["id"]], {"access_token": tok}])
            except Exception as e:
                logging.warning(f"access_token facture {inv['id']}: {e}")
                tok = ""
        url = f"{SITE_URL}{inv['access_url']}" + (f"?access_token={tok}" if tok else "")
    return {"paid": paid, "url": url, "amount": float(inv.get("amount_residual") or 0.0),
            "posted": inv.get("state") == "posted", "none": False}


def _pp_locked_page(token):
    return HTMLResponse(status_code=402, content=f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Rapport disponible après paiement</title></head>
<body style="font-family:Arial,sans-serif;background:#f4f6fb;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;">
<div style="background:#fff;border-radius:16px;padding:32px;max-width:460px;text-align:center;box-shadow:0 8px 30px rgba(28,80,142,.12);">
<div style="font-size:2.2rem;">🔒</div><h2 style="color:#1C508E;">Votre rapport définitif est prêt</h2>
<p style="color:#475569;">Il sera disponible au téléchargement dès réception du paiement de votre facture.</p>
<a href="{SITE_URL}/peb-pulse-token?token={token}" style="display:inline-block;margin-top:12px;background:#1C508E;color:#fff;padding:12px 20px;border-radius:10px;text-decoration:none;font-weight:bold;">Retour à mon dossier</a>
</div></body></html>""")


def _pp_mark(uid, models, event_id, tag, texte):
    try:
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "message_post", [[event_id]],
            {"body": f"{texte} [pp:{tag}]", "message_type": "comment", "subtype_xmlid": "mail.mt_note"})
    except Exception as e:
        logging.warning(f"_pp_mark {event_id} {tag}: {e}")


def _hist(uid, models, event_id, tag, texte):
    """Journal de la mission (affiché dans l'historique du dashboard)."""
    try:
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "message_post", [[event_id]],
            {"body": f"{texte} [hist:{tag}]", "message_type": "comment", "subtype_xmlid": "mail.mt_note"})
    except Exception as e:
        logging.warning(f"_hist {event_id} {tag}: {e}")


def _pp_mail_html(titre, couleur, client_nom, adresse, lignes, bouton_url="", bouton_txt=""):
    btn = (f"<div style='text-align:center;margin:26px 0;'><a href='{bouton_url}' style='background:{couleur};color:#fff;"
           f"padding:14px 22px;border-radius:12px;text-decoration:none;font-weight:bold;display:inline-block;'>{bouton_txt}</a></div>") if bouton_url else ""
    corps = "".join(f"<p style='color:#374151;'>{l}</p>" for l in lignes)
    return f"""<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">
    <div style="background:{couleur};padding:26px 32px;border-radius:12px 12px 0 0;"><h1 style="color:#fff;font-size:1.3rem;margin:0;">{titre}</h1></div>
    <div style="background:#fff;padding:26px 32px;border:1px solid #e5e7eb;border-radius:0 0 12px 12px;">
        <p style="color:#374151;">Bonjour <strong>{client_nom}</strong>,</p>
        <p style="background:#f0f4ff;padding:12px;border-radius:8px;color:#1C508E;font-weight:bold;">{adresse}</p>
        {corps}{btn}
        <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;"/>{SIGNATURE_HTML}
    </div></div>"""


def _pp_process(uid, models, ev, marks, now, envoi_ok):
    """Traite une mission clôturée. marks : {tag: date}. envoi_ok : heures ouvrables pour les e-mails « prêt » / rappels."""
    eid, token = ev["id"], ev.get("x_studio_client_token") or ""
    pay = _pp_paid(uid, models, ev)
    if pay["none"]:
        return
    info = get_mission_info(uid, models, eid) or {}
    m = EMAIL_RE.search(info.get("email") or "") or EMAIL_RE.search(ev.get("x_studio_informations_sur_le_bien") or "")
    email = m.group(0).lower() if m else ""
    if not email:
        return
    nom, adresse = info.get("nom") or "", info.get("adresse") or ""
    dossier = f"{SITE_URL}/peb-pulse-token?token={token}" if token else ""
    montant = f"{pay['amount']:.2f} €".replace(".", ",")

    if pay["paid"]:
        if "pret" in marks and "paye" not in marks:
            send_odoo_mail(uid, models, email, "Votre rapport PEB définitif est disponible",
                _pp_mail_html("Votre rapport PEB définitif est disponible", "#10B981", nom, adresse,
                    ["Merci pour votre paiement. Votre rapport PEB <strong>définitif</strong> est maintenant disponible."],
                    dossier, "Télécharger mon rapport définitif"))
            _pp_mark(uid, models, eid, "paye", "Facture payée : rapport définitif envoyé au client.")
        return

    if not envoi_ok:
        return
    if "pret" not in marks:
        send_odoo_mail(uid, models, email, "Votre rapport PEB définitif est prêt",
            _pp_mail_html("Votre rapport PEB définitif est prêt", "#1C508E", nom, adresse,
                ["Votre rapport PEB <strong>définitif</strong> est prêt.",
                 f"Il sera disponible au téléchargement dès réception du paiement de votre facture ({montant})."],
                pay["url"] or dossier, "Payer ma facture" if pay["url"] else "Voir mon dossier"))
        _pp_mark(uid, models, eid, "pret", f"Rapport définitif prêt : e-mail envoyé au client, en attente du paiement ({montant}).")
        return

    rappels = sorted(int(t.split(":")[1]) for t in marks if t.startswith("rappel:"))
    n = rappels[-1] if rappels else 0
    dernier = marks.get(f"rappel:{n}") if n else marks.get("pret")
    if not dernier or _pp_jours_ouvrables(dernier, now.date()) < PP_JOURS_OUVRABLES:
        return
    if n < PP_MAX_RAPPELS:
        k = n + 1
        html = _pp_mail_html(f"Rappel : votre rapport PEB définitif vous attend", "#ED6C23", nom, adresse,
            [f"Votre rapport PEB <strong>définitif</strong> est prêt, mais nous n'avons pas encore reçu le paiement de votre facture ({montant}).",
             "Il sera disponible au téléchargement dès réception du paiement."],
            pay["url"] or dossier, "Payer ma facture" if pay["url"] else "Voir mon dossier")
        send_odoo_mail(uid, models, email, f"Rappel : votre rapport PEB définitif vous attend ({k}/{PP_MAX_RAPPELS})", html)
        send_odoo_mail(uid, models, PP_CC, f"[Copie] Rappel {k}/{PP_MAX_RAPPELS} envoyé à {nom or email} — {adresse}", html)
        _pp_mark(uid, models, eid, f"rappel:{k}", f"Rappel de paiement {k}/{PP_MAX_RAPPELS} envoyé au client ({montant}).")
    elif "alerte" not in marks:
        send_odoo_mail(uid, models, PP_CC, f"À relancer : {nom or email} n'a pas payé après {PP_MAX_RAPPELS} rappels",
            _pp_mail_html("Facture toujours impayée", "#EF4444", "Charlotte", adresse,
                [f"{nom or email} ({email}) n'a pas payé sa facture ({montant}) après {PP_MAX_RAPPELS} rappels automatiques.",
                 "Les rappels automatiques sont terminés : à relancer manuellement."], pay["url"], "Voir la facture"))
        _pp_mark(uid, models, eid, "alerte", f"{PP_MAX_RAPPELS} rappels sans paiement : alerte envoyée à Charlotte.")


def run_payment_job(event_ids=None, force=False):
    try:
        uid, models = odoo_connect()
        now = _pp_now()
        envoi_ok = force or (now.weekday() < 5 and 8 <= now.hour < 19)
        dom = [["active", "=", True], ["x_studio_statut_draft", "=", "closed"],
               ["x_studio_pdf_definitif", "!=", False], ["x_studio_facture_liee", "!=", False]]
        if event_ids:
            dom.append(["id", "in", list(event_ids)])
        else:
            dom.append(["start", ">=", (datetime.now(timezone.utc) - timedelta(days=PP_RECUL_JOURS)).strftime("%Y-%m-%d %H:%M:%S")])
        evs = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "search_read", [dom],
            {"fields": ["id", "x_studio_facture_liee", "x_studio_client_token", "x_studio_informations_sur_le_bien"], "limit": 500})
        if not evs:
            return 0
        msgs = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "mail.message", "search_read",
            [[["model", "=", "calendar.event"], ["res_id", "in", [e["id"] for e in evs]], ["body", "ilike", "[pp:"]]],
            {"fields": ["res_id", "body", "date"], "limit": 5000})
        marks = {}
        for mm in msgs:
            for tag in re.findall(r"\[pp:([a-z]+(?::\d+)?)\]", mm.get("body") or ""):
                d = datetime.strptime(mm["date"][:10], "%Y-%m-%d").date()
                cur = marks.setdefault(mm["res_id"], {})
                if tag not in cur or d > cur[tag]:
                    cur[tag] = d
        for ev in evs:
            try:
                _pp_process(uid, models, ev, marks.get(ev["id"], {}), now, envoi_ok)
            except Exception as e:
                logging.error(f"payment_job mission {ev['id']}: {e}")
        return len(evs)
    except Exception as e:
        logging.error(f"payment_job: {e}")
        return -1


async def _payment_loop():
    await asyncio.sleep(90)
    while True:
        try:
            n = await asyncio.to_thread(run_payment_job)
            logging.info(f"payment_job : {n} mission(s) clôturée(s) vérifiée(s)")
        except Exception as e:
            logging.error(f"payment_loop: {e}")
        await asyncio.sleep(3600)


@app.post("/pebepc/dashboard/final_check")
def final_check(event_id: int = Form(...)):
    """Appelé par le dashboard juste après le dépôt d'un définitif : e-mail « prêt » ou « disponible » tout de suite."""
    n = run_payment_job([event_id], force=True)
    return {"success": n >= 0}


# ══ RENVOI DU LIEN PROVISOIRE / DÉPÔT DU CONTRÔLE ÉLECTRIQUE ═════════════════
def _ensure_token(uid, models, event_id):
    cur = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_client_token"]})
    token = (cur[0].get("x_studio_client_token") if cur else "") or ""
    if not token:
        token = secrets.token_urlsafe(24)
        models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "write", [[event_id], {"x_studio_client_token": token}])
    return token


def _client_email(uid, models, event_id, infos):
    m = EMAIL_RE.search(infos.get("email") or "")
    if not m:
        ev = models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "calendar.event", "read", [[event_id]], {"fields": ["x_studio_informations_sur_le_bien"]})
        m = EMAIL_RE.search((ev[0].get("x_studio_informations_sur_le_bien") or "") if ev else "")
    return m.group(0).lower() if m else ""


@app.post("/pebepc/dashboard/resend_draft")
def resend_draft(event_id: int = Form(...), unit: int = Form(0), unit_label: str = Form("")):
    """Renvoie au client l'e-mail « PEB provisoire disponible » (sans changer le PDF)."""
    try:
        uid, models = odoo_connect()
        token = _ensure_token(uid, models, event_id)
        infos = get_mission_info(uid, models, event_id) or {}
        email = _client_email(uid, models, event_id, infos)
        if not email:
            return {"success": False, "error": "Aucun e-mail client trouvé"}
        link = f"{SITE_URL}/peb-pulse-token?token={token}" + (f"&bien={unit}" if unit else "")
        suffix = f" ({unit_label})" if unit_label else ""
        send_odoo_mail(uid, models, email, "Votre PEB provisoire est disponible" + (f" — {unit_label}" if unit_label else ""),
            _pp_mail_html("Votre PEB provisoire est disponible", "#1C508E", infos.get("nom") or "", infos.get("adresse") or "",
                [f"Votre certificat PEB provisoire{suffix} est disponible : merci de le consulter et de le valider (ou de nous indiquer vos remarques)."],
                link, "Consulter mon PEB provisoire"))
        _hist(uid, models, event_id, "draft_resent", f"✉️ Lien du rapport provisoire renvoyé au client{suffix} ({email})")
        return {"success": True, "email": email}
    except Exception as e:
        logging.error(f"resend_draft error: {e}")
        return {"success": False, "error": str(e)}


@app.post("/pebepc/dashboard/send_elec")
async def send_elec(event_id: int = Form(...), files: List[UploadFile] = File(...), notify: int = Form(1)):
    """Dépose un ou plusieurs documents du contrôle électrique (ex. version FR et NL) et prévient le client."""
    try:
        uid, models = odoo_connect()
        token = _ensure_token(uid, models, event_id)
        noms = []
        for f in files:
            data = await f.read()
            if not data:
                continue
            nom = f"Contrôle électrique - {f.filename or 'document.pdf'}"
            models.execute_kw(ODOO_DB, uid, ODOO_PASSWORD, "ir.attachment", "create", [{
                "name": nom, "datas": base64.b64encode(data).decode("utf-8"),
                "res_model": "calendar.event", "res_id": event_id,
                "mimetype": f.content_type or "application/pdf",
                "description": "Contrôle électrique déposé depuis le dashboard"}])
            noms.append(f.filename or "document")
        if not noms:
            return {"success": False, "error": "Aucun fichier reçu"}
        email = ""
        if notify:
            infos = get_mission_info(uid, models, event_id) or {}
            email = _client_email(uid, models, event_id, infos)
            if email:
                link = f"{SITE_URL}/peb-pulse-token?token={token}"
                liste = "".join(f"<li>{n}</li>" for n in noms)
                send_odoo_mail(uid, models, email, "Votre rapport de contrôle électrique est disponible",
                    _pp_mail_html("Votre rapport de contrôle électrique est disponible", "#ED6C23", infos.get("nom") or "", infos.get("adresse") or "",
                        ["Le rapport de votre contrôle de l'installation électrique est disponible :",
                         f"<ul style='margin:0;padding-left:18px;'>{liste}</ul>",
                         "Vous le retrouvez dans la rubrique « Vos documents » de votre dossier."],
                        link, "Voir mes documents"))
        _hist(uid, models, event_id, "elec_sent", f"⚡ Contrôle électrique déposé ({', '.join(noms)})" + (f" et envoyé au client ({email})" if email else (" — client non prévenu" if not notify else " — aucun e-mail client trouvé")))
        return {"success": True, "files": noms, "email": email}
    except Exception as e:
        logging.error(f"send_elec error: {e}")
        return {"success": False, "error": str(e)}


app.mount("/", mcp_app)
