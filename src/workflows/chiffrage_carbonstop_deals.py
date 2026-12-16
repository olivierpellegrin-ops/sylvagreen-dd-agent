"""Workflow chiffrage-carbonstop-deals : passe les 20 affaires balisees
« Carbon-Stop » en chiffrage TEST complet, en valeurs francaises.

Etapes (reel) :
A. picklists : ajoute « Nouveau client » (Type) et « Partenaire » (Lead_Source),
B. mets a jour chaque deal balise : Type, Lead_Source, Taux_nominal_accord (8 %),
   Montant_financer (= prix HT, montage 100 %), Dur_e_des_loyers (60),
   Loyer_mensuel_propos (annuite mensuelle sur 60 mois), Valeur_r_siduelle
   (formule vie restante), Financeur_organismes (Societe Generale Equipment Finance),
   + note de chiffrage datee en Description,
C. re-scanne les deals ; supprime « New Business » et « Partner » des picklists
   si plus AUCUNE fiche ne les utilise,
D. verifie TOUT en relecture (champs + balise + pipeline + Amount intact).

Formule valeur residuelle (retenue le 07/12/2026, vie utile) :
  VR_fin_bail = Prix HT x (vie restante / vie totale)
  avec vie totale = duree du bail (5 ans) + vie utile restante (15 ans) = 20 ans
  -> VR = 75 % du prix HT (amortissement lineaire).
  Pratique marche credit-bail (cefin.fr) : option d'achat materiel industriel
  5-7 ans = 1 a 6 % du prix HT ; la formule vie utile est un chiffrage de TEST.

Passe « convention holding » (mode="convention", 07/12/2026, rév. gains) :
  - Montant_Total_payer = somme des loyers du bail (loyer mensuel x duree,
    VR non incluse : l'option d'achat se paie en sus au terme).
  - Base_de_r_mun_ration = « Gains » (valeur ajoutee a la picklist au besoin).
    REVISION d'Olivier (07/12 au soir) : 10 % des loyers prelevait plus que
    la marge de taux (banque a 4-5 %, prete au client a 8 %) ; la commission
    se prend sur les GAINS du bail, pas sur les loyers.
  - convention_holding = 10 %.
  - Gains = Montant_Total_payer - Montant_financer (interets du bail).
  - Apport_du_Client = 20 % du montant a financer (TEST).
  - Amount (« Montant ») = commission SylvaGreen Management =
    10 % x Gains (base Gains).
  - L'ancienne note « base Loyers » est REMPLACEE par la note révisée.
  Champs lus sur la fiche (loyer, montant, duree) : jamais recalcules,
  la passe derive tout des valeurs deja stockees et verifiees.

Passe « chiffrage officiel credit-bail » (mode="officiel", 08/12/2026, D1-D4) :
  - D1 : Taux_de_refinancement = 4,5 %/an (TEST, milieu de la fourchette 4-5 %).
  - D2 : VR_fix = 4 % du montant a financer (option d'achat marche) ; le loyer
    mensuel devient l'annuite OFFICIELLE sur (montant - VR actualisee), la VR
    se paie en sus au terme ; Montant_Total_payer = loyers cumules + VR.
  - D3 : Base_de_r_mun_ration = « Marge d'interets » (valeur ajoutee au layout
    au besoin) ; la commission se prend sur la MARGE D'INTERETS (loyers client
    - loyers organisme), pas sur les gains bruts.
  - D4 : convention_holding = 25 % de la marge d'interets (~0,5 %/an du finance).
  - Champs ecrits : Taux_de_refinancement, VR_fix, Loyer_mensuel_propos,
    Loyers_mensuels_de_r_f_rence (= loyer organisme), Valeur_r_siduelle,
    Montant_Total_payer, Marge_d_int_r_ts (marge en % du montant finance),
    TRI_annuel, Revenu_financier_ann_e_1, Base_de_r_mun_ration,
    convention_holding, Amount (= commission), note datee.
  - Loyers_intercalaires : volontairement non rempli (calendrier reel) ;
    Marge_de_taux : champ formula Zoho, calcule par le CRM, jamais ecrit.
  - Remplace les anciennes notes (chiffrage TEST 75 % + convention base gains).

mode : "convention" (defaut) = passe convention holding seule ;
        "complet" = pipeline d'origine (picklists + chiffrage + retrait) ;
        "officiel" = chiffrage officiel credit-bail (decisions D1-D7,
        D6 v2 : frais de dossier = frais ORGANISME refactures au client
        MAJORES, seule la majoration est un revenu holding ; D7 capital
        engage holding 10 % + TRI sur capital engage).
        "auto" = RECALCUL AUTOMATIQUE par affaire (16/12/2026) : lit les
        champs D'ENTRÉE de chaque affaire balisée (montant, durée, taux
        nominal, taux de refinancement, % VR fixé, frais organisme, frais
        refacturés, capital engagé, convention holding), n'utilise les
        paramètres du workflow que comme VALEURS DE REPLI quand un champ
        est vide, recalcule toutes les grandeurs dérivées, ne réécrit que
        les affaires divergentes, vérifie en relecture et pose la note v6
        avec l'empreinte des entrées (piste d'audit). Les affaires sans
        entrées suffisantes sont listées « en attente » (étapes amont du
        pipeline), les produits autres que la location/cession sont
        listés « produit non couvert » (prise de capital et prêt
        participatif : modes à venir).
dry_run=True : lecture seule, rien n'est ecrit.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from datetime import date
from pathlib import Path

import mistralai.workflows as workflows
from mistralai.workflows import workflow
from pydantic import BaseModel

with workflow.unsafe.imports_passed_through():
    import httpx

ZOHO_ACCOUNTS = "https://accounts.zoho.eu/oauth/v2/token"
ZOHO_CRM = "https://www.zohoapis.eu/crm/v8"
BALISE = "Carbon-Stop"
PIPELINE = "Refinancement"

TAUX_PCT = 8.0          # taux nominal accorde (% / an)
DUREE_MOIS = 60         # duree des loyers
VIE_RESTANTE_ANS = 15   # vie utile restante apres le bail
VIE_TOTALE_ANS = 5 + VIE_RESTANTE_ANS  # 5 ans de bail + 15 ans
PART_VR = VIE_RESTANTE_ANS / VIE_TOTALE_ANS  # 0.75

TYPE_FR = "Nouveau client"     # nouvelle valeur API du champ Type
SOURCE_FR = "Partenaire"       # nouvelle valeur API du champ Lead_Source
TYPE_EN = "New Business"       # valeur a supprimer
SOURCE_EN = "Partner"          # valeur a supprimer

FINANCEUR_ID = "968010000002472002"  # Societe Generale Equipment Finance
FINANCEUR_NOM = "Société Générale Equipment Finance"

NOTE_CHIFFRAGE = (
    "[07/12/2026] Chiffrage TEST (phase d'essai) : taux nominal accordé 8 %/an, "
    "60 loyers mensuels. Montant à financer = 100 % du prix HT. "
    "Loyer mensuel proposé = annuité sur 60 mois à 8 %/an. "
    "Valeur résiduelle estimée au terme : 75 % du prix HT "
    "(formule vie utile : 15 ans de vie restante sur 20 ans de vie totale, "
    "amortissement linéaire). "
    "Financeur pressenti : Société Générale Equipment Finance (test)."
)
MARQUEUR_NOTE = NOTE_CHIFFRAGE[:30]

# --- Passe convention holding (07/12/2026, rév. base GAINS le 07/12 au soir) ---
PCT_CONVENTION = 10.0   # % commission SylvaGreen Management sur les GAINS
PART_APPORT = 0.20       # apport client = 20 % du montant à financer (TEST)
BASE_REMU = "Gains"      # valeur picklist « Base de rémunération » (ajoutée au besoin)
# Gains = Montant total à payer (somme des loyers) - Montant à financer (capital).
# Révision d'Olivier : 10 % des loyers prélevait plus que la marge de taux
# (la banque prête à 4-5 %, on prête à 8 % : 10 % des loyers = toute la marge
# + une part du capital de la banque, illogique). La commission se prend
# sur les gains du bail, pas sur les loyers.
NOTE_CONVENTION = (
    "[07/12/2026] Convention holding (TEST, révision base gains) : "
    "rémunération SylvaGreen Management = 10 % des gains du bail "
    "(base de rémunération : Gains). Gains = montant total à payer "
    "(somme des 60 loyers, valeur résiduelle non incluse, option "
    "d'achat en sus) moins le montant à financer (capital du prêt). "
    "Apport client (test) = 20 % du montant à financer. "
    "Montant = commission = 10 % des gains."
)
MARQUEUR_NOTE_CONVENTION = "révision base gains"  # sous-chaine, distincte de l'ancienne note
NOTE_CONVENTION_ANCIENNE = (
    "[07/12/2026] Convention holding (TEST) : rémunération SylvaGreen "
    "Management = 10 % des loyers encaissés sur la durée du bail "
    "(base de rémunération : Loyers ; modèle financier holding, "
    "« Commission gérant sur loyers »). Montant total à payer = somme des "
    "60 loyers (valeur résiduelle non incluse, option d'achat en sus). "
    "Apport client (test) = 20 % du montant à financer. "
    "Montant = commission = 10 % du montant total à payer."
)

CHAMPS_CONVENTION = (
    "Deal_Name,Tag,Pipeline,Stage,Montant_financer,Dur_e_des_loyers,"
    "Loyer_mensuel_propos,Amount,Montant_Total_payer,Base_de_r_mun_ration,"
    "convention_holding,Apport_du_Client,Description"
)

# --- Passe chiffrage officiel credit-bail (08/12/2026, decisions D1 a D4) ---
TAUX_REFINANCEMENT_TEST = 4.5   # D1 : cout des fonds TEST (fourchette 4-5 %)
PCT_VR_OFFICIEL = 4.0           # D2 : % VR fixe (option d'achat marche)
PCT_CONVENTION_OFFICIELLE = 25.0  # D4 : 25 % de la marge d'interets
BASE_REMU_OFFICIELLE = "Marge d'intérêts"
# D6 v2 (révision Olivier) : les frais de dossier sont ceux de l'ORGANISME
# bancaire (coût, saisi avec la grille REP-) ; la holding les REFACTURE au
# client MAJORES (décision : scénario majoré, ex. organisme 0,5 % refacturés
# 1 %). Seule la majoration est un revenu de la holding, HORS base de
# commission (Amount reste 25 % de la marge d'intérêts).
PCT_FRAIS_ORGANISME_TEST = 0.5   # frais facturés par l'organisme (TEST)
PCT_FRAIS_REFACTURES_TEST = 1.0  # frais refacturés au client (TEST)
# D7 (08/12 au soir) : capital engage holding en TEST (modele Lesbats 10 %).
PART_CAPITAL_ENGAGE_TEST = 10.0
CHAMPS_A_CREER = [
    {"field_label": "Capital engagé holding", "api_name": "Capital_engag_holding",
     "data_type": "currency"},
    {"field_label": "TRI sur capital engagé", "api_name": "TRI_capital_engag",
     "data_type": "percent"},
    {"field_label": "Frais refacturés client", "api_name": "Frais_refactur_s_client",
     "data_type": "currency"},
]
# Les champs « ... du PP » et « ... de PdC » sont créés par Olivier en
# interface (16/12) : le moteur ne crée PLUS les champs participatif par
# API (les champs Montant_du_pr_t etc. du 16/12 sont OBSOLÈTES, Olivier
# peut les supprimer en UI ; le moteur ne les lit ni ne les écrit plus).

NOTE_OFFICIELLE = (
    "[08/12/2026] Chiffrage officiel crédit-bail (décisions D1-D4 du 08/12) : "
    "loyer mensuel = annuité sur (montant à financer - valeur résiduelle "
    "actualisée) au taux nominal 8 %/an ; valeur résiduelle = 4 % du montant "
    "à financer (option d'achat, payée en sus au terme) ; montant total à "
    "payer = loyers cumulés + valeur résiduelle. Taux de refinancement "
    "organisme (test) : 4,5 %/an ; loyers mensuels de référence = annuité au "
    "taux de refinancement. Marge d'intérêts (champ %) = marge de taux "
    "cumulée (loyers client moins loyers organisme) en % du montant à "
    "financer ; commission SylvaGreen Management = 25 % de la marge "
    "d'intérêts (base de rémunération : Marge d'intérêts). TRI annuel = "
    "marge d'intérêts / montant à financer / durée en années ; revenu "
    "financier année 1 = intérêts du contrat sur les 12 premiers loyers."
)
MARQUEUR_NOTE_OFFICIELLE = "Chiffrage officiel crédit-bail"
NOTE_OFFICIELLE_V2 = (
    "[08/12/2026] Chiffrage officiel crédit-bail (D1-D7 : frais de dossier et "
    "TRI sur capital engagé) : loyer mensuel = annuité sur (montant à "
    "financer - valeur résiduelle actualisée) au taux nominal 8 %/an ; "
    "valeur résiduelle = 4 % du montant à financer (option d'achat, payée en "
    "sus au terme) ; montant total à payer = loyers cumulés + valeur "
    "résiduelle. Taux de refinancement organisme (test) : 4,5 %/an ; loyers "
    "mensuels de référence = annuité au taux de refinancement. Marge "
    "d'intérêts (champ %) = marge de taux cumulée en % du montant à "
    "financer ; commission SylvaGreen Management = 25 % de la marge "
    "d'intérêts (base de rémunération : Marge d'intérêts), les frais de "
    "dossier n'en font pas partie. Frais de dossier = 1 % du montant à "
    "financer, facturés par la holding au client à la signature (revenu "
    "direct holding). Capital engagé holding (test) = 10 % du montant à "
    "financer ; TRI sur capital engagé = (marge d'intérêts + frais de "
    "dossier) / capital engagé / durée en années. TRI annuel = marge "
    "d'intérêts / montant à financer / durée en années ; revenu financier "
    "année 1 = intérêts du contrat sur les 12 premiers loyers. Loyers "
    "intercalaires : au cas par cas selon le calendrier de fabrication."
)
MARQUEUR_NOTE_OFFICIELLE_V2 = "frais de dossier et TRI sur capital engagé"
NOTE_OFFICIELLE_V3 = (
    "[08/12/2026] Chiffrage officiel crédit-bail (D1-D7, révision v3 : frais "
    "de dossier organisme refacturés) : loyer mensuel = annuité sur (montant "
    "à financer - valeur résiduelle actualisée) au taux nominal 8 %/an ; "
    "valeur résiduelle = 4 % du montant à financer (option d'achat, payée en "
    "sus au terme) ; montant total à payer = loyers cumulés + valeur "
    "résiduelle + frais de dossier refacturés. Taux de refinancement "
    "organisme (test) : 4,5 %/an ; loyers mensuels de référence = annuité au "
    "taux de refinancement. Marge d'intérêts (champ %) = marge de taux "
    "cumulée en % du montant à financer ; commission SylvaGreen Management = "
    "25 % de la marge d'intérêts (base de rémunération : Marge d'intérêts). "
    "Frais de dossier = frais facturés par l'organisme (test : 0,5 % du "
    "montant à financer), refacturés au client majorés (test : 1 %) : seule "
    "la majoration est un revenu de la holding, en sus de la commission. "
    "Capital engagé holding (test) = 10 % du montant à financer ; TRI sur "
    "capital engagé = (marge d'intérêts + majoration des frais) / capital "
    "engagé / durée en années. TRI annuel = marge d'intérêts / montant à "
    "financer / durée en années ; revenu financier année 1 = intérêts du "
    "contrat sur les 12 premiers loyers. Loyers intercalaires : au cas par "
    "cas selon le calendrier de fabrication."
)
MARQUEUR_NOTE_OFFICIELLE_V3 = "frais de dossier organisme refacturés"

# --- Mode « auto » : recalcul automatique par affaire (16/12/2026) ---
# Le moteur dérive toutes les grandeurs des champs D'ENTRÉE de chaque
# affaire ; les paramètres du workflow ne sont que des valeurs de repli
# (phase TEST) quand un champ d'entrée est vide. Toute réception
# d'information (grille REP- à l'étape Accord organisme, frais, capital
# engagé, convention) déclenche le recalcul des grandeurs dérivées à la
# passe suivante, sans jamais toucher aux entrées ni à l'étape.
PRODUIT_CB = "Location/Cession"   # produit chiffré par le moteur crédit-bail
PRODUIT_PARTICIPATIF = "Prêt participatif"  # moteur participatif (R3, 16/12)
PRODUIT_CAPITAL = "Prise de capital"  # moteur prise de capital (R4, 16/12)
BASE_REMU_CAPITAL = "Montant financé"  # base commission d'entrée (valeur
# déjà présente dans la picklist Base_de_r_mun_ration)
PCT_ENTREE_CAPITAL_DEF = 1.5  # repli : commission d'entrée SylvaGreen
# Management = 1,5 % des capitaux intégrés sur l'affaire (décision du
# 16/12/2026 au soir ; saisie par Olivier dans convention_holding)
MOTEUR_VERSION = "chiffrage-auto-v6"
NOTE_OFFICIELLE_V6 = (
    "[16/12/2026] Recalcul automatique (moteur chiffrage v6, mode auto) : "
    "toutes les grandeurs dérivées de l'affaire (loyer mensuel proposé, "
    "loyers mensuels de référence organisme, valeur résiduelle, montant "
    "total à payer, marge d'intérêts, TRI annuel, revenu financier année 1, "
    "commission, frais refacturés, capital engagé holding, TRI sur capital "
    "engagé) sont recalculées depuis les champs d'entrée de l'affaire "
    "(montant à financer, durée des loyers, taux nominal accordé, taux de "
    "refinancement, % VR fixé, frais de dossier organisme, frais refacturés "
    "client, capital engagé holding, convention holding) selon les formules "
    "officielles du crédit-bail (décisions D1-D7). Toute mise à jour d'un "
    "champ d'entrée entraîne le recalcul automatique des grandeurs dérivées "
    "à la passe suivante. Loyers intercalaires : saisis au cas par cas, "
    "jamais recalculés."
)
MARQUEUR_NOTE_OFFICIELLE_V6 = "Recalcul automatique (moteur chiffrage v6"
NOTE_OFFICIELLE_V6_PARTICIPATIF = (
    "[16/12/2026] Recalcul automatique (moteur chiffrage v6, mode auto, "
    "prêt participatif) : mensualité constante du PP, loyers mensuels de "
    "référence organisme, intérêts totaux du PP, montant total à payer, "
    "marge d'intérêts (écart des flux client / organisme), commission, "
    "TRI et TRI sur capital engagé sont recalculés depuis les champs "
    "d'entrée de l'affaire (montant du PP, durée du PP, différé du PP, "
    "taux nominal du PP, taux de refinancement, frais de dossier "
    "organisme, frais refacturés client, capital engagé holding, "
    "convention holding). Pendant le différé, seuls les intérêts sont "
    "payés ; puis mensualités constantes sur la durée restante (pas de "
    "valeur résiduelle). Toute mise à jour d'un champ d'entrée entraîne "
    "le recalcul automatique des grandeurs dérivées à la passe suivante."
)
# --- Prise de capital (R4, 16/12/2026) : champs « ... de PdC » d'Olivier ---
NOTE_OFFICIELLE_V6_CAPITAL = (
    "[16/12/2026] Recalcul automatique (moteur chiffrage v6, mode auto, "
    "prise de capital) : valeur de sortie cible de PdC, plus-value "
    "attendue de PdC, commission d'entrée (1,5 % des capitaux intégrés "
    "sur l'affaire, base « Montant financé », encaissée à l'intégration "
    "du capital) et TRI sur capital engagé (rendement immédiat, non "
    "annualisé) sont recalculés depuis les champs d'entrée de l'affaire "
    "(montant levé de PdC, durée avant sortie de PdC, TRI visé de PdC, "
    "convention holding = % de la commission d'entrée, capital engagé "
    "holding). Valeur de sortie cible = montant levé x (1 + TRI visé) "
    "puissance durée ; plus-value = valeur de sortie cible moins montant "
    "levé (indicateur d'investissement, la commission ne porte pas "
    "dessus). Toute mise à jour d'un champ d'entrée entraîne le recalcul "
    "automatique des grandeurs dérivées à la passe suivante."
)

CHAMPS_OFFICIEL = (
    "Deal_Name,Tag,Pipeline,Stage,Montant_financer,Dur_e_des_loyers,"
    "Taux_nominal_accord,Taux_de_refinancement,VR_fix,Loyer_mensuel_propos,"
    "Loyers_mensuels_de_r_f_rence,Valeur_r_siduelle,Marge_d_int_r_ts,"
    "TRI_annuel,Revenu_financier_ann_e_1,Montant_Total_payer,"
    "Base_de_r_mun_ration,convention_holding,Frais_de_dossier,"
    "Frais_refactur_s_client,Capital_engag_holding,TRI_capital_engag,"
    "Amount,Description"
)

MOTS_CREUX = {"scierie", "scieries", "ets", "et", "fils", "freres", "sas", "sasu",
              "sa", "sarl", "groupe", "vosges", "jurassienne"}

CHAMPS_DEALS = ("Deal_Name,Tag,Stage,Pipeline,Type,Lead_Source,Taux_nominal_accord,"
                "Montant_financer,Dur_e_des_loyers,Loyer_mensuel_propos,"
                "Valeur_r_siduelle,Financeur_organismes,Prix_d_acquisition_HT,"
                "Fournisseur_quipement,Description")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def _tokens(nom: str) -> set:
    mots = re.sub(r"[^a-z0-9 ]", " ", _fold(nom)).split()
    return {m for m in mots if m not in MOTS_CREUX and not m.isdigit()}


class ChiffrageInput(BaseModel):
    dry_run: bool = True
    mode: str = "convention"  # "convention", "complet", "officiel" ou "auto"
    taux_refinancement: float = TAUX_REFINANCEMENT_TEST
    vr_fix: float = PCT_VR_OFFICIEL
    pct_convention: float = PCT_CONVENTION_OFFICIELLE
    pct_frais_organisme: float = PCT_FRAIS_ORGANISME_TEST
    pct_frais_refactures: float = PCT_FRAIS_REFACTURES_TEST
    part_capital_engage_pct: float = PART_CAPITAL_ENGAGE_TEST
    pct_entree_capital: float = PCT_ENTREE_CAPITAL_DEF
    echeanciers: bool = True  # R5 : pièces jointes ECH- (audit interne)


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

    def req(self, method: str, url: str, **kw):
        if not self.token:
            self._refresh()
        for attempt in range(2):
            headers = {**kw.pop("headers", {}), "Authorization": "Zoho-oauthtoken " + self.token}
            if url.startswith("/"):
                url = ZOHO_CRM + url
            r = self.client.request(method, url, headers=headers, **kw)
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
    params = {"fields": "Account_Name,Account_Type,SIRET", "per_page": 200, "page": 1}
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
            params = {"fields": "Account_Name,Account_Type,SIRET", "per_page": 200, "page_token": token}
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


def _loyer_mensuel(montant: float, taux_pct: float, mois: int) -> float:
    tm = taux_pct / 100.0 / 12.0
    return round(montant * tm / (1.0 - (1.0 + tm) ** (-mois)), 2)


def _loyer_credit_bail(montant: float, vr: float, taux_pct: float, mois: int) -> float:
    """Annuite OFFICIELLE du credit-bail : le loyer amortit le montant moins
    la VR actualisee au taux demande (la VR se paie en sus au terme).
    Formule : L = (P - VR/(1+t/12)^n) x (t/12) / (1 - (1+t/12)^-n)."""
    tm = taux_pct / 100.0 / 12.0
    base = montant - vr / (1.0 + tm) ** mois
    return round(base * tm / (1.0 - (1.0 + tm) ** (-mois)), 2)


def _base_amortissable(montant: float, vr: float, taux_pct: float, mois: int) -> float:
    tm = taux_pct / 100.0 / 12.0
    return round(montant - vr / (1.0 + tm) ** mois, 2)


def _interets_annee_1(base: float, loyer: float, taux_pct: float) -> float:
    """Interets (revenu financier) de la 1re annee du contrat : encours x
    taux/12, modele officiel de l'echeancier d'amortissement."""
    tm = taux_pct / 100.0 / 12.0
    encours, total = float(base), 0.0
    for _ in range(12):
        interet = encours * tm
        total += interet
        encours -= (loyer - interet)
    return round(total, 2)


def _calculs_officiels(montant: float, duree: int, taux_client: float,
                       taux_refi: float, vr_fix_pct: float,
                       pct_convention: float,
                       pct_frais: float = PCT_FRAIS_ORGANISME_TEST,
                       pct_frais_refact: float = PCT_FRAIS_REFACTURES_TEST,
                       part_capital_pct: float = PART_CAPITAL_ENGAGE_TEST) -> dict:
    """Derive TOUT le chiffrage officiel credit-bail des parametres D1-D7
    (D6 v2 : frais organisme refactures majores au client)."""
    vr = round(montant * vr_fix_pct / 100.0, 2)
    loyer_client = _loyer_credit_bail(montant, vr, taux_client, duree)
    loyer_org = _loyer_credit_bail(montant, vr, taux_refi, duree)
    base_client = _base_amortissable(montant, vr, taux_client, duree)
    total_loyers = round(loyer_client * duree, 2)
    frais_dossier = round(montant * pct_frais / 100.0, 2)
    frais_refactures = round(montant * pct_frais_refact / 100.0, 2)
    # seule la majoration de refacturation est un revenu de la holding
    revenu_frais = round(max(0.0, frais_refactures - frais_dossier), 2)
    total_payer = round(total_loyers + vr + frais_refactures, 2)
    marge = round((loyer_client - loyer_org) * duree, 2)
    commission = round(marge * pct_convention / 100.0, 2)
    capital_engage = round(montant * part_capital_pct / 100.0, 2)
    ans = duree / 12.0
    tri_capital_engage = (
        round((marge + revenu_frais) / capital_engage / ans * 100.0, 2)
        if capital_engage > 0 else None)
    return {
        "vr": vr,
        "loyer_client": loyer_client,
        "loyer_org": loyer_org,
        "base_amortissable": base_client,
        "total_loyers": total_loyers,
        "montant_total_payer": total_payer,
        "marge_interets": marge,
        "marge_interets_pct": round(marge / montant * 100.0, 2),
        "commission": commission,
        "frais_dossier": frais_dossier,
        "frais_refactures": frais_refactures,
        "revenu_frais": revenu_frais,
        "capital_engage": capital_engage,
        "tri_capital_engage": tri_capital_engage,
        "tri_annuel_pct": round(marge / montant / ans * 100.0, 2),
        "revenu_financier_an1": _interets_annee_1(base_client, loyer_client, taux_client),
    }


def _interets_an1_pret(base: float, mensualite: float, taux_pct: float,
                       differe: int) -> float:
    """Intérêts des 12 premiers mois d'un prêt : intérêts seuls pendant le
    différé (l'encours ne s'amortit pas), puis échéancier d'amortissement
    aux mensualités constantes."""
    tm = taux_pct / 100.0 / 12.0
    encours, total = float(base), 0.0
    for m in range(12):
        interet = encours * tm
        total += interet
        if m >= differe:
            encours -= (mensualite - interet)
    return round(total, 2)


def _calculs_participatif(montant: float, duree: int, differe: int,
                          taux_client: float, taux_refi: float,
                          pct_convention: float, pct_frais: float,
                          pct_frais_refact: float,
                          part_capital_pct: float) -> dict:
    """Chiffrage officiel du PRÊT PARTICIPATIF : pas de valeur résiduelle,
    le capital est amorti par mensualités constantes après un éventuel
    différé (intérêts seuls pendant le différé). Marge d'intérêts = écart
    des flux client / organisme ; les frais suivent la même sémantique que
    le crédit-bail (D6 v2 : majoration seule = revenu holding)."""
    am_mois = duree - differe
    tm_c = taux_client / 100.0 / 12.0
    tm_o = taux_refi / 100.0 / 12.0
    mensualite_client = _loyer_mensuel(montant, taux_client, am_mois)
    mensualite_org = _loyer_mensuel(montant, taux_refi, am_mois)
    int_differe_client = round(montant * tm_c * differe, 2)
    int_differe_org = round(montant * tm_o * differe, 2)
    total_client = round(int_differe_client + mensualite_client * am_mois, 2)
    total_org = round(int_differe_org + mensualite_org * am_mois, 2)
    interets_totaux = round(total_client - montant, 2)
    frais_dossier = round(montant * pct_frais / 100.0, 2)
    frais_refactures = round(montant * pct_frais_refact / 100.0, 2)
    revenu_frais = round(max(0.0, frais_refactures - frais_dossier), 2)
    total_payer = round(total_client + frais_refactures, 2)
    marge = round(total_client - total_org, 2)
    commission = round(marge * pct_convention / 100.0, 2)
    capital_engage = round(montant * part_capital_pct / 100.0, 2)
    ans = duree / 12.0
    tri_capital_engage = (
        round((marge + revenu_frais) / capital_engage / ans * 100.0, 2)
        if capital_engage > 0 else None)
    return {
        "mensualite_client": mensualite_client,
        "mensualite_org": mensualite_org,
        "interets_differe": int_differe_client,
        "interets_totaux": interets_totaux,
        "montant_total_payer": total_payer,
        "marge_interets": marge,
        "marge_interets_pct": round(marge / montant * 100.0, 2),
        "commission": commission,
        "frais_dossier": frais_dossier,
        "frais_refactures": frais_refactures,
        "revenu_frais": revenu_frais,
        "capital_engage": capital_engage,
        "tri_capital_engag": tri_capital_engage,
        "tri_annuel_pct": round(marge / montant / ans * 100.0, 2),
        "revenu_financier_an1": _interets_an1_pret(montant, mensualite_client,
                                                   taux_client, differe),
    }


def _calculs_capital(montant: float, duree_ans: int, tri_vise: float,
                     pct_entree: float) -> dict:
    """Chiffrage officiel de la PRISE DE CAPITAL (R4, v5, 16/12 au soir) :
    pas de loyer ni de valeur résiduelle, le fonds investit un montant
    levé et vise un TRI annuel sur un horizon de sortie. Valeur de sortie
    cible = montant levé x (1 + TRI visé) ^ durée ; plus-value = sortie
    cible - montant levé (indicateur). COMMISSION D'ENTRÉE (décision
    d'Olivier du 16/12 au soir) : SylvaGreen Management prélève
    pct_entree % des capitaux intégrés sur l'affaire (= montant levé),
    encaissée à l'intégration du capital, base de rémunération
    « Montant financé »."""
    sortie_cible = round(montant * (1.0 + tri_vise / 100.0) ** duree_ans, 2)
    plus_value = round(sortie_cible - montant, 2)
    commission = round(montant * pct_entree / 100.0, 2)
    return {
        "sortie_cible": sortie_cible,
        "plus_value": plus_value,
        "commission": commission,
        "tri_implicite_pct": round(
            ((sortie_cible / montant) ** (1.0 / duree_ans) - 1.0) * 100.0, 2)
        if montant > 0 and duree_ans > 0 else None,
    }


def _structures_settings(rapport: dict, zoho: Zoho) -> dict:
    """Lit les structures brutes des champs Type et Lead_Source (id + valeurs)."""
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    out = {}
    if r.status_code != 200:
        rapport["avertissements"].append(f"GET settings/fields -> HTTP {r.status_code} : {r.text[:200]}")
        return out
    corps = r.json()
    champs = corps.get("fields", []) if isinstance(corps, dict) else []
    for f in champs:
        if f.get("api_name") in ("Type", "Lead_Source"):
            fid = f.get("id")
            rid = zoho.req("GET", f"/settings/fields/{fid}", params={"module": "Deals"})
            if rid.status_code != 200:
                out[f["api_name"]] = {"http": rid.status_code, "texte": rid.text[:300]}
                rapport["avertissements"].append(
                    f"GET settings/fields/{fid} -> HTTP {rid.status_code} : {rid.text[:300]}")
            else:
                try:
                    j = rid.json()
                except Exception:
                    j = {"texte_brut": rid.text[:300]}
                # Zoho v8 encapsule parfois la structure ({"fields": [ {...} ]})
                for nest in ("fields", "data"):
                    if nest in j and isinstance(j, dict):
                        inner = j[nest]
                        if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                            inner = inner[0]
                        if isinstance(inner, dict):
                            j = inner
                        break
                out[f["api_name"]] = j
    return out


def _resume_struct(v) -> dict:
    """Resume une structure de champ pour le rapport (sans perdre id ni http)."""
    if not isinstance(v, dict):
        return {"brut": str(v)[:200]}
    base = {k: v.get(k) for k in ("id", "field_label", "api_name", "data_type",
                                  "http", "texte", "texte_brut") if k in v}
    vals = v.get("pick_list_values")
    if isinstance(vals, list):
        base["pick_list_values"] = [
            {k: e.get(k) for k in ("id", "actual_value", "display_value",
                                   "sequence_number", "maps")}
            for e in vals if isinstance(e, dict)]
    if "id" not in base and "pick_list_values" not in base:
        try:
            base["raw"] = json.dumps(v, ensure_ascii=False)[:1200]
        except Exception:
            base["cles"] = list(v)[:15]
    return base


def _scan_valeurs(zoho: Zoho, rapport: dict) -> dict:
    """Liste les deals consommant encore les valeurs anglaises."""
    consos = {"Type": [], "Lead_Source": []}
    params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200, "page": 1}
    for _ in range(10):
        r = zoho.req("GET", "/Deals", params=params)
        if r.status_code == 204:
            break
        if r.status_code != 200:
            rapport["avertissements"].append(f"Scan deals -> HTTP {r.status_code}")
            break
        body = r.json()
        for d in body.get("data", []):
            if d.get("Type") == TYPE_EN:
                consos["Type"].append(d.get("Deal_Name"))
            if d.get("Lead_Source") == SOURCE_EN:
                consos["Lead_Source"].append(d.get("Deal_Name"))
        info = body.get("info", {})
        if not info.get("more_records"):
            break
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200, "page_token": token}
        elif params.get("page"):
            params["page"] = params["page"] + 1
        else:
            break
    return consos


def _egal(a, b) -> bool:
    """Comparaison tolérante : numérique si possible, sinon textuelle.

    Nécessaire car Zoho renvoie Dur_e_des_loyers en chaîne (« 60 ») et les
    nombres sans décimale (8, 150000) alors que les cibles sont des floats.
    """
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _detail_champ(rapport: dict, zoho: Zoho, field_id: str) -> dict:
    """Relit la structure complete d'un champ (reponse encapsulee sous fields/data)."""
    r = zoho.req("GET", f"/settings/fields/{field_id}", params={"module": "Deals"})
    if r.status_code != 200:
        rapport["avertissements"].append(
            f"GET settings/fields/{field_id} -> HTTP {r.status_code} : {r.text[:200]}")
        return {}
    j = r.json()
    for nest in ("fields", "data"):
        if isinstance(j, dict) and nest in j:
            inner = j[nest]
            if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                inner = inner[0]
            if isinstance(inner, dict):
                j = inner
            break
    return j if isinstance(j, dict) else {}


