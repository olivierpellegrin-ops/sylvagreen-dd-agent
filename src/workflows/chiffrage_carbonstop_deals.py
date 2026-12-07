"""Workflow chiffrage-carbonstop-deals : passe les 20 affaires balisees
« Carbon-Stop » en chiffrage TEST complet, en valeurs francaises.

Etapes (reel) :
A. picklists : ajoute « Nouveau client » (Type) et « Partenaire » (Lead_Source),
B. mets a jour chaque deal balise : Type, Lead_Source, Taux_nominal_accord (8 %),
   Montant_financer (= prix HT, montage 100 %), Dur_e_des_loyers (60),
   Loyer_mensuel_propos (annuite mensuelle sur 60 mois), Valeur_r_siduelle
   (formule vie restante), Financeur_organismes (Societe Generale Equipment Finance),
   + note de chiffrage datee en Description,
C. re-scanne les deals ; supprime « New Business » et « Partner » des picklists
   si plus AUCUNE fiche ne les utilise,
D. verifie TOUT en relecture (champs + balise + pipeline + Amount intact).

Formule valeur residuelle (retenue le 07/12/2026, vie utile) :
  VR_fin_bail = Prix HT x (vie restante / vie totale)
  avec vie totale = duree du bail (5 ans) + vie utile restante (15 ans) = 20 ans
  -> VR = 75 % du prix HT (amortissement lineaire).
  Pratique marche credit-bail (cefin.fr) : option d'achat materiel industriel
  5-7 ans = 1 a 6 % du prix HT ; la formule vie utile est un chiffrage de TEST.

Passe « convention holding » (mode="convention", 07/12/2026, rév. gains) :
  - Montant_Total_payer = somme des loyers du bail (loyer mensuel x duree,
    VR non incluse : l'option d'achat se paie en sus au terme).
  - Base_de_r_mun_ration = « Gains » (valeur ajoutee a la picklist au besoin).
    REVISION d'Olivier (07/12 au soir) : 10 % des loyers prelevait plus que
    la marge de taux (banque a 4-5 %, prete au client a 8 %) ; la commission
    se prend sur les GAINS du bail, pas sur les loyers.
  - convention_holding = 10 %.
  - Gains = Montant_Total_payer - Montant_financer (interets du bail).
  - Apport_du_Client = 20 % du montant a financer (TEST).
  - Amount (« Montant ») = commission SylvaGreen Management =
    10 % x Gains (base Gains).
  - L'ancienne note « base Loyers » est REMPLACEE par la note révisée.
  Champs lus sur la fiche (loyer, montant, duree) : jamais recalcules,
  la passe derive tout des valeurs deja stockees et verifiees.

mode : "convention" (defaut) = passe convention holding seule ;
        "complet" = pipeline d'origine (picklists + chiffrage + retrait).
dry_run=True : lecture seule, rien n'est ecrit.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from datetime import date
from pathlib import Path

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"
BALISE = "Carbon-Stop"
PIPELINE = "Refinancement"

TAUX_PCT = 8.0          # taux nominal accorde (% / an)
DUREE_MOIS = 60         # duree des loyers
VIE_RESTANTE_ANS = 15   # vie utile restante apres le bail
VIE_TOTALE_ANS = 5 + VIE_RESTANTE_ANS  # 5 ans de bail + 15 ans
PART_VR = VIE_RESTANTE_ANS / VIE_TOTALE_ANS  # 0.75

TYPE_FR = "Nouveau client"     # nouvelle valeur API du champ Type
SOURCE_FR = "Partenaire"       # nouvelle valeur API du champ Lead_Source
TYPE_EN = "New Business"       # valeur a supprimer
SOURCE_EN = "Partner"          # valeur a supprimer

FINANCEUR_ID = "968010000002472002"  # Societe Generale Equipment Finance
FINANCEUR_NOM = "Société Générale Equipment Finance"

NOTE_CHIFFRAGE = (
    "[07/12/2026] Chiffrage TEST (phase d'essai) : taux nominal accordé 8 %/an, "
    "60 loyers mensuels. Montant à financer = 100 % du prix HT. "
    "Loyer mensuel proposé = annuité sur 60 mois à 8 %/an. "
    "Valeur résiduelle estimée au terme : 75 % du prix HT "
    "(formule vie utile : 15 ans de vie restante sur 20 ans de vie totale, "
    "amortissement linéaire). "
    "Financeur pressenti : Société Générale Equipment Finance (test)."
)
MARQUEUR_NOTE = NOTE_CHIFFRAGE[:30]

# --- Passe convention holding (07/12/2026, rév. base GAINS le 07/12 au soir) ---
PCT_CONVENTION = 10.0   # % commission SylvaGreen Management sur les GAINS
PART_APPORT = 0.20       # apport client = 20 % du montant à financer (TEST)
BASE_REMU = "Gains"      # valeur picklist « Base de rémunération » (ajoutée au besoin)
# Gains = Montant total à payer (somme des loyers) - Montant à financer (capital).
# Révision d'Olivier : 10 % des loyers prélevait plus que la marge de taux
# (la banque prête à 4-5 %, on prête à 8 % : 10 % des loyers = toute la marge
# + une part du capital de la banque, illogique). La commission se prend
# sur les gains du bail, pas sur les loyers.
NOTE_CONVENTION = (
    "[07/12/2026] Convention holding (TEST, révision base gains) : "
    "rémunération SylvaGreen Management = 10 % des gains du bail "
    "(base de rémunération : Gains). Gains = montant total à payer "
    "(somme des 60 loyers, valeur résiduelle non incluse, option "
    "d'achat en sus) moins le montant à financer (capital du prêt). "
    "Apport client (test) = 20 % du montant à financer. "
    "Montant = commission = 10 % des gains."
)
MARQUEUR_NOTE_CONVENTION = "révision base gains"  # sous-chaine, distincte de l'ancienne note
NOTE_CONVENTION_ANCIENNE = (
    "[07/12/2026] Convention holding (TEST) : rémunération SylvaGreen "
    "Management = 10 % des loyers encaissés sur la durée du bail "
    "(base de rémunération : Loyers ; modèle financier holding, "
    "« Commission gérant sur loyers »). Montant total à payer = somme des "
    "60 loyers (valeur résiduelle non incluse, option d'achat en sus). "
    "Apport client (test) = 20 % du montant à financer. "
    "Montant = commission = 10 % du montant total à payer."
)

CHAMPS_CONVENTION = (
    "Deal_Name,Tag,Pipeline,Stage,Montant_financer,Dur_e_des_loyers,"
    "Loyer_mensuel_propos,Amount,Montant_Total_payer,Base_de_r_mun_ration,"
    "convention_holding,Apport_du_Client,Description"
)

MOTS_CREUX = {"scierie", "scieries", "ets", "et", "fils", "freres", "sas", "sasu",
              "sa", "sarl", "groupe", "vosges", "jurassienne"}

CHAMPS_DEALS = ("Deal_Name,Tag,Stage,Pipeline,Type,Lead_Source,Taux_nominal_accord,"
                "Montant_financer,Dur_e_des_loyers,Loyer_mensuel_propos,"
                "Valeur_r_siduelle,Financeur_organismes,Prix_d_acquisition_HT,"
                "Fournisseur_quipement,Description")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def _tokens(nom: str) -> set:
    mots = re.sub(r"[^a-z0-9 ]", " ", _fold(nom)).split()
    return {m for m in mots if m not in MOTS_CREUX and not m.isdigit()}


class ChiffrageInput(BaseModel):
    dry_run: bool = True
    mode: str = "convention"  # "convention" (passe holding seule) ou "complet"


class Zoho:
    def __init__(self) -> None:
        self.client = httpx.Client(timeout=60)
        self.token = None

    def _refresh(self) -> str:
        r = self.client.post(ZOHO_ACCOUNTS, params={
            "refresh_token": os.environ.get("ZOHO_REFRESH_TOKEN", ""),
            "client_id": os.environ.get("ZOHO_CLIENT_ID", ""),
            "client_secret": os.environ.get("ZOHO_CLIENT_SECRET", ""),
            "grant_type": "refresh_token",
        })
        body = r.json()
        if "access_token" not in body:
            raise RuntimeError(f"Refresh token Zoho refuse : HTTP {r.status_code} / {body}")
        self.token = body["access_token"]
        return self.token

    def req(self, method: str, url: str, **kw):
        if not self.token:
            self._refresh()
        for attempt in range(2):
            headers = {**kw.pop("headers", {}), "Authorization": "Zoho-oauthtoken " + self.token}
            if url.startswith("/"):
                url = ZOHO_CRM + url
            r = self.client.request(method, url, headers=headers, **kw)
            if r.status_code == 401 and attempt == 0:
                self._refresh()
                continue
            return r
        return r


def _lire_data(rapport: dict, zoho: Zoho, path: str, params: dict) -> list:
    r = zoho.req("GET", path, params=params)
    if r.status_code == 204:
        return []
    if r.status_code != 200:
        rapport["avertissements"].append(f"GET {path} -> HTTP {r.status_code} : {r.text[:200]}")
        return []
    return r.json().get("data", [])


def _charger_comptes(rapport: dict, zoho: Zoho) -> list:
    comptes: list = []
    params = {"fields": "Account_Name,Account_Type,SIRET", "per_page": 200, "page": 1}
    while True:
        r = zoho.req("GET", "/Accounts", params=params)
        if r.status_code == 204:
            break
        if r.status_code != 200:
            rapport["avertissements"].append(f"Liste comptes -> HTTP {r.status_code}")
            break
        body = r.json()
        comptes.extend(body.get("data", []))
        info = body.get("info", {})
        if not info.get("more_records"):
            break
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": "Account_Name,Account_Type,SIRET", "per_page": 200, "page_token": token}
        else:
            if params.get("page"):
                params["page"] = params["page"] + 1
            else:
                break
    rapport["nb_comptes_lus"] = len(comptes)
    return comptes


def _trouver_compte(rapport: dict, comptes: list, entree: dict):
    cible = _tokens(entree["scierie"])
    if not cible:
        return None
    exacts, proches = [], []
    for a in comptes:
        toks = _tokens(a["Account_Name"])
        if toks == cible:
            exacts.append(a)
        elif cible.issubset(toks):
            proches.append((len(toks - cible), a))
    retenus = exacts or [a for _, a in sorted(proches)[:1]] if (proches or exacts) else []
    if not retenus:
        racine = entree["racines"][0].lower() if entree.get("racines") else ""
        if racine:
            for a in comptes:
                if racine in " ".join(_tokens(a["Account_Name"])):
                    retenus = [a]
                    break
    if not retenus:
        rapport["comptes_introuvables"].append(entree["scierie"])
        return None
    if len(retenus) > 1:
        with_siret = [a for a in retenus if a.get("SIRET")]
        if with_siret:
            return with_siret[0]
    if len(retenus) == 1:
        return retenus[0]
    rapport["comptes_ambigus"][entree["scierie"]] = [a["Account_Name"] for a in retenus[:5]]
    return None


def _a_la_balise(deal: dict) -> bool:
    for t in deal.get("Tag") or []:
        if (t.get("name") or "").strip().lower() == BALISE.lower():
            return True
    return False


def _loyer_mensuel(montant: float, taux_pct: float, mois: int) -> float:
    tm = taux_pct / 100.0 / 12.0
    return round(montant * tm / (1.0 - (1.0 + tm) ** (-mois)), 2)


def _structures_settings(rapport: dict, zoho: Zoho) -> dict:
    """Lit les structures brutes des champs Type et Lead_Source (id + valeurs)."""
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    out = {}
    if r.status_code != 200:
        rapport["avertissements"].append(f"GET settings/fields -> HTTP {r.status_code} : {r.text[:200]}")
        return out
    corps = r.json()
    champs = corps.get("fields", []) if isinstance(corps, dict) else []
    for f in champs:
        if f.get("api_name") in ("Type", "Lead_Source"):
            fid = f.get("id")
            rid = zoho.req("GET", f"/settings/fields/{fid}", params={"module": "Deals"})
            if rid.status_code != 200:
                out[f["api_name"]] = {"http": rid.status_code, "texte": rid.text[:300]}
                rapport["avertissements"].append(
                    f"GET settings/fields/{fid} -> HTTP {rid.status_code} : {rid.text[:300]}")
            else:
                try:
                    j = rid.json()
                except Exception:
                    j = {"texte_brut": rid.text[:300]}
                # Zoho v8 encapsule parfois la structure ({"fields": [ {...} ]})
                for nest in ("fields", "data"):
                    if nest in j and isinstance(j, dict):
                        inner = j[nest]
                        if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                            inner = inner[0]
                        if isinstance(inner, dict):
                            j = inner
                        break
                out[f["api_name"]] = j
    return out


def _resume_struct(v) -> dict:
    """Resume une structure de champ pour le rapport (sans perdre id ni http)."""
    if not isinstance(v, dict):
        return {"brut": str(v)[:200]}
    base = {k: v.get(k) for k in ("id", "field_label", "api_name", "data_type",
                                  "http", "texte", "texte_brut") if k in v}
    vals = v.get("pick_list_values")
    if isinstance(vals, list):
        base["pick_list_values"] = [
            {k: e.get(k) for k in ("id", "actual_value", "display_value",
                                   "sequence_number", "maps")}
            for e in vals if isinstance(e, dict)]
    if "id" not in base and "pick_list_values" not in base:
        try:
            base["raw"] = json.dumps(v, ensure_ascii=False)[:1200]
        except Exception:
            base["cles"] = list(v)[:15]
    return base


def _scan_valeurs(zoho: Zoho, rapport: dict) -> dict:
    """Liste les deals consommant encore les valeurs anglaises."""
    consos = {"Type": [], "Lead_Source": []}
    params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200, "page": 1}
    for _ in range(10):
        r = zoho.req("GET", "/Deals", params=params)
        if r.status_code == 204:
            break
        if r.status_code != 200:
            rapport["avertissements"].append(f"Scan deals -> HTTP {r.status_code}")
            break
        body = r.json()
        for d in body.get("data", []):
            if d.get("Type") == TYPE_EN:
                consos["Type"].append(d.get("Deal_Name"))
            if d.get("Lead_Source") == SOURCE_EN:
                consos["Lead_Source"].append(d.get("Deal_Name"))
        info = body.get("info", {})
        if not info.get("more_records"):
            break
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200, "page_token": token}
        elif params.get("page"):
            params["page"] = params["page"] + 1
        else:
            break
    return consos


def _egal(a, b) -> bool:
    """Comparaison tolérante : numérique si possible, sinon textuelle.

    Nécessaire car Zoho renvoie Dur_e_des_loyers en chaîne (« 60 ») et les
    nombres sans décimale (8, 150000) alors que les cibles sont des floats.
    """
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _detail_champ(rapport: dict, zoho: Zoho, field_id: str) -> dict:
    """Relit la structure complete d'un champ (reponse encapsulee sous fields/data)."""
    r = zoho.req("GET", f"/settings/fields/{field_id}", params={"module": "Deals"})
    if r.status_code != 200:
        rapport["avertissements"].append(
            f"GET settings/fields/{field_id} -> HTTP {r.status_code} : {r.text[:200]}")
        return {}
    j = r.json()
    for nest in ("fields", "data"):
        if isinstance(j, dict) and nest in j:
            inner = j[nest]
            if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                inner = inner[0]
            if isinstance(inner, dict):
                j = inner
            break
    return j if isinstance(j, dict) else {}


