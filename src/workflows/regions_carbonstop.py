"""Workflow regions-carbonstop-deals : renseigne la region du beneficiaire sur
les affaires balisees « Carbon-Stop » du pipeline « Refinancement ».

Source de la region : registre national via Pappers (region du siege du
beneficiaire, SIREN lu sur le compte Zoho, champ SIRET, 9 chiffres) ; repli
sur Billing_State du compte si le SIREN est absent ou si Pappers echoue.

Etapes (reel) :
A. lit les Deals balises du pipeline Refinancement (avec compte lie),
B. lit chaque compte beneficiaire (SIRET, Billing_State),
C. Pappers : region du siege pour chaque SIREN (cache par SIREN),
D. cree le champ « Region » (api_name R_gion, text) sur Deals si absent,
E. ecrit la region sur chaque affaire + note datee idempotente,
F. verifie TOUT en relecture (valeur + note).

dry_run=True : lecture seule, rapport previsionnel, RIEN n'est ecrit.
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
PAPPERS_ENTREPRISE = "https://api.pappers.fr/v2/entreprise"
PAPPERS_RECHERCHE = "https://api.pappers.fr/v2/recherche"

BALISE = "Carbon-Stop"
PIPELINE = "Refinancement"
API_REGION = "R_gion"  # Zoho remplace les accents par des underscores
LABEL_REGION = "Région"
MARQUEUR_NOTE = "Région du bénéficiaire"
NOTE_REGION = (
    "\n\n[08/12/2026] Région du bénéficiaire renseignée "
    "(siège social, registre national via Pappers) : {region}."
)


class RegionsInput(BaseModel):
    """dry_run=True : lecture seule (defaut). dry_run=False : ecrit les regions."""

    dry_run: bool = True


def _norm(v) -> str:
    return (v or "").strip()


def _sans_accents(s: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch)
    )


async def _region_par_nom(client, nom: str) -> dict:
    """Recherche Pappers par nom : region du siege si resultat UNIQUE et
    similaire (premier mot significatif retrouve dans la denomination).
    Jamais de SIREN devine : en cas de doute, region vide. Renvoie aussi
    les diagnostics (http, total) pour le rapport."""
    nom = _norm(nom)
    out: dict = {"region": "", "http": None, "total": None, "denomination": ""}
    if not nom:
        return out
    deja = set()
    for q in (nom, nom.split()[0]):
        if not q or q in deja:
            continue
        deja.add(q)
        r = await client.get(
            PAPPERS_RECHERCHE,
            params={"api_token": os.environ.get("PAPPERS_API_KEY", ""), "q": q},
        )
        if r.status_code != 200:
            out["http"] = r.status_code
            continue
        body = r.json() or {}
        resultats = body.get("resultats") or []
        out["http"] = 200
        out["total"] = body.get("total_results", body.get("total"))
        if len(resultats) != 1:
            continue
        p = resultats[0]
        nom_p = _sans_accents(_norm(p.get("nom_entreprise")).lower())
        mot = _sans_accents(nom.split()[0].lower())
        if len(mot) >= 4 and mot not in nom_p:
            continue
        siege = p.get("siege") or {}
        region = _norm(siege.get("region"))
        if region:
            out["region"] = region
            out["denomination"] = _norm(p.get("nom_entreprise"))
            return out
    return out


def _a_la_balise(d: dict) -> bool:
    return any(
        _norm((t or {}).get("name")).lower() == BALISE.lower()
        for t in (d.get("Tag") or [])
    )


@workflows.activity()
async def remplir_regions(dry_run: bool) -> dict:
    rapport = {"dry_run": dry_run, "avertissements": [], "affaires": []}
    async with httpx.AsyncClient(timeout=60) as client:
        # --- jeton OAuth (refresh, scope v5) ---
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

        # --- ETAPE A : Deals balises du pipeline Refinancement ---
        affaires = []
        page = 1
        while page < 25:
            r = await client.get(
                f"{ZOHO_CRM}/Deals",
                params={
                    "fields": "Deal_Name,Account_Name,Pipeline,Tag,Description",
                    "per_page": 200,
                    "page": page,
                },
                headers=headers,
            )
            if r.status_code == 204:
                break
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
                affaires.append(
                    {
                        "id": str(d.get("id")),
                        "deal": _norm(d.get("Deal_Name")) or "—",
                        "compte_id": str(compte.get("id") or ""),
                        "compte": _norm(compte.get("name")) or "—",
                        "description": d.get("Description") or "",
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

        # --- ETAPE B : comptes beneficiaires (SIRET = SIREN 9 chiffres, Billing_State) ---
        comptes: dict = {}
        for a in affaires:
            cid = a["compte_id"]
            if not cid or cid in comptes:
                continue
            r = await client.get(
                f"{ZOHO_CRM}/Accounts/{cid}",
                params={"fields": "Account_Name,SIRET,Billing_State"},
                headers=headers,
            )
            if r.status_code != 200:
                comptes[cid] = {"nom": a["compte"], "erreur": f"HTTP {r.status_code}"}
                continue
            f = (r.json().get("data") or [{}])[0]
            siren = _norm(f.get("SIRET")).replace(" ", "")
            comptes[cid] = {
                "nom": _norm(f.get("Account_Name")) or a["compte"],
                "siren": siren if siren.isdigit() and len(siren) == 9 else "",
                "billing_state": _norm(f.get("Billing_State")),
            }

        # --- ETAPE C : Pappers, region du siege (cache par SIREN) ---
        regions_pappers: dict = {}
        for c in comptes.values():
            siren = c.get("siren") or ""
            if not siren or siren in regions_pappers:
                continue
            rp = await client.get(
                PAPPERS_ENTREPRISE,
                params={
                    "api_token": os.environ.get("PAPPERS_API_KEY", ""),
                    "siren": siren,
                },
            )
            if rp.status_code != 200:
                regions_pappers[siren] = {"erreur": f"HTTP {rp.status_code}"}
                continue
            body = rp.json() or {}
            if "siege_brut" not in rapport:
                rapport["siege_brut"] = {
                    "cles_reponse": list(body.keys())[:40],
                    "siege": body.get("siege"),
                }
            siege = body.get("siege") or {}
            regions_pappers[siren] = {"region": _norm(siege.get("region"))}

        # region retenue par compte : Pappers d'abord, repli Billing_State
        for c in comptes.values():
            rp = regions_pappers.get(c.get("siren") or "", {})
            if not c.get("siren"):
                c["pappers"] = "sans SIREN sur le compte"
            elif rp.get("region"):
                c["pappers"] = rp["region"]
            elif "erreur" in rp:
                c["pappers"] = f"échec {rp['erreur']}"
            else:
                c["pappers"] = "région vide"
            if rp.get("region"):
                c["region"] = rp["region"]
                c["source_region"] = "Pappers (siège)"
            elif c.get("billing_state"):
                c["region"] = c["billing_state"]
                c["source_region"] = "compte (Billing_State)"
                if c.get("siren") and "erreur" in rp:
                    rapport["avertissements"].append(
                        f"{c.get('nom')} : Pappers {rp['erreur']}, repli Billing_State."
                    )
            else:
                rn = await _region_par_nom(client, c.get("nom") or "")
                c["recherche_nom"] = {
                    "http": rn.get("http"),
                    "total": rn.get("total"),
                    "denomination": rn.get("denomination"),
                }
                if rn.get("region"):
                    c["region"] = rn["region"]
                    c["source_region"] = "Pappers (recherche nom)"
                else:
                    c["region"] = None
                    c["source_region"] = "inconnue"
                    rapport["avertissements"].append(
                        f"{c.get('nom')} : ni SIREN exploitable ni Billing_State, région introuvable."
                    )

        for a in affaires:
            c = comptes.get(a["compte_id"]) or {}
            a["region"] = c.get("region")
            a["source_region"] = c.get("source_region")

        if dry_run:
            rapport["affaires"] = [
                {k: a[k] for k in ("deal", "compte", "region", "source_region")}
                for a in affaires
            ]
            rapport["comptes"] = [
                {
                    k: c.get(k)
                    for k in (
                        "nom",
                        "siren",
                        "billing_state",
                        "pappers",
                        "recherche_nom",
                        "region",
                        "source_region",
                    )
                }
                for c in comptes.values()
            ]
            return rapport

        # --- ETAPE D : champ « Region » sur Deals (creation idempotente) ---
        r = await client.get(
            f"{ZOHO_CRM}/settings/fields",
            params={"module": "Deals"},
            headers=headers,
        )
        if r.status_code != 200:
            raise ValueError(
                f"Lecture settings/fields refusée : HTTP {r.status_code} / {r.text[:300]}"
            )
        existants = {f.get("api_name") or "" for f in r.json().get("fields", [])}
        deja_present = API_REGION in existants
        if not deja_present:
            rc = await client.post(
                f"{ZOHO_CRM}/settings/fields",
                params={"module": "Deals"},
                headers=headers,
                json={
                    "fields": [
                        {
                            "field_label": LABEL_REGION,
                            "api_name": API_REGION,
                            "data_type": "text",
                        }
                    ]
                },
            )
            if rc.status_code not in (200, 201):
                raise ValueError(
                    f"Création du champ Région refusée : HTTP {rc.status_code} / {rc.text[:300]}"
                )
            r2 = await client.get(
                f"{ZOHO_CRM}/settings/fields",
                params={"module": "Deals"},
                headers=headers,
            )
            existants2 = {f.get("api_name") or "" for f in r2.json().get("fields", [])}
            if API_REGION not in existants2:
                raise ValueError("Champ Région toujours absent après création.")
        rapport["champ_region"] = {"api_name": API_REGION, "existant": deja_present}

        # --- ETAPE E : ecriture region + note datee idempotente ---
        for a in affaires:
            if not a.get("region"):
                a["action"] = "région introuvable, rien écrit"
                continue
            payload = {API_REGION: a["region"]}
            if MARQUEUR_NOTE not in (a["description"] or ""):
                payload["Description"] = (
                    (a["description"] or "").rstrip() + NOTE_REGION.format(region=a["region"])
                )
            rp = await client.put(
                f"{ZOHO_CRM}/Deals/{a['id']}",
                json={"data": [payload]},
                headers=headers,
            )
            if rp.status_code == 200:
                a["action"] = f"région écrite ({a['source_region']})"
            else:
                a["action"] = f"PUT HTTP {rp.status_code}"
                rapport["avertissements"].append(
                    f"{a['deal']} : PUT refusé ({rp.text[:150]})"
                )

        # --- ETAPE F : verification complete en relecture ---
        for a in affaires:
            if not a.get("region"):
                continue
            rv = await client.get(
                f"{ZOHO_CRM}/Deals/{a['id']}",
                params={"fields": "Deal_Name,R_gion,Description"},
                headers=headers,
            )
            if rv.status_code != 200:
                a["verification"] = f"relecture HTTP {rv.status_code}"
                rapport["avertissements"].append(
                    f"{a['deal']} : relecture HTTP {rv.status_code}"
                )
                continue
            fiche = (rv.json().get("data") or [{}])[0]
            ecarts = []
            if _norm(fiche.get(API_REGION)) != a["region"]:
                ecarts.append(API_REGION)
            if MARQUEUR_NOTE not in (fiche.get("Description") or ""):
                ecarts.append("note région")
            a["verification"] = {
                "region": fiche.get(API_REGION),
                "ecarts": ecarts,
            }
            if ecarts:
                rapport["avertissements"].append(
                    f"{a['deal']} non conforme : {ecarts}"
                )
        rapport["affaires"] = [
            {
                k: a.get(k)
                for k in ("deal", "compte", "region", "source_region", "action", "verification")
            }
            for a in affaires
        ]
        return rapport


@workflows.workflow.define(
    name="regions-carbonstop-deals",
    workflow_display_name="Régions affaires Carbon Stop",
    workflow_description=(
        "Renseigne la région du bénéficiaire sur les affaires balisées "
        "Carbon-Stop (siège via Pappers, repli Billing_State du compte), "
        "champ R_gion sur les Deals + note datée, vérification en relecture."
    ),
)
class RegionsCarbonStopWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RegionsInput) -> dict:
        return await remplir_regions(dry_run=input.dry_run)