def _ajouter_valeurs(rapport: dict, zoho: Zoho, api_name: str, struct: dict,
                     ajouts: list, dry_run: bool) -> dict:
    """PATCH settings/fields/{id} : ajoute des options (actual + display francais).

    Contrat v8 (doc update-custom-fields) : corps {"fields":[{"pick_list_values":
    [{"actual_value": ..., "display_value": ...}]}]}, methode PATCH uniquement.
    """
    res = {"champ": api_name, "ajoutes": [], "deja_presents": [], "http": None,
           "reponse": None, "valeurs": None, "erreur": None}
    if not isinstance(struct, dict) or "id" not in struct:
        res["erreur"] = "structure introuvable (pas d'id de champ)"
        return res
    existants = {v.get("actual_value") for v in (struct.get("pick_list_values") or [])}
    for a in ajouts:
        (res["deja_presents"] if a in existants else res["ajoutes"]).append(a)
    res["valeurs"] = [f"{v.get('actual_value')}|{v.get('display_value')}"
                      for v in (struct.get("pick_list_values") or [])]
    if dry_run or not res["ajoutes"]:
        return res
    corps = {"fields": [{"pick_list_values": [
        {"actual_value": a, "display_value": a} for a in res["ajoutes"]]}]}
    r = zoho.req("PATCH", f"/settings/fields/{struct['id']}",
                 params={"module": "Deals"}, json=corps)
    res["http"] = r.status_code
    try:
        res["reponse"] = r.json()
    except Exception:
        res["reponse"] = r.text[:300]
    apres = _detail_champ(rapport, zoho, struct["id"])
    res["valeurs"] = [f"{v.get('actual_value')}|{v.get('display_value')}"
                      for v in (apres.get("pick_list_values") or [])]
    actuels = {v.get("actual_value") for v in (apres.get("pick_list_values") or [])}
    for a in res["ajoutes"]:
        if a not in actuels:
            res["erreur"] = f"{a} absente en relecture"
    return res