def _ajouter_valeurs(rapport: dict, zoho: Zoho, api_name: str, struct: dict,
                     ajouts: list, dry_run: bool) -> dict:
    """PATCH settings/fields/{id} : ajoute des options (actual + display francais).

    Contrat v8 (doc update-custom-fields) : corps {"fields":[{"pick_list_values":
    [{"actual_value": ..., "display_value": ...}]}]}, methode PATCH uniquement.
    """
    res = {"champ": api_name, "ajoutes": [], "deja_presents": [], "http": None,
           "reponse": None, "valeurs": None, "erreur": None}
    if not isinstance(struct, dict) or "id" not in struct:
        res["erreur"] = "structure introuvable (pas d'id de champ)"
        return res
    existants = {v.get("actual_value") for v in (struct.get("pick_list_values") or [])}
    for a in ajouts:
        (res["deja_presents"] if a in existants else res["ajoutes"]).append(a)
    res["valeurs"] = [f"{v.get('actual_value')}|{v.get('display_value')}"
                      for v in (struct.get("pick_list_values") or [])]
    if dry_run or not res["ajoutes"]:
        return res
    corps = {"fields": [{"pick_list_values": [
        {"actual_value": a, "display_value": a} for a in res["ajoutes"]]}]}
    r = zoho.req("PATCH", f"/settings/fields/{struct['id']}",
                 params={"module": "Deals"}, json=corps)
    res["http"] = r.status_code
    try:
        res["reponse"] = r.json()
    except Exception:
        res["reponse"] = r.text[:300]
    apres = _detail_champ(rapport, zoho, struct["id"])
    res["valeurs"] = [f"{v.get('actual_value')}|{v.get('display_value')}"
                      for v in (apres.get("pick_list_values") or [])]
    actuels = {v.get("actual_value") for v in (apres.get("pick_list_values") or [])}
    for a in res["ajoutes"]:
        if a not in actuels:
            res["erreur"] = f"{a} absente en relecture"
    return res


