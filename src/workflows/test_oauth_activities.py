"""Activites test-oauth : test d'un refresh token Zoho (I/O isolees hors du sandbox)."""

import os
from typing import Optional

import httpx

import mistralai.workflows as workflows

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"


@workflows.activity()
async def tester_refresh(
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    refresh_token: Optional[str] = None,
) -> dict:
    """Teste le grant refresh_token contre accounts.zoho.eu, sans aucune ecriture CRM.

    Trio fourni en entee -> teste ce trio ; champs vides -> trio des secrets workspace.
    Ne renvoie JAMAIS les tokens, seulement le verdict.
    """
    cid = client_id or os.environ.get("ZOHO_CLIENT_ID", "")
    cs = client_secret or os.environ.get("ZOHO_CLIENT_SECRET", "")
    rt = refresh_token or os.environ.get("ZOHO_REFRESH_TOKEN", "")
    source = "trio fourni" if refresh_token else "secrets workspace"
    params = {
        "refresh_token": rt,
        "client_id": cid,
        "client_secret": cs,
        "grant_type": "refresh_token",
    }
    async with httpx.AsyncClient(timeout=30) as client:
        t = await client.post(ZOHO_ACCOUNTS, params=params)
        try:
            body = t.json()
        except Exception:
            body = {"raw": t.text[:200]}
    ok = "access_token" in body
    return {
        "source": source,
        "verdict": "VALIDE" if ok else "REFUSE",
        "http": t.status_code,
        "erreur": body.get("error"),
        "erreur_detail": body.get("error_description"),
        "api_domain": body.get("api_domain"),
        "expires_in": body.get("expires_in"),
    }