def _preparer_ajout(rapport: dict, zoho: Zoho, struct: dict, val_en: str,
                    dry_run: bool) -> dict:
    """Libère le libellé français : l'option anglaise (désormais unused dans
    tous les layouts) reprend son libellé anglais d'origine, ce qui permet
    ensuite d'ajouter l'option française sans « Duplicate option display_value ».
    """
    res = {"option": val_en, "http": None, "reponse": None, "erreur": None, "fait": False}
    if not isinstance(struct, dict) or "id" not in struct:
        res["erreur"] = "structure introuvable"
        return res
    opt = next((v for v in (struct.get("pick_list_values") or [])
                if str(v.get("actual_value") or "") == val_en and v.get("id")), None)
    if not opt:
        res["erreur"] = f"option {val_en} introuvable"
        return res
    if (opt.get("display_value") or "") == val_en:
        res["fait"] = True  # déjà renommée (libellé = valeur anglaise)
        return res
    if dry_run:
        return res
    corps = {"fields": [{"pick_list_values": [
        {"id": opt["id"], "actual_value": val_en, "display_value": val_en}]}]}
    r = zoho.req("PATCH", f"/settings/fields/{struct['id']}",
                 params={"module": "Deals"}, json=corps)
    res["http"] = r.status_code
    try:
        res["reponse"] = r.json()
    except Exception:
        res["reponse"] = r.text[:300]
    apres = _detail_champ(rapport, zoho, struct["id"])
    opt2 = next((v for v in (apres.get("pick_list_values") or [])
                 if v.get("id") == opt["id"]), None)
    res["fait"] = bool(opt2 and (opt2.get("display_value") or "") == val_en)
    if not res["fait"]:
        res["erreur"] = f"display non renommé en relecture : {opt2}"
    return res


def _ids_champs(zoho: Zoho) -> dict:
    """ids des champs Type et Lead_Source (decouverte dynamique)."""
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    ids = {}
    if r.status_code == 200:
        for f in r.json().get("fields", []):
            if f.get("api_name") in ("Type", "Lead_Source"):
                ids[f["api_name"]] = f.get("id")
    return ids


def _detail_layout(zoho: Zoho, lid: str) -> dict:
    r = zoho.req("GET", f"/settings/layouts/{lid}", params={"module": "Deals"})
    if r.status_code != 200:
        return {}
    j = r.json()
    for nest in ("layouts", "data"):
        if isinstance(j, dict) and nest in j:
            inner = j[nest]
            if isinstance(inner, list) and inner and isinstance(inner[0], dict):
                inner = inner[0]
            if isinstance(inner, dict):
                j = inner
            break
    return j if isinstance(j, dict) else {}


def _iterer_deals(zoho: Zoho):
    """Itérateur paginé sur tous les Deals (champs Type/Lead_Source/Tag)."""
    params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200, "page": 1}
    for _ in range(10):
        r = zoho.req("GET", "/Deals", params=params)
        if r.status_code == 204:
            return
        if r.status_code != 200:
            return
        body = r.json()
        for d in body.get("data", []):
            yield d
        info = body.get("info", {})
        if not info.get("more_records"):
            return
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": "Deal_Name,Type,Lead_Source,Tag", "per_page": 200,
                      "page_token": token}
        elif params.get("page"):
            params["page"] = params["page"] + 1
        else:
            return