def _preparer_ajout(rapport: dict, zoho: Zoho, struct: dict, val_en: str,
                    dry_run: bool) -> dict:
    """Libère le libellé français : l'option anglaise (désormais unused dans
    tous les layouts) reprend son libellé anglais d'origine, ce qui permet
    ensuite d'ajouter l'option française sans « Duplicate option display_value ».
    """
    res = {"option": val_en, "http": None, "reponse": None, "erreur": None, "fait": False}
    if not isinstance(struct, dict) or "id" not in struct:
        res["erreur"] = "structure introuvable"
        return res
    opt = next((v for v in (struct.get("pick_list_values") or [])
                if str(v.get("actual_value") or "") == val_en and v.get("id")), None)
    if not opt:
        res["erreur"] = f"option {val_en} introuvable"
        return res
    if (opt.get("display_value") or "") == val_en:
        res["fait"] = True  # déjà renommée (libellé = valeur anglaise)
        return res
    if dry_run:
        return res
    corps = {"fields": [{"pick_list_values": [
        {"id": opt["id"], "actual_value": val_en, "display_value": val_en}]}]}
    r = zoho.req("PATCH", f"/settings/fields/{struct['id']}",
                 params={"module": "Deals"}, json=corps)
    res["http"] = r.status_code
    try:
        res["reponse"] = r.json()
    except Exception:
        res["reponse"] = r.text[:300]
    apres = _detail_champ(rapport, zoho, struct["id"])
    opt2 = next((v for v in (apres.get("pick_list_values") or [])
                 if v.get("id") == opt["id"]), None)
    res["fait"] = bool(opt2 and (opt2.get("display_value") or "") == val_en)
    if not res["fait"]:
        res["erreur"] = f"display non renommé en relecture : {opt2}"
    return res


