"""Workflow import-carbonstop-deal : creation des affaires Refinancement Carbon Stop.

Import idempotent depuis src/workflows/carbonstop_deals.json :
- retrouve le Compte scierie (recherche par nom + filtre mots significatifs + dept),
- cree/met a jour les Contacts rattaches au compte (enrichissement des champs vides seulement),
- cree les Deals du Pipeline "Refinancement" (layout Refinancement, etape Qualification,
  Closing_Date = J+90 faute de devis), champ Prix_d_acquisition_HT = estimation marche,
  Fournisseur = CARBON-STOP (lookup), Amount JAMAIS touche (convention : commission),
- pose la balise "Carbon-Stop" sur chaque affaire (convention D1, lue par le tampon Zoho),
- verifie chaque ecriture en relecture.

dry_run=true : tout resout, aucune ecriture.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"
LAYOUT_REFINANCEMENT = "968010000002421014"
PIPELINE = "Refinancement"
ETAPE = "Qualification"
FOURNISSEUR_CARBON_STOP = "968010000002443070"  # CARBON-STOP
BALISE = "Carbon-Stop"
MOTS_CREUX = {"scierie", "scieries", "ets", "et", "fils", "freres", "sas", "sasu",
              "sa", "sarl", "groupe", "vosges", "jurassienne"}

MOTIF_NOTE = ("[05/12/2026] Import Carbon Stop (fichier Carbon-Stop_scieries_all requalifie) : "
              "affaire issue de la prospection Carbon Stop (colonne TermoLegno). "
              "Equipement identifie : {equipement}. "
              "Montant ESTIME marche HT (pas de devis fournisseur a ce jour) : {montant} EUR. {note}")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def _mots_significatifs(nom: str) -> list[str]:
    mots = re.sub(r"[^a-z0-9 ]", " ", _fold(nom)).split()
    return [m for m in mots if len(m) >= 3 and m not in MOTS_CREUX]


class ImportInput(BaseModel):
    dry_run: bool = True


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

    def req(self, method: str, path: str, **kw) -> httpx.Response:
        if not self.token:
            self._refresh()
        for attempt in range(2):
            headers = {"Authorization": "Zoho-oauthtoken " + self.token}
            r = self.client.request(method, f"{ZOHO_CRM}{path}", headers=headers, **kw)
            if r.status_code == 401 and attempt == 0:
                self._refresh()
                continue
            return r
        return r


def _lire_data(rapport: dict, zoho: Zoho, path: str, params: dict) -> list:
    """GET qui retourne une liste (204 = vide)."""
    r = zoho.req("GET", path, params=params)
    if r.status_code == 204:
        return []
    if r.status_code != 200:
        rapport["avertissements"].append(f"GET {path} -> HTTP {r.status_code} : {r.text[:200]}")
        return []
    return r.json().get("data", [])


def _verifier_ecriture(rapport: dict, zoho: Zoho, module: str, rid: str, champs: str) -> dict:
    """Relit la fiche pour verifier l'ecriture reelle (recette : SUCCESS silencieux sinon)."""
    r = zoho.req("GET", f"/{module}/{rid}", params={"fields": champs})
    if r.status_code != 200:
        rapport["avertissements"].append(f"Relecture {module}/{rid} -> HTTP {r.status_code}")
        return {}
    return r.json().get("data", [{}])[0]


def _tokens(nom: str) -> set[str]:
    mots = re.sub(r"[^a-z0-9 ]", " ", _fold(nom)).split()
    return {m for m in mots if m not in MOTS_CREUX and not m.isdigit()}


def _charger_comptes(rapport: dict, zoho: Zoho) -> list:
    """Liste complete des comptes (pagination), pour un rapprochement fiable par mots."""
    comptes: list = []
    params = {"fields": "Account_Name,SIRET,Industry,Billing_Code,Account_Site,Billing_City,Phone",
              "per_page": 200, "page": 1}
    while True:
        r = zoho.req("GET", "/Accounts", params=params)
        if r.status_code == 204:
            break
        if r.status_code != 200:
            rapport["avertissements"].append(f"Liste comptes -> HTTP {r.status_code} : {r.text[:150]}")
            break
        body = r.json()
        comptes.extend(body.get("data", []))
        info = body.get("info", {})
        if not info.get("more_records"):
            break
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": params["fields"], "per_page": 200, "page_token": token}
        else:
            if params.get("page"):
                params["page"] = params["page"] + 1
            else:
                break
    rapport["nb_comptes_lus"] = len(comptes)
    return comptes


