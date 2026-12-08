"""Workflow annuler-region-deals : ANNULE le passage du 08/12/2026 du
workflow regions-carbonstop-deals (retiré du repo) sur les affaires balisées
« Carbon-Stop » du pipeline « Refinancement » :

1. retire la note datée « Région du bénéficiaire » des Descriptions,
2. supprime le champ « Région » (api_name R_gion) du module Deals,
3. vérifie le tout en relecture.

La région vit sur le COMPTE bénéficiaire (Billing_State, convention des
rapports natifs Zoho) : le rapport inclut donc l'état Billing_State / GPS
des comptes bénéficiaires, pour brancher le back-office dessus.

dry_run=True : lecture seule, rapport prévisionnel, RIEN n'est modifié.
dry_run=False : nettoyage réel + vérification complète.
"""

from __future__ import annotations

import os
import re

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"

BALISE = "Carbon-Stop"
PIPELINE = "Refinancement"
API_REGION = "R_gion"  # champ à supprimer (créé le 08/12 par erreur)
NOTE_MOTIF = re.compile(
    r"\s*\[08/12/2026\] Région du bénéficiaire renseignée"
    r" \(siège social, registre national via Pappers\) : [^\n]*"
)

CHAMPS_AFFAIRES = "Deal_Name,Account_Name,Pipeline,Tag,Description"
CHAMPS_COMPTES = "Account_Name,Billing_State,Billing_Code,Billing_City,Billing_Latitude,Billing_Longitude"


class AnnulerRegionInput(BaseModel):
    """dry_run=True : lecture seule (défaut). dry_run=False : efface."""

    dry_run: bool = True


def _norm(v) -> str:
    return (v or "").strip()


def _a_la_balise(d: dict) -> bool:
    return any(
        _norm((t or {}).get("name")).lower() == BALISE.lower()
        for t in (d.get("Tag") or [])
    )


