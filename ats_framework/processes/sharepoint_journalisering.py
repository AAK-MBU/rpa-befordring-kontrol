"""Journalisering af ansøgningernes bilag i SharePoint.

MIDLERTIDIG. GetOrganized udskiftes med SBSYS, og i overgangen er GO lukket.
De tre befordringsformularer er taget ud af go_journaliserings HANDLE_FORMS,
så ingen anden journaliserer dem; i perioden lægges bilagene i stedet i
barnets egen mappe på Befordrings teamsite:

    Delte dokumenter/Periode fra GO til SBSYS/<cpr>/

Én mappe pr. barn, bilagene direkte i den. Samme mapper som
rpa-afgoerelsesbreve lægger afgørelsesbrevene i — derfor skal CPR staves ens
begge steder: ti cifre, ingen bindestreg.

Hele modulet fjernes igen i januar. Se ats_framework/helpers/config.py.

Bilagene findes og hentes på samme måde som i go_journalisering: URL'erne
ligger under "attachments" og "linked" i formulardata, og hentes fra OS2Forms
med processens api-nøgle.

VIGTIGT OM FEJLHÅNDTERING:
Sharepoint-klassen fanger alle undtagelser, printer dem og returnerer None —
også når en upload fejler. For en journalisering er det ubrugeligt: et bilag,
der ikke nåede frem, må ikke se ud, som om det gjorde. Mappen læses derfor
efter uploadene, og der rejses hvis noget mangler. ensure_folder rejser selv.
"""

import logging
import os
import re
from urllib.parse import unquote, urlparse

from mbu_dev_shared_components.database.connection import RPAConnection
from mbu_dev_shared_components.os2forms.documents import download_file_bytes
from mbu_msoffice_integration.sharepoint_class import Sharepoint

from ats_framework.helpers import config

logger = logging.getLogger(__name__)


# Tegn SharePoint ikke tillader i et filnavn. Samme liste som
# go_journalisering bruger, så et bilag får det samme navn, uanset hvem der
# lagde det op.
_ULOVLIGE_TEGN = re.compile(r'[~"#%&*:<>?\\{|}]')

# Et dansk CPR-nummer. Mappenavnet ER de ti cifre, så længden er en regel og
# ikke en tilfældighed.
_CPR_CIFRE = 10


def _filnavn_fra_url(url: str) -> str:
    """Bilagets filnavn, som det skal hedde i SharePoint."""

    sti = urlparse(url).path
    navn = unquote(sti.split("/")[-1])
    stamme, endelse = os.path.splitext(navn)

    return _ULOVLIGE_TEGN.sub("-", stamme) + endelse


def find_bilag(form_data) -> dict[str, str]:
    """Bilagenes navn og URL fra formulardata.

    Kopieret fra go_journaliserings helper_functions.find_name_url_pairs, så
    de to lægger de samme filer op. Bilag ligger to steder i et
    OS2Forms-skema:

        attachments   {navn: url} pr. uploadet fil
        linked        indlejrede skemaer, hvor id'et er navnet

    Begge dele findes rekursivt, fordi de kan ligge vilkårligt dybt.
    """

    bilag: dict[str, str] = {}

    def _attachments(node: dict):
        for vaerdi in node.values():
            if isinstance(vaerdi, dict) and "name" in vaerdi and "url" in vaerdi:
                bilag[vaerdi["name"]] = vaerdi["url"]

    def _linked(node: dict):
        for vaerdi in node.values():
            if not isinstance(vaerdi, dict):
                continue

            for post in vaerdi.values():
                if isinstance(post, dict) and "id" in post and "url" in post:
                    bilag[post["id"]] = post["url"]

    def _soeg(node):
        if isinstance(node, dict):
            for noegle, vaerdi in node.items():
                if noegle == "attachments" and isinstance(vaerdi, dict):
                    _attachments(vaerdi)
                elif noegle == "linked" and isinstance(vaerdi, dict):
                    _linked(vaerdi)
                elif isinstance(vaerdi, (dict, list)):
                    _soeg(vaerdi)
        elif isinstance(node, list):
            for post in node:
                _soeg(post)

    _soeg(form_data)

    return bilag