def _migrer_valeurs_anglaises(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Migre TOUTES les affaires consommant encore « New Business »/« Partner »
    (hors périmètre Carbon Stop inclus) vers les valeurs françaises équivalentes,
    pour pouvoir retirer les valeurs anglaises des listes sans casser personne.
    """
    out = {"migrees": [], "erreurs": []}
    for d in _iterer_deals(zoho):
        payload = {}
        if d.get("Type") == TYPE_EN:
            payload["Type"] = TYPE_FR
        if d.get("Lead_Source") == SOURCE_EN:
            payload["Lead_Source"] = SOURCE_FR
        if not payload:
            continue
        if dry_run:
            out["migrees"].append({"deal": d.get("Deal_Name"), **payload})
            continue
        payload["id"] = d["id"]
        rr = zoho.req("PUT", "/Deals", json={"data": [payload]})
        ok = False
        if rr.status_code == 200:
            corps = rr.json().get("data", [{}])[0]
            ok = corps.get("code") == "SUCCESS"
            if not ok:
                out["erreurs"].append({"deal": d.get("Deal_Name"), "reponse": corps})
                continue
        else:
            out["erreurs"].append({"deal": d.get("Deal_Name"), "http": rr.status_code})
            continue
        fr = zoho.req("GET", f"/Deals/{d['id']}",
                      params={"fields": "Deal_Name,Type,Lead_Source"})
        fiche = (fr.json().get("data", [{}])[0] if fr.status_code == 200 else {})
        verif_ok = True
        if payload.get("Type") and fiche.get("Type") != TYPE_FR:
            verif_ok = False
        if payload.get("Lead_Source") and fiche.get("Lead_Source") != SOURCE_FR:
            verif_ok = False
        out["migrees"].append({"deal": d.get("Deal_Name"), **{
            k: v for k, v in payload.items() if k != "id"}, "verif": verif_ok})
        if not verif_ok:
            out["erreurs"].append({"deal": d.get("Deal_Name"),
                                   "relecture": {"Type": fiche.get("Type"),
                                                 "Lead_Source": fiche.get("Lead_Source")}})
    return out


def _supprimer_valeurs_layouts(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Retire « New Business » et « Partner » des listes : PATCH settings/layouts/{id}
    en ne persistant que les valeurs a garder (les autres passent en unused).
    Contrat v8 (doc update-custom-layout, sample « mark picklist options as unused »).
    """
    out = {"layouts": [], "erreur": None}
    a_exclure = {"Type": TYPE_EN, "Lead_Source": SOURCE_EN}
    ids_champs = _ids_champs(zoho)
    if set(ids_champs) != {"Type", "Lead_Source"}:
        out["erreur"] = f"champs introuvables : {ids_champs}"
        return out
    persistes = {}
    for api, fid in ids_champs.items():
        det = _detail_champ(rapport, zoho, fid)
        vals = det.get("pick_list_values") or []
        out[f"{api}_valeurs_field_level"] = [
            f"{v.get('actual_value')}|{v.get('display_value')}" for v in vals]
        persistes[api] = [
            {"id": v["id"], "display_value": v.get("display_value") or v.get("actual_value")}
            for v in vals
            if v.get("id") and str(v.get("actual_value") or "") != a_exclure[api]
        ]
    r = zoho.req("GET", "/settings/layouts", params={"module": "Deals"})
    if r.status_code != 200:
        out["erreur"] = f"GET layouts -> HTTP {r.status_code} : {r.text[:200]}"
        return out
    corps = r.json()
    layouts = corps.get("layouts", []) if isinstance(corps, dict) else []
    for lay in layouts:
        lid = lay.get("id")
        detail = _detail_layout(zoho, lid)
        sections = detail.get("sections") or lay.get("sections") or []
        entry = {"layout": detail.get("name") or lay.get("name"), "id": lid,
                 "sections": [], "http": None, "reponse": None, "verif": None}
        payload_sections = []
        for sec in sections:
            champs_sec = []
            for f in (sec.get("fields") or []):
                api = f.get("api_name")
                if api not in ids_champs and f.get("id") in ids_champs.values():
                    api = next(k for k, v in ids_champs.items() if v == f.get("id"))
                if api in ids_champs:
                    champs_sec.append({"id": f.get("id") or ids_champs[api],
                                       "pick_list_values": persistes[api]})
            if champs_sec:
                payload_sections.append({"id": sec.get("id"), "fields": champs_sec})
                entry["sections"].append(
                    {"id": sec.get("id"),
                     "champs": [c["id"] for c in champs_sec]})
        if not payload_sections:
            entry["note"] = "aucun champ Type/Lead_Source dans ce layout"
            out["layouts"].append(entry)
            continue
        if dry_run:
            out["layouts"].append(entry)
            continue
        pr = zoho.req("PATCH", f"/settings/layouts/{lid}", params={"module": "Deals"},
                      json={"layouts": [{"id": lid, "sections": payload_sections}]})
        entry["http"] = pr.status_code
        try:
            entry["reponse"] = pr.json()
        except Exception:
            entry["reponse"] = pr.text[:300]
        # verification en relecture : les valeurs anglaises ne doivent plus
        # apparaitre associees au layout pour ces champs
        apres = _detail_layout(zoho, lid)
        reste = []
        for sec in (apres.get("sections") or []):
            for f in (sec.get("fields") or []):
                if f.get("api_name") in a_exclure:
                    for v in (f.get("pick_list_values") or []):
                        if str(v.get("actual_value") or "") == a_exclure[f["api_name"]]:
                            reste.append({f["api_name"]: v})
        if reste:
            entry["verif"] = reste
        elif not any(sec.get("fields") for sec in (apres.get("sections") or [])):
            entry["verif"] = "non verifiable (layout sans champs en relecture)"
        else:
            entry["verif"] = "OK : valeurs anglaises absentes des listes"
        out["layouts"].append(entry)
    return out


def _iterer_deals_champs(zoho: Zoho, champs: str):
    """Itérateur paginé sur tous les Deals avec les champs demandés."""
    params = {"fields": champs, "per_page": 200, "page": 1}
    for _ in range(15):
        r = zoho.req("GET", "/Deals", params=params)
        if r.status_code == 204:
            return
        if r.status_code != 200:
            return
        body = r.json()
        for d in body.get("data", []):
            yield d
        info = body.get("info", {})
        if not info.get("more_records"):
            return
        token = info.get("next_page_token") or info.get("page_token")
        if token:
            params = {"fields": champs, "per_page": 200, "page_token": token}
        elif params.get("page"):
            params["page"] = params["page"] + 1
        else:
            return


def _ajouter_valeur_base_remu(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Assure la présence de la valeur « Gains » dans la picklist
    Base_de_r_mun_ration. Le champ est un champ personnalisé créé dans le
    layout Refinancement : le PATCH settings/fields répond SUCCESS mais
    n'attache PAS la valeur au layout (constaté le 07/12 : valeur invisible
    en relecture). Méthode fiable = PATCH settings/layouts/{id} en
    persistant les valeurs existantes + la nouvelle (recette layout v8)."""
    res = {"champ": "Base_de_r_mun_ration", "valeur": BASE_REMU,
           "deja_presente": False, "ajoutee": False, "http": None,
           "reponse": None, "erreur": None, "layouts": []}
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    if r.status_code != 200:
        res["erreur"] = f"GET settings/fields -> HTTP {r.status_code}"
        return res
    f = next((f for f in r.json().get("fields", [])
              if f.get("api_name") == "Base_de_r_mun_ration"), None)
    if not f:
        res["erreur"] = "champ Base_de_r_mun_ration introuvable"
        return res
    field_id = f.get("id")
    res["field_id"] = field_id
    # etat module-level (informatif : les valeurs visibles dependant du layout)
    det = _detail_champ(rapport, zoho, field_id)
    res["valeurs_module"] = sorted(
        str(v.get("actual_value")) for v in (det.get("pick_list_values") or []))
    # parcours des layouts : ou le champ vit-il, quelles valeurs y sont visibles
    rl = zoho.req("GET", "/settings/layouts", params={"module": "Deals"})
    if rl.status_code != 200:
        res["erreur"] = f"GET layouts -> HTTP {rl.status_code}"
        return res
    for lay in rl.json().get("layouts", []):
        lid = lay.get("id")
        detail = _detail_layout(zoho, lid)
        for sec in (detail.get("sections") or []):
            fl = next((x for x in (sec.get("fields") or [])
                       if x.get("api_name") == "Base_de_r_mun_ration"
                       or x.get("id") == field_id), None)
            if fl is None:
                continue
            res["champ_dans_layout"] = True
            vals = [v for v in (fl.get("pick_list_values") or []) if v.get("id")]
            entry = {"layout": detail.get("name") or lay.get("name"),
                     "layout_id": lid, "section_id": sec.get("id"),
                     "field_id": fl.get("id") or field_id,
                     "valeurs_avant": sorted(str(v.get("actual_value")) for v in vals)}
            res["layouts"].append(entry)
            if BASE_REMU in {str(v.get("actual_value")) for v in vals}:
                entry["deja_presente"] = True
                res["deja_presente"] = True
                break
            if dry_run:
                entry["ajout_prevu"] = True
                break
            # persiste les existantes + la nouvelle (sinon elles passent unused)
            persistes = [{"id": v["id"],
                          "display_value": v.get("display_value") or v.get("actual_value")}
                         for v in vals]
            persistes.append({"actual_value": BASE_REMU, "display_value": BASE_REMU})
            corps = {"layouts": [{"id": lid, "sections": [{
                "id": sec.get("id"),
                "fields": [{"id": fl.get("id") or field_id,
                            "pick_list_values": persistes}]}]}]}
            pr = zoho.req("PATCH", f"/settings/layouts/{lid}",
                          params={"module": "Deals"}, json=corps)
            entry["http"] = pr.status_code
            try:
                entry["reponse"] = pr.json()
            except Exception:
                entry["reponse"] = pr.text[:300]
            apres = _detail_layout(zoho, lid)
            ok = False
            for sec2 in (apres.get("sections") or []):
                for fl2 in (sec2.get("fields") or []):
                    if fl2.get("api_name") == "Base_de_r_mun_ration" or fl2.get("id") == field_id:
                        actuels = {str(v.get("actual_value")) for v in (fl2.get("pick_list_values") or [])}
                        entry["valeurs_apres"] = sorted(actuels)
                        ok = BASE_REMU in actuels
            entry["ajoutee"] = ok
            if ok:
                res["ajoutee"] = True
            else:
                res["erreur"] = f"{BASE_REMU} absente du layout en relecture"
            break
    if not res["layouts"]:
        res["erreur"] = (res["erreur"] or "") + " champ absent de tous les layouts"
    return res


def _assurer_valeur_picklist(rapport: dict, zoho: Zoho, api_name: str,
                             valeur: str, dry_run: bool) -> dict:
    """Assure la presence d'une valeur dans la picklist d'un champ
    personnalisé du layout Refinancement. Piège du 07/12 : le PATCH
    settings/fields répond SUCCESS mais n'attache PAS la valeur au layout.
    Méthode fiable = PATCH settings/layouts/{id} en persistant les valeurs
    existantes + la nouvelle (recette layout v8)."""
    res = {"champ": api_name, "valeur": valeur, "deja_presente": False,
           "ajoutee": False, "http": None, "reponse": None, "erreur": None,
           "layouts": []}
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    if r.status_code != 200:
        res["erreur"] = f"GET settings/fields -> HTTP {r.status_code}"
        return res
    f = next((f for f in r.json().get("fields", [])
              if f.get("api_name") == api_name), None)
    if not f:
        res["erreur"] = f"champ {api_name} introuvable"
        return res
    field_id = f.get("id")
    res["field_id"] = field_id
    rl = zoho.req("GET", "/settings/layouts", params={"module": "Deals"})
    if rl.status_code != 200:
        res["erreur"] = f"GET layouts -> HTTP {rl.status_code}"
        return res
    for lay in rl.json().get("layouts", []):
        lid = lay.get("id")
        detail = _detail_layout(zoho, lid)
        for sec in (detail.get("sections") or []):
            fl = next((x for x in (sec.get("fields") or [])
                       if x.get("api_name") == api_name
                       or x.get("id") == field_id), None)
            if fl is None:
                continue
            vals = [v for v in (fl.get("pick_list_values") or []) if v.get("id")]
            entry = {"layout": detail.get("name") or lay.get("name"),
                     "layout_id": lid, "section_id": sec.get("id"),
                     "field_id": fl.get("id") or field_id,
                     "valeurs_avant": sorted(str(v.get("actual_value")) for v in vals)}
            res["layouts"].append(entry)
            if valeur in {str(v.get("actual_value")) for v in vals}:
                entry["deja_presente"] = True
                res["deja_presente"] = True
                break
            if dry_run:
                entry["ajout_prevu"] = True
                break
            persistes = [{"id": v["id"],
                          "display_value": v.get("display_value") or v.get("actual_value")}
                         for v in vals]
            persistes.append({"actual_value": valeur, "display_value": valeur})
            corps = {"layouts": [{"id": lid, "sections": [{
                "id": sec.get("id"),
                "fields": [{"id": fl.get("id") or field_id,
                            "pick_list_values": persistes}]}]}]}
            pr = zoho.req("PATCH", f"/settings/layouts/{lid}",
                          params={"module": "Deals"}, json=corps)
            entry["http"] = pr.status_code
            try:
                entry["reponse"] = pr.json()
            except Exception:
                entry["reponse"] = pr.text[:300]
            apres = _detail_layout(zoho, lid)
            ok = False
            for sec2 in (apres.get("sections") or []):
                for fl2 in (sec2.get("fields") or []):
                    if fl2.get("api_name") == api_name or fl2.get("id") == field_id:
                        actuels = {str(v.get("actual_value"))
                                   for v in (fl2.get("pick_list_values") or [])}
                        entry["valeurs_apres"] = sorted(actuels)
                        ok = valeur in actuels
            entry["ajoutee"] = ok
            if ok:
                res["ajoutee"] = True
            else:
                res["erreur"] = f"{valeur} absente du layout en relecture"
            break
    if not res["layouts"]:
        res["erreur"] = (res["erreur"] or "") + " champ absent de tous les layouts"
    return res


def _api_names_existants(zoho: Zoho) -> set:
    """Ensemble des api_names des champs du module Deals."""
    r = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    if r.status_code != 200:
        return set()
    return {f.get("api_name") for f in r.json().get("fields", [])}


def _assurer_champs(rapport: dict, zoho: Zoho, specs: list, dry_run: bool) -> dict:
    """Creation idempotente de champs custom Deals (POST settings/fields,
    recette du 19/11 : corps {"fields": [ {...} ]}). La presence est
    TOUJOURS verifiee en relecture (Zoho repond SUCCESS meme en cas d'echec
    silencieux)."""
    out = {"crees": [], "existants": [], "erreurs": []}
    existants = _api_names_existants(zoho)
    for spec in specs:
        api = spec["api_name"]
        if api in existants:
            out["existants"].append(api)
            continue
        if dry_run:
            out["crees"].append({"prevu": api, "spec": spec})
            continue
        pr = zoho.req("POST", "/settings/fields", params={"module": "Deals"},
                      json={"fields": [dict(spec)]})
        try:
            corps = pr.json()
        except Exception:
            corps = pr.text[:300]
        if api in _api_names_existants(zoho):
            out["crees"].append(api)
        else:
            out["erreurs"].append({"champ": api, "http": pr.status_code,
                                   "reponse": corps})
            rapport["avertissements"].append(
                f"creation champ {api} non confirmee : HTTP {pr.status_code}")
    return out


def _chiffrage_officiel(rapport: dict, zoho: Zoho, dry_run: bool,
                        taux_refi: float, vr_fix: float,
                        pct_convention: float, pct_frais: float,
                        pct_frais_refact: float,
                        part_capital_pct: float) -> dict:
    """Passe chiffrage officiel credit-bail (decisions D1-D7, D6 v2) sur les
    affaires balisées : loyer = annuité sur (montant - VR actualisée),
    VR = % VR fixé du montant, loyers de référence organisme au taux de
    refinancement, marge d'intérêts, commission = pct x marge, frais de
    dossier ORGANISME refacturés au client MAJORES (D6 v2 : seule la
    majoration est un revenu holding), capital engagé holding + TRI sur
    capital engagé (D7), TRI annuel, revenu financier année 1, montant
    total à payer = loyers + VR + frais refacturés ; remplace les anciennes
    notes, vérifie TOUT en relecture."""
    out = {"affaires": [], "nb": 0, "nb_chiffrees": 0, "nb_deja_conformes": 0,
           "parametres": {"taux_refinancement": taux_refi,
                          "vr_fix_pct": vr_fix,
                          "pct_convention": pct_convention,
                          "pct_frais_organisme": pct_frais,
                          "pct_frais_refactures": pct_frais_refact,
                          "part_capital_engage_pct": part_capital_pct},
           "picklist_marge": _assurer_valeur_picklist(
               rapport, zoho, "Base_de_r_mun_ration", BASE_REMU_OFFICIELLE, dry_run),
           "champs_crees": _assurer_champs(rapport, zoho, CHAMPS_A_CREER, dry_run),
           "champ_marge_de_taux": None}
    # champs reels du module : n'itere/verifie que sur les champs existants
    disponibles = _api_names_existants(zoho)
    champs_iter = ",".join(c for c in CHAMPS_OFFICIEL.split(",") if c in disponibles)
    # lecture informative du champ formula Marge_de_taux (formule d'Olivier)
    rf = zoho.req("GET", "/settings/fields", params={"module": "Deals"})
    if rf.status_code == 200:
        fm = next((f for f in rf.json().get("fields", [])
                   if f.get("api_name") == "Marge_de_taux"), None)
        if fm:
            out["champ_marge_de_taux"] = _resume_struct(
                _detail_champ(rapport, zoho, fm.get("id")))
    for d in _iterer_deals_champs(zoho, champs_iter):
        if not _a_la_balise(d):
            continue
        out["nb"] += 1
        nom = d.get("Deal_Name")
        a = {"deal": nom, "id": d.get("id"), "action": "", "verification": None}
        out["affaires"].append(a)
        if d.get("Pipeline") != PIPELINE:
            a["action"] = f"pipeline inattendu : {d.get('Pipeline')}"
            rapport["avertissements"].append(f"{nom} : pipeline {d.get('Pipeline')}")
            continue
        montant_brut = d.get("Montant_financer")
        duree_brut = d.get("Dur_e_des_loyers")
        taux_brut = d.get("Taux_nominal_accord")
        if montant_brut is None or duree_brut is None or taux_brut is None:
            a["action"] = "chiffrage de base absent (montant/durée/taux)"
            rapport["avertissements"].append(f"{nom} : chiffrage de base absent")
            continue
        montant = float(montant_brut)
        duree = int(float(duree_brut))
        taux_client = float(taux_brut)
        c = _calculs_officiels(montant, duree, taux_client,
                               taux_refi, vr_fix, pct_convention,
                               pct_frais, pct_frais_refact, part_capital_pct)
        cible = {
            "Taux_de_refinancement": taux_refi,
            "VR_fix": vr_fix,
            "Loyer_mensuel_propos": c["loyer_client"],
            "Loyers_mensuels_de_r_f_rence": c["loyer_org"],
            "Valeur_r_siduelle": c["vr"],
            "Montant_Total_payer": c["montant_total_payer"],
            "Marge_d_int_r_ts": c["marge_interets_pct"],
            "TRI_annuel": c["tri_annuel_pct"],
            "Revenu_financier_ann_e_1": c["revenu_financier_an1"],
            "Base_de_r_mun_ration": BASE_REMU_OFFICIELLE,
            "convention_holding": pct_convention,
            "Amount": c["commission"],
            "Frais_de_dossier": c["frais_dossier"],
            "Frais_refactur_s_client": c["frais_refactures"],
            "Capital_engag_holding": c["capital_engage"],
            "TRI_capital_engag": c["tri_capital_engage"],
        }
        # ne porter que les champs reels du module (PUT SUCCESS silencieux sinon)
        cible = {k: v for k, v in cible.items() if k in disponibles}
        a.update({"montant_financer": montant, "duree": duree,
                  "taux_client": taux_client,
                  **{k: v for k, v in c.items()}})
        divergents = {k: v for k, v in cible.items() if not _egal(d.get(k), v)}
        desc = str(d.get("Description") or "")
        note_presente = MARQUEUR_NOTE_OFFICIELLE_V3 in desc
        if not divergents and note_presente:
            a["action"] = "deja conforme"
            out["nb_deja_conformes"] += 1
            if dry_run:
                continue
        else:
            a["action"] = "mise a jour prevue : " + ",".join(
                list(divergents) + ([] if note_presente else ["Description(note)"]))
            if dry_run:
                continue
        payload = {"id": d["id"]}
        payload.update(cible)
        if not note_presente:
            desc_nettoyee = (desc
                             .replace(NOTE_CHIFFRAGE, "")
                             .replace(NOTE_CONVENTION_ANCIENNE, "")
                             .replace(NOTE_CONVENTION, "")
                             .replace(NOTE_OFFICIELLE, "")
                             .replace(NOTE_OFFICIELLE_V2, "")).strip()
            payload["Description"] = (
                desc_nettoyee + ("\n\n" if desc_nettoyee else "")
                + NOTE_OFFICIELLE_V3).strip()
        r = zoho.req("PUT", "/Deals", json={"data": [payload]})
        if r.status_code == 200:
            corps = r.json().get("data", [{}])[0]
            if corps.get("code") == "SUCCESS":
                a["action"] = "chiffrage officiel pose"
                out["nb_chiffrees"] += 1
            else:
                a["action"] = f"refuse : {corps}"
                rapport["avertissements"].append(f"{nom} : refus PUT {corps}")
                continue
        else:
            a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
            rapport["avertissements"].append(f"{nom} : HTTP {r.status_code}")
            continue
        fr = zoho.req("GET", f"/Deals/{d['id']}", params={"fields": champs_iter})
        if fr.status_code != 200:
            a["action"] += f" ; relecture HTTP {fr.status_code}"
            rapport["avertissements"].append(f"{nom} : relecture HTTP {fr.status_code}")
            continue
        fiche = fr.json().get("data", [{}])[0]
        ecarts = [k for k, v in cible.items() if not _egal(fiche.get(k), v)]
        if MARQUEUR_NOTE_OFFICIELLE_V3 not in str(fiche.get("Description") or ""):
            ecarts.append("note chiffrage officiel")
        if fiche.get("Pipeline") != PIPELINE:
            ecarts.append("pipeline")
        if not _a_la_balise(fiche):
            ecarts.append("balise")
        a["verification"] = {
            "etape": fiche.get("Stage"),
            "taux_refinancement": fiche.get("Taux_de_refinancement"),
            "vr_fix": fiche.get("VR_fix"),
            "loyer_client": fiche.get("Loyer_mensuel_propos"),
            "loyer_reference": fiche.get("Loyers_mensuels_de_r_f_rence"),
            "valeur_residuelle": fiche.get("Valeur_r_siduelle"),
            "montant_total_a_payer": fiche.get("Montant_Total_payer"),
            "marge_interets_pct": fiche.get("Marge_d_int_r_ts"),
            "tri_annuel": fiche.get("TRI_annuel"),
            "revenu_financier_an1": fiche.get("Revenu_financier_ann_e_1"),
            "base": fiche.get("Base_de_r_mun_ration"),
            "pct_convention": fiche.get("convention_holding"),
            "amount_commission": fiche.get("Amount"),
            "frais_dossier": fiche.get("Frais_de_dossier"),
            "frais_refactures_client": fiche.get("Frais_refactur_s_client"),
            "capital_engage_holding": fiche.get("Capital_engag_holding"),
            "tri_capital_engage": fiche.get("TRI_capital_engag"),
            "marge_interets_attendue": c["marge_interets"],
            "ecarts": ecarts,
        }
        if ecarts:
            rapport["avertissements"].append(f"{nom} non conforme : {ecarts}")
    return out


def _empreinte_entrees(entrees: dict) -> str:
    """Empreinte SHA1 (10 hexa) des entrées effectives : la note de chaque
    affaire la conserve, la passe suivante la recalcule ; une empreinte
    différente signale que les entrées ont changé depuis le dernier
    recalcul (piste d'audit : chaque valeur affichée est recalculable
    depuis ses entrées et son horodatage)."""
    cle = json.dumps({"moteur": MOTEUR_VERSION, "entrees": entrees},
                     sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(cle.encode("utf-8")).hexdigest()[:10]


def _retirer_note_auto(desc: str) -> str:
    """Retire une éventuelle note automatique antérieure, v4 ou v5 (2
    lignes : libellé + ligne empreinte) : les entrées ont changé, la
    nouvelle empreinte remplace l'ancienne. Le préfixe commun sans
    numéro de version retire toutes les générations de la note."""
    prefixe = "Recalcul automatique (moteur chiffrage v"
    while True:
        i = desc.find(prefixe)
        if i == -1:
            return desc.strip()
        j = desc.find("recalcul automatique du ", i)
        if j == -1:
            return desc.strip()
        j = desc.find(".", j)
        if j == -1:
            return desc.strip()
        desc = (desc[:i] + desc[j + 1:]).strip()


def _chiffrage_auto_participatif(rapport: dict, zoho: Zoho, d: dict, a: dict,
                                 out: dict, dry_run: bool,
                                 taux_refi_def: float, pct_conv_def: float,
                                 frais_org_def: float, frais_refact_def: float,
                                 part_cap_def: float, aujourdhui: str,
                                 disponibles: set, champs_iter: str) -> None:
    """Passe de recalcul auto d'une affaire PRÊT PARTICIPATIF (R3, 16/12) :
    mêmes règles d'or que le crédit-bail (entrées déjà stockées jamais
    réécrites, % dérivés à 2 décimales, note v6 + empreinte des entrées,
    vérification en relecture), formules spécifiques : mensualités
    constantes après un éventuel différé, pas de valeur résiduelle, marge
    = écart des flux client / organisme."""
    nom = d.get("Deal_Name")
    montant_brut = d.get("Montant_du_PP")
    duree_brut = d.get("Dur_e_du_PP")
    taux_brut = d.get("Taux_nominal_du_PP")
    manquants = [lib for lib, v in (
        ("montant du prêt", montant_brut),
        ("durée du prêt", duree_brut),
        ("taux nominal du prêt", taux_brut)) if v is None]
    if manquants:
        a["action"] = "en attente d'entrées : " + ", ".join(manquants)
        out["nb_en_attente"] += 1
        return
    montant = float(montant_brut)
    duree = int(float(duree_brut))
    taux_client = float(taux_brut)
    brut = d.get("Diff_r_du_PP")
    differe = int(float(brut)) if brut is not None else 0
    if differe < 0 or differe >= duree:
        a["action"] = (f"différé invalide : {differe} mois sur une durée "
                       f"de {duree} mois")
        rapport["avertissements"].append(f"{nom} : différé invalide")
        return
    defauts = []
    brut = d.get("Taux_de_refinancement")
    if brut is None:
        taux_refi = taux_refi_def
        defauts.append("taux de refinancement")
    else:
        taux_refi = float(brut)
    brut = d.get("convention_holding")
    if brut is None:
        pct_conv = pct_conv_def
        defauts.append("convention holding")
    else:
        pct_conv = float(brut)
    # % dérivés des montants arrondis à 2 décimales + entrées stockées
    # jamais réécrites (leçons d'idempotence du 16/12)
    entrees_stockees = {k for k in ("Frais_de_dossier",
                                    "Frais_refactur_s_client",
                                    "Capital_engag_holding")
                        if d.get(k) is not None}
    brut = d.get("Frais_de_dossier")
    if brut is None:
        pct_frais = frais_org_def
        defauts.append("frais de dossier organisme")
    else:
        pct_frais = round(float(brut) / montant * 100.0, 2)
    brut = d.get("Frais_refactur_s_client")
    if brut is None:
        pct_frais_refact = frais_refact_def
        defauts.append("frais refacturés client")
    else:
        pct_frais_refact = round(float(brut) / montant * 100.0, 2)
    brut = d.get("Capital_engag_holding")
    if brut is None:
        part_cap = part_cap_def
        defauts.append("capital engagé holding")
    else:
        part_cap = round(float(brut) / montant * 100.0, 2)
    if defauts:
        out["valeurs_defaut_utilisees"][nom] = defauts
    c = _calculs_participatif(montant, duree, differe, taux_client, taux_refi,
                              pct_conv, pct_frais, pct_frais_refact, part_cap)
    cible = {
        "Taux_de_refinancement": taux_refi,
        "Mensualit_constante_du_PP": c["mensualite_client"],
        "Loyers_mensuels_de_r_f_rence": c["mensualite_org"],
        "Int_r_ts_Totaux_du_PP": c["interets_totaux"],
        "Montant_Total_payer": c["montant_total_payer"],
        "Marge_d_int_r_ts": c["marge_interets_pct"],
        "TRI_annuel": c["tri_annuel_pct"],
        "Revenu_financier_ann_e_1": c["revenu_financier_an1"],
        "Base_de_r_mun_ration": BASE_REMU_OFFICIELLE,
        "convention_holding": pct_conv,
        "Amount": c["commission"],
        "Frais_de_dossier": c["frais_dossier"],
        "Frais_refactur_s_client": c["frais_refactures"],
        "Capital_engag_holding": c["capital_engage"],
        "TRI_capital_engag": c["tri_capital_engag"],
    }
    cible = {k: v for k, v in cible.items() if k in disponibles}
    cible = {k: v for k, v in cible.items()
             if k not in entrees_stockees}
    entrees = {"montant": montant, "duree": duree, "differe": differe,
               "taux_client": taux_client, "taux_refi": taux_refi,
               "pct_frais": pct_frais,
               "pct_frais_refact": pct_frais_refact,
               "part_capital_pct": part_cap, "pct_convention": pct_conv}
    empreinte = _empreinte_entrees(entrees)
    a["empreinte"] = empreinte
    a["entrees_effectives"] = entrees
    if defauts:
        a["defauts_utilises"] = defauts
    desc = str(d.get("Description") or "")
    note_prete = (MARQUEUR_NOTE_OFFICIELLE_V6 in desc
                  and f"empreinte={empreinte}" in desc)
    divergents = {k: v for k, v in cible.items()
                  if not _egal(d.get(k), v)}
    if not divergents and note_prete:
        a["action"] = "déjà conforme (aucune entrée n'a changé)"
        out["nb_inchangees"] += 1
        return
    a["action"] = "recalcul prévu : " + ",".join(
        list(divergents)
        + ([] if note_prete else ["Description(note v6 + empreinte)"]))
    if dry_run:
        return
    payload = {"id": d["id"]}
    payload.update(cible)
    desc_nettoyee = (desc
                     .replace(NOTE_CHIFFRAGE, "")
                     .replace(NOTE_CONVENTION_ANCIENNE, "")
                     .replace(NOTE_CONVENTION, "")
                     .replace(NOTE_OFFICIELLE, "")
                     .replace(NOTE_OFFICIELLE_V2, "")
                     .replace(NOTE_OFFICIELLE_V3, "")).strip()
    desc_nettoyee = _retirer_note_auto(desc_nettoyee)
    note = (NOTE_OFFICIELLE_V6_PARTICIPATIF
            + f"\nEmpreinte des entrées (moteur {MOTEUR_VERSION}) : "
            f"empreinte={empreinte} ; recalcul automatique du {aujourdhui}.")
    payload["Description"] = (desc_nettoyee
                              + ("\n\n" if desc_nettoyee else "")
                              + note).strip()
    r = zoho.req("PUT", "/Deals", json={"data": [payload]})
    if r.status_code == 200:
        corps = r.json().get("data", [{}])[0]
        if corps.get("code") == "SUCCESS":
            a["action"] = "recalcul posé"
            out["nb_recalculees"] += 1
        else:
            a["action"] = f"refusé : {corps}"
            rapport["avertissements"].append(
                f"{nom} : refus PUT {corps}")
            return
    else:
        a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
        rapport["avertissements"].append(f"{nom} : HTTP {r.status_code}")
        return
    fr = zoho.req("GET", f"/Deals/{d['id']}",
                  params={"fields": champs_iter})
    if fr.status_code != 200:
        a["action"] += f" ; relecture HTTP {fr.status_code}"
        rapport["avertissements"].append(
            f"{nom} : relecture HTTP {fr.status_code}")
        return
    fiche = fr.json().get("data", [{}])[0]
    ecarts = [k for k, v in cible.items()
              if not _egal(fiche.get(k), v)]
    desc_apres = str(fiche.get("Description") or "")
    if (MARQUEUR_NOTE_OFFICIELLE_V6 not in desc_apres
            or f"empreinte={empreinte}" not in desc_apres):
        ecarts.append("note v6/empreinte")
    if fiche.get("Pipeline") != PIPELINE:
        ecarts.append("pipeline")
    if not _a_la_balise(fiche):
        ecarts.append("balise")
    a["verification"] = {
        "etape": fiche.get("Stage"),
        "mensualite_constante": fiche.get("Mensualit_constante_du_PP"),
        "mensualite_organisme": fiche.get("Loyers_mensuels_de_r_f_rence"),
        "interets_totaux": fiche.get("Int_r_ts_Totaux_du_PP"),
        "montant_total_a_payer": fiche.get("Montant_Total_payer"),
        "marge_interets_pct": fiche.get("Marge_d_int_r_ts"),
        "amount_commission": fiche.get("Amount"),
        "tri_capital_engag": fiche.get("TRI_capital_engag"),
        "ecarts": ecarts,
    }
    if ecarts:
        rapport["avertissements"].append(
            f"{nom} non conforme : {ecarts}")


def _chiffrage_auto_capital(rapport: dict, zoho: Zoho, d: dict, a: dict,
                            out: dict, dry_run: bool, pct_entree_def: float,
                            aujourdhui: str, disponibles: set,
                            champs_iter: str) -> None:
    """Passe de recalcul auto d'une affaire PRISE DE CAPITAL (R4, v5,
    16/12 au soir) : champs « ... de PdC » créés par Olivier en interface.
    Mêmes règles d'or (entrées jamais réécrites, note v6 + empreinte,
    vérification en relecture). COMMISSION D'ENTRÉE (décision d'Olivier
    du 16/12 au soir) : Amount = convention_holding % du montant levé
    (repli 1,5 %), base « Montant financé », encaissée à l'intégration
    du capital ; TRI sur capital engagé = rendement immédiat non
    annualisé (commission / capital engagé)."""
    nom = d.get("Deal_Name")
    montant_brut = d.get("Montant_lev_de_PdC")
    duree_brut = d.get("Dur_e_avant_sortie_de_PdC")
    tri_brut = d.get("TRI_vis_de_PdC")
    manquants = [lib for lib, v in (
        ("montant levé de PdC", montant_brut),
        ("durée avant sortie de PdC", duree_brut),
        ("TRI visé de PdC", tri_brut)) if v is None]
    if manquants:
        a["action"] = "en attente d'entrées : " + ", ".join(manquants)
        out["nb_en_attente"] += 1
        return
    montant = float(montant_brut)
    duree_ans = int(float(duree_brut))
    tri_vise = float(tri_brut)
    if duree_ans <= 0 or tri_vise <= -100.0:
        a["action"] = (f"entrées invalides : durée {duree_ans} ans, "
                       f"TRI visé {tri_vise} %")
        rapport["avertissements"].append(f"{nom} : entrées capital invalides")
        return
    defauts = []
    brut = d.get("convention_holding")
    if brut is None:
        pct_conv = pct_entree_def
        defauts.append("convention holding (% commission d'entrée)")
    else:
        pct_conv = float(brut)
    # capital engagé holding : entrée stockée jamais réécrite ; si absente,
    # matérialisée UNE fois à la valeur du montant levé (l'investissement)
    capital_stocke = d.get("Capital_engag_holding")
    if capital_stocke is None:
        capital_engage = montant
        defauts.append("capital engagé holding (matérialisé = montant levé)")
    else:
        capital_engage = float(capital_stocke)
    if defauts:
        out["valeurs_defaut_utilisees"][nom] = defauts
    c = _calculs_capital(montant, duree_ans, tri_vise, pct_conv)
    # commission d'entrée encaissée à l'intégration : rendement immédiat
    # NON annualisé (décision d'Olivier du 16/12 au soir)
    tri_ce = (round(c["commission"] / capital_engage * 100.0, 2)
              if capital_engage > 0 else None)
    cible = {
        "Valeur_de_sortie_cible_de_PdC": c["sortie_cible"],
        "Plus_value_attendu_de_PdC": c["plus_value"],
        "Base_de_r_mun_ration": BASE_REMU_CAPITAL,
        "convention_holding": pct_conv,
        "Amount": c["commission"],
        "TRI_capital_engag": tri_ce,
        "TRI_annuel": c["tri_implicite_pct"],
    }
    cible = {k: v for k, v in cible.items() if k in disponibles}
    if capital_stocke is None:
        cible["Capital_engag_holding"] = capital_engage
    entrees = {"montant_leve": montant, "duree_sortie_ans": duree_ans,
               "tri_vise": tri_vise, "pct_entree": pct_conv,
               "capital_engage": capital_engage}
    empreinte = _empreinte_entrees(entrees)
    a["empreinte"] = empreinte
    a["entrees_effectives"] = entrees
    if defauts:
        a["defauts_utilises"] = defauts
    desc = str(d.get("Description") or "")
    note_prete = (MARQUEUR_NOTE_OFFICIELLE_V6 in desc
                  and f"empreinte={empreinte}" in desc)
    divergents = {k: v for k, v in cible.items()
                  if not _egal(d.get(k), v)}
    if not divergents and note_prete:
        a["action"] = "déjà conforme (aucune entrée n'a changé)"
        out["nb_inchangees"] += 1
        return
    a["action"] = "recalcul prévu : " + ",".join(
        list(divergents)
        + ([] if note_prete else ["Description(note v6 + empreinte)"]))
    if dry_run:
        return
    payload = {"id": d["id"]}
    payload.update(cible)
    desc_nettoyee = (desc
                     .replace(NOTE_CHIFFRAGE, "")
                     .replace(NOTE_CONVENTION_ANCIENNE, "")
                     .replace(NOTE_CONVENTION, "")
                     .replace(NOTE_OFFICIELLE, "")
                     .replace(NOTE_OFFICIELLE_V2, "")
                     .replace(NOTE_OFFICIELLE_V3, "")).strip()
    desc_nettoyee = _retirer_note_auto(desc_nettoyee)
    note = (NOTE_OFFICIELLE_V6_CAPITAL
            + f"\nEmpreinte des entrées (moteur {MOTEUR_VERSION}) : "
            f"empreinte={empreinte} ; recalcul automatique du {aujourdhui}.")
    payload["Description"] = (desc_nettoyee
                              + ("\n\n" if desc_nettoyee else "")
                              + note).strip()
    r = zoho.req("PUT", "/Deals", json={"data": [payload]})
    if r.status_code == 200:
        corps = r.json().get("data", [{}])[0]
        if corps.get("code") == "SUCCESS":
            a["action"] = "recalcul posé"
            out["nb_recalculees"] += 1
        else:
            a["action"] = f"refusé : {corps}"
            rapport["avertissements"].append(
                f"{nom} : refus PUT {corps}")
            return
    else:
        a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
        rapport["avertissements"].append(f"{nom} : HTTP {r.status_code}")
        return
    fr = zoho.req("GET", f"/Deals/{d['id']}",
                  params={"fields": champs_iter})
    if fr.status_code != 200:
        a["action"] += f" ; relecture HTTP {fr.status_code}"
        rapport["avertissements"].append(
            f"{nom} : relecture HTTP {fr.status_code}")
        return
    fiche = fr.json().get("data", [{}])[0]
    ecarts = [k for k, v in cible.items()
              if not _egal(fiche.get(k), v)]
    desc_apres = str(fiche.get("Description") or "")
    if (MARQUEUR_NOTE_OFFICIELLE_V6 not in desc_apres
            or f"empreinte={empreinte}" not in desc_apres):
        ecarts.append("note v6/empreinte")
    if fiche.get("Pipeline") != PIPELINE:
        ecarts.append("pipeline")
    if not _a_la_balise(fiche):
        ecarts.append("balise")
    a["verification"] = {
        "etape": fiche.get("Stage"),
        "valeur_sortie_cible": fiche.get("Valeur_de_sortie_cible_de_PdC"),
        "plus_value_attendue": fiche.get("Plus_value_attendu_de_PdC"),
        "base": fiche.get("Base_de_r_mun_ration"),
        "amount_commission": fiche.get("Amount"),
        "tri_capital_engag": fiche.get("TRI_capital_engag"),
        "ecarts": ecarts,
    }
    if ecarts:
        rapport["avertissements"].append(
            f"{nom} non conforme : {ecarts}")


# --- R5 : échéanciers d'amortissement en pièces jointes (16/12/2026) ---

def _fmt_eur(v) -> str:
    """Montant au format français : 1 234 567,89 (sans symbole)."""
    if v is None:
        return "—"
    s = f"{float(v):,.2f}".replace(",", " ").replace(".", ",")
    return s


def _fmt_pct(v) -> str:
    if v is None:
        return "—"
    return f"{float(v):.2f}".replace(".", ",") + " %"


def _tableau_amortissement(base: float, loyer: float, taux_pct: float,
                           mois: int) -> list:
    """Échéancier d'amortissement complet d'un crédit-bail (modèle
    officiel D2, cohérent avec _interets_annee_1) : une ligne par
    échéance (intérêts, amortissement, encours restant) sur la base
    amortissable (montant − VR actualisée). La VR se paie en sus au
    terme et figure en ligne finale séparée du document."""
    tm = taux_pct / 100.0 / 12.0
    encours = float(base)
    lignes = []
    for n in range(1, mois + 1):
        interet = encours * tm
        amort = loyer - interet
        encours = max(0.0, encours - amort)
        lignes.append({"n": n, "loyer": loyer,
                       "interets": round(interet, 2),
                       "amortissement": round(amort, 2),
                       "reste_du": round(encours, 2)})
    return lignes


def _libelles_echeances(depart: str, mois: int) -> list:
    """Libellé de chaque échéance : dates AAAA-MM-JJ décalées d'un mois
    depuis la date de départ (blocage des fonds ou accord), jour calé
    sur le jour de départ ; sans date de départ, mois relatifs M+1."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(depart or ""))
    if not m:
        return [f"M+{n}" for n in range(1, mois + 1)]
    an, mo, jo = int(m.group(1)), int(m.group(2)), int(m.group(3))
    libelles = []
    for n in range(1, mois + 1):
        t = (an * 12 + mo - 1) + n
        an2, mo2 = divmod(t, 12)
        mo2 += 1
        jours = [31, 29 if an2 % 4 == 0 and (an2 % 100 != 0
                 or an2 % 400 == 0) else 28, 31, 30, 31, 30,
                31, 31, 30, 31, 30, 31][mo2 - 1]
        libelles.append(f"{an2:04d}-{mo2:02d}-{min(jo, jours):02d}")
    return libelles


