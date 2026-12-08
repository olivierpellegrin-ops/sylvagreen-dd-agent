"""Workflow rattacher-comptes-deals : comptes bénéficiaires des affaires
balisées « Carbon-Stop » du pipeline « Refinancement » (demande du
08/12/2026).

Épisode 1 (08/12) : création du compte BGI Bourgogne Granulés Industrie
(SIREN 909897050, siège 1 allée des Chapelains 71600 Paray-le-Monial,
source registre national) pour remplacer le compte inexistant « Granulats
BGI ». LE PIÈGE : le endpoint /search de Zoho indexe avec un DÉLAI de
quelques minutes → la relecture SIRET juste après la création échoue et
l'activité a été rejouée 3 fois, créant probablement 3 DOUBLONS.

Épisode 2 (cette version) : plus AUCUNE recherche via /search. Le scan
pagine TOUT le module Accounts (filtrage côté client, immuni contre le
délai d'indexation) :

- action="verifier" (défaut) : liste tous les comptes BGI/Granulats et
  Lesbats (id, nom, SIRET, région, adresse) pour arbitrer les doublons ;
- action="nettoyer" : supprime les supprimer_ids (sauf garder_id) puis
  re-scanne pour vérifier qu'il ne reste qu'un compte BGI.

La suppression Zoho passe par la corbeille (récupérable dans l'UI).
"""

from __future__ import annotations

import os
import unicodedata

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"

CHAMPS_COMPTES = (
    "Account_Name,SIRET,Billing_State,Billing_City,Billing_Code,"
    "Billing_Street,Industry"
)


class RattacherComptesInput(BaseModel):
    """action="verifier" : scan complet (défaut, lecture seule).

    action="nettoyer" : supprime supprimer_ids (sauf garder_id), puis
    re-scanne pour vérifier.
    action="lire" : fiche complète des Deals ids (tous les champs lus
    par la synchro du back-office).
    """

    action: str = "verifier"
    garder_id: str | None = None
    supprimer_ids: list[str] | None = None
    ids: list[str] | None = None


def _norm(v) -> str:
    return (v or "").strip()