@workflows.activity()
async def annuler_region(dry_run: bool) -> dict:
    rapport = {"dry_run": dry_run, "avertissements": [], "affaires": [], "comptes": []}
    async with httpx.AsyncClient(timeout=60) as client:
        # --- jeton OAuth (refresh, secrets workspace) ---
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
        headers = {"Authorization": "Zoho-oauthtoken " + tb["access_token"]}

        # --- ETAPE A : affaires balisées (champ R_gion toléré absent) ---
        affaires = []
        page = 1
        champs = CHAMPS_AFFAIRES + "," + API_REGION
        while page < 25:
            r = await client.get(
                f"{ZOHO_CRM}/Deals",
                params={"fields": champs, "per_page": 200, "page": page},
                headers=headers,
            )
            if r.status_code == 204:
                break
            if r.status_code == 400 and API_REGION in champs:
                # le champ a déjà été supprimé : relire sans lui, même page
                champs = CHAMPS_AFFAIRES
                continue
            if r.status_code != 200:
                raise ValueError(
                    f"Lecture Deals refusée : HTTP {r.status_code} / {r.text[:300]}"
                )
            body = r.json()
            for d in body.get("data", []):
                if not _a_la_balise(d):
                    continue
                if _norm(d.get("Pipeline")) != PIPELINE:
                    continue
                compte = d.get("Account_Name") or {}
                description = d.get("Description") or ""
                affaires.append(
                    {
                        "id": str(d.get("id")),
                        "deal": _norm(d.get("Deal_Name")) or "—",
                        "compte_id": str(compte.get("id") or ""),
                        "compte": _norm(compte.get("name")) or "—",
                        "description": description,
                        "region_ecrite": _norm(d.get(API_REGION)) or None,
                        "note_presente": bool(NOTE_MOTIF.search(description)),
                    }
                )
            if not (body.get("info") or {}).get("more_records"):
                break
            page += 1
        rapport["nb"] = len(affaires)
        if not affaires:
            rapport["avertissements"].append(
                "Aucune affaire balisée « Carbon-Stop » dans le pipeline Refinancement."
            )
            return rapport

        # --- ETAPE B : état des comptes bénéficiaires (région côté compte) ---
        comptes: dict = {}
        for a in affaires:
            cid = a["compte_id"]
            if not cid or cid in comptes:
                continue
            r = await client.get(
                f"{ZOHO_CRM}/Accounts/{cid}",
                params={"fields": CHAMPS_COMPTES},
                headers=headers,
            )
            if r.status_code != 200:
                comptes[cid] = {"nom": a["compte"], "erreur": f"HTTP {r.status_code}"}
                continue
            f = (r.json().get("data") or [{}])[0]
            comptes[cid] = {
                "nom": _norm(f.get("Account_Name")) or a["compte"],
                "billing_state": _norm(f.get("Billing_State")) or None,
                "billing_code": _norm(f.get("Billing_Code")) or None,
                "billing_city": _norm(f.get("Billing_City")) or None,
                "latitude": f.get("Billing_Latitude"),
                "longitude": f.get("Billing_Longitude"),
            }
        rapport["comptes"] = list(comptes.values())
        sans_region = [c["nom"] for c in comptes.values() if not c.get("billing_state")]
        rapport["comptes_sans_billing_state"] = sans_region

        if dry_run:
            rapport["affaires"] = [
                {
                    "deal": a["deal"],
                    "compte": a["compte"],
                    "region_ecrite": a["region_ecrite"],
                    "note_presente": a["note_presente"],
                }
                for a in affaires
            ]
            return rapport

        # --- ETAPE C : retrait des notes datées des Descriptions ---
        for a in affaires:
            if not a["note_presente"]:
                a["note"] = "absente, rien à faire"
                continue
            nettoyee = NOTE_MOTIF.sub("", a["description"], count=1).rstrip()
            rp = await client.put(
                f"{ZOHO_CRM}/Deals/{a['id']}",
                json={"data": [{"Description": nettoyee}]},
                headers=headers,
            )
            if rp.status_code == 200:
                a["description_nettoyee"] = nettoyee
                a["note"] = "retirée"
            else:
                a["note"] = f"PUT HTTP {rp.status_code}"
                rapport["avertissements"].append(
                    f"{a['deal']} : retrait note refusé ({rp.text[:150]})"
                )

        # --- ETAPE D : suppression du champ R_gion sur Deals ---
        r = await client.get(
            f"{ZOHO_CRM}/settings/fields",
            params={"module": "Deals"},
            headers=headers,
        )
        if r.status_code != 200:
            raise ValueError(
                f"Lecture settings/fields refusée : HTTP {r.status_code} / {r.text[:300]}"
            )
        champ = next(
            (f for f in r.json().get("fields", []) if f.get("api_name") == API_REGION),
            None,
        )
        if not champ:
            rapport["suppression_champ"] = {"statut": "champ déjà absent"}
        else:
            # Delete Custom Field API : DELETE /settings/fields/{id}?module=X
            rd = await client.delete(
                f"{ZOHO_CRM}/settings/fields/{champ['id']}",
                params={"module": "Deals"},
                headers=headers,
            )
            rapport["suppression_champ"] = {
                "http": rd.status_code,
                "corps": rd.text[:400],
            }
            if rd.status_code not in (200, 201):
                rapport["avertissements"].append(
                    f"Suppression du champ R_gion refusée : HTTP {rd.status_code} / {rd.text[:200]}"
                )

        # --- ETAPE E : vérification en relecture ---
        for a in affaires:
            rv = await client.get(
                f"{ZOHO_CRM}/Deals/{a['id']}",
                params={"fields": CHAMPS_AFFAIRES},
                headers=headers,
            )
            if rv.status_code != 200:
                a["verification"] = f"relecture HTTP {rv.status_code}"
                rapport["avertissements"].append(
                    f"{a['deal']} : relecture HTTP {rv.status_code}"
                )
                continue
            fiche = (rv.json().get("data") or [{}])[0]
            note_restante = bool(NOTE_MOTIF.search(fiche.get("Description") or ""))
            if note_restante and a.get("description_nettoyee") is not None:
                # repli : champ vidé explicitement à null
                rn = await client.put(
                    f"{ZOHO_CRM}/Deals/{a['id']}",
                    json={"data": [{"Description": None}]},
                    headers=headers,
                )
                rv2 = await client.get(
                    f"{ZOHO_CRM}/Deals/{a['id']}",
                    params={"fields": CHAMPS_AFFAIRES},
                    headers=headers,
                )
                fiche2 = (rv2.json().get("data") or [{}])[0]
                note_restante = bool(
                    NOTE_MOTIF.search(fiche2.get("Description") or "")
                )
                a["note"] += " (repli null " + ("OK" if not note_restante else "KO") + ")"
            a["verification"] = {"note_restante": note_restante}
            if note_restante:
                rapport["avertissements"].append(f"{a['deal']} : note toujours présente.")

        r2 = await client.get(
            f"{ZOHO_CRM}/settings/fields",
            params={"module": "Deals"},
            headers=headers,
        )
        restants = (
            [
                f.get("api_name")
                for f in r2.json().get("fields", [])
                if f.get("api_name") == API_REGION
            ]
            if r2.status_code == 200
            else [f"settings HTTP {r2.status_code}"]
        )
        rapport["verification_champ"] = {"R_gion_restant": restants}

        rapport["affaires"] = [
            {k: a.get(k) for k in ("deal", "compte", "note", "verification")}
            for a in affaires
        ]
        return rapport


@workflows.workflow.define(
    name="annuler-region-deals",
    workflow_display_name="Annuler région affaires",
    workflow_description=(
        "Annule le passage du 08/12 : retire la note « Région du bénéficiaire » "
        "des Descriptions et supprime le champ R_gion des Deals. Rapporte "
        "l'état Billing_State / GPS des comptes bénéficiaires."
    ),
)
class AnnulerRegionWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: AnnulerRegionInput) -> dict:
        return await annuler_region(dry_run=input.dry_run)