def _code_affaire(nom: str) -> str:
    """Code court d'une affaire (ex. MUT-001) extrait de son nom ; repli :
    slug du nom."""
    m = re.search(r"\b([A-Z]{2,4}-\d{2,4})\b", str(nom or ""))
    if m:
        return m.group(1)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(nom or "affaire")).strip("-")
    return slug[:24] or "affaire"


def _lister_pieces(zoho: Zoho, deal_id: str):
    """Noms des pièces jointes d'une affaire, ou None si la lecture
    échoue (on ne doit JAMAIS deviner : sans liste fiable, aucune pièce
    n'est posée, pour éviter tout doublon)."""
    for champs in ("File_Name,Id,Size", "File_Name"):
        r = zoho.req("GET", f"/Deals/{deal_id}/Attachments",
                     params={"fields": champs})
        if r.status_code == 204:
            return []
        if r.status_code != 200:
            continue
        return [str(p.get("File_Name") or "") for p in r.json().get("data", [])]
    return None


def _html_echeancier(nom_affaire: str, code: str, empreinte: str,
                     aujourdhui: str, entrees: dict, c: dict,
                     lignes_client: list, lignes_org: list,
                     libelles: list, vr: float, duree: int) -> str:
    """Document interne d'audit (4 pages A4) : hypothèses/entrées,
    échéancier client, échéancier organisme, synthèse interne. Jamais
    remis au client (la règle « aucun total dans l'offre client » reste
    inchangée ; l'annexe B client relève du futur generer_devis)."""
    def tab_ech(titre: str, lignes: list, taux: float) -> str:
        corps = "".join(
            f"<tr><td>{l['n']}</td><td>{libelles[l['n'] - 1]}</td>"
            f"<td class='d'>{_fmt_eur(l['loyer'])}</td>"
            f"<td class='d'>{_fmt_eur(l['interets'])}</td>"
            f"<td class='d'>{_fmt_eur(l['amortissement'])}</td>"
            f"<td class='d'>{_fmt_eur(l['reste_du'])}</td></tr>"
            for l in lignes)
        return (
            f"<div class='page'><h2>{titre}</h2>"
            f"<p class='sous'>Taux nominal : {_fmt_pct(taux)} — "
            f"{duree} loyers mensuels — loyer fixe "
            f"{_fmt_eur(lignes[0]['loyer'] if lignes else 0)} si redevable</p>"
            "<table><tr><th>N°</th><th>Échéance</th><th>Loyer</th>"
            "<th>Intérêts</th><th>Amortissement</th>"
            "<th>Encours après</th></tr>"
            f"{corps}"
            f"<tr class='fin'><td colspan='5'>Option de cession au terme "
            f"(payée en sus de la dernière échéance)</td>"
            f"<td class='d'>{_fmt_eur(vr)}</td></tr></table></div>")

    lignes_e = "".join(
        f"<tr><td>{lib}</td><td class='d'>{val}</td></tr>" for lib, val in (
            ("Affaire", f"{nom_affaire} (code {code})"),
            ("Produit", "Location/Cession (crédit-bail)"),
            ("Montant à financer", _fmt_eur(entrees.get("montant")) + " €"),
            ("Durée des loyers", f"{entrees.get('duree')} mois"),
            ("Taux nominal client", _fmt_pct(entrees.get("taux_client"))),
            ("Taux de refinancement organisme",
             _fmt_pct(entrees.get("taux_refi"))),
            ("% VR fixé", _fmt_pct(entrees.get("vr_fix_pct"))),
            ("Frais organisme (% du montant)",
             _fmt_pct(entrees.get("pct_frais"))),
            ("Frais refacturés client (% du montant)",
             _fmt_pct(entrees.get("pct_frais_refact"))),
            ("Capital engagé holding (% du montant)",
             _fmt_pct(entrees.get("part_capital_pct"))),
            ("Convention holding (% de la marge)",
             _fmt_pct(entrees.get("pct_convention")))))
    lignes_d = "".join(
        f"<tr><td>{lib}</td><td class='d'>{val}</td></tr>" for lib, val in (
            ("Loyer mensuel client", _fmt_eur(c.get("loyer_client")) + " €"),
            ("Loyer mensuel organisme de référence",
             _fmt_eur(c.get("loyer_org")) + " €"),
            ("Valeur résiduelle (option de cession)",
             _fmt_eur(c.get("vr")) + " €"),
            ("Marge d'intérêts totale", _fmt_eur(c.get("marge_interets")) + " €"),
            ("Commission (Amount)", _fmt_eur(c.get("commission")) + " €"),
            ("TRI sur capital engagé", _fmt_pct(c.get("tri_capital_engage"))),
            ("TRI annuel (marge / montant)",
             _fmt_pct(c.get("tri_annuel_pct")))))
    return f"""<!DOCTYPE html><html><head><meta charset='utf-8'>
<style>
@page {{ size: A4; margin: 16mm 14mm 18mm; }}
body {{ font-family: 'DejaVu Sans', sans-serif; font-size: 9pt; color: #222; }}
.page {{ page-break-after: always; }}
.page:last-child {{ page-break-after: auto; }}
h1 {{ font-size: 14pt; margin: 0 0 2mm; }}
h2 {{ font-size: 12pt; margin: 0 0 2mm; }}
.sous {{ color: #555; margin: 0 0 3mm; font-size: 8.5pt; }}
table {{ width: 100%; border-collapse: collapse; margin-bottom: 4mm; }}
th, td {{ border: 0.4pt solid #999; padding: 1.4mm 2mm; text-align: left; }}
th {{ background: #eee; font-size: 8pt; }}
td.d {{ text-align: right; }}
tr.fin td {{ background: #f4f4f4; font-weight: bold; }}
.interne {{ border: 0.8pt solid #444; background: #f8f8f8; padding: 2mm;
            font-size: 8.5pt; margin-bottom: 3mm; }}
</style></head><body>
<div class='page'><h1>Échéancier d'amortissement — {nom_affaire}</h1>
<p class='sous'>SylvaGreen — document interne d'audit (AMF), jamais remis
au client — code {code} — généré le {aujourdhui} par le moteur
{MOTEUR_VERSION} — empreinte des entrées : {empreinte}</p>
<div class='interne'>Usage interne SylvaGreen uniquement. Loyers
d'avancement (intercalaires) : hors périmètre du chiffrage, saisis au cas
par cas. Ce document archive le détail du calcul justifiant les grandeurs
déposées dans le CRM à cette version des entrées.</div>
<h2>Hypothèses (entrées du chiffrage)</h2><table>{lignes_e}</table>
<h2>Valeurs dérivées déposées dans le CRM</h2>
<p class='sous'>Vérifiées en relecture à la passe de recalcul (0 écart
exigé avant dépôt de ce document).</p><table>{lignes_d}</table></div>
{tab_ech("Échéancier client (loyers payés par le client)", lignes_client,
         float(entrees.get("taux_client") or 0))}
{tab_ech("Échéancier organisme de financement (loyers de référence)",
         lignes_org, float(entrees.get("taux_refi") or 0))}
<div class='page'><h2>Synthèse interne (usage SylvaGreen)</h2>
<table>{"".join(
        f"<tr><td>{lib}</td><td class='d'>{val}</td></tr>" for lib, val in (
            ("Total des loyers client",
             _fmt_eur(c.get("total_loyers")) + " €"),
            ("Total des loyers organisme",
             _fmt_eur(round(float(c.get("loyer_org") or 0) * duree, 2)) + " €"),
            ("Marge d'intérêts (écart des flux)",
             _fmt_eur(c.get("marge_interets")) + " €"),
            ("Frais de dossier organisme",
             _fmt_eur(c.get("frais_dossier")) + " €"),
            ("Frais refacturés au client",
             _fmt_eur(c.get("frais_refactures")) + " €"),
            ("Majoration de frais (revenu holding)",
             _fmt_eur(c.get("revenu_frais")) + " €"),
            ("Commission (convention holding)",
             _fmt_eur(c.get("commission")) + " €"),
            ("Capital engagé holding",
             _fmt_eur(c.get("capital_engage")) + " €"),
            ("TRI sur capital engagé",
             _fmt_pct(c.get("tri_capital_engage"))),
            ("Montant total à payer (loyers + VR + frais refacturés)",
             _fmt_eur(c.get("montant_total_payer")) + " €")))}</table>
<div class='interne'>Empreinte des entrées : {empreinte} — moteur
{MOTEUR_VERSION} — génération {aujourdhui}. Ce récapitulatif ne figure
JAMAIS dans un document client (règle : aucun total ni coût global dans
l'offre).</div></div>
</body></html>"""


