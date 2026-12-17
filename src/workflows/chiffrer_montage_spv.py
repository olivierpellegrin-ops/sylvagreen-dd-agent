"""Workflow chiffrer-montage-spv : brique Zoho CRM du chantier « Economie reelle »
(couts SPV mode Optim. refactures au client x1,20 + financement apport 30 % par defaut).

Deux actions :
- create_fields : cree (idempotent, dry_run par defaut) les champs du module Deals.
  Resolution dynamique des api_names par libelle normalise : Zoho genere les
  api_names en remplacant les caracteres accentues par "_" (ex. « Frais
  refactures client » -> Frais_refactur_s_client), on ne les devine donc jamais.
- chiffrer : lit le deal (code affaire ou id), calcule le cout SPV selon le jeu
  d'hypotheses (Optim. par defaut, Std / Mutual. disponibles, interpolation
  lineaire entre paliers), les frais factures (x1,20), le montant finance
  (= prix HT x (1 + frais %)), l'apport (ratio, 30 % par defaut, overridable
  25-40 % par affaire) et le pret ; puis ecrit ces valeurs sur le deal.
- chiffrer_lot : TRAITEMENT EN SERIE ESPACEE d'une liste d'affaires (par
  balise Zoho, par codes ou par ids), UNE SEULE execution, une affaire a la
  fois, pause entre chaque, reprise exponentielle sur rate-limit Zoho.
  ⚠️ LECON DU 17/12 : ne JAMAIS declencher un lot par une rafale
  d'executions paralleles (Zoho repond rate-limit / blocage). Tout lot,
  y compris planifie a 3 h du matin, passe par chiffrer_lot.

Bareme SPV acte 18/12 (mode Optim., cout -> facture = cout x 1,20) :
  150 kE/60 m : 7 075 -> 8 490 (5,66 %)   300 kE/60 m : 7 700 -> 9 240 (3,08 %)
  450 kE/60 m : 8 325 -> 9 990 (2,22 %)    600 kE/60 m : 8 950 -> 10 740 (1,79 %)
  750 kE/72 m : 10 625 -> 12 750 (1,70 %)  800 kE/72 m : 10 800 -> 12 960 (1,62 %)
Std / Mutual. (cycle complet) :
  150 kE : 17 550 / 12 725 ; 400 kE : 19 400 / 13 700 ; 800 kE : 25 100 / 16 200.

Regle : Montant_financé = Prix_équipement_HT x (1 + bareme frais %) ;
couts SPV refactures au client dans le financement global.
"""

from __future__ import annotations

import asyncio
import os
import re
import unicodedata

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"
MODULE = "Deals"

# ---------------------------------------------------------------- baremes SPV
# (montant_equipement_ht, cout_spv) ; interpolation lineaire, bornes clampees.
BAREMES = {
    "optim.": [(150_000, 7075), (300_000, 7700), (450_000, 8325),
               (600_000, 8950), (750_000, 10625), (800_000, 10800)],
    "std": [(150_000, 17550), (400_000, 19400), (800_000, 25100)],
    "mutual.": [(150_000, 12725), (400_000, 13700), (800_000, 16200)],
}
COEF_REFRACTURATION = 1.20  # marge montage 20 % en produit holding
RATIO_APPORT_DEFAUT = 30.0   # % du montant finance ; overridable 25-40 par affaire

# ------------------------------------------------- passe-partout du lot serie
PAUSE_ENTRE_DEALS_S = 2.0    # pause fixe entre deux affaires (lecon du 17/12)
BACKOFFS_S = (5.0, 15.0, 45.0)  # attente avant chaque nouvelle tentative
CODES_RATE_LIMIT = {
    "TOO_MANY_REQUESTS", "RATE_LIMIT_EXCEEDED", "RATE_LIMIT_EXCEEDED_PER_DAY",
    "DUPLICATE_REQUEST", "LIMIT_EXCEEDED",
}

# ------------------------------------------------------------- champs a creer
CHAMPS = [
    {"label": "Mode de montage", "type": "picklist",
     "valeurs": ["Montage club SPV", "Refinancement organisme 100 %"]},
    {"label": "Jeu d'hypothèses", "type": "picklist",
     "valeurs": ["Std", "Mutual.", "Optim."]},
    {"label": "Ratio d'apport", "type": "percent"},
    {"label": "Montant de l'apport SPV", "type": "currency"},
    {"label": "Coûts SPV", "type": "currency"},
    {"label": "Frais de montage facturés", "type": "currency"},
    {"label": "Nom de la SPV", "type": "text", "longueur": 120},
    {"label": "SIREN SPV", "type": "text", "longueur": 20},
    {"label": "Date de constitution SPV", "type": "date"},
    {"label": "Collecte en pourcentage", "type": "percent"},
    {"label": "Montant collecté", "type": "currency"},
    {"label": "Date limite de collecte", "type": "date"},
    {"label": "Collecte libre", "type": "boolean"},
]

