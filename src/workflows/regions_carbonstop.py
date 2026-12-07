"""Workflow regions-carbonstop-deals : renseigne la region du beneficiaire sur
les affaires balisees « Carbon-Stop » du pipeline « Refinancement ».

Source de la region : registre national via Pappers (le siege Pappers n'a PAS
de champ region : la region est derivee du CODE POSTAL du siege, carte des
departements ; le SIREN est lu sur le compte Zoho, champ SIRET, 9 chiffres).
Replis dans l'ordre : Billing_State du compte, code postal du compte,
recherche Pappers par nom (resultat unique uniquement, jamais de SIREN devine).

Etapes (reel) :
A. lit les Deals balises du pipeline Refinancement (avec compte lie),
B. lit chaque compte beneficiaire (SIRET, Billing_State, Billing_Code),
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

# Regions administratives (decoupage 2016) derivees du departement
DEPARTEMENTS_REGION = {
    "01": "Auvergne-Rhône-Alpes", "03": "Auvergne-Rhône-Alpes",
    "07": "Auvergne-Rhône-Alpes", "15": "Auvergne-Rhône-Alpes",
    "26": "Auvergne-Rhône-Alpes", "38": "Auvergne-Rhône-Alpes",
    "42": "Auvergne-Rhône-Alpes", "43": "Auvergne-Rhône-Alpes",
    "63": "Auvergne-Rhône-Alpes", "69": "Auvergne-Rhône-Alpes",
    "73": "Auvergne-Rhône-Alpes", "74": "Auvergne-Rhône-Alpes",
    "21": "Bourgogne-Franche-Comté", "25": "Bourgogne-Franche-Comté",
    "39": "Bourgogne-Franche-Comté", "58": "Bourgogne-Franche-Comté",
    "70": "Bourgogne-Franche-Comté", "71": "Bourgogne-Franche-Comté",
    "89": "Bourgogne-Franche-Comté", "90": "Bourgogne-Franche-Comté",
    "22": "Bretagne", "29": "Bretagne", "35": "Bretagne", "56": "Bretagne",
    "18": "Centre-Val de Loire", "28": "Centre-Val de Loire",
    "36": "Centre-Val de Loire", "37": "Centre-Val de Loire",
    "41": "Centre-Val de Loire", "45": "Centre-Val de Loire",
    "08": "Grand Est", "10": "Grand Est", "51": "Grand Est", "52": "Grand Est",
    "54": "Grand Est", "55": "Grand Est", "57": "Grand Est", "67": "Grand Est",
    "68": "Grand Est", "88": "Grand Est",
    "02": "Hauts-de-France", "59": "Hauts-de-France", "60": "Hauts-de-France",
    "62": "Hauts-de-France", "80": "Hauts-de-France",
    "75": "Île-de-France", "77": "Île-de-France", "78": "Île-de-France",
    "91": "Île-de-France", "92": "Île-de-France", "93": "Île-de-France",
    "94": "Île-de-France", "95": "Île-de-France",
    "14": "Normandie", "27": "Normandie", "50": "Normandie",
    "61": "Normandie", "76": "Normandie",
    "16": "Nouvelle-Aquitaine", "17": "Nouvelle-Aquitaine",
    "19": "Nouvelle-Aquitaine", "23": "Nouvelle-Aquitaine",
    "24": "Nouvelle-Aquitaine", "33": "Nouvelle-Aquitaine",
    "40": "Nouvelle-Aquitaine", "47": "Nouvelle-Aquitaine",
    "64": "Nouvelle-Aquitaine", "79": "Nouvelle-Aquitaine",
    "86": "Nouvelle-Aquitaine", "87": "Nouvelle-Aquitaine",
    "09": "Occitanie", "11": "Occitanie", "12": "Occitanie", "30": "Occitanie",
    "31": "Occitanie", "32": "Occitanie", "34": "Occitanie", "46": "Occitanie",
    "48": "Occitanie", "65": "Occitanie", "66": "Occitanie", "81": "Occitanie",
    "82": "Occitanie",
    "44": "Pays de la Loire", "49": "Pays de la Loire",
    "53": "Pays de la Loire", "72": "Pays de la Loire",
    "85": "Pays de la Loire",
    "04": "Provence-Alpes-Côte d'Azur", "05": "Provence-Alpes-Côte d'Azur",
    "06": "Provence-Alpes-Côte d'Azur", "13": "Provence-Alpes-Côte d'Azur",
    "83": "Provence-Alpes-Côte d'Azur", "84": "Provence-Alpes-Côte d'Azur",
}
OUTRE_MER = {
    "971": "Guadeloupe", "972": "Martinique", "973": "Guyane",
    "974": "La Réunion", "976": "Mayotte",
}


class RegionsInput(BaseModel):
    """dry_run=True : lecture seule (defaut). dry_run=False : ecrit les regions."""

    dry_run: bool = True


def _norm(v) -> str:
    return (v or "").strip()


def _sans_accents(s: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch)
    )


def _region_depuis_cp(cp) -> str:
    """Region administrative derivee du prefixe du code postal."""
    cp = _norm(cp).replace(" ", "")
    if len(cp) < 2 or not cp[:2].isdigit():
        return ""
    if cp[:3] in OUTRE_MER:
        return OUTRE_MER[cp[:3]]
    dep = cp[:2]
    if dep == "20":
        return "Corse"
    return DEPARTEMENTS_REGION.get(dep, "")


def _siren_depuis_siret(v) -> str:
    s = _norm(v).replace(" ", "")
    if len(s) == 14 and s.isdigit():
        s = s[:9]
    return s if s.isdigit() and len(s) == 9 else ""


def _a_la_balise(d: dict) -> bool:
    return any(
        _norm((t or {}).get("name")).lower() == BALISE.lower()
        for t in (d.get("Tag") or [])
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
        region = _region_depuis_cp(siege.get("code_postal"))
        if region:
            out["region"] = region
            out["denomination"] = _norm(p.get("nom_entreprise"))
            return out
    return out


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

        # --- ETAPE B : comptes beneficiaires (SIRET, adresse, Billing_State) ---
        comptes: dict = {}
        for a in affaires:
            cid = a["compte_id"]
            if not cid or cid in comptes:
                continue
            r = await client.get(
                f"{ZOHO_CRM}/Accounts/{cid}",
                params={
                    "fields": "Account_Name,SIRET,Billing_State,Billing_Code,Billing_City"
                },
                headers=headers,
            )
            if r.status_code != 200:
                comptes[cid] = {"nom": a["compte"], "erreur": f"HTTP {r.status_code}"}
                continue
            f = (r.json().get("data") or [{}])[0]
            comptes[cid] = {
                "nom": _norm(f.get("Account_Name")) or a["compte"],
                "siren": _siren_depuis_siret(f.get("SIRET")),
                "billing_state": _norm(f.get("Billing_State")),
                "billing_code": _norm(f.get("Billing_Code")),
                "billing_city": _norm(f.get("Billing_City")),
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
            siege = (rp.json() or {}).get("siege") or {}
            regions_pappers[siren] = {
                "region": _region_depuis_cp(siege.get("code_postal")),
                "cp": _norm(siege.get("code_postal")),
                "ville": _norm(siege.get("ville")),
            }

        # region retenue par compte : Pappers d'abord, replis ensuite
        for c in comptes.values():
            rp = regions_pappers.get(c.get("siren") or "", {})
            if not c.get("siren"):
                c["pappers"] = "sans SIREN sur le compte"
            elif rp.get("region"):
                c["pappers"] = f"{rp['region']} (CP {rp.get('cp')} {rp.get('ville')})"
            elif "erreur" in rp:
                c["pappers"] = f"échec {rp['erreur']}"
            else:
                c["pappers"] = "code postal du siège illisible"
            region_cp_compte = _region_depuis_cp(c.get("billing_code"))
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
            elif region_cp_compte:
                c["region"] = region_cp_compte
                c["source_region"] = "compte (code postal)"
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
                        f"{c.get('nom')} : ni SIREN ni adresse exploitable, région introuvable."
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
                        "billing_code",
                        "billing_city",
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
        "Carbon-Stop (siège via Pappers, repli Billing_State puis code "
        "postal du compte), champ R_gion sur les Deals + note datée, "
        "vérification en relecture."
    ),
)
class RegionsCarbonStopWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RegionsInput) -> dict:
        return await remplir_regions(dry_run=input.dry_run)