def _gerer_echeancier(rapport: dict, zoho: Zoho, d: dict, a: dict,
                      out: dict, empreinte: str, c: dict, entrees: dict,
                      aujourdhui: str, dry_run: bool) -> None:
    """Vérifie/pose la pièce jointe ECH- de l'empreinte courante d'une
    affaire crédit-bail (R5). Une pièce PAR VERSION d'entrées : jamais
    remplacée ni supprimée (piste d'audit AMF). Sans liste de pièces
    fiable, rien n'est posé (anti-doublon)."""
    if not empreinte:
        return
    nom_affaire = str(d.get("Deal_Name") or "")
    code = _code_affaire(nom_affaire)
    suffixe = f"_{empreinte}.pdf"
    noms = _lister_pieces(zoho, d["id"])
    if noms is None:
        a["echeancier"] = "non vérifiable (lecture des pièces en échec)"
        rapport["avertissements"].append(
            f"{nom_affaire} : lecture des pièces jointes impossible, "
            "échéancier non vérifié")
        return
    for n in noms:
        if n.startswith("ECH-") and n.endswith(suffixe):
            a["echeancier"] = f"existant ({n})"
            out["nb_echeanciers_existants"] = \
                out.get("nb_echeanciers_existants", 0) + 1
            return
    if dry_run:
        a["echeancier"] = "prévu (ECH-" + code + "_" + empreinte + ".pdf)"
        out["nb_echeanciers_prevus"] = out.get("nb_echeanciers_prevus", 0) + 1
        return
    montant = float(entrees.get("montant") or 0)
    duree = int(entrees.get("duree") or 0)
    vr = float(c.get("vr") or 0)
    libelles = _libelles_echeances(
        d.get("Date_de_d_blocage_des_fonds") or d.get("Date_de_l_accord"),
        duree)
    lignes_client = _tableau_amortissement(
        c.get("base_amortissable") or montant, c.get("loyer_client") or 0,
        float(entrees.get("taux_client") or 0), duree)
    lignes_org = _tableau_amortissement(
        c.get("base_amortissable") or montant, c.get("loyer_org") or 0,
        float(entrees.get("taux_refi") or 0), duree)
    html = _html_echeancier(nom_affaire, code, empreinte, aujourdhui,
                            entrees, c, lignes_client, lignes_org,
                            libelles, vr, duree)
    from weasyprint import HTML
    pdf = HTML(string=html).write_pdf()
    nom_fichier = f"ECH-{code}_{aujourdhui.replace('-', '')}_{empreinte}.pdf"
    r = zoho.req("POST", f"/Deals/{d['id']}/Attachments",
                 files={"file": (nom_fichier, pdf, "application/pdf")})
    pose = (r.status_code in (200, 201)
            and r.json().get("data", [{}])[0].get("code") == "SUCCESS")
    if not pose:
        a["echeancier"] = f"refusé (HTTP {r.status_code})"
        rapport["avertissements"].append(
            f"{nom_affaire} : dépôt échéancier refusé "
            f"HTTP {r.status_code} : {r.text[:200]}")
        return
    noms_apres = _lister_pieces(zoho, d["id"])
    if noms_apres is None or nom_fichier not in (noms_apres or []):
        a["echeancier"] = "posé mais non confirmé en relecture"
        rapport["avertissements"].append(
            f"{nom_affaire} : échéancier {nom_fichier} non confirmé "
            "en relecture")
        return
    a["echeancier"] = f"posé ({nom_fichier}, {len(pdf)} octets)"
    out["nb_echeanciers_poses"] = out.get("nb_echeanciers_poses", 0) + 1