# Libelles des champs existants reutilises (jamais crees, jamais ecrases).
L_PRIX = "Prix d'acquisition HT"
L_MONTANT_FINANCER = "Montant à financer"
L_DUREE = "Durée des loyers"
L_JEU = "Jeu d'hypothèses"
L_RATIO = "Ratio d'apport"
L_APPORT_CLIENT = "Apport du client"  # lu, jamais ecrit (arbitrage 18/12 :
# l'apport client compte DANS l'apport 30 % — premier investisseur du club —
# la collecte club diminue d'autant, le pret est calcule en consequence)


def _norm(label: str) -> str:
    sans = unicodedata.normalize("NFKD", label or "")
    ascii_ = "".join(c for c in sans if not unicodedata.combining(c))
    return "".join(ascii_.lower().split())


def _erreur_courte(resp) -> str:
    try:
        corps = resp.json()
        if isinstance(corps, dict):
            for m in corps.get("data") or []:
                if isinstance(m, dict) and m.get("message"):
                    return f"HTTP {resp.status_code} {m.get('code')} : {str(m['message'])[:200]}"
        return f"HTTP {resp.status_code} : {str(corps)[:200]}"
    except Exception:
        return f"HTTP {resp.status_code} : {resp.text[:200]}"


def _est_rate_limit(resp) -> bool:
    """Vrai si Zoho refuse la requete pour saturation (429 ou code dedie)."""
    if resp.status_code == 429:
        return True
    try:
        corps = resp.json()
        if isinstance(corps, dict) and corps.get("code") in CODES_RATE_LIMIT:
            return True
        for m in (corps.get("data") or []) if isinstance(corps, dict) else []:
            if isinstance(m, dict) and m.get("code") in CODES_RATE_LIMIT:
                return True
    except Exception:
        pass
    return False


def _payloads(spec: dict) -> list:
    """Tuples (nom_tentative, body) du plus probable au repli. v8 : fields=[...]."""
    label, t = spec["label"], spec["type"]
    if t == "picklist":
        v2 = {"field_label": label, "data_type": "picklist",
              "pick_list_values_v2": [{"display_value": v, "sequence_number": i + 1}
                                      for i, v in enumerate(spec["valeurs"])]}
        v1 = {"field_label": label, "data_type": "picklist",
              "pick_list_values": [{"display_value": v} for v in spec["valeurs"]]}
        corps = [("picklist_v2", v2), ("picklist_v1", v1)]
    elif t == "percent":
        corps = [("percent", {"field_label": label, "data_type": "percent"})]
    elif t == "currency":
        corps = [("currency", {"field_label": label, "data_type": "currency"})]
    elif t == "date":
        corps = [("date", {"field_label": label, "data_type": "date"})]
    elif t == "boolean":
        corps = [("boolean", {"field_label": label, "data_type": "boolean"})]
    else:
        corps = [("texte", {"field_label": label, "data_type": "text",
                            "length": spec.get("longueur", 120)})]
    return [(nom, {"fields": [body]}) for nom, body in corps]


def _cout_spv(jeu: str, montant: float) -> float:
    paliers = BAREMES[jeu]
    if montant <= paliers[0][0]:
        return paliers[0][1]
    if montant >= paliers[-1][0]:
        return paliers[-1][1]
    for (x0, y0), (x1, y1) in zip(paliers, paliers[1:]):
        if x0 <= montant <= x1:
            return y0 + (y1 - y0) * (montant - x0) / (x1 - x0)
    return paliers[-1][1]