def _ids_champs(zoho: Zoho) -> dict:
    """ids des champs Type et Lead_Source (decouverte dynamique)."""
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    ids = {}
    if r.status_code == 200:
        for f in r.json().get("fields", []):
            if f.get("api_name") in ("Type", "Lead_Source"):
                ids[f["api_name"]] = f.get("id")
    return ids


def _detail_layout(zoho: Zoho, lid: str) -> dict:
    r = zoho.req("GET", f"/settings/layouts/{lid}", params={"module": "Deals"})
    if r.status_code != 200:
        return {}
    j = r.json()
    for nest in ("layouts", "data"):
        if isinstance(j, dict) and nest in j:
            inner = j[nest]
            if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                inner = inner[0]
            if isinstance(inner, dict):
                j = inner
            break
    return j if isinstance(j, dict) else {}


def _iterer_deals(zoho: Zoho):
    """Itérateur paginé sur tous les Deals (champs Type/Lead_Source/Tag)."""
    params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200, "page": 1}
    for _ in range(10):
        r = zoho.req("GET", "/Deals", params=params)
        if r.status_code == 204:
            return
        if r.status_code != 200:
            return
        body = r.json()
        for d in body.get("data", []):
            yield d
        info = body.get("info", {})
        if not info.get("more_records"):
            return
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200,
                      "page_token": token}
        elif params.get("page"):
            params["page"] = params["page"] + 1
        else:
            return