def _sans_accent(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


async def _jeton(client) -> str:
    t = await client.post(
        ZOHO_ACCOUNTS,
        params={
            "refresh_token": os.environ.get("ZOHO_REFRESH_TOKEN", ""),
            "client_id": os.environ.get("ZOHO_CLIENT_ID", ""),
            "client_secret": os.environ.get("ZOHO_CLIENT_SECRET", ""),
            "grant_type": "refresh_token",
        },
    )
    tb = t.json()
    if "access_token" not in tb:
        raise ValueError(f"Refresh token Zoho refusé : HTTP {t.status_code} / {tb}")
    return tb["access_token"]


async def _scan_comptes(client, headers) -> dict:
    """Pagine TOUT le module Accounts et filtre côté client.

    Aucune dépendance au endpoint /search (délai d'indexation Zoho).
    """
    lus = 0
    bgi = []
    lesbiansats = []
    # Pagination v8 : au-delà des 2000 premiers enregistrements, Zoho EXIGE
    # page_token (sinon DISCRETE_PAGINATION_LIMIT_EXCEEDED) — même logique
    # que lireTamponZoho du back-office.
    params: dict = {"fields": CHAMPS_COMPTES, "per_page": 200, "page": 1}
    for _garde in range(25):
        r = await client.get(
            f"{ZOHO_CRM}/Accounts",
            params=params,
            headers=headers,
        )
        if r.status_code == 204:
            break
        if r.status_code != 200:
            raise ValueError(
                f"Lecture des comptes refusée : HTTP {r.status_code} / {r.text[:300]}"
            )
        body = r.json()
        for c in body.get("data", []):
            lus += 1
            nom = _norm(c.get("Account_Name"))
            botte = _sans_accent(nom).lower()
            siret = "".join(ch for ch in _norm(c.get("SIRET")) if ch.isdigit())
            fiche = {
                "id": str(c.get("id")),
                "nom": nom,
                "siret": _norm(c.get("SIRET")) or None,
                "region": _norm(c.get("Billing_State")) or None,
                "ville": _norm(c.get("Billing_City")) or None,
                "cp": _norm(c.get("Billing_Code")) or None,
                "rue": _norm(c.get("Billing_Street")) or None,
                "industry": _norm(c.get("Industry")) or None,
            }
            if "bgi" in botte or "granulats" in botte or siret.startswith(
                "909897050"
            ):
                bgi.append(fiche)
            if "lesbats" in botte:
                lesbiansats.append(fiche)
        info = body.get("info") or {}
        if not info.get("more_records"):
            break
        token = info.get("next_page_token")
        if not token:
            break
        params = {"fields": CHAMPS_COMPTES, "per_page": 200, "page_token": token}
    return {"nb_comptes_lus": lus, "bgi": bgi, "lesbats": lesbiansats}


@workflows.activity()
async def rattacher_comptes(
    action: str,
    garder_id: str | None,
    supprimer_ids: list[str] | None,
    ids: list[str] | None,
) -> dict:
    if action not in ("verifier", "nettoyer", "lire"):
        raise ValueError(f"Action inconnue : {action}")
    async with httpx.AsyncClient(timeout=60) as client:
        headers = {"Authorization": "Zoho-oauthtoken " + await _jeton(client)}
        rapport: dict = {"action": action}

        if action == "lire":
            champs = (
                "Deal_Name,Account_Name,Stage,Type_de_produit,"
                "Prix_d_acquisition_HT,Financeur_organismes,"
                "Dur_e_des_loyers,Equipement_nature_et_marque,"
                "Description,Pipeline,Tag"
            )
            fiches = []
            for did in ids or []:
                r = await client.get(
                    f"{ZOHO_CRM}/Deals/{did}",
                    params={"fields": champs},
                    headers=headers,
                )
                if r.status_code != 200:
                    fiches.append(
                        {"id": did, "erreur": f"HTTP {r.status_code} / {r.text[:200]}"}
                    )
                    continue
                d = (r.json().get("data") or [{}])[0]
                fiches.append(
                    {
                        "id": str(d.get("id")),
                        "Deal_Name": d.get("Deal_Name"),
                        "Account_Name": (d.get("Account_Name") or {}).get("name"),
                        "account_id": str(
                            (d.get("Account_Name") or {}).get("id") or ""
                        ),
                        "Stage": d.get("Stage"),
                        "Type_de_produit": d.get("Type_de_produit"),
                        "Prix_d_acquisition_HT": d.get("Prix_d_acquisition_HT"),
                        "Financeur_organismes": (
                            (d.get("Financeur_organismes") or {}).get("name")
                        ),
                        "Dur_e_des_loyers": d.get("Dur_e_des_loyers"),
                        "Equipement_nature_et_marque": d.get(
                            "Equipement_nature_et_marque"
                        ),
                        "Description": d.get("Description"),
                        "Pipeline": d.get("Pipeline"),
                        "Tag": [(t or {}).get("name") for t in (d.get("Tag") or [])],
                    }
                )
            return {"action": "lire", "deals": fiches}

        if action == "verifier":
            rapport.update(await _scan_comptes(client, headers))
            return rapport

        # --- action nettoyer : suppression des doublons (corbeille Zoho) ---
        supprimes = []
        refus = []
        for ident in supprimer_ids or []:
            if not ident or ident == garder_id:
                continue
            rd = await client.delete(
                f"{ZOHO_CRM}/Accounts/{ident}", headers=headers
            )
            entree = {"id": ident, "http": rd.status_code, "corps": rd.text[:200]}
            if rd.status_code in (200, 201):
                supprimes.append(entree)
            else:
                refus.append(entree)
        rapport["supprimes"] = supprimes
        rapport["refus"] = refus
        rapport.update(await _scan_comptes(client, headers))
        return rapport


@workflows.workflow.define(
    name="rattacher-comptes-deals",
    workflow_display_name="Rattacher comptes affaires",
    workflow_description=(
        "Vérifie (scan complet du module Accounts, sans /search) les comptes "
        "BGI Bourgogne Granulés Industrie et Lesbats, et nettoie les "
        "doublons créés par le délai d'indexation du endpoint search Zoho. "
        "action=verifier (défaut, lecture seule) ou action=nettoyer "
        "(supprimer_ids sauf garder_id, corbeille Zoho)."
    ),
)
class RattacherComptesWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RattacherComptesInput) -> dict:
        return await rattacher_comptes(
            action=input.action,
            garder_id=input.garder_id,
            supprimer_ids=input.supprimer_ids,
            ids=input.ids,
        )