def _chiffrage_auto(rapport: dict, zoho: Zoho, dry_run: bool,
                    taux_refi_def: float, vr_fix_def: float,
                    pct_conv_def: float, frais_org_def: float,
                    frais_refact_def: float, part_cap_def: float,
                    pct_entree_cap_def: float,
                    echeanciers: bool = True) -> dict:
    """Passe de RECALCUL AUTOMATIQUE (mode « auto », 16/12/2026).

    Chaque affaire balisée « Carbon-Stop » du pipeline Refinancement est
    recalculée depuis SES PROPRES champs d'entrée ; les paramètres du
    workflow ne servent que de valeurs PAR DÉFAUT quand un champ d'entrée
    est vide (phase TEST). Toute évolution du cycle de vie de l'affaire
    (grille REP- à l'étape Accord organisme, frais, capital engagé,
    convention) se reflète automatiquement : la passe ne réécrit que les
    affaires dont une grandeur dérivée diverge, vérifie TOUT en relecture
    et pose la note v6 avec l'empreinte des entrées (piste d'audit AMF).
    Les affaires sans entrées suffisantes sont listées « en attente »
    (étapes amont du pipeline), jamais en erreur ; le prêt participatif
    et la prise de capital sont chiffrés par leurs moteurs dédiés
    (R3/R4, champs « du PP » / « de PdC »), seuls les autres produits
    sont listés « produit non couvert ». Pour chaque affaire
    crédit-bail traitée avec succès, la passe dépose aussi la pièce
    jointe ECH- de son échéancier d'amortissement (R5, une pièce par
    version d'empreinte, jamais remplacée) si echeanciers=True."""
    out = {"affaires": [], "nb": 0, "nb_recalculees": 0, "nb_inchangees": 0,
           "nb_en_attente": 0, "nb_produit_non_couvert": 0,
           "nb_echeanciers_poses": 0, "nb_echeanciers_existants": 0,
           "nb_echeanciers_prevus": 0,
           "valeurs_defaut_utilisees": {},
           "parametres_defaut": {"taux_refinancement": taux_refi_def,
                                 "vr_fix_pct": vr_fix_def,
                                 "pct_convention": pct_conv_def,
                                 "pct_frais_organisme": frais_org_def,
                                 "pct_frais_refactures": frais_refact_def,
                                 "part_capital_engage_pct": part_cap_def,
                                 "pct_entree_capital": pct_entree_cap_def},
           "picklist_marge": _assurer_valeur_picklist(
               rapport, zoho, "Base_de_r_mun_ration", BASE_REMU_OFFICIELLE,
               dry_run),
           "picklist_produit": _assurer_valeur_picklist(
               rapport, zoho, "Type_de_produit", PRODUIT_PARTICIPATIF,
               dry_run),
           "picklist_capital": _assurer_valeur_picklist(
               rapport, zoho, "Type_de_produit", PRODUIT_CAPITAL,
               dry_run),
           "picklist_base_capital": _assurer_valeur_picklist(
               rapport, zoho, "Base_de_r_mun_ration", BASE_REMU_CAPITAL,
               dry_run),
           "champs_crees": _assurer_champs(rapport, zoho, CHAMPS_A_CREER,
                                           dry_run)}
    disponibles = _api_names_existants(zoho)
    champs_auto = (CHAMPS_OFFICIEL + ",Type_de_produit,Loyers_intercalaires"
                   + ",Montant_du_PP,Dur_e_du_PP,Taux_nominal_du_PP"
                   + ",Diff_r_du_PP,Mensualit_constante_du_PP"
                   + ",Int_r_ts_Totaux_du_PP"
                   + ",Montant_lev_de_PdC,Pourcentage_du_capital_pris"
                   + ",Valorisation_d_entr_e_de_PdC,Dur_e_avant_sortie_de_PdC"
                   + ",TRI_vis_de_PdC,Mode_de_sortie_de_PdC"
                   + ",Valeur_de_sortie_cible_de_PdC"
                   + ",Plus_value_attendu_de_PdC"
                   + ",Date_de_d_blocage_des_fonds,Date_de_l_accord")
    champs_iter = ",".join(c for c in champs_auto.split(",")
                           if c in disponibles)
    aujourdhui = str(date.today())
    for d in _iterer_deals_champs(zoho, champs_iter):
        if not _a_la_balise(d):
            continue
        out["nb"] += 1
        nom = d.get("Deal_Name")
        a = {"deal": nom, "id": d.get("id"), "etape": d.get("Stage"),
             "produit": d.get("Type_de_produit"), "action": "",
             "verification": None}
        out["affaires"].append(a)
        if d.get("Pipeline") != PIPELINE:
            a["action"] = f"pipeline inattendu : {d.get('Pipeline')}"
            rapport["avertissements"].append(
                f"{nom} : pipeline {d.get('Pipeline')}")
            continue
        produit = str(d.get("Type_de_produit") or "").strip()
        if produit == PRODUIT_PARTICIPATIF:
            _chiffrage_auto_participatif(
                rapport, zoho, d, a, out, dry_run,
                taux_refi_def=taux_refi_def, pct_conv_def=pct_conv_def,
                frais_org_def=frais_org_def, frais_refact_def=frais_refact_def,
                part_cap_def=part_cap_def, aujourdhui=aujourdhui,
                disponibles=disponibles, champs_iter=champs_iter)
            continue
        if produit == PRODUIT_CAPITAL:
            _chiffrage_auto_capital(
                rapport, zoho, d, a, out, dry_run,
                pct_entree_def=pct_entree_cap_def, aujourdhui=aujourdhui,
                disponibles=disponibles, champs_iter=champs_iter)
            continue
        if produit and produit != PRODUIT_CB:
            a["action"] = (f"produit non couvert par le moteur : "
                           f"{produit} (modes à venir)")
            out["nb_produit_non_couvert"] += 1
            continue
        montant_brut = d.get("Montant_financer")
        duree_brut = d.get("Dur_e_des_loyers")
        taux_brut = d.get("Taux_nominal_accord")
        manquants = [lib for lib, v in (
            ("montant à financer", montant_brut),
            ("durée des loyers", duree_brut),
            ("taux nominal accordé", taux_brut)) if v is None]
        if manquants:
            a["action"] = "en attente d'entrées : " + ", ".join(manquants)
            out["nb_en_attente"] += 1
            continue
        montant = float(montant_brut)
        duree = int(float(duree_brut))
        taux_client = float(taux_brut)
        if not produit:
            rapport["avertissements"].append(
                f"{nom} : Type_de_produit vide, traité comme crédit-bail")
        a["loyers_intercalaires"] = d.get("Loyers_intercalaires")
        # --- entrées par affaire ; paramètres du workflow = repli TEST ---
        defauts = []
        brut = d.get("Taux_de_refinancement")
        if brut is None:
            taux_refi = taux_refi_def
            defauts.append("taux de refinancement")
        else:
            taux_refi = float(brut)
        brut = d.get("VR_fix")
        if brut is None:
            vr_fix = vr_fix_def
            defauts.append("% VR fixé")
        else:
            vr_fix = float(brut)
        brut = d.get("convention_holding")
        if brut is None:
            pct_conv = pct_conv_def
            defauts.append("convention holding")
        else:
            pct_conv = float(brut)
        # % arrondi à 2 décimales : la valeur stockée est le MONTANT, le %
        # en est dérivé ; un % à 6 décimales ferait osciller l'empreinte à
        # chaque aller-retour montant -> % -> montant (idempotence rompue).
        entrees_stockees = {k for k in ("Frais_de_dossier",
                                        "Frais_refactur_s_client",
                                        "Capital_engag_holding")
                            if d.get(k) is not None}
        brut = d.get("Frais_de_dossier")
        if brut is None:
            pct_frais = frais_org_def
            defauts.append("frais de dossier organisme")
        else:
            pct_frais = round(float(brut) / montant * 100.0, 2)
        brut = d.get("Frais_refactur_s_client")
        if brut is None:
            pct_frais_refact = frais_refact_def
            defauts.append("frais refacturés client")
        else:
            pct_frais_refact = round(float(brut) / montant * 100.0, 2)
        brut = d.get("Capital_engag_holding")
        if brut is None:
            part_cap = part_cap_def
            defauts.append("capital engagé holding")
        else:
            part_cap = round(float(brut) / montant * 100.0, 2)
        if defauts:
            out["valeurs_defaut_utilisees"][nom] = defauts
        c = _calculs_officiels(montant, duree, taux_client, taux_refi,
                               vr_fix, pct_conv, pct_frais, pct_frais_refact,
                               part_cap)
        cible = {
            "Taux_de_refinancement": taux_refi,
            "VR_fix": vr_fix,
            "Loyer_mensuel_propos": c["loyer_client"],
            "Loyers_mensuels_de_r_f_rence": c["loyer_org"],
            "Valeur_r_siduelle": c["vr"],
            "Montant_Total_payer": c["montant_total_payer"],
            "Marge_d_int_r_ts": c["marge_interets_pct"],
            "TRI_annuel": c["tri_annuel_pct"],
            "Revenu_financier_ann_e_1": c["revenu_financier_an1"],
            "Base_de_r_mun_ration": BASE_REMU_OFFICIELLE,
            "convention_holding": pct_conv,
            "Amount": c["commission"],
            "Frais_de_dossier": c["frais_dossier"],
            "Frais_refactur_s_client": c["frais_refactures"],
            "Capital_engag_holding": c["capital_engage"],
            "TRI_capital_engag": c["tri_capital_engage"],
        }
        # ne porter que les champs réels du module (PUT SUCCESS silencieux)
        cible = {k: v for k, v in cible.items() if k in disponibles}
        # entrées déjà stockées dans l'affaire : jamais réécrites (le
        # moteur ne touche pas aux entrées ; seule une entrée ABSENTE
        # est matérialisée avec la valeur de repli, une fois)
        cible = {k: v for k, v in cible.items()
                 if k not in entrees_stockees}
        empreinte = _empreinte_entrees({
            "montant": montant, "duree": duree, "taux_client": taux_client,
            "taux_refi": taux_refi, "vr_fix_pct": vr_fix,
            "pct_frais": pct_frais, "pct_frais_refact": pct_frais_refact,
            "part_capital_pct": part_cap, "pct_convention": pct_conv})
        a["empreinte"] = empreinte
        a["entrees_effectives"] = {
            "montant": montant, "duree": duree, "taux_client": taux_client,
            "taux_refi": taux_refi, "vr_fix_pct": vr_fix,
            "pct_frais": pct_frais, "pct_frais_refact": pct_frais_refact,
            "part_capital_pct": part_cap, "pct_convention": pct_conv}
        if defauts:
            a["defauts_utilises"] = defauts
        desc = str(d.get("Description") or "")
        note_prete = (MARQUEUR_NOTE_OFFICIELLE_V6 in desc
                      and f"empreinte={empreinte}" in desc)
        divergents = {k: v for k, v in cible.items()
                      if not _egal(d.get(k), v)}
        if not divergents and note_prete:
            a["action"] = "déjà conforme (aucune entrée n'a changé)"
            out["nb_inchangees"] += 1
            if echeanciers:
                _gerer_echeancier(rapport, zoho, d, a, out, empreinte, c,
                                  a["entrees_effectives"], aujourdhui,
                                  dry_run)
            continue
        a["action"] = "recalcul prévu : " + ",".join(
            list(divergents)
            + ([] if note_prete else ["Description(note v6 + empreinte)"]))
        if dry_run:
            if echeanciers:
                _gerer_echeancier(rapport, zoho, d, a, out, empreinte, c,
                                  a["entrees_effectives"], aujourdhui,
                                  dry_run)
            continue
        payload = {"id": d["id"]}
        payload.update(cible)
        desc_nettoyee = (desc
                         .replace(NOTE_CHIFFRAGE, "")
                         .replace(NOTE_CONVENTION_ANCIENNE, "")
                         .replace(NOTE_CONVENTION, "")
                         .replace(NOTE_OFFICIELLE, "")
                         .replace(NOTE_OFFICIELLE_V2, "")
                         .replace(NOTE_OFFICIELLE_V3, "")).strip()
        desc_nettoyee = _retirer_note_auto(desc_nettoyee)
        note = (NOTE_OFFICIELLE_V6
                + f"\nEmpreinte des entrées (moteur {MOTEUR_VERSION}) : "
                f"empreinte={empreinte} ; recalcul automatique du {aujourdhui}.")
        payload["Description"] = (desc_nettoyee
                                  + ("\n\n" if desc_nettoyee else "")
                                  + note).strip()
        r = zoho.req("PUT", "/Deals", json={"data": [payload]})
        if r.status_code == 200:
            corps = r.json().get("data", [{}])[0]
            if corps.get("code") == "SUCCESS":
                a["action"] = "recalcul posé"
                out["nb_recalculees"] += 1
            else:
                a["action"] = f"refusé : {corps}"
                rapport["avertissements"].append(
                    f"{nom} : refus PUT {corps}")
                continue
        else:
            a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
            rapport["avertissements"].append(f"{nom} : HTTP {r.status_code}")
            continue
        fr = zoho.req("GET", f"/Deals/{d['id']}",
                      params={"fields": champs_iter})
        if fr.status_code != 200:
            a["action"] += f" ; relecture HTTP {fr.status_code}"
            rapport["avertissements"].append(
                f"{nom} : relecture HTTP {fr.status_code}")
            continue
        fiche = fr.json().get("data", [{}])[0]
        ecarts = [k for k, v in cible.items()
                  if not _egal(fiche.get(k), v)]
        desc_apres = str(fiche.get("Description") or "")
        if (MARQUEUR_NOTE_OFFICIELLE_V6 not in desc_apres
                or f"empreinte={empreinte}" not in desc_apres):
            ecarts.append("note v6/empreinte")
        if fiche.get("Pipeline") != PIPELINE:
            ecarts.append("pipeline")
        if not _a_la_balise(fiche):
            ecarts.append("balise")
        a["verification"] = {
            "etape": fiche.get("Stage"),
            "loyer_client": fiche.get("Loyer_mensuel_propos"),
            "loyer_reference": fiche.get("Loyers_mensuels_de_r_f_rence"),
            "taux_refinancement": fiche.get("Taux_de_refinancement"),
            "vr_fix": fiche.get("VR_fix"),
            "montant_total_a_payer": fiche.get("Montant_Total_payer"),
            "marge_interets_pct": fiche.get("Marge_d_int_r_ts"),
            "tri_annuel": fiche.get("TRI_annuel"),
            "amount_commission": fiche.get("Amount"),
            "tri_capital_engag": fiche.get("TRI_capital_engag"),
            "ecarts": ecarts,
        }
        if ecarts:
            rapport["avertissements"].append(
                f"{nom} non conforme : {ecarts}")
        elif echeanciers:
            _gerer_echeancier(rapport, zoho, d, a, out, empreinte, c,
                              a["entrees_effectives"], aujourdhui,
                              dry_run)
    return out