def _migrer_valeurs_anglaises(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Migre TOUTES les affaires consommant encore « New Business »/« Partner »
    (hors périmètre Carbon Stop inclus) vers les valeurs françaises équivalentes,
    pour pouvoir retirer les valeurs anglaises des listes sans casser personne.
    """
    out = {"migrees": [], "erreurs": []}
    for d in _iterer_deals(zoho):
        payload = {}
        if d.get("Type") == TYPE_EN:
            payload["Type"] = TYPE_FR
        if d.get("Lead_Source") == SOURCE_EN:
            payload["Lead_Source"] = SOURCE_FR
        if not payload:
            continue
        if dry_run:
            out["migrees"].append({"deal": d.get("Deal_Name"), **payload})
            continue
        payload["id"] = d["id"]
        rr = zoho.req("PUT", "/Deals", json={"data": [payload]})
        ok = False
        if rr.status_code == 200:
            corps = rr.json().get("data", [{}])[0]
            ok = corps.get("code") == "SUCCESS"
            if not ok:
                out["erreurs"].append({"deal": d.get("Deal_Name"), "reponse": corps})
                continue
        else:
            out["erreurs"].append({"deal": d.get("Deal_Name"), "http": rr.status_code})
            continue
        fr = zoho.req("GET", f"/Deals/{d['id']}",
                      params={"fields": "Deal_Name,Type,Lead_Source"})
        fiche = (fr.json().get("data", [{}])[0] if fr.status_code == 200 else {})
        verif_ok = True
        if payload.get("Type") and fiche.get("Type") != TYPE_FR:
            verif_ok = False
        if payload.get("Lead_Source") and fiche.get("Lead_Source") != SOURCE_FR:
            verif_ok = False
        out["migrees"].append({"deal": d.get("Deal_Name"), **{
            k: v for k, v in payload.items() if k != "id"}, "verif": verif_ok})
        if not verif_ok:
            out["erreurs"].append({"deal": d.get("Deal_Name"),
                                   "relecture": {"Type": fiche.get("Type"),
                                                 "Lead_Source": fiche.get("Lead_Source")}})
    return out


def _supprimer_valeurs_layouts(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Retire « New Business » et « Partner » des listes : PATCH settings/layouts/{id}
    en ne persistant que les valeurs a garder (les autres passent en unused).
    Contrat v8 (doc update-custom-layout, sample « mark picklist options as unused »).
    """
    out = {"layouts": [], "erreur": None}
    a_exclure = {"Type": TYPE_EN, "Lead_Source": SOURCE_EN}
    ids_champs = _ids_champs(zoho)
    if set(ids_champs) != {"Type", "Lead_Source"}:
        out["erreur"] = f"champs introuvables : {ids_champs}"
        return out
    persistes = {}
    for api, fid in ids_champs.items():
        det = _detail_champ(rapport, zoho, fid)
        vals = det.get("pick_list_values") or []
        out[f"{api}_valeurs_field_level"] = [
            f"{v.get('actual_value')}|{v.get('display_value')}" for v in vals]
        persistes[api] = [
            {"id": v["id"], "display_value": v.get("display_value") or v.get("actual_value")}
            for v in vals
            if v.get("id") and str(v.get("actual_value") or "") != a_exclure[api]
        ]
    r = zoho.req("GET", "/settings/layouts", params={"module": "Deals"})
    if r.status_code != 200:
        out["erreur"] = f"GET layouts -> HTTP {r.status_code} : {r.text[:200]}"
        return out
    corps = r.json()
    layouts = corps.get("layouts", []) if isinstance(corps, dict) else []
    for lay in layouts:
        lid = lay.get("id")
        detail = _detail_layout(zoho, lid)
        sections = detail.get("sections") or lay.get("sections") or []
        entry = {"layout": detail.get("name") or lay.get("name"), "id": lid,
                 "sections": [], "http": None, "reponse": None, "verif": None}
        payload_sections = []
        for sec in sections:
            champs_sec = []
            for f in (sec.get("fields") or []):
                api = f.get("api_name")
                if api not in ids_champs and f.get("id") in ids_champs.values():
                    api = next(k for k, v in ids_champs.items() if v == f.get("id"))
                if api in ids_champs:
                    champs_sec.append({"id": f.get("id") or ids_champs[api],
                                       "pick_list_values": persistes[api]})
            if champs_sec:
                payload_sections.append({"id": sec.get("id"), "fields": champs_sec})
                entry["sections"].append(
                    {"id": sec.get("id"),
                     "champs": [c["id"] for c in champs_sec]})
        if not payload_sections:
            entry["note"] = "aucun champ Type/Lead_Source dans ce layout"
            out["layouts"].append(entry)
            continue
        if dry_run:
            out["layouts"].append(entry)
            continue
        pr = zoho.req("PATCH", f"/settings/layouts/{lid}", params={"module": "Deals"},
                      json={"layouts": [{"id": lid, "sections": payload_sections}]})
        entry["http"] = pr.status_code
        try:
            entry["reponse"] = pr.json()
        except Exception:
            entry["reponse"] = pr.text[:300]
        # verification en relecture : les valeurs anglaises ne doivent plus
        # apparaitre associees au layout pour ces champs
        apres = _detail_layout(zoho, lid)
        reste = []
        for sec in (apres.get("sections") or []):
            for f in (sec.get("fields") or []):
                if f.get("api_name") in a_exclure:
                    for v in (f.get("pick_list_values") or []):
                        if str(v.get("actual_value") or "") == a_exclure[f["api_name"]]:
                            reste.append({f["api_name"]: v})
        if reste:
            entry["verif"] = reste
        elif not any(sec.get("fields") for sec in (apres.get("sections") or [])):
            entry["verif"] = "non verifiable (layout sans champs en relecture)"
        else:
            entry["verif"] = "OK : valeurs anglaises absentes des listes"
        out["layouts"].append(entry)
    return out


def _iterer_deals_champs(zoho: Zoho, champs: str):
    """Itérateur paginé sur tous les Deals avec les champs demandés."""
    params = {"fields": champs, "per_page": 200, "page": 1}
    for _ in range(15):
        r = zoho.req("GET", "/Deals", params=params)
        if r.status_code == 204:
            return
        if r.status_code != 200:
            return
        body = r.json()
        for d in body.get("data", []):
            yield d
        info = body.get("info", {})
        if not info.get("more_records"):
            return
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": champs, "per_page": 200, "page_token": token}
        elif params.get("page"):
            params["page"] = params["page"] + 1
        else:
            return


def _ajouter_valeur_base_remu(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Assure la présence de la valeur « Gains » dans la picklist
    Base_de_r_mun_ration. Le champ est un champ personnalisé créé dans le
    layout Refinancement : le PATCH settings/fields répond SUCCESS mais
    n'attache PAS la valeur au layout (constaté le 07/12 : valeur invisible
    en relecture). Méthode fiable = PATCH settings/layouts/{id} en
    persistant les valeurs existantes + la nouvelle (recette layout v8)."""
    res = {"champ": "Base_de_r_mun_ration", "valeur": BASE_REMU,
           "deja_presente": False, "ajoutee": False, "http": None,
           "reponse": None, "erreur": None, "layouts": []}
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    if r.status_code != 200:
        res["erreur"] = f"GET settings/fields -> HTTP {r.status_code}"
        return res
    f = next((f for f in r.json().get("fields", [])
              if f.get("api_name") == "Base_de_r_mun_ration"), None)
    if not f:
        res["erreur"] = "champ Base_de_r_mun_ration introuvable"
        return res
    field_id = f.get("id")
    res["field_id"] = field_id
    # etat module-level (informatif : les valeurs visibles dependant du layout)
    det = _detail_champ(rapport, zoho, field_id)
    res["valeurs_module"] = sorted(
        str(v.get("actual_value")) for v in (det.get("pick_list_values") or []))
    # parcours des layouts : ou le champ vit-il, quelles valeurs y sont visibles
    rl = zoho.req("GET", "/settings/layouts", params={"module": "Deals"})
    if rl.status_code != 200:
        res["erreur"] = f"GET layouts -> HTTP {rl.status_code}"
        return res
    for lay in rl.json().get("layouts", []):
        lid = lay.get("id")
        detail = _detail_layout(zoho, lid)
        trouve = False
        for sec in (detail.get("sections") or []):
            for fl in (sec.get("fields") or []):
                if fl.get("api_name") != "Base_de_r_mun_ration" and fl.get("id") != field_id:
                    continue
                trouve = True
                vals = [v for v in (fl.get("pick_list_values") or []) if v.get("id")]
                entry = {"layout": detail.get("name") or lay.get("name"),
                         "layout_id": lid, "section_id": sec.get("id"),
                         "field_id": fl.get("id") or field_id,
                         "valeurs_avant": sorted(str(v.get("actual_value")) for v in vals)}
                res["layouts"].append(entry)
                if BASE_REMU in {str(v.get("actual_value")) for v in vals}:
                    entry["deja_presente"] = True
                    res["deja_presente"] = True
                    continue
                if dry_run:
                    entry["ajout_prevu"] = True
                    continue
                # persiste les existantes + la nouvelle (sinon elles passent unused)
                persistes = [{"id": v["id"],
                              "display_value": v.get("display_value") or v.get("actual_value")}
                             for v in vals]
                persistes.append({"actual_value": BASE_REMU, "display_value": BASE_REMU})
                corps = {"layouts": [{"id": lid, "sections": [{
                    "id": sec.get("id"),
                    "fields": [{"id": fl.get("id") or field_id,
                                "pick_list_values": persistes}]}]}]}
                pr = zoho.req("PATCH", f"/settings/layouts/{lid}",
                              params={"module": "Deals"}, json=corps)
                entry["http"] = pr.status_code
                try:
                    entry["reponse"] = pr.json()
                except Exception:
                    entry["reponse"] = pr.text[:300]
                apres = _detail_layout(zoho, lid)
                ok = False
                for sec2 in (apres.get("sections") or []):
                    for fl2 in (sec2.get("fields") or []):
                        if fl2.get("api_name") == "Base_de_r_mun_ration" or fl2.get("id") == field_id:
                            actuels = {str(v.get("actual_value")) for v in (fl2.get("pick_list_values") or [])}
                            entry["valeurs_apres"] = sorted(actuels)
                            ok = BASE_REMU in actuels
                entry["ajoutee"] = ok
                if ok:
                    res["ajoutee"] = True
                else:
                    res["erreur"] = f"{BASE_REMU} absente du layout en relecture"
                break
            if entry.get("ajoutee") is not None or entry.get("deja_presente") or entry.get("ajout_prevu") or entry.get("http"):
                break
        res["champ_dans_layout"] = res.get("champ_dans_layout") or trouve
    if not res["layouts"]:
        res["erreur"] = (res["erreur"] or "") + " champ absent de tous les layouts"
    return res


def _convention_holding(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Passe convention holding sur les affaires balisées : dérive tout des
    valeurs stockées (loyer, montant, durée), écrit Montant_Total_payer,
    Base_de_r_mun_ration, convention_holding, Apport_du_Client et Amount
    (= commission = 10 % des GAINS : total à payer - montant à financer),
    remplace l'ancienne note « base Loyers », puis vérifie en relecture."""
    out = {"affaires": [], "nb": 0, "nb_chiffrees": 0, "nb_deja_conformes": 0,
           "picklist_base": _ajouter_valeur_base_remu(rapport, zoho, dry_run)}
    for d in _iterer_deals_champs(zoho, CHAMPS_CONVENTION):
        if not _a_la_balise(d):
            continue
        out["nb"] += 1
        nom = d.get("Deal_Name")
        a = {"deal": nom, "id": d.get("id"), "action": "", "verification": None}
        out["affaires"].append(a)
        if d.get("Pipeline") != PIPELINE:
            a["action"] = f"pipeline inattendu : {d.get('Pipeline')}"
            rapport["avertissements"].append(f"{nom} : pipeline {d.get('Pipeline')}")
            continue
        loyer_brut = d.get("Loyer_mensuel_propos")
        montant_brut = d.get("Montant_financer")
        duree_brut = d.get("Dur_e_des_loyers")
        if loyer_brut is None or montant_brut is None or duree_brut is None:
            a["action"] = "chiffrage de base absent (loyer/montant/durée)"
            rapport["avertissements"].append(f"{nom} : chiffrage de base absent")
            continue
        loyer = float(loyer_brut)
        montant = float(montant_brut)
        duree = int(float(duree_brut))
        total = round(loyer * duree, 2)
        gains = round(total - montant, 2)
        commission = round(gains * PCT_CONVENTION / 100.0, 2)
        apport = round(montant * PART_APPORT, 2)
        cible = {
            "Montant_Total_payer": total,
            "Base_de_r_mun_ration": BASE_REMU,
            "convention_holding": PCT_CONVENTION,
            "Apport_du_Client": apport,
            "Amount": commission,
        }
        a.update({"montant_total_a_payer": total, "gains": gains,
                  "commission": commission,
                  "apport_client": apport, "loyer_mensuel": loyer,
                  "montant_financer": montant, "duree": duree})
        divergents = {k: v for k, v in cible.items() if not _egal(d.get(k), v)}
        desc = str(d.get("Description") or "")
        note_presente = MARQUEUR_NOTE_CONVENTION in desc
        if not divergents and note_presente:
            a["action"] = "deja conforme"
            out["nb_deja_conformes"] += 1
            if dry_run:
                continue
        else:
            a["action"] = "mise a jour prevue : " + ",".join(
                list(divergents) + ([] if note_presente else ["Description(note)"]))
            if dry_run:
                continue
        payload = {"id": d["id"]}
        payload.update(cible)
        if not note_presente:
            # remplace l'ancienne note « base Loyers » si présente, sinon ajoute
            desc_nettoyee = desc.replace(NOTE_CONVENTION_ANCIENNE, "").strip()
            payload["Description"] = (
                desc_nettoyee + ("\n\n" if desc_nettoyee else "") + NOTE_CONVENTION
            ).strip()
        r = zoho.req("PUT", "/Deals", json={"data": [payload]})
        if r.status_code == 200:
            corps = r.json().get("data", [{}])[0]
            if corps.get("code") == "SUCCESS":
                a["action"] = "convention posee"
                out["nb_chiffrees"] += 1
            else:
                a["action"] = f"refuse : {corps}"
                rapport["avertissements"].append(f"{nom} : refus PUT {corps}")
                continue
        else:
            a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
            rapport["avertissements"].append(f"{nom} : HTTP {r.status_code}")
            continue
        # verification complete en relecture
        fr = zoho.req("GET", f"/Deals/{d['id']}", params={"fields": CHAMPS_CONVENTION})
        if fr.status_code != 200:
            a["action"] += f" ; relecture HTTP {fr.status_code}"
            rapport["avertissements"].append(f"{nom} : relecture HTTP {fr.status_code}")
            continue
        fiche = fr.json().get("data", [{}])[0]
        ecarts = [k for k, v in cible.items() if not _egal(fiche.get(k), v)]
        if MARQUEUR_NOTE_CONVENTION not in str(fiche.get("Description") or ""):
            ecarts.append("note convention")
        if fiche.get("Pipeline") != PIPELINE:
            ecarts.append("pipeline")
        if not _a_la_balise(fiche):
            ecarts.append("balise")
        a["verification"] = {
            "etape": fiche.get("Stage"),
            "montant_total_a_payer": fiche.get("Montant_Total_payer"),
            "base": fiche.get("Base_de_r_mun_ration"),
            "pct_convention": fiche.get("convention_holding"),
            "apport_client": fiche.get("Apport_du_Client"),
            "amount_commission": fiche.get("Amount"),
            "gains_attendus": gains,
            "ecarts": ecarts,
        }
        if ecarts:
            rapport["avertissements"].append(f"{nom} non conforme : {ecarts}")
    return out


@workflows.activity()
async def chiffrer(dry_run: bool, mode: str = "convention") -> dict:
    data = json.loads((Path(__file__).parent / "carbonstop_deals.json").read_text(encoding="utf-8"))
    zoho = Zoho()
    rapport = {
        "dry_run": dry_run,
        "mode": mode,
        "date": str(date.today()),
        "formule_vr": {"part": PART_VR, "vie_restante_ans": VIE_RESTANTE_ANS,
                        "vie_totale_ans": VIE_TOTALE_ANS},
        "nb_comptes_lus": 0,
        "comptes_introuvables": [],
        "comptes_ambigus": {},
        "avertissements": [],
        "picklists": {"ajout": {}, "suppression": {}},
        "usage_valeurs_anglaises_avant": {},
        "usage_valeurs_anglaises_apres": {},
        "nb_affaires": 0,
        "resultats": [],
    }

    if mode == "convention":
        rapport["convention_holding"] = _convention_holding(rapport, zoho, dry_run)
        return rapport

    structures = _structures_settings(rapport, zoho)
    rapport["structures_brutes"] = {k: _resume_struct(v) for k, v in structures.items()}
    rapport["usage_valeurs_anglaises_avant"] = _scan_valeurs(zoho, rapport)

    # --- ETAPE A : libelle anglais rendu a l'option anglaise, puis ajout des
    #     valeurs francaises (AVANT toute ecriture de deal) ---
    rapport["picklists"]["renommage"] = {}
    for api, ajout, val_en in (("Type", TYPE_FR, TYPE_EN),
                               ("Lead_Source", SOURCE_FR, SOURCE_EN)):
        struct = structures.get(api)
        ren = _preparer_ajout(rapport, zoho, struct, val_en, dry_run)
        rapport["picklists"]["renommage"][api] = ren
        if not dry_run and ren.get("fait"):
            struct = _detail_champ(rapport, zoho, struct["id"])  # structure fraiche
        rapport["picklists"]["ajout"][api] = _ajouter_valeurs(
            rapport, zoho, api, struct, [ajout], dry_run)

    # --- ETAPE A2 : migration des affaires hors Carbon Stop encore anglaises ---
    rapport["migration_valeurs"] = _migrer_valeurs_anglaises(rapport, zoho, dry_run)

    # --- ETAPE B : chiffrage des deals balises ---
    comptes = _charger_comptes(rapport, zoho)
    rapport["account_type_scieries_recentes"] = {}
    for entree in data:
        res = {"scierie": entree["scierie"], "compte": None, "affaires": [], "erreurs": []}
        rapport["resultats"].append(res)
        compte = _trouver_compte(rapport, comptes, entree)
        if not compte:
            res["erreurs"].append("compte introuvable")
            continue
        res["compte"] = compte["Account_Name"]
        nom_compte = str(compte.get("Account_Name") or "")
        if nom_compte in ("SAVOLDELLI FRERES SCIERIE", "RICHPAL"):
            rapport["account_type_scieries_recentes"][nom_compte] = {
                "Account_Type": compte.get("Account_Type"), "id": compte.get("id")}

        deals = _lire_data(rapport, zoho, f"/Accounts/{compte['id']}/Deals",
                           {"fields": CHAMPS_DEALS, "per_page": 200})
        for d in deals:
            if not _a_la_balise(d):
                continue
            rapport["nb_affaires"] += 1
            prix = d.get("Prix_d_acquisition_HT")
            if prix is None:
                res["affaires"].append({"deal": d.get("Deal_Name"), "erreur": "Prix HT absent"})
                continue
            montant = round(float(prix), 2)
            loyer = _loyer_mensuel(montant, TAUX_PCT, DUREE_MOIS)
            vr = round(montant * PART_VR, 2)
            cible = {
                "Type": TYPE_FR,
                "Lead_Source": SOURCE_FR,
                "Taux_nominal_accord": TAUX_PCT,
                "Montant_financer": montant,
                "Dur_e_des_loyers": DUREE_MOIS,
                "Loyer_mensuel_propos": loyer,
                "Valeur_r_siduelle": vr,
            }
            a = {"deal": d.get("Deal_Name"), "id": d.get("id"), "montant_financer": montant,
                 "loyer_mensuel": loyer, "valeur_residuelle": vr, "action": "", "verification": None}
            res["affaires"].append(a)
            divergents = {k: v for k, v in cible.items() if not _egal(d.get(k), v)}
            financement_ok = (d.get("Financeur_organismes") or {}).get("id") == FINANCEUR_ID
            desc = str(d.get("Description") or "")
            note_presente = MARQUEUR_NOTE in desc
            if not divergents and financement_ok and note_presente:
                a["action"] = "deja conforme"
                if dry_run:
                    continue
            else:
                a["action"] = "mise a jour prevue : " + ",".join(
                    list(divergents) + ([] if financement_ok else ["Financeur_organismes"])
                    + ([] if note_presente else ["Description(note)"]))
                if dry_run:
                    continue
            payload = {"id": d["id"]}
            payload.update(cible)
            if not financement_ok:
                payload["Financeur_organismes"] = {"id": FINANCEUR_ID}
            if not note_presente:
                payload["Description"] = (desc + ("\n\n" if desc else "") + NOTE_CHIFFRAGE).strip()
            r = zoho.req("PUT", "/Deals", json={"data": [payload]})
            if r.status_code == 200:
                corps = r.json().get("data", [{}])[0]
                if corps.get("code") == "SUCCESS":
                    a["action"] = "chiffree"
                else:
                    a["action"] = f"refuse : {corps}"
                    continue
            else:
                a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
                continue
            # verification complete en relecture
            fr = zoho.req("GET", f"/Deals/{d['id']}",
                          params={"fields": CHAMPS_DEALS + ",Amount"})
            if fr.status_code != 200:
                a["action"] += f" ; relecture HTTP {fr.status_code}"
                continue
            fiche = fr.json().get("data", [{}])[0]
            ecarts = [k for k, v in cible.items() if not _egal(fiche.get(k), v)]
            if (fiche.get("Financeur_organismes") or {}).get("id") != FINANCEUR_ID:
                ecarts.append("Financeur_organismes")
            if MARQUEUR_NOTE not in str(fiche.get("Description") or ""):
                ecarts.append("note chiffrage")
            if fiche.get("Pipeline") != PIPELINE:
                ecarts.append("pipeline")
            if not _a_la_balise(fiche):
                ecarts.append("balise")
            if fiche.get("Amount") is not None:
                ecarts.append("Amount modifie !")
            a["verification"] = {
                "etape": fiche.get("Stage"), "type": fiche.get("Type"),
                "origine": fiche.get("Lead_Source"), "taux": fiche.get("Taux_nominal_accord"),
                "montant_financer": fiche.get("Montant_financer"),
                "duree": fiche.get("Dur_e_des_loyers"),
                "loyer": fiche.get("Loyer_mensuel_propos"),
                "vr": fiche.get("Valeur_r_siduelle"),
                "financeur": (fiche.get("Financeur_organismes") or {}).get("name"),
                "balise": [t.get("name") for t in (fiche.get("Tag") or [])],
                "ecarts": ecarts,
            }
            if ecarts:
                rapport["avertissements"].append(
                    f"{d.get('Deal_Name')} non conforme : {ecarts}")

    # --- ETAPE C : re-scan puis retrait des valeurs anglaises des listes (layouts) ---
    rapport["usage_valeurs_anglaises_apres"] = _scan_valeurs(zoho, rapport)
    if dry_run:
        for api, val_en in (("Type", TYPE_EN), ("Lead_Source", SOURCE_EN)):
            consos = rapport["usage_valeurs_anglaises_apres"][api]
            rapport["picklists"]["suppression"][api] = {
                "prevu": val_en, "consommateurs_restants": consos,
                "sera_supprimee": not consos}
        rapport["suppression_layouts"] = {
            "prevu": "PATCH settings/layouts : « New Business » et « Partner » "
                     "marquees unused dans tous les layouts Deals"}
    else:
        bloques = {api: rapport["usage_valeurs_anglaises_apres"][api]
                   for api in ("Type", "Lead_Source")}
        if any(bloques.values()):
            rapport["picklists"]["suppression"] = {
                "supprimee": False, "consommateurs_restants": bloques}
        else:
            rapport["suppression_layouts"] = _supprimer_valeurs_layouts(
                rapport, zoho, dry_run=False)
    return rapport


@workflows.workflow.define(
    name="chiffrage-carbonstop-deals",
    workflow_display_name="Chiffrage affaires Carbon Stop",
    workflow_description="Chiffrage TEST des affaires Carbon-Stop : taux 8 %, 60 loyers, "
                          "loyer mensuel, valeur residuelle (formule vie utile 15/20 ans), "
                          "financeur Societe Generale, valeurs picklist francaises.",
)
class ChiffrageCarbonStopWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ChiffrageInput) -> dict:
        return await chiffrer(dry_run=input.dry_run, mode=input.mode)
