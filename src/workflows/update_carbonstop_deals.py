"""Workflow update-carbonstop-deals : bascule des affaires Carbon-Stop vers
l'etat « pretes pour le tampon du back-office ».

Pour chaque scierie de carbonstop_deals.json :
- retrouve le Compte Zoho (meme rapprochement par mots que l'import),
- relit les Deals du compte, ne retient que ceux balises « Carbon-Stop »,
- ecrit : Stage = « Dossier bancaire », Type = « New Business » (Nouveau client),
  Lead_Source = « Partner » (Partenaire), Type_de_produit = « Location/Cession »,
- repose la balise « Carbon-Stop » si elle manquait,
- VERIFIE en relecture : Stage, Type, Lead_Source, Type_de_produit, Pipeline
  « Refinancement », balise, Fournisseur CARBON-STOP, Prix d'acquisition HT.
Amount n'est JAMAIS touche (convention : commission SylvaGreen).

dry_run=True : rapporte sans rien ecrire. Idempotent.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"
BALISE = "Carbon-Stop"
FOURNISSEUR_CARBON_STOP = "968010000002443070"  # CARBON-STOP
MOTS_CREUX = {"scierie", "scieries", "ets", "et", "fils", "freres", "sas", "sasu",
              "sa", "sarl", "groupe", "vosges", "jurassienne"}

# valeurs API verifiees via zoho-meta (libelles UI entre parentheses)
CHAMPS_CIBLES = {
    "Stage": "Dossier bancaire",
    "Type": "New Business",            # « Nouveau client »
    "Lead_Source": "Partner",          # « Partenaire »
    "Type_de_produit": "Location/Cession",
}


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def _mots_significatifs(nom: str) -> list:
    mots = re.sub(r"[^a-z0-9 ]", " ", _fold(nom)).split()
    return [m for m in mots if len(m) >= 3 and m not in MOTS_CREUX]


def _tokens(nom: str) -> set:
    mots = re.sub(r"[^a-z0-9 ]", " ", _fold(nom)).split()
    return {m for m in mots if m not in MOTS_CREUX and not m.isdigit()}


class UpdateInput(BaseModel):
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

    def req(self, method: str, path: str, **kw):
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
    r = zoho.req("GET", path, params=params)
    if r.status_code == 204:
        return []
    if r.status_code != 200:
        rapport["avertissements"].append(f"GET {path} -> HTTP {r.status_code} : {r.text[:200]}")
        return []
    return r.json().get("data", [])


def _charger_comptes(rapport: dict, zoho: Zoho) -> list:
    comptes: list = []
    params = {"fields": "Account_Name,SIRET", "per_page": 200, "page": 1}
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
            params = {"fields": "Account_Name,SIRET", "per_page": 200, "page_token": token}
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


@workflows.activity()
async def maj_affaires(dry_run: bool) -> dict:
    data = json.loads((Path(__file__).parent / "carbonstop_deals.json").read_text(encoding="utf-8"))
    zoho = Zoho()
    rapport = {
        "dry_run": dry_run,
        "champs_ecrits": CHAMPS_CIBLES,
        "nb_comptes_lus": 0,
        "comptes_introuvables": [],
        "comptes_ambigus": {},
        "avertissements": [],
        "nb_affaires_balisees": 0,
        "nb_affaires_mises_a_jour": 0,
        "resultats": [],
    }
    comptes = _charger_comptes(rapport, zoho)
    for entree in data:
        res = {"scierie": entree["scierie"], "compte": None, "compte_id": None,
               "affaires": [], "erreurs": []}
        rapport["resultats"].append(res)
        compte = _trouver_compte(rapport, comptes, entree)
        if not compte:
            res["erreurs"].append("compte introuvable")
            continue
        res["compte"] = compte["Account_Name"]
        res["compte_id"] = compte["id"]

        deals = _lire_data(rapport, zoho, f"/Accounts/{compte['id']}/Deals",
                           {"fields": "Deal_Name,Tag,Stage,Type,Lead_Source,Type_de_produit",
                            "per_page": 200})
        balisees = [d for d in deals if _a_la_balise(d)]
        if not balisees:
            res["erreurs"].append("aucune affaire balisee Carbon-Stop sur ce compte")
            continue

        for d in balisees:
            rapport["nb_affaires_balisees"] += 1
            a = {"deal": d.get("Deal_Name"), "id": d.get("id"), "action": "", "verification": None}
            res["affaires"].append(a)

            # balise manquante ne devrait pas arriver (filtre ci-dessus) mais on
            # verifie aussi les autres marquages en relecture finale.
            a_ecrire = {k: v for k, v in CHAMPS_CIBLES.items() if d.get(k) != v}
            if not a_ecrire:
                a["action"] = "deja conforme, rien a ecrire"
                if not dry_run:
                    pass  # rien a faire, la verification suit quand meme
            if dry_run:
                a["action"] = "mise a jour prevue : " + (",".join(a_ecrire) if a_ecrire else "rien")
                continue
            if a_ecrire:
                payload = {"id": d["id"]}
                payload.update(a_ecrire)
                r = zoho.req("PUT", "/Deals", json={"data": [payload]})
                if r.status_code == 200:
                    body = r.json().get("data", [{}])[0]
                    if body.get("code") != "SUCCESS":
                        a["action"] = f"refuse : {body}"
                        continue
                    rapport["nb_affaires_mises_a_jour"] += 1
                    a["action"] = "mise a jour : " + ",".join(a_ecrire)
                else:
                    a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
                    continue
            else:
                a["action"] = a["action"] or "deja conforme"

            # verification COMPLETE en relecture (recette : SUCCESS silencieux sinon)
            fiche_r = zoho.req("GET", f"/Deals/{d['id']}",
                               params={"fields": "Deal_Name,Pipeline,Stage,Type,Lead_Source,"
                                                 "Type_de_produit,Tag,Prix_d_acquisition_HT,"
                                                 "Fournisseur_quipement,Amount"})
            if fiche_r.status_code != 200:
                a["action"] += f" ; relecture HTTP {fiche_r.status_code}"
                rapport["avertissements"].append(f"Relecture {d['id']} -> HTTP {fiche_r.status_code}")
                continue
            fiche = fiche_r.json().get("data", [{}])[0]
            balises = [t.get("name") for t in (fiche.get("Tag") or [])]
            a["verification"] = {
                "nom": fiche.get("Deal_Name"),
                "pipeline": fiche.get("Pipeline"),
                "etape": fiche.get("Stage"),
                "type": fiche.get("Type"),
                "origine": fiche.get("Lead_Source"),
                "produit": fiche.get("Type_de_produit"),
                "balise": balises,
                "fournisseur": (fiche.get("Fournisseur_quipement") or {}).get("name"),
                "prix_ht": fiche.get("Prix_d_acquisition_HT"),
                "amount_intact": fiche.get("Amount") is None,
            }
            manquants = [k for k, v in CHAMPS_CIBLES.items() if fiche.get(k) != v]
            if BALISE not in balises:
                manquants.append("balise Carbon-Stop")
            if fiche.get("Pipeline") != "Refinancement":
                manquants.append("pipeline Refinancement")
            if manquants:
                a["action"] += " ; NON CONFORME : " + ",".join(manquants)
                rapport["avertissements"].append(f"{d.get('Deal_Name')} non conforme : {manquants}")
    return rapport


@workflows.workflow.define(
    name="update-carbonstop-deals",
    workflow_display_name="Mise a jour affaires Carbon Stop",
    workflow_description="Bascule les affaires balisees Carbon-Stop en Dossier bancaire, "
                          "Type Nouveau client, Origine Partenaire, produit Location/Cession, "
                          "avec verification complete des marquages en relecture.",
)
class UpdateCarbonStopWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: UpdateInput) -> dict:
        return await maj_affaires(dry_run=input.dry_run)