def _duree_mois(v) -> int | None:
    m = re.search(r"(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


async def _token(client) -> dict:
    params = {
        "refresh_token": os.environ.get("ZOHO_REFRESH_TOKEN", ""),
        "client_id": os.environ.get("ZOHO_CLIENT_ID", ""),
        "client_secret": os.environ.get("ZOHO_CLIENT_SECRET", ""),
        "grant_type": "refresh_token",
    }
    t = await client.post(ZOHO_ACCOUNTS, params=params)
    body = t.json()
    if "access_token" not in body:
        raise ValueError(f"Refresh token Zoho refuse : HTTP {t.status_code} / {body}")
    return {"Authorization": "Zoho-oauthtoken " + body["access_token"]}


async def _champs_existants(client, headers) -> dict:
    """{cle_normee: {api_name, data_type, label}} ; vide si settings inaccessible."""
    rf = await client.get(f"{ZOHO_CRM}/settings/fields",
                          params={"module": MODULE}, headers=headers)
    if rf.status_code != 200:
        return {}
    existants = {}
    for f in rf.json().get("fields", []):
        existants[_norm(f.get("field_label"))] = {
            "api_name": f.get("api_name"),
            "data_type": f.get("data_type"),
            "label": f.get("field_label"),
            "id": f.get("id"),
        }
    return existants


async def _fixer_defaut_ratio(client, headers, field_id: str) -> str:
    """Tente PUT settings/fields/{id} avec default_value 30 (idempotent)."""
    corps = [
        {"field_label": L_RATIO, "data_type": "percent", "default_value": 30},
        {"field_label": L_RATIO, "default_value": "30"},
    ]
    essais = []
    for c in corps:
        u = await client.put(f"{ZOHO_CRM}/settings/fields/{field_id}",
                            params={"module": MODULE},
                            headers=headers, json=c)
        if u.status_code in (200, 201):
            return f"ok (default_value 30 pose, HTTP {u.status_code})"
        essais.append(_erreur_courte(u))
    return "refuse par l'API : " + " | ".join(essais)[:300]


@workflows.activity()
async def creer_champs_spv(dry_run: bool) -> dict:
    async with httpx.AsyncClient(timeout=120) as client:
        headers = await _token(client)
        existants = await _champs_existants(client, headers)
        if not existants:
            return {"module": MODULE, "erreur": "settings/fields inaccessible"}
        resultat = []
        for spec in CHAMPS:
            cle = _norm(spec["label"])
            item = {"label": spec["label"], "type": spec["type"]}
            if cle in existants:
                item.update(statut="existe", api_name=existants[cle]["api_name"],
                            data_type_reel=existants[cle]["data_type"])
                # Ratio d'apport : tenter de fixer la valeur par defaut 30 %
                # (demande d'Olivier : l'affichage doit montrer le ratio pris
                # pour le calcul, meme sur une affaire pas encore chiffree).
                if spec["label"] == L_RATIO and not dry_run \
                        and existants[cle].get("id"):
                    item["defaut_30"] = await _fixer_defaut_ratio(
                        client, headers, existants[cle]["id"])
                resultat.append(item)
                continue
            if dry_run:
                item["statut"] = "a_creer"
                resultat.append(item)
                continue
            cree, erreurs = None, []
            for nom, payload in _payloads(spec):
                r = await client.post(f"{ZOHO_CRM}/settings/fields",
                                      params={"module": MODULE},
                                      headers=headers, json=payload)
                if r.status_code in (200, 201):
                    d = (r.json().get("data") or [{}])[0]
                    cree = {"tentative": nom, "api_name": d.get("api_name"),
                            "id": d.get("id"), "label": d.get("field_label")}
                    break
                erreurs.append(f"{nom} -> {_erreur_courte(r)}")
            if cree:
                item.update(statut="cree", tentative=cree["tentative"],
                            api_name=cree["api_name"], id=cree["id"])
            else:
                item.update(statut="erreur", erreurs=erreurs[:4])
            resultat.append(item)
        return {"module": MODULE, "dry_run": dry_run,
                "nb_cible": len(CHAMPS), "champs": resultat}


@workflows.activity()
async def chiffrer_montage(deal_code: str | None, deal_id: str | None,
                   dry_run: bool, ratio_override: float | None,
                   jeu_override: str | None) -> dict:
    async with httpx.AsyncClient(timeout=120) as client:
        headers = await _token(client)

        # 0) Resolution des api_names par libelle (Zoho remplace les accents
        #    par "_" : jamais de nom devine en dur).
        existants = await _champs_existants(client, headers)
        def api(label):
            e = existants.get(_norm(label))
            return e["api_name"] if e else None
        apis = {l: api(l) for l in
                [L_PRIX, L_MONTANT_FINANCER, L_DUREE, L_JEU, L_RATIO,
                 L_APPORT_CLIENT,
                 "Coûts SPV", "Frais de montage facturés",
                 "Montant de l'apport SPV", "Collecte en pourcentage",
                 "Montant collecté"]}
        manquants = [l for l, a in apis.items() if not a]
        if manquants:
            return {"erreur": f"Champs absents du module Deals : {manquants} ; "
                              "lancer d'abord create_fields.",
                    "api_names": apis}

        # 1) Lecture du deal
        if deal_id:
            r = await client.get(f"{ZOHO_CRM}/{MODULE}/{deal_id}", headers=headers)
        else:
            r = await client.get(
                f"{ZOHO_CRM}/{MODULE}/search",
                params={"criteria": f"(Deal_Name:starts_with:{deal_code})"},
                headers=headers)
        if r.status_code != 200:
            return {"erreur": f"Deal introuvable : {_erreur_courte(r)}"}
        data = r.json().get("data") or []
        if not data:
            return {"erreur": f"Aucun deal pour « {deal_code or deal_id} »."}
        deal = data[0]
        return await _chiffrer_un(client, headers, apis, deal,
                                  dry_run, ratio_override, jeu_override)


async def _chiffrer_un(client, headers, apis, deal, dry_run,
                       ratio_override, jeu_override) -> dict:
    """Chiffrage + ecriture d'UN deal (token et api_names deja resolus)."""
    deal_id_reel = deal.get("id")

    prix = deal.get(apis[L_PRIX]) or 0
    if not prix:
        return {"erreur": "Prix d'acquisition HT vide sur ce deal.",
                "deal": deal.get("Deal_Name"), "deal_id": deal_id_reel}
    duree = _duree_mois(deal.get(apis[L_DUREE]))
    jeu = (jeu_override or deal.get(apis[L_JEU]) or "Optim.").strip().lower()
    if jeu not in BAREMES:
        return {"erreur": f"Jeu d'hypotheses inconnu : {jeu} "
                          "(Std / Mutual. / Optim.).",
                "deal": deal.get("Deal_Name"), "deal_id": deal_id_reel}

    # 2) Calcul
    cout = round(_cout_spv(jeu, float(prix)), 2)
    frais = round(cout * COEF_REFRACTURATION, 2)
    taux_frais = frais / float(prix)
    montant_finance = round(float(prix) * (1 + taux_frais), 2)
    ratio = ratio_override if ratio_override is not None else (
        _pct_vers_float(deal.get(apis[L_RATIO])) or RATIO_APPORT_DEFAUT)
    if not (25 <= ratio <= 40):
        return {"erreur": f"Ratio d'apport hors bornes (25-40 % attendus) : {ratio}",
                "deal": deal.get("Deal_Name"), "deal_id": deal_id_reel}
    apport_total = round(montant_finance * ratio / 100, 2)
    # Arbitrage Olivier 18/12 : l'apport du CLIENT compte dans l'apport
    # (premier investisseur du club). La collecte club diminue d'autant ;
    # le pret est le complement (si le client depasse l'apport vise, le pret
    # baisse mecaniquement, jamais au-dessus de 100 - ratio %).
    try:
        apport_client = float(deal.get(apis[L_APPORT_CLIENT]) or 0)
    except (TypeError, ValueError):
        apport_client = 0.0
    collecte_club = round(max(0.0, apport_total - apport_client), 2)
    pret = round(montant_finance - apport_client - collecte_club, 2)
    collecte_pct = round(collecte_club / montant_finance * 100, 2)

    calcul = {
        "deal": deal.get("Deal_Name"), "deal_id": deal_id_reel,
        "prix_ht": prix, "duree_mois": duree, "jeu": jeu,
        "couts_spv": cout, "frais_factures": frais,
        "taux_frais_pct": round(taux_frais * 100, 2),
        "montant_finance": montant_finance, "ratio_apport_pct": ratio,
        "apport_total": apport_total, "apport_client": apport_client,
        "collecte_club": collecte_club, "collecte_pct": collecte_pct,
        "pret": pret, "dry_run": dry_run,
    }
    if dry_run:
        return calcul

    # 3) Ecriture sur le deal (PUT v8). Zoho repond SUCCESS silencieux sur
    #    un api_name inconnu : on relit le deal pour verifier chaque champ.
    payload = {"data": [{
        "id": deal_id_reel,
        apis["Coûts SPV"]: cout,
        apis["Frais de montage facturés"]: frais,
        apis[L_MONTANT_FINANCER]: montant_finance,
        apis[L_RATIO]: ratio,  # ratio TOUJOURS ecrit, meme inchange :
        apis["Montant de l'apport SPV"]: apport_total,  # l'affichage doit montrer
        apis["Collecte en pourcentage"]: collecte_pct,  # ce qui a servi au calcul
        apis["Montant collecté"]: collecte_club,  # (demande d'Olivier du 17/12)
    }]}
    w = await client.put(f"{ZOHO_CRM}/{MODULE}", headers=headers, json=payload)
    if w.status_code not in (200, 201):
        return {**calcul, "erreur_ecriture": _erreur_courte(w),
                "_rate_limit": _est_rate_limit(w)}
    rv = await client.get(f"{ZOHO_CRM}/{MODULE}/{deal_id_reel}", headers=headers)
    relu = (rv.json().get("data") or [{}])[0]
    verif = {
        l: relu.get(apis[l]) for l in
        ["Coûts SPV", "Frais de montage facturés",
         L_MONTANT_FINANCER, L_RATIO, "Montant de l'apport SPV",
         "Collecte en pourcentage", "Montant collecté"]}
    return {**calcul, "ecrit": True, "verification_relecture": verif}


def _apis_spv(existants: dict) -> dict | None:
    """api_names par libelle ; None si un champ manque (avec la liste)."""
    apis = {}
    for l in [L_PRIX, L_MONTANT_FINANCER, L_DUREE, L_JEU, L_RATIO,
              L_APPORT_CLIENT,
              "Coûts SPV", "Frais de montage facturés",
              "Montant de l'apport SPV", "Collecte en pourcentage",
              "Montant collecté"]:
        e = existants.get(_norm(l))
        apis[l] = e["api_name"] if e else None
    manquants = [l for l, a in apis.items() if not a]
    return None if manquants else apis


@workflows.activity()
async def chiffrer_lot_spv(tag: str | None, pipeline: str | None,
                           deal_codes: list | None, deal_ids: list | None,
                           dry_run: bool, ratio_override: float | None,
                           jeu_override: str | None) -> dict:
    """Chiffre une LISTE d'affaires en SERIE ESPACEE, une seule execution.

    Selection des deals : par balise (tag, ex. « Carbon-Stop », filtre
    pipeline optionnel), par codes (prefixes Deal_Name) ou par ids. Chaque
    deal est traite seul : lecture, calcul, ecriture, relecture, puis pause
    avant le suivant. Sur rate-limit Zoho : attente exponentielle et
    nouvelle tentative, l'affaire en cours n'est JAMAIS sautee silencieusement.
    """
    async with httpx.AsyncClient(timeout=120) as client:
        headers = await _token(client)
        existants = await _champs_existants(client, headers)
        apis = _apis_spv(existants)
        if not apis:
            return {"erreur": "Champs SPV absents du module Deals ; "
                              "lancer d'abord create_fields."}

        # 1) Constitution de la liste de deals (en serie, avec paging).
        cibles: list[dict] = []
        if deal_ids:
            for did in deal_ids:
                r = await client.get(f"{ZOHO_CRM}/{MODULE}/{did}",
                                     headers=headers)
                if r.status_code == 200:
                    d = (r.json().get("data") or [{}])[0]
                    if d.get("id"):
                        cibles.append(d)
                else:
                    cibles.append({"id": did, "Deal_Name": did,
                                   "_erreur_lecture": _erreur_courte(r)})
        elif deal_codes:
            for code in deal_codes:
                r = await client.get(
                    f"{ZOHO_CRM}/{MODULE}/search",
                    params={"criteria": f"(Deal_Name:starts_with:{code})"},
                    headers=headers)
                data = (r.json().get("data") or []) if r.status_code == 200 else []
                if data:
                    cibles.append(data[0])
                else:
                    cibles.append({"id": None, "Deal_Name": code,
                                   "_erreur_lecture": _erreur_courte(r)
                                   if r.status_code != 200
                                   else "Aucun deal pour ce code."})
        elif tag:
            page, vus = 1, []
            while page <= 10:
                r = await client.get(
                    f"{ZOHO_CRM}/{MODULE}/search",
                    params={"criteria": f"(Tag:equals:{tag})",
                            "per_page": 200, "page": page},
                    headers=headers)
                if r.status_code != 200:
                    return {"erreur": f"Recherche par balise « {tag} » : "
                                      f"{_erreur_courte(r)}"}
                page_data = r.json().get("data") or []
                vus.extend(page_data)
                if len(page_data) < 200:
                    break
                page += 1
            if pipeline:
                cibles = [d for d in vus
                          if (d.get("Pipeline") or "") == pipeline]
            else:
                cibles = vus
        else:
            return {"erreur": "Fournir tag, deal_codes ou deal_ids."}

        # 2) Traitement SERIE : un deal a la fois, pause entre chaque,
        #    reprise exponentielle sur rate-limit.
        resultats, nb_ok, nb_err = [], 0, 0
        for i, deal in enumerate(cibles):
            if deal.get("_erreur_lecture"):
                resultats.append({"deal": deal.get("Deal_Name"),
                                  "erreur": deal["_erreur_lecture"]})
                nb_err += 1
                continue
            res, tentative = None, 0
            while True:
                try:
                    res = await _chiffrer_un(client, headers, apis, deal,
                                             dry_run, ratio_override,
                                             jeu_override)
                except Exception as exc:  # jamais muet dans le resume
                    res = {"erreur": f"exception : {exc}"[:300]}
                rate = bool(res and res.get("_rate_limit"))
                if not rate or tentative >= len(BACKOFFS_S):
                    break
                tentative += 1
                await asyncio.sleep(BACKOFFS_S[tentative - 1])
            if res and "_rate_limit" in res:
                res.pop("_rate_limit", None)
            ok = bool(res and not res.get("erreur")
                      and not res.get("erreur_ecriture"))
            resultats.append(res if res else {"erreur": "sans reponse"})
            nb_ok, nb_err = nb_ok + (1 if ok else 0), nb_err + (0 if ok else 1)
            if i < len(cibles) - 1:
                await asyncio.sleep(PAUSE_ENTRE_DEALS_S)
        return {"nb": len(cibles), "ok": nb_ok, "erreurs": nb_err,
                "dry_run": dry_run, "resultats": resultats}


def _pct_vers_float(v) -> float | None:
    """Zoho renvoie les percent soit en « 30 % » soit en 30, soit 3000."""
    m = re.search(r"(\d+(?:[.,]\d+)?)", str(v or ""))
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    if n > 100:  # stockage en milliemes
        n = n / 100
    return n


class ChiffrerMontageSpvInput(BaseModel):
    """action=create_fields : plan (dry_run) ou creation des champs Deals.
    action=chiffrer : calcul + ecriture sur le deal designe par deal_code
    (prefixe du nom d'affaire, ex. LES-001) ou deal_id.
    action=chiffrer_lot : TRAITEMENT EN SERIE d'une liste d'affaires, une
    seule execution (lecon du 17/12 : jamais de rafale d'executions
    paralleles vers Zoho). Selection : tag (balise Zoho, ex. Carbon-Stop,
    filtre pipeline optionnel ex. Refinancement) OU deal_codes OU deal_ids.
    dry_run par defaut ; ratio_override : apport % (defaut 30, bornes 25-40
    par affaire) ; jeu_override : Std / Mutual. / Optim. (defaut Optim.).
    """

    action: str = "create_fields"
    dry_run: bool = True
    deal_code: str | None = None
    deal_id: str | None = None
    tag: str | None = None
    pipeline: str | None = None
    deal_codes: list[str] | None = None
    deal_ids: list[str] | None = None
    ratio_override: float | None = None
    jeu_override: str | None = None


@workflows.workflow.define(
    name="chiffrer-montage-spv",
    workflow_display_name="Chiffrer Montage SPV",
    workflow_description=(
        "Brique Zoho CRM « Economie reelle » : creation des champs SPV du module "
        "Deals (mode, jeu d'hypotheses, ratio d'apport, couts SPV, frais factures, "
        "collecte) puis chiffrage par affaire : cout SPV Optim. x1,20 refacture "
        "au client, montant finance = prix HT x (1 + frais %), apport 30 % par "
        "defaut (overridable 25-40 %), pret complementaire."
    ),
)
class ChiffrerMontageSpvWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ChiffrerMontageSpvInput) -> dict:
        action = input.action.strip().lower()
        if action == "create_fields":
            return await creer_champs_spv(input.dry_run)
        if action == "chiffrer":
            if not (input.deal_code or input.deal_id):
                return {"erreur": "Fournir deal_code ou deal_id pour chiffrer."}
            return await chiffrer_montage(input.deal_code, input.deal_id,
                                  input.dry_run, input.ratio_override,
                                  input.jeu_override)
        if action == "chiffrer_lot":
            return await chiffrer_lot_spv(input.tag, input.pipeline,
                                         input.deal_codes, input.deal_ids,
                                         input.dry_run, input.ratio_override,
                                         input.jeu_override)
        return {"erreur": f"Action inconnue : {input.action} "
                          "(create_fields / chiffrer / chiffrer_lot)."}
