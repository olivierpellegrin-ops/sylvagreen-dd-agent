"""Workflow rattacher-comptes-deals : corrige les comptes bénéficiaires des
affaires balisées « Carbon-Stop » du pipeline « Refinancement » (demande du
08/12/2026) :

1. rattache l'affaire « écorceuse » de la scierie Lesbats au compte
   LESBATS SCIERIES D AQUITAINE (SIREN 985620129, déjà présent dans le CRM) ;
2. crée si absent le compte BGI Bourgogne Granulés Industrie (SIREN
   909897050, siège 1 allée des Chapelains 71600 Paray-le-Monial, source
   registre national) et rattache à ce compte l'affaire jusque-là liée à
   « Granulats BGI » (compte inexistant).

Le bénéficiaire affiché dans le tampon du back-office vient du compte lié à
l'affaire (Account_Name) : après ce workflow, un clic « Synchroniser »
suffit. Le rapport liste les zohoDealId visés pour la correction SQL locale
(statut SELECTIONNEE de l'affaire Lesbats).

dry_run=True : lecture seule, rapport complet (dump des affaires balisées,
candidats par mots-clés, état des comptes), RIEN n'est modifié.
dry_run=False : rattachements réels + vérification en relecture.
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

BALISE = "Carbon-Stop"
PIPELINE = "Refinancement"

SIREN_LESBATS = "985620129"

COMPTE_BGI = {
    "Account_Name": "BGI Bourgogne Granulés Industrie",
    "SIRET": "909897050",
    "Billing_Street": "1 Allée des Chapelains",
    "Billing_Code": "71600",
    "Billing_City": "Paray-le-Monial",
    "Billing_State": "Bourgogne-Franche-Comté",
    "Industry": "Industrie du bois",
    "Description": (
        "Compte créé le 08/12/2026 (source registre national, SIREN 909897050) : "
        "production et commercialisation de granulés de bois (sigle BGI). SAS "
        "créée le 27/01/2022, président Pierre-Yves Lautissier. Siège : 1 allée "
        "des Chapelains, 71600 Paray-le-Monial ; établissement de production : "
        "489 route du Bois de Meaudres, 71220 La Guiche. Rattaché à l'affaire "
        "balisée « Carbon-Stop » ex-« Granulats BGI »."
    ),
}

CHAMPS_AFFAIRES = (
    "Deal_Name,Account_Name,Pipeline,Tag,Stage,Description,"
    "Equipement_nature_et_marque"
)
CHAMPS_COMPTES = "Account_Name,Billing_State,SIRET"


class RattacherComptesInput(BaseModel):
    """dry_run=True : lecture seule (défaut). dry_run=False : rattache."""

    dry_run: bool = True


def _norm(v) -> str:
    return (v or "").strip()


def _sans_accent(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def _a_la_balise(d: dict) -> bool:
    return any(
        _norm((t or {}).get("name")).lower() == BALISE.lower()
        for t in (d.get("Tag") or [])
    )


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


async def _compte_par_siren(client, headers, siren: str):
    r = await client.get(
        f"{ZOHO_CRM}/Accounts/search",
        params={"criteria": f"(SIRET:equals:{siren})", "fields": CHAMPS_COMPTES},
        headers=headers,
    )
    if r.status_code == 204:
        return None
    if r.status_code != 200:
        raise ValueError(
            f"Recherche du compte SIREN {siren} refusée : "
            f"HTTP {r.status_code} / {r.text[:300]}"
        )
    data = r.json().get("data") or []
    if not data:
        return None
    if len(data) > 1:
        noms = [_norm(c.get("Account_Name")) for c in data]
        raise ValueError(f"{len(data)} comptes portent le SIREN {siren} : {noms}")
    c = data[0]
    return {
        "id": str(c.get("id")),
        "nom": _norm(c.get("Account_Name")),
        "region": _norm(c.get("Billing_State")) or None,
        "siren": _norm(c.get("SIRET")) or None,
    }


async def _comptes_par_nom(client, headers, debut: str) -> list:
    r = await client.get(
        f"{ZOHO_CRM}/Accounts/search",
        params={
            "criteria": f"(Account_Name:starts_with:{debut})",
            "fields": CHAMPS_COMPTES,
        },
        headers=headers,
    )
    if r.status_code == 204:
        return []
    if r.status_code != 200:
        return [{"erreur": f"HTTP {r.status_code} / {r.text[:200]}"}]
    out = []
    for c in r.json().get("data") or []:
        out.append(
            {
                "id": str(c.get("id")),
                "nom": _norm(c.get("Account_Name")),
                "region": _norm(c.get("Billing_State")) or None,
                "siren": _norm(c.get("SIRET")) or None,
            }
        )
    return out


@workflows.activity()
async def rattacher_comptes(dry_run: bool) -> dict:
    rapport = {"dry_run": dry_run, "avertissements": [], "erreurs": []}
    async with httpx.AsyncClient(timeout=60) as client:
        headers = {"Authorization": "Zoho-oauthtoken " + await _jeton(client)}

        # --- ETAPE A : lecture de TOUTES les affaires ---
        balisees = []
        suspects = []
        page = 1
        while page < 20:
            r = await client.get(
                f"{ZOHO_CRM}/Deals",
                params={
                    "fields": CHAMPS_AFFAIRES,
                    "per_page": 200,
                    "page": page,
                },
                headers=headers,
            )
            if r.status_code == 204:
                break
            if r.status_code != 200:
                raise ValueError(
                    f"Lecture des affaires refusée : "
                    f"HTTP {r.status_code} / {r.text[:300]}"
                )
            body = r.json()
            for d in body.get("data", []):
                compte = d.get("Account_Name") or {}
                fiche = {
                    "zohoDealId": str(d.get("id")),
                    "deal": _norm(d.get("Deal_Name")) or "—",
                    "compte_id": str(compte.get("id") or ""),
                    "compte": _norm(compte.get("name")) or "—",
                    "pipeline": _norm(d.get("Pipeline")),
                    "etape": _norm(d.get("Stage")),
                    "description": (
                        (_norm(d.get("Equipement_nature_et_marque")) or " ")
                        + " "
                        + (_norm(d.get("Description")) or "")
                    ).strip()[:120],
                }
                balise_tag = _a_la_balise(d)
                if balise_tag and _norm(d.get("Pipeline")) == PIPELINE:
                    balisees.append(fiche)
                botte = _sans_accent(
                    fiche["deal"]
                    + " "
                    + fiche["compte"]
                    + " "
                    + fiche["description"]
                ).lower()
                mots = ["lesbats", "bgi", "granulat", "ecorce", "gonnachon"]
                if any(m in botte for m in mots):
                    fiche["balise"] = balise_tag
                    suspects.append(fiche)
            if not (body.get("info") or {}).get("more_records"):
                break
            page += 1
        rapport["nb_lues"] = len(balisees) + len(suspects)
        rapport["nb_balisees"] = len(balisees)
        rapport["balisees"] = balisees
        rapport["suspects"] = suspects

        def candidats(motif: str) -> list:
            m = _sans_accent(motif).lower()
            return [
                a
                for a in balisees
                if m
                in _sans_accent(
                    a["deal"] + " " + a["compte"] + " " + a["description"]
                ).lower()
            ]

        cible_lesbats = candidats("lesbats")
        cible_bgi = candidats("bgi")
        rapport["candidats_lesbats"] = cible_lesbats
        rapport["candidats_bgi"] = cible_bgi

        # --- ETAPE B : comptes cibles ---
        compte_lesbats = await _compte_par_siren(client, headers, SIREN_LESBATS)
        if not compte_lesbats:
            par_nom = await _comptes_par_nom(client, headers, "LESBATS")
            if len(par_nom) == 1:
                compte_lesbats = par_nom[0]
            else:
                rapport["recherche_nom_lesbats"] = par_nom
        rapport["compte_lesbats"] = compte_lesbats
        if not compte_lesbats:
            rapport["erreurs"].append(
                "Compte Lesbats (SIREN 985620129 ou nom LESBATS*) introuvable : "
                "le rattachement Lesbats ne peut pas se faire."
            )
        elif not compte_lesbats.get("region"):
            rapport["avertissements"].append(
                "Le compte Lesbats n'a pas de Billing_State (région) : l'affaire "
                "sera « incomplète » dans le tampon (contrôle A3-bis)."
            )

        rapport["comptes_bgi_existants"] = await _comptes_par_nom(
            client, headers, "BGI"
        ) + await _comptes_par_nom(client, headers, "Granulats")
        compte_bgi = await _compte_par_siren(client, headers, COMPTE_BGI["SIRET"])
        if compte_bgi:
            rapport["compte_bgi"] = {**compte_bgi, "statut": "déjà présent"}
        elif dry_run:
            rapport["compte_bgi"] = {
                "statut": "à créer",
                "Account_Name": COMPTE_BGI["Account_Name"],
                "SIRET": COMPTE_BGI["SIRET"],
                "Billing_State": COMPTE_BGI["Billing_State"],
            }
        else:
            rc = await client.post(
                f"{ZOHO_CRM}/Accounts",
                json={"data": [dict(COMPTE_BGI)]},
                headers=headers,
            )
            if rc.status_code not in (200, 201):
                raise ValueError(
                    f"Création du compte BGI refusée : "
                    f"HTTP {rc.status_code} / {rc.text[:400]}"
                )
            corps = (rc.json().get("data") or [{}])[0]
            if corps.get("code") != "SUCCESS":
                raise ValueError(f"Création du compte BGI en échec : {corps}")
            compte_bgi = await _compte_par_siren(
                client, headers, COMPTE_BGI["SIRET"]
            )
            if not compte_bgi:
                raise ValueError(
                    "Compte BGI créé mais introuvable en relecture "
                    "(SIRET 909897050)."
                )
            rapport["compte_bgi"] = {**compte_bgi, "statut": "créé"}

        if dry_run:
            return rapport

        # --- ETAPE C : rattachements réels ---
        async def rattacher(cible: list, compte, etiquette: str) -> dict:
            if not compte:
                rapport["erreurs"].append(
                    f"{etiquette} : compte cible introuvable, rien n'a été "
                    "modifié."
                )
                return {"action": "abandon : compte cible introuvable"}
            if len(cible) != 1:
                rapport["erreurs"].append(
                    f"{etiquette} : {len(cible)} affaire(s) candidate(s) "
                    f"(il en faut exactement une), rien n'a été modifié."
                )
                return {
                    "action": "abandon : candidature ambiguë",
                    "candidats": cible,
                }
            a = cible[0]
            if a["compte_id"] == compte["id"]:
                return {
                    "zohoDealId": a["zohoDealId"],
                    "deal": a["deal"],
                    "action": "déjà rattachée au bon compte",
                    "compte": compte["nom"],
                }
            rp = await client.put(
                f"{ZOHO_CRM}/Deals/{a['zohoDealId']}",
                json={"data": [{"Account_Name": {"id": compte["id"]}}]},
                headers=headers,
            )
            if rp.status_code != 200:
                erreur = f"PUT HTTP {rp.status_code} : {rp.text[:200]}"
                rapport["erreurs"].append(f"{etiquette} : {erreur}")
                return {
                    "zohoDealId": a["zohoDealId"],
                    "deal": a["deal"],
                    "action": "échec",
                    "erreur": erreur,
                }
            return {
                "zohoDealId": a["zohoDealId"],
                "deal": a["deal"],
                "action": "rattachée",
                "ancien_compte": a["compte"],
                "nouveau_compte": compte["nom"],
                "compte_id": compte["id"],
            }

        rapport["lesbats"] = await rattacher(
            cible_lesbats, compte_lesbats, "Lesbats"
        )
        rapport["bgi"] = await rattacher(cible_bgi, compte_bgi, "BGI")

        # --- ETAPE D : vérification en relecture ---
        attendus = {
            "lesbats": (rapport["lesbats"].get("zohoDealId"), compte_lesbats),
            "bgi": (rapport["bgi"].get("zohoDealId"), compte_bgi),
        }
        for cle, (deal_id, compte) in attendus.items():
            if not deal_id or not compte:
                continue
            if rapport[cle].get("action") == "abandon : candidature ambiguë":
                continue
            rv = await client.get(
                f"{ZOHO_CRM}/Deals/{deal_id}",
                params={"fields": "Deal_Name,Account_Name"},
                headers=headers,
            )
            if rv.status_code != 200:
                rapport["avertissements"].append(
                    f"{cle} : relecture HTTP {rv.status_code}"
                )
                continue
            fiche = (rv.json().get("data") or [{}])[0]
            lu = str(((fiche.get("Account_Name") or {}).get("id")) or "")
            rapport[cle]["verification"] = {
                "compte_lu": _norm((fiche.get("Account_Name") or {}).get("name")),
                "ok": lu == compte["id"],
            }
            if lu != compte["id"]:
                rapport["avertissements"].append(
                    f"{cle} : le compte lu ne correspond pas au compte cible."
                )
        return rapport


@workflows.workflow.define(
    name="rattacher-comptes-deals",
    workflow_display_name="Rattacher comptes affaires",
    workflow_description=(
        "Rattache l'affaire écorceuse Lesbats au compte LESBATS SCIERIES "
        "D AQUITAINE (SIREN 985620129) et l'affaire ex-« Granulats BGI » au "
        "compte BGI Bourgogne Granulés Industrie (SIREN 909897050, créé au "
        "besoin). Rapporte les zohoDealId visés pour le correctif SQL du "
        "tampon. dry_run=True : lecture seule avec dump complet."
    ),
)
class RattacherComptesWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RattacherComptesInput) -> dict:
        return await rattacher_comptes(dry_run=input.dry_run)