def _trouver_compte(rapport: dict, comptes: list, entree: dict) -> dict | None:
    """Rapprochement par ensemble de mots (les mots creux sont ignores) :
    0) ensemble exact apres nettoyage, 1) sur-ensemble minimal (moins de mots en trop),
    2) presence du premier mot significatif. Deux candidats de noms identiques = doublon CRM :
    on retient celui avec SIRET et on le signale."""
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
    retenus = exacts or [a for _, a in sorted(proches)[:1]] if proches or exacts else []
    if not retenus:
        racine = entree["racines"][0].lower()
        for a in comptes:
            if racine in " ".join(_tokens(a["Account_Name"])):
                retenus.append(a)
                break
    if not retenus:
        rapport["comptes_introuvables"].append(entree["scierie"])
        return None
    if len(retenus) > 1:
        # doublon probable : noms normalises identiques -> preferer SIRET, sinon alerte
        noms = {_fold(" ".join(sorted(_tokens(a["Account_Name"]))) + " " + _fold(a["Account_Name"])) for a in retenus}
        with_siret = [a for a in retenus if a.get("SIRET")]
        if with_siret:
            rapport["doublons_compte"][entree["scierie"]] = [a["Account_Name"] + " (id " + a["id"] + ")" for a in retenus]
            return with_siret[0]
    if len(retenus) == 1:
        return retenus[0]
    rapport["comptes_ambigus"][entree["scierie"]] = [a["Account_Name"] for a in retenus[:5]]
    return None


def _trouver_contact(contacts: list, prenom: str, nom: str) -> dict | None:
    nf = _fold(nom)
    pf = _fold(prenom)
    for c in contacts:
        if nf in _fold(c.get("Last_Name") or "") and (not pf or pf in _fold(c.get("First_Name") or "")):
            return c
    for c in contacts:
        if nf in _fold(c.get("Last_Name") or "") and not c.get("First_Name"):
            return c
    return None


def _deals_compte(rapport: dict, zoho: Zoho, compte_id: str) -> list:
    return _lire_data(rapport, zoho, f"/Accounts/{compte_id}/Deals",
                      {"fields": "Deal_Name,Stage,Pipeline", "per_page": 200})


def _prochain_index(deals: list, code: str) -> int:
    maxi = 0
    for d in deals:
        m = re.match(rf"^{code}-(\d{{3}})", str(d.get("Deal_Name") or ""))
        if m:
            maxi = max(maxi, int(m.group(1)))
    return maxi + 1


def _code_compte(nom: str) -> str:
    """Code = 3 premieres lettres du mot SIGNIFICATIF du nom (jamais 'SCIERIE'/'SARL'/...)."""
    mots = _mots_significatifs(nom)
    lettres = re.sub(r"[^A-Za-z]", "", _fold(mots[0] if mots else nom))[:3].upper()
    return lettres


