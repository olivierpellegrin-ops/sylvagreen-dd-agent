"""Workflow test-oauth : diagnostic OAuth Zoho (grant refresh_token), lecture seule.

Teste un trio fourni (client_id, client_secret, refresh_token) contre accounts.zoho.eu,
ou le trio des secrets workspace si les champs sont vides. Ne lit ni n'ecrit dans le CRM.
Optionnel : sonde la lecture de modules (GET per_page=1) pour verifier le scope reel.
"""

from __future__ import annotations

from typing import List, Optional

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    from .test_oauth_activities import tester_refresh


class TestOauthInput(BaseModel):
    """Trio a tester ; champs vides -> trio des secrets workspace."""

    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    refresh_token: Optional[str] = None
    modules: Optional[List[str]] = None


@workflows.workflow.define(
    name="test-oauth",
    workflow_display_name="Test OAuth Zoho",
    workflow_description=(
        "Teste le grant refresh_token Zoho sans ecriture : trio fourni en entree, "
        "ou trio des secrets workspace si champs vides. Renvoie le verdict seulement."
    ),
)
class TestOauthWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: TestOauthInput) -> dict:
        return await tester_refresh(
            client_id=input.client_id,
            client_secret=input.client_secret,
            refresh_token=input.refresh_token,
            modules=input.modules,
        )