def mappe_for_cpr(cpr: str) -> str:
    """Stien til barnets mappe, relativt til dokumentbiblioteket.

    Ti cifre uden bindestreg — samme form som cpr_elev i Befordringssystemet
    og som rpa-afgoerelsesbreve bruger. Bilag og breve for det samme barn
    ender kun i den SAMME mappe, hvis navnet staves ens begge steder.

    Raises:
        ValueError: Hvis der ikke er ti cifre at lave en mappe af.
    """

    cifre = re.sub(r"\D", "", str(cpr or ""))

    if len(cifre) != _CPR_CIFRE:
        raise ValueError(
            f"Kan ikke danne en SharePoint-mappe af CPR med {len(cifre)} "
            f"cifre, forventede {_CPR_CIFRE}."
        )

    return f"{config.PERIODE_FOLDER}/{cifre}"


def _os2_api_key() -> str:
    """OS2Forms-api-nøglen fra RPA-credential-storet.

    Samme nøgle go_journalisering henter bilagene med. Læst pr. kørsel frem
    for at ligge i miljøet, så en udskiftet nøgle virker uden en ny
    deployment.
    """

    with RPAConnection(db_env=config.RPA_DB_ENV, commit=False) as rpa_conn:
        return rpa_conn.get_credential("os2_api")["decrypted_password"]


def journaliser_submission(cpr: str, form_data) -> int:
    """Læg ansøgningens bilag i barnets mappe. Returnerer antal filer.

    Args:
        cpr:
            Barnets CPR. Med eller uden bindestreg — cifrene plukkes ud.

        form_data:
            Det parsede formularskema.

    Returns:
        Hvor mange bilag der blev lagt op. Nul er et gyldigt svar: en
        ansøgning uden vedhæftninger har ingenting at journalisere, og det er
        ikke en fejl.

    Raises:
        RuntimeError: Hvis mappen ikke kunne oprettes, eller hvis et bilag
            ikke kan findes i mappen bagefter.
    """

    bilag = find_bilag(form_data)

    if not bilag:
        logger.info("Ansøgningen har ingen bilag - intet at lægge i SharePoint.")
        return 0

    mappe = mappe_for_cpr(cpr)

    sharepoint = Sharepoint(**config.SHAREPOINT_KWARGS)

    # Rejser selv hvis den ikke kan oprette mappen. True betyder, at den
    # faktisk blev oprettet - altså barnets første dokument i perioden.
    if sharepoint.ensure_folder(mappe):
        logger.info("Oprettede SharePoint-mappe til barnet.")

    api_key = _os2_api_key()

    forventede: list[str] = []

    for url in bilag.values():
        filnavn = _filnavn_fra_url(url)

        # Rejser af sig selv på et dårligt svar (raise_for_status), så et
        # bilag, der ikke kunne hentes, aldrig ender som en tom fil.
        fil_bytes = download_file_bytes(url, api_key)

        sharepoint.upload_file_from_bytes(
            binary_content=fil_bytes,
            file_name=filnavn,
            folder_name=mappe,
        )

        forventede.append(filnavn)

    # Uploaden siger ikke selv fra - se modulets docstring. Ét opslag efter
    # alle filerne frem for ét pr. fil: svaret er det samme, og en ansøgning
    # med fem bilag skal ikke koste fem ekstra kald.
    faktiske = sharepoint.fetch_files_list(folder_name=mappe)

    if faktiske is None:
        raise RuntimeError(
            "Kunne ikke læse indholdet af SharePoint-mappen efter upload. "
            "Det er uvist, om bilagene nåede frem."
        )

    til_stede = {fil.get("Name") for fil in faktiske}
    mangler = [navn for navn in forventede if navn not in til_stede]

    if mangler:
        raise RuntimeError(
            f"{len(mangler)} af {len(forventede)} bilag ligger ikke i "
            f"SharePoint-mappen efter uploaden: {', '.join(mangler)}. "
            "Ansøgningen er IKKE journaliseret."
        )

    logger.info("Lagde %d bilag i SharePoint-mappen.", len(forventede))

    return len(forventede)