def _convention_holding(rapport: dict, zoho: Zoho, dry_run: bool) -> dict:
    """Passe convention holding sur les affaires balisées : dérive tout des
    valeurs stockées (loyer, montant, durée), écrit Montant_Total_payer,
    Base_de_r_mun_ration, convention_holding, Apport_du_Client et Amount
    (= commission = 10 % des GAINS : total à payer - montant à financer),
    remplace l'ancienne note « base Loyers », puis vérifie en relecture."""
    out = {"affaires": [], "nb": 0, "nb_chiffrees": 0, "nb_deja_conformes": 0,
           "picklist_base": _ajouter_valeur_base_remu(rapport, zoho, dry_run)}
    for d in _iterer_deals_champs(zoho, CHAMPS_CONVENTION):
        if not _a_la_balise(d):
            continue
        out["nb"] += 1
        nom = d.get("Deal_Name")
        a = {"deal": nom, "id": d.get("id"), "action": "", "verification": None}
        out["affaires"].append(a)
        if d.get("Pipeline") != PIPELINE:
            a["action"] = f"pipeline inattendu : {d.get('Pipeline')}"
            rapport["avertissements"].append(f"{nom} : pipeline {d.get('Pipeline')}")
            continue
        loyer_brut = d.get("Loyer_mensuel_propos")
        montant_brut = d.get("Montant_financer")
        duree_brut = d.get("Dur_e_des_loyers")
        if loyer_brut is None or montant_brut is None or duree_brut is None:
            a["action"] = "chiffrage de base absent (loyer/montant/durée)"
            rapport["avertissements"].append(f"{nom} : chiffrage de base absent")
            continue
        loyer = float(loyer_brut)
        montant = float(montant_brut)
        duree = int(float(duree_brut))
        total = round(loyer * duree, 2)
        gains = round(total - montant, 2)
        commission = round(gains * PCT_CONVENTION / 100.0, 2)
        apport = round(montant * PART_APPORT, 2)
        cible = {
            "Montant_Total_payer": total,
            "Base_de_r_mun_ration": BASE_REMU,
            "convention_holding": PCT_CONVENTION,
            "Apport_du_Client": apport,
            "Amount": commission,
        }
        a.update({"montant_total_a_payer": total, "gains": gains,
                  "commission": commission,
                  "apport_client": apport, "loyer_mensuel": loyer,
                  "montant_financer": montant, "duree": duree})
        divergents = {k: v for k, v in cible.items() if not _egal(d.get(k), v)}
        desc = str(d.get("Description") or "")
        note_presente = MARQUEUR_NOTE_CONVENTION in desc
        if not divergents and note_presente:
            a["action"] = "deja conforme"
            out["nb_deja_conformes"] += 1
            if dry_run:
                continue
        else:
            a["action"] = "mise a jour prevue : " + ",".join(
                list(divergents) + ([] if note_presente else ["Description(note)"]))
            if dry_run:
                continue
        payload = {"id": d["id"]}
        payload.update(cible)
        if not note_presente:
            # remplace l'ancienne note « base Loyers » si présente, sinon ajoute
            desc_nettoyee = desc.replace(NOTE_CONVENTION_ANCIENNE, "").strip()
            payload["Description"] = (
                desc_nettoyee + ("\n\n" if desc_nettoyee else "") + NOTE_CONVENTION
            ).strip()
        r = zoho.req("PUT", "/Deals", json={"data": [payload]})
        if r.status_code == 200:
            corps = r.json().get("data", [{}])[0]
            if corps.get("code") == "SUCCESS":
                a["action"] = "convention posee"
                out["nb_chiffrees"] += 1
            else:
                a["action"] = f"refuse : {corps}"
                rapport["avertissements"].append(f"{nom} : refus PUT {corps}")
                continue
        else:
            a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
            rapport["avertissements"].append(f"{nom} : HTTP {r.status_code}")
            continue
        # verification complete en relecture
        fr = zoho.req("GET", f"/Deals/{d['id']}", params={"fields": CHAMPS_CONVENTION})
        if fr.status_code != 200:
            a["action"] += f" ; relecture HTTP {fr.status_code}"
            rapport["avertissements"].append(f"{nom} : relecture HTTP {fr.status_code}")
            continue
        fiche = fr.json().get("data", [{}])[0]
        ecarts = [k for k, v in cible.items() if not _egal(fiche.get(k), v)]
        if MARQUEUR_NOTE_CONVENTION not in str(fiche.get("Description") or ""):
            ecarts.append("note convention")
        if fiche.get("Pipeline") != PIPELINE:
            ecarts.append("pipeline")
        if not _a_la_balise(fiche):
            ecarts.append("balise")
        a["verification"] = {
            "etape": fiche.get("Stage"),
            "montant_total_a_payer": fiche.get("Montant_Total_payer"),
            "base": fiche.get("Base_de_r_mun_ration"),
            "pct_convention": fiche.get("convention_holding"),
            "apport_client": fiche.get("Apport_du_Client"),
            "amount_commission": fiche.get("Amount"),
            "gains_attendus": gains,
            "ecarts": ecarts,
        }
        if ecarts:
            rapport["avertissements"].append(f"{nom} non conforme : {ecarts}")
    return out


@workflows.activity()
async def chiffrer(dry_run: bool, mode: str = "convention",
                   taux_refi: float = TAUX_REFINANCEMENT_TEST,
                   vr_fix: float = PCT_VR_OFFICIEL,
                   pct_conv: float = PCT_CONVENTION_OFFICIELLE,
                   frais_org: float = PCT_FRAIS_ORGANISME_TEST,
                   frais_refact: float = PCT_FRAIS_REFACTURES_TEST,
                   part_cap: float = PART_CAPITAL_ENGAGE_TEST,
                   pct_entree_capital: float = PCT_ENTREE_CAPITAL_DEF,
                   echeanciers: bool = True
                   ) -> dict:
    data = json.loads((Path(__file__).parent / "carbonstop_deals.json").read_text(encoding="utf-8"))
    zoho = Zoho()
    rapport = {
        "dry_run": dry_run,
        "mode": mode,
        "date": str(date.today()),
        "formule_vr": {"part": PART_VR, "vie_restante_ans": VIE_RESTANTE_ANS,
                        "vie_totale_ans": VIE_TOTALE_ANS},
        "nb_comptes_lus": 0,
        "comptes_introuvables": [],
        "comptes_ambigus": {},
        "avertissements": [],
        "picklists": {"ajout": {}, "suppression": {}},
        "usage_valeurs_anglaises_avant": {},
        "usage_valeurs_anglaises_apres": {},
        "nb_affaires": 0,
        "resultats": [],
    }

    if mode == "convention":
        rapport["convention_holding"] = _convention_holding(rapport, zoho, dry_run)
        return rapport

    if mode == "auto":
        rapport["parametres_repli"] = {
            "D1_taux_refinancement": taux_refi,
            "D2_pct_vr": vr_fix,
            "D4_pct_convention": pct_conv,
            "D6_pct_frais_organisme": frais_org,
            "D6_pct_frais_refactures": frais_refact,
            "D7_part_capital_engage_pct": part_cap,
            "D4b_pct_entree_capital": pct_entree_capital,
        }
        rapport["chiffrage_auto"] = _chiffrage_auto(
            rapport, zoho, dry_run, taux_refi_def=taux_refi,
            vr_fix_def=vr_fix, pct_conv_def=pct_conv,
            frais_org_def=frais_org, frais_refact_def=frais_refact,
            part_cap_def=part_cap, pct_entree_cap_def=pct_entree_capital,
            echeanciers=echeanciers)
        return rapport

    if mode == "officiel":
        rapport["decisions"] = {
            "D1_taux_refinancement": taux_refi,
            "D2_pct_vr": vr_fix,
            "D3_base": BASE_REMU_OFFICIELLE,
            "D4_pct_convention": pct_conv,
            "D6_pct_frais_organisme": frais_org,
            "D6_pct_frais_refactures": frais_refact,
            "D7_part_capital_engage_pct": part_cap,
        }
        rapport["chiffrage_officiel"] = _chiffrage_officiel(
            rapport, zoho, dry_run, taux_refi=taux_refi, vr_fix=vr_fix,
            pct_convention=pct_conv, pct_frais=frais_org,
            pct_frais_refact=frais_refact,
            part_capital_pct=part_cap)
        return rapport

    structures = _structures_settings(rapport, zoho)
    rapport["structures_brutes"] = {k: _resume_struct(v) for k, v in structures.items()}
    rapport["usage_valeurs_anglaises_avant"] = _scan_valeurs(zoho, rapport)

    # --- ETAPE A : libelle anglais rendu a l'option anglaise, puis ajout des
    #     valeurs francaises (AVANT toute ecriture de deal) ---
    rapport["picklists"]["renommage"] = {}
    for api, ajout, val_en in (("Type", TYPE_FR, TYPE_EN),
                               ("Lead_Source", SOURCE_FR, SOURCE_EN)):
        struct = structures.get(api)
        ren = _preparer_ajout(rapport, zoho, struct, val_en, dry_run)
        rapport["picklists"]["renommage"][api] = ren
        if not dry_run and ren.get("fait"):
            struct = _detail_champ(rapport, zoho, struct["id"])  # structure fraiche
        rapport["picklists"]["ajout"][api] = _ajouter_valeurs(
            rapport, zoho, api, struct, [ajout], dry_run)

    # --- ETAPE A2 : migration des affaires hors Carbon Stop encore anglaises ---
    rapport["migration_valeurs"] = _migrer_valeurs_anglaises(rapport, zoho, dry_run)

    # --- ETAPE B : chiffrage des deals balises ---
    comptes = _charger_comptes(rapport, zoho)
    rapport["account_type_scieries_recentes"] = {}
    for entree in data:
        res = {"scierie": entree["scierie"], "compte": None, "affaires": [], "erreurs": []}
        rapport["resultats"].append(res)
        compte = _trouver_compte(rapport, comptes, entree)
        if not compte:
            res["erreurs"].append("compte introuvable")
            continue
        res["compte"] = compte["Account_Name"]
        nom_compte = str(compte.get("Account_Name") or "")
        if nom_compte in ("SAVOLDELLI FRERES SCIERIE", "RICHPAL"):
            rapport["account_type_scieries_recentes"][nom_compte] = {
                "Account_Type": compte.get("Account_Type"), "id": compte.get("id")}

        deals = _lire_data(rapport, zoho, f"/Accounts/{compte['id']}/Deals",
                           {"fields": CHAMPS_DEALS, "per_page": 200})
        for d in deals:
            if not _a_la_balise(d):
                continue
            rapport["nb_affaires"] += 1
            prix = d.get("Prix_d_acquisition_HT")
            if prix is None:
                res["affaires"].append({"deal": d.get("Deal_Name"), "erreur": "Prix HT absent"})
                continue
            montant = round(float(prix), 2)
            loyer = _loyer_mensuel(montant, TAUX_PCT, DUREE_MOIS)
            vr = round(montant * PART_VR, 2)
            cible = {
                "Type": TYPE_FR,
                "Lead_Source": SOURCE_FR,
                "Taux_nominal_accord": TAUX_PCT,
                "Montant_financer": montant,
                "Dur_e_des_loyers": DUREE_MOIS,
                "Loyer_mensuel_propos": loyer,
                "Valeur_r_siduelle": vr,
            }
            a = {"deal": d.get("Deal_Name"), "id": d.get("id"), "montant_financer": montant,
                 "loyer_mensuel": loyer, "valeur_residuelle": vr, "action": "", "verification": None}
            res["affaires"].append(a)
            divergents = {k: v for k, v in cible.items() if not _egal(d.get(k), v)}
            financement_ok = (d.get("Financeur_organismes") or {}).get("id") == FINANCEUR_ID
            desc = str(d.get("Description") or "")
            note_presente = MARQUEUR_NOTE in desc
            if not divergents and financement_ok and note_presente:
                a["action"] = "deja conforme"
                if dry_run:
                    continue
            else:
                a["action"] = "mise a jour prevue : " + ",".join(
                    list(divergents) + ([] if financement_ok else ["Financeur_organismes"])
                    + ([] if note_presente else ["Description(note)"]))
                if dry_run:
                    continue
            payload = {"id": d["id"]}
            payload.update(cible)
            if not financement_ok:
                payload["Financeur_organismes"] = {"id": FINANCEUR_ID}
            if not note_presente:
                payload["Description"] = (desc + ("\n\n" if desc else "") + NOTE_CHIFFRAGE).strip()
            r = zoho.req("PUT", "/Deals", json={"data": [payload]})
            if r.status_code == 200:
                corps = r.json().get("data", [{}])[0]
                if corps.get("code") == "SUCCESS":
                    a["action"] = "chiffree"
                else:
                    a["action"] = f"refuse : {corps}"
                    continue
            else:
                a["action"] = f"HTTP {r.status_code} : {r.text[:200]}"
                continue
            # verification complete en relecture
            fr = zoho.req("GET", f"/Deals/{d['id']}",
                          params={"fields": CHAMPS_DEALS + ",Amount"})
            if fr.status_code != 200:
                a["action"] += f" ; relecture HTTP {fr.status_code}"
                continue
            fiche = fr.json().get("data", [{}])[0]
            ecarts = [k for k, v in cible.items() if not _egal(fiche.get(k), v)]
            if (fiche.get("Financeur_organismes") or {}).get("id") != FINANCEUR_ID:
                ecarts.append("Financeur_organismes")
            if MARQUEUR_NOTE not in str(fiche.get("Description") or ""):
                ecarts.append("note chiffrage")
            if fiche.get("Pipeline") != PIPELINE:
                ecarts.append("pipeline")
            if not _a_la_balise(fiche):
                ecarts.append("balise")
            if fiche.get("Amount") is not None:
                ecarts.append("Amount modifie !")
            a["verification"] = {
                "etape": fiche.get("Stage"), "type": fiche.get("Type"),
                "origine": fiche.get("Lead_Source"), "taux": fiche.get("Taux_nominal_accord"),
                "montant_financer": fiche.get("Montant_financer"),
                "duree": fiche.get("Dur_e_des_loyers"),
                "loyer": fiche.get("Loyer_mensuel_propos"),
                "vr": fiche.get("Valeur_r_siduelle"),
                "financeur": (fiche.get("Financeur_organismes") or {}).get("name"),
                "balise": [t.get("name") for t in (fiche.get("Tag") or [])],
                "ecarts": ecarts,
            }
            if ecarts:
                rapport["avertissements"].append(
                    f"{d.get('Deal_Name')} non conforme : {ecarts}")

    # --- ETAPE C : re-scan puis retrait des valeurs anglaises des listes (layouts) ---
    rapport["usage_valeurs_anglaises_apres"] = _scan_valeurs(zoho, rapport)
    if dry_run:
        for api, val_en in (("Type", TYPE_EN), ("Lead_Source", SOURCE_EN)):
            consos = rapport["usage_valeurs_anglaises_apres"][api]
            rapport["picklists"]["suppression"][api] = {
                "prevu": val_en, "consommateurs_restants": consos,
                "sera_supprimee": not consos}
        rapport["suppression_layouts"] = {
            "prevu": "PATCH settings/layouts : « New Business » et « Partner » "
                     "marquees unused dans tous les layouts Deals"}
    else:
        bloques = {api: rapport["usage_valeurs_anglaises_apres"][api]
                   for api in ("Type", "Lead_Source")}
        if any(bloques.values()):
            rapport["picklists"]["suppression"] = {
                "supprimee": False, "consommateurs_restants": bloques}
        else:
            rapport["suppression_layouts"] = _supprimer_valeurs_layouts(
                rapport, zoho, dry_run=False)
    return rapport


@workflows.workflow.define(
    name="chiffrage-carbonstop-deals",
    workflow_display_name="Chiffrage affaires Carbon Stop",
    workflow_description="Chiffrage TEST des affaires Carbon-Stop : taux 8 %, 60 loyers, "
                          "loyer mensuel, valeur residuelle, financeur Societe Generale, "
                          "valeurs picklist francaises. Mode officiel : chiffrage "
                          "credit-bail officiel (D1-D7, D6 v2 : refinancement 4,5 %, "
                          "VR fixe 4 %, base Marge d'interets, convention 25 %, "
                          "frais de dossier organisme 0,5 % refactures au client "
                          "1 %, capital engage holding 10 % + TRI capital engage). "
                          "Mode auto : recalcul automatique par affaire "
                          "depuis ses champs d'entree (valeurs TEST en "
                          "repli), detection des changements, empreinte "
                          "d'audit, verification en relecture. Moteurs "
                          "produits : credit-bail Location/Cession (D1-D7), "
                          "pret participatif (R3, champs du PP), prise de "
                          "capital (R4 v5, champs de PdC, commission "
                          "d'entree = 1,5 % des capitaux integres, base "
                          "Montant finance, TRI sur capital engage non "
                          "annualise). R5 v6 : echeancier d'amortissement "
                          "en piece jointe ECH- par affaire credit-bail "
                          "(document interne d'audit AMF, 4 pages, une "
                          "piece par version d'empreinte, jamais "
                          "remplacee) ; desactive si echeanciers=false.",
)
class ChiffrageCarbonStopWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: ChiffrageInput) -> dict:
        return await chiffrer(dry_run=input.dry_run, mode=input.mode,
                              taux_refi=input.taux_refinancement,
                              vr_fix=input.vr_fix,
                              pct_conv=input.pct_convention,
                              frais_org=input.pct_frais_organisme,
                              frais_refact=input.pct_frais_refactures,
                              part_cap=input.part_capital_engage_pct,
                              pct_entree_capital=input.pct_entree_capital,
                              echeanciers=input.echeanciers)