@workflows.activity()
async def importer(dry_run: bool) -> dict:
    data = json.loads((Path(__file__).parent / "carbonstop_deals.json").read_text(encoding="utf-8"))
    zoho = Zoho()
    rapport = {
        "dry_run": dry_run,
        "date": str(date.today()),
        "comptes_introuvables": [],
        "comptes_ambigus": {},
        "doublons_compte": {},
        "comptes_a_creer": [],
        "comptes_crees": [],
        "avertissements": [],
        "resultats": [],
    }
    closing = str(date.today() + timedelta(days=90))
    comptes = _charger_comptes(rapport, zoho)
    for entree in data:
        res = {"scierie": entree["scierie"], "compte": None, "compte_id": None,
               "contacts": [], "affaires": [], "erreurs": []}
        rapport["resultats"].append(res)
        compte = _trouver_compte(rapport, comptes, entree)
        if not compte:
            # compte absent du CRM : creation a partir des donnees du fichier Carbon Stop
            if dry_run:
                rapport["comptes_a_creer"].append(entree["scierie"])
                res["erreurs"].append("Compte absent du CRM : sera cree a partir du fichier Carbon Stop")
                continue
            payload_compte = {
                "Account_Name": entree["scierie"],
                "Industry": "Scieries",
                "Phone": entree.get("tel") or "",
                "Billing_Code": entree.get("cp") or "",
                "Billing_City": entree.get("commune") or "",
                "Description": ("[05/12/2026] Compte cree depuis le fichier Carbon Stop "
                                "(prospection Carbon Stop, scieries) ; SIREN a resoudre."),
            }
            if not payload_compte["Phone"]:
                del payload_compte["Phone"]
            rc = zoho.req("POST", "/Accounts", json={"data": [payload_compte]})
            if rc.status_code in (200, 201):
                dc = rc.json().get("data", [{}])[0]
                if dc.get("code") in ("SUCCESS", "CREATE_SUCCESS", None):
                    compte = {"id": dc.get("details", {}).get("id"),
                              "Account_Name": entree["scierie"], "SIRET": None}
                    rapport["comptes_crees"].append(f"{entree['scierie']} (id {compte['id']})")
                else:
                    res["erreurs"].append(f"Creation compte refusee : {dc}")
                    continue
            else:
                res["erreurs"].append(f"Creation compte HTTP {rc.status_code} : {rc.text[:200]}")
                continue
        res["compte"] = compte["Account_Name"]
        res["compte_id"] = compte["id"]
        code = _code_compte(entree["scierie"])

        # --- Contacts ---
        contacts = _lire_data(rapport, zoho, f"/Accounts/{compte['id']}/Contacts",
                               {"fields": "First_Name,Last_Name,Email,Phone,Mobile,Designation", "per_page": 200})
        for ct in entree["contacts"]:
            existant = _trouver_contact(contacts, ct["prenom"], ct["nom"])
            tel = str(ct.get("tel") or "").strip()
            actions = {"contact": f"{ct['prenom']} {ct['nom']}", "action": "", "id": None}
            res["contacts"].append(actions)
            if not existant:
                if dry_run:
                    actions["action"] = "creation (dry run)"
                else:
                    payload = {
                        "Last_Name": ct["nom"],
                        "First_Name": ct["prenom"],
                        "Account_Name": {"id": compte["id"]},
                        "Description": ("[05/12/2026] Contact importe du fichier Carbon Stop "
                                        "(prospection Carbon Stop, scieries)."),
                    }
                    if ct.get("fonction"):
                        payload["Designation"] = ct["fonction"]
                    if ct.get("email"):
                        payload["Email"] = ct["email"]
                    if ct.get("tel"):
                        payload["Phone"] = ct["tel"]
                    r = zoho.req("POST", "/Contacts", json={"data": [payload]})
                    if r.status_code in (200, 201):
                        d = r.json().get("data", [{}])[0]
                        if d.get("code") in ("SUCCESS", "CREATE_SUCCESS", None):
                            cid = d.get("details", {}).get("id")
                            actions["action"] = "cree"
                            actions["id"] = cid
                            fiche = _verifier_ecriture(rapport, zoho, "Contacts", cid,
                                                       "First_Name,Last_Name,Email,Account_Name,Designation")
                            actions["verification"] = {
                                "nom": fiche.get("First_Name", "") + " " + fiche.get("Last_Name", ""),
                                "compte": (fiche.get("Account_Name") or {}).get("name"),
                                "email": fiche.get("Email"),
                            }
                            contacts.append({"id": cid, "Last_Name": ct["nom"], "First_Name": ct["prenom"]})
                        else:
                            actions["action"] = f"refuse : {d}"
                    else:
                        actions["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
            else:
                actions["id"] = existant["id"]
                maj = {}
                if ct.get("email") and not existant.get("Email"):
                    maj["Email"] = ct["email"]
                if ct.get("fonction") and not existant.get("Designation"):
                    maj["Designation"] = ct["fonction"]
                if not maj:
                    actions["action"] = "deja present, rien a completer"
                elif dry_run:
                    actions["action"] = "mise a jour (dry run) : " + ",".join(maj)
                else:
                    maj["id"] = existant["id"]
                    r = zoho.req("PUT", "/Contacts", json={"data": [maj]})
                    if r.status_code == 200:
                        actions["action"] = "mis a jour : " + ",".join(k for k in maj if k != "id")
                        fiche = _verifier_ecriture(rapport, zoho, "Contacts", existant["id"],
                                                   "Email,Designation")
                        actions["verification"] = {"email": fiche.get("Email"), "fonction": fiche.get("Designation")}
                    else:
                        actions["action"] = f"HTTP {r.status_code} : {r.text[:200]}"

        # --- Affaires ---
        deals = _deals_compte(rapport, zoho, compte["id"])
        for dl in entree["deals"]:
            equipement = dl["equipement"]
            montant = dl["montant"]
            eq_fold = _fold(equipement.split(" (")[0])
            deja = [d for d in deals if eq_fold[:12] in _fold(str(d.get("Deal_Name") or ""))]
            a = {"equipement": equipement, "montant_estime": montant, "action": "", "deal_id": None, "nom": None}
            res["affaires"].append(a)
            if deja:
                a["action"] = "deja existante, ignoree"
                a["deal_id"] = deja[0]["id"]
                a["nom"] = deja[0]["Deal_Name"]
                continue
            index = _prochain_index(deals, code)
            nom = f"{code}-{index:03d} — {equipement}"
            a["nom"] = nom
            if dry_run:
                a["action"] = "creation (dry run)"
                continue
            note = dl.get("note") or ""
            payload = {
                "Deal_Name": nom,
                "Pipeline": PIPELINE,
                "Stage": ETAPE,
                "Layout": {"id": LAYOUT_REFINANCEMENT},
                "Account_Name": {"id": compte["id"]},
                "Contact_Name": {"id": res["contacts"][0]["id"]} if res["contacts"] and res["contacts"][0].get("id") else None,
                "Closing_Date": closing,
                "Equipement_nature_et_marque": f"{equipement} — estimation marche, sans devis fournisseur",
                "Prix_d_acquisition_HT": montant,
                "Fournisseur_quipement": {"id": FOURNISSEUR_CARBON_STOP},
                "Description": MOTIF_NOTE.format(equipement=equipement, montant=f"{montant:,}".replace(",", " "),
                                                note=("Note : " + note + ".") if note else ""),
            }
            if payload["Contact_Name"] is None:
                del payload["Contact_Name"]
            r = zoho.req("POST", "/Deals", json={"data": [payload]})
            if r.status_code in (200, 201):
                d = r.json().get("data", [{}])[0]
                if d.get("code") in ("SUCCESS", "CREATE_SUCCESS", None):
                    did = d.get("details", {}).get("id")
                    a["deal_id"] = did
                    a["action"] = "creee"
                    # balise Carbon-Stop
                    rt = zoho.req("POST", f"/Deals/{did}/actions/add_tags",
                                  json={"over_write": "false", "tags": [{"name": BALISE}]})
                    a["balise"] = f"HTTP {rt.status_code}" if rt.status_code not in (200, 201) else BALISE
                    # verification en relecture
                    fiche = _verifier_ecriture(rapport, zoho, "Deals", did,
                                                "Deal_Name,Pipeline,Stage,Prix_d_acquisition_HT,Fournisseur_quipement,Tag,Account_Name")
                    a["verification"] = {
                        "nom": fiche.get("Deal_Name"),
                        "pipeline": fiche.get("Pipeline"),
                        "etape": fiche.get("Stage"),
                        "prix_ht": fiche.get("Prix_d_acquisition_HT"),
                        "fournisseur": (fiche.get("Fournisseur_quipement") or {}).get("name"),
                        "balise": [t.get("name") for t in (fiche.get("Tag") or [])],
                        "compte": (fiche.get("Account_Name") or {}).get("name"),
                    }
                    deals.append({"Deal_Name": nom, "id": did})
                else:
                    a["action"] = f"refuse : {d}"
            else:
                a["action"] = f"HTTP {r.status_code} : {r.text[:300]}"
    return rapport


@workflows.workflow.define(
    name="import-carbonstop-deals",
    workflow_display_name="Import affaires Carbon Stop",
    workflow_description="Import idempotent des affaires Refinancement Carbon Stop (deals + contacts + balise).",
)
class ImportCarbonStopWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ImportInput) -> dict:
        return await importer(dry_run=input.dry_run)
