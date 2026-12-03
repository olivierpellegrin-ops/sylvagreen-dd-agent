"""Workflow zoho-update : mise a jour d'une fiche du CRM Zoho.

- met a jour les champs fournis (dict champs),
- ajoute une note horodatee a la Description (journal),
- genere un PDF depuis un HTML (WeasyPrint) et le joint a la fiche.

Modules supportes : Leads, Contacts, Accounts, Deals...
"""

from __future__ import annotations

import datetime
import os

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx
    from weasyprint import HTML

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"


class ZohoUpdateInput(BaseModel):
    """Une mise a jour unique.

    module : Leads (defaut), Contacts, Accounts, Deals...
    id_zoho : identifiant de la fiche.
    champs : dict {champ_api: valeur} a ecrire directement (optionnel).
    note : texte ajoute en fin de Description, horodate (optionnel).
    html : HTML complet du PDF a joindre (optionnel).
    pj_nom : nom du fichier joint, ex. "Synthese - Ferrandi.pdf".
    """

    module: str = "Leads"
    id_zoho: str
    champs: dict | None = None
    note: str | None = None
    html: str | None = None
    pj_nom: str = "Piece jointe.pdf"


async def _token(client: httpx.AsyncClient) -> str:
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
    return body["access_token"]


@workflows.activity()
async def maj_fiche(
    module: str, id_zoho: str, champs: dict | None, note: str | None
) -> dict:
    async with httpx.AsyncClient(timeout=120) as client:
        token = await _token(client)
        headers = {"Authorization": "Zoho-oauthtoken " + token}
        payload: dict = {}
        if champs:
            payload.update(champs)
        if note:
            r = await client.get(
                f"{ZOHO_CRM}/{module}/{id_zoho}",
                params={"fields": "Description"},
                headers=headers,
            )
            ancienne = ""
            if r.status_code == 200:
                data = r.json().get("data", [])
                if data:
                    ancienne = data[0].get("Description") or ""
            stamp = datetime.date.today().strftime("%d/%m/%Y")
            payload["Description"] = (
                ancienne.rstrip() + "\n" if ancienne else ""
            ) + f"[{stamp}] {note}"
        if not payload:
            return {"http": 0, "erreur": "Rien a mettre a jour (champs/note vides)."}
        r = await client.put(
            f"{ZOHO_CRM}/{module}/{id_zoho}",
            headers=headers,
            json={"data": [payload]},
        )
        return {
            "http": r.status_code,
            "ok": r.status_code in (200, 201),
            "reponse": r.text[:600],
        }


@workflows.activity()
async def joindre_pdf(
    module: str, id_zoho: str, html: str, pj_nom: str
) -> dict:
    chemin = "/tmp/pj.pdf"
    HTML(string=html).write_pdf(chemin)
    with open(chemin, "rb") as f:
        contenu = f.read()
    async with httpx.AsyncClient(timeout=120) as client:
        token = await _token(client)
        headers = {"Authorization": "Zoho-oauthtoken " + token}
        r = await client.post(
            f"{ZOHO_CRM}/{module}/{id_zoho}/Attachments",
            headers=headers,
            files={"file": (pj_nom, contenu, "application/pdf")},
        )
        return {
            "http": r.status_code,
            "ok": r.status_code in (200, 201),
            "taille_pdf_octets": len(contenu),
            "reponse": r.text[:600],
        }


@workflows.workflow.define(
    name="zoho-update",
    workflow_display_name="Zoho Update",
    workflow_description="Met a jour une fiche Zoho (champs + note de journal) et joint un PDF genere depuis un HTML.",
)
class ZohoUpdateWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ZohoUpdateInput) -> dict:
        module = input.module.strip()
        resultat: dict = {"module": module, "id_zoho": input.id_zoho}
        if input.champs or input.note:
            resultat["maj"] = await maj_fiche(
                module, input.id_zoho, input.champs, input.note
            )
        if input.html:
            resultat["piece_jointe"] = await joindre_pdf(
                module, input.id_zoho, input.html, input.pj_nom
            )
        return resultat
