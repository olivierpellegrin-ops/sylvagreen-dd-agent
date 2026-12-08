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

CHAMPS_FICHE = (
    "Deal_Name,Account_Name,Stage,Type_de_produit,"
    "Prix_d_acquisition_HT,Financeur_organismes,"
    "Dur_e_des_loyers,Equipement_nature_et_marque,"
    "Description,Pipeline,Tag"
)

# Affaire réelle Lesbats (pipeline Refinancement, NON balisée Carbon-Stop) :
# renommée à l'occurrence classique (le nom actuel se termine par une
# virgule, artefact de création).
LES_ID = "968010000002468003"
NOUVEAU_NOM_LES = "LES-001 — Écorceur fixe rotatif électrique 9 m"

# Affaire pilote BGI (demande Olivier 08/12) : mêmes conventions que les 20
# affaires Carbon-Stop (Type Location/Cession, durée en mois, balise).
PILOTE_BGI = {
    "Deal_Name": "BGI-001 — Ligne de conditionnement",
    "Account_Name": {"id": "968010000002623007"},
    "Stage": "Dossier bancaire",
    "Type_de_produit": "Location/Cession",
    "Prix_d_acquisition_HT": 480000,
    "Dur_e_des_loyers": "84",
    "Equipement_nature_et_marque": (
        "Ligne de conditionnement des granulats — estimation marche, "
        "sans devis fournisseur"
    ),
    "Description": (
        "[08/12/2026] Affaire pilote BGI (back-office Gestion des "
        "affaires) : ligne de conditionnement des granulats pour BGI "
        "Bourgogne Granulés Industrie (SIREN 909897050, Paray-le-Monial). "
        "Montant ESTIME marche HT (pas de devis fournisseur a ce jour) : "
        "480 000 EUR."
    ),
    # Pipeline et Tag ne sont PAS inscriptibles a la creation : le
    # pipeline se deduit du Layout (voir action pilotes), la balise
    # Carbon-Stop est ajoutee APRES creation via add_tags.
}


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
    if action not in (
        "verifier",
        "nettoyer",
        "lire",
        "pilotes",
        "layouts",
        "pipeline",
        "prix",
    ):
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

        if action == "pilotes":
            # --- A. Renommage de l'affaire réelle Lesbats ---
            r = await client.put(
                f"{ZOHO_CRM}/Deals/{LES_ID}",
                json={"data": [{"Deal_Name": NOUVEAU_NOM_LES}]},
                headers=headers,
            )
            rapport["renommage_lesbats"] = {
                "http": r.status_code,
                "corps": r.text[:200],
            }
            # --- B. BGI-001 déjà présent ? (scan client, JAMAIS /search :
            # délai d'indexation) ---
            bgi_id: str | None = None
            params_d: dict = {
                "fields": "Deal_Name,Account_Name,Pipeline,Tag",
                "per_page": 200,
                "page": 1,
            }
            for _garde in range(10):
                rd = await client.get(
                    f"{ZOHO_CRM}/Deals", params=params_d, headers=headers
                )
                if rd.status_code == 204:
                    break
                if rd.status_code != 200:
                    raise ValueError(
                        f"Lecture des affaires refusée : "
                        f"HTTP {rd.status_code} / {rd.text[:200]}"
                    )
                corps = rd.json()
                for d in corps.get("data", []):
                    if _norm(d.get("Deal_Name")).startswith("BGI-001"):
                        bgi_id = str(d.get("id"))
                info = corps.get("info") or {}
                if not info.get("more_records") or not info.get(
                    "next_page_token"
                ):
                    break
                params_d = {
                    "fields": "Deal_Name,Account_Name,Pipeline,Tag",
                    "per_page": 200,
                    "page_token": info["next_page_token"],
                }
            if bgi_id:
                rapport["creation_bgi"] = {
                    "statut": "déjà présent",
                    "id": bgi_id,
                }
            else:
                # Le pipeline n'est pas inscriptible a la creation
                # (MAPPING_MISMATCH : Layout doesn't contain the
                # Pipeline) : on recupere le layout du module Deals
                # dont le pipeline est Refinancement et on le passe
                # par son id. La balise Carbon-Stop, retiree du
                # payload, est ajoutee APRES creation (repli add_tags
                # prevu en D).
                layout_id: str | None = None

                def _a_refinancement(lay: dict) -> bool:
                    # Le JSON des layouts n'a PAS de cle pipelines : le
                    # layout du pipeline porte directement son nom.
                    return _sans_accent(lay.get("name") or "") == "Refinancement"

                rl = await client.get(
                    f"{ZOHO_CRM}/settings/layouts",
                    params={"module": "Deals"},
                    headers=headers,
                )
                if rl.status_code == 200:
                    for lay in rl.json().get("layouts", []):
                        if _a_refinancement(lay):
                            layout_id = str(lay.get("id"))
                            break
                    rapport["layout_refinancement"] = layout_id
                else:
                    rapport["layout_refinancement"] = (
                        f"HTTP {rl.status_code} / {rl.text[:200]}"
                    )
                charge = dict(PILOTE_BGI)
                if layout_id:
                    charge["Layout"] = {"id": layout_id}
                rc = await client.post(
                    f"{ZOHO_CRM}/Deals",
                    json={"data": [charge]},
                    headers=headers,
                )
                if rc.status_code not in (200, 201):
                    raise ValueError(
                        f"Création BGI-001 refusée : "
                        f"HTTP {rc.status_code} / {rc.text[:400]}"
                    )
                corps = (rc.json().get("data") or [{}])[0]
                if corps.get("code") != "SUCCESS":
                    raise ValueError(f"Création BGI-001 en échec : {corps}")
                bgi_id = str((corps.get("details") or {}).get("id") or "")
                rapport["creation_bgi"] = {"statut": "créé", "id": bgi_id}
            # --- C. Relecture des deux affaires (par id, pas /search) ---
            async def fiche(did: str) -> dict:
                rv = await client.get(
                    f"{ZOHO_CRM}/Deals/{did}",
                    params={"fields": CHAMPS_FICHE},
                    headers=headers,
                )
                if rv.status_code != 200:
                    return {"id": did, "erreur": f"HTTP {rv.status_code}"}
                d = (rv.json().get("data") or [{}])[0]
                return {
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

            rapport["lesbats"] = await fiche(LES_ID)
            rapport["bgi"] = await fiche(bgi_id or "")
            # --- D. Balise Carbon-Stop sur BGI-001 si absente (repli) ---
            if bgi_id and "Carbon-Stop" not in (rapport["bgi"].get("Tag") or []):
                rt = await client.post(
                    f"{ZOHO_CRM}/Deals/{bgi_id}/actions/add_tags",
                    json={"over_write": "false", "tags": [{"name": "Carbon-Stop"}]},
                    headers=headers,
                )
                rapport["ajout_balise"] = {
                    "http": rt.status_code,
                    "corps": rt.text[:200],
                }
                rapport["bgi"] = await fiche(bgi_id)
            return rapport

        if action == "layouts":
            # Diagnostic : structure REELLE de /settings/layouts (module
            # Deals) pour localiser le layout du pipeline Refinancement,
            # sans dumper les gros tableaux fields/profiles.
            rl = await client.get(
                f"{ZOHO_CRM}/settings/layouts",
                params={"module": "Deals"},
                headers=headers,
            )
            if rl.status_code != 200:
                return {
                    "action": "layouts",
                    "http": rl.status_code,
                    "corps": rl.text[:400],
                }
            apercus = []
            for lay in rl.json().get("layouts", []):
                cles = sorted(lay.keys())
                apercu = {"id": str(lay.get("id")), "name": lay.get("name")}
                for cle in cles:
                    if "pipe" in cle.lower():
                        apercu[cle] = lay.get(cle)
                apercus.append(apercu)
            return {"action": "layouts", "nb": len(apercus), "layouts": apercus}

        if action == "pipeline":
            # Bascule BGI-001 dans le pipeline Refinancement : le deal
            # a ete cree sans pipeline (champ non inscriptible), on lui
            # applique le layout Refinancement puis on relit.
            scan_params: dict = {
                "fields": "Deal_Name,Account_Name,Pipeline,Tag",
                "per_page": 200,
                "page": 1,
            }
            bgi_id2: str | None = None
            for _garde in range(10):
                rd = await client.get(
                    f"{ZOHO_CRM}/Deals", params=scan_params, headers=headers
                )
                if rd.status_code == 204:
                    break
                if rd.status_code != 200:
                    return {
                        "action": "pipeline",
                        "erreur": f"HTTP {rd.status_code} / {rd.text[:200]}",
                    }
                corps = rd.json()
                for d in corps.get("data", []):
                    if _norm(d.get("Deal_Name")).startswith("BGI-001"):
                        bgi_id2 = str(d.get("id"))
                info = corps.get("info") or {}
                if not info.get("more_records") or not info.get(
                    "next_page_token"
                ):
                    break
                scan_params = {
                    "fields": "Deal_Name,Account_Name,Pipeline,Tag",
                    "per_page": 200,
                    "page_token": info["next_page_token"],
                }
            if not bgi_id2:
                return {"action": "pipeline", "erreur": "BGI-001 introuvable"}
            rl = await client.get(
                f"{ZOHO_CRM}/settings/layouts",
                params={"module": "Deals"},
                headers=headers,
            )
            if rl.status_code != 200:
                return {
                    "action": "pipeline",
                    "erreur": f"layouts HTTP {rl.status_code} / "
                    + rl.text[:200],
                }
            layout_id2: str | None = None
            for lay in rl.json().get("layouts", []):
                if _sans_accent(lay.get("name") or "") == "Refinancement":
                    layout_id2 = str(lay.get("id"))
                    break
            if not layout_id2:
                return {
                    "action": "pipeline",
                    "erreur": "layout Refinancement introuvable",
                }
            rput = await client.put(
                f"{ZOHO_CRM}/Deals/{bgi_id2}",
                json={
                    "data": [
                        {
                            "Layout": {"id": layout_id2},
                            "Stage": "Dossier bancaire",
                            # MANDATORY_NOT_FOUND : le changement de
                            # layout exige les champs obligatoires du
                            # layout cible ; date de clôture plausible
                            # pour un dossier bancaire en cours.
                            "Closing_Date": "2027-06-30",
                            # MANDATORY_NOT_FOUND : Pipeline est
                            # EXIGE dans le corps quand on change de
                            # layout (le couple Layout+Pipeline doit
                            # etre coherent).
                            "Pipeline": "Refinancement",
                        }
                    ]
                },
                headers=headers,
            )
            reponse: dict = {
                "action": "pipeline",
                "id": bgi_id2,
                "layout": layout_id2,
                "http": rput.status_code,
                "corps": rput.text[:300],
            }
            rv = await client.get(
                f"{ZOHO_CRM}/Deals/{bgi_id2}",
                params={"fields": CHAMPS_FICHE},
                headers=headers,
            )
            if rv.status_code == 200:
                d = (rv.json().get("data") or [{}])[0]
                reponse["bgi"] = {
                    "id": str(d.get("id")),
                    "Deal_Name": d.get("Deal_Name"),
                    "Pipeline": d.get("Pipeline"),
                    "Stage": d.get("Stage"),
                    "Tag": [(t or {}).get("name") for t in (d.get("Tag") or [])],
                }
            return reponse

        if action == "prix":
            # Prix d'acquisition HT du deal Lesbats pilote : devis AJP
            # 632 703 EUR + installation 10 000 EUR (transport a calculer).
            rpx = await client.put(
                f"{ZOHO_CRM}/Deals/{LES_ID}",
                json={"data": [{"Prix_d_acquisition_HT": 642703}]},
                headers=headers,
            )
            rapport_prix: dict = {
                "action": "prix",
                "http": rpx.status_code,
                "corps": rpx.text[:300],
            }
            rvx = await client.get(
                f"{ZOHO_CRM}/Deals/{LES_ID}",
                params={"fields": "Deal_Name,Prix_d_acquisition_HT,Pipeline,Tag"},
                headers=headers,
            )
            if rvx.status_code == 200:
                dx = (rvx.json().get("data") or [{}])[0]
                rapport_prix["lesbats"] = {
                    "Deal_Name": dx.get("Deal_Name"),
                    "Prix_d_acquisition_HT": dx.get("Prix_d_acquisition_HT"),
                    "Pipeline": dx.get("Pipeline"),
                    "Tag": [(t or {}).get("name") for t in (dx.get("Tag") or [])],
                }
            return rapport_prix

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
