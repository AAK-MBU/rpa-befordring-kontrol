"""Calling Befordringssystemet.

The create endpoint takes the submission exactly as OS2Forms' own remote post
handler sent it: form-encoded, every value at the top level, authenticated with
X-API-Key. That shape is kept because the receiving end is unchanged.

The one addition is form_id. Befordringssystemet stores it as
Bevilling.os2forms_id behind a unique index, which is what makes a repeat call
safe: a submission that already produced a bevilling comes back as
"already_exists" instead of producing a second one.
"""

import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from ats_framework.helpers import config

logger = logging.getLogger(__name__)

_TIMEZONE = ZoneInfo("Europe/Copenhagen")


def _unix_time(value) -> str | None:
    """Convert a stored completion time to the Unix timestamp the API expects.

    Args:
        value:
            The value from entity.completed[0].value.

    Returns:
        The timestamp as a string of seconds, or None where it cannot be read.

    Notes:
        The API has always taken "completed" as a Unix timestamp, because
        OS2Forms' own remote post handler sends one. [RPA].[journalizing]
        stores an ISO 8601 string instead — "2026-10-01T14:12:28+00:00" — and
        sending that through made the API's int() raise, which surfaced as a
        500 and lost the whole submission over a date field.

        Converted here rather than widened there, for the same reason this
        module flattens the payload at all: the API's contract is the shape
        OS2Forms sends, and it is this process's job to match it.

        The offset is preserved through .timestamp(), so the backend converts
        back to the correct Copenhagen date. That matters: a submission at
        23:30 UTC is already the next day here.
    """

    if value in (None, ""):
        return None

    text = str(value).strip()

    # Already a timestamp — tolerated so the function is safe to apply twice.
    if text.isdigit():
        return text

    try:
        tidspunkt = datetime.fromisoformat(text)
    except ValueError:
        logger.warning("Kunne ikke læse completed-tidsstempel: %r", value)
        return None

    # A value with no offset is local time; that is what a bare timestamp means
    # in this data.
    if tidspunkt.tzinfo is None:
        tidspunkt = tidspunkt.replace(tzinfo=_TIMEZONE)

    return str(int(tidspunkt.timestamp()))


def _api() -> tuple[str, str]:
    """Endpoint and key from the environment."""

    endpoint = os.getenv("BEFORDRING_API_ENDPOINT")
    api_key = os.getenv("BEFORDRING_API_KEY")

    if not endpoint or not api_key:
        raise OSError(
            "BEFORDRING_API_ENDPOINT or BEFORDRING_API_KEY is not set in the environment"
        )

    return endpoint.rstrip("/"), api_key


def build_payload(form_id: str, form_type: str, form_data: dict) -> dict:
    """Flatten a stored submission into the shape the API expects.

    Args:
        form_id:
            The OS2Forms submission id. Sent so the bevilling can be tied back
            to this submission, and so a repeat call is recognised.

        form_type:
            The webform id, sent as webform_id.

        form_data:
            The submission as the journalization view stores it — values under
            "data", submission metadata under "entity".

    Returns:
        A flat dictionary ready to post.

    Notes:
        The nesting is the difference between what is stored and what the API
        reads. Befordringssystemet asks for payload.get("webform_id") and
        payload.get("dato_for_foerste_koersel") at the top level, so a nested
        payload reads as entirely empty — every field missing, no error.

        "completed" becomes the bevilling's ansoegningsdato. Dug out
        defensively: a shape that does not match must not cost the bevilling,
        since the date can be corrected afterwards but a lost application
        cannot.
    """

    payload = dict(form_data.get("data") or {})

    payload["webform_id"] = form_type
    payload["form_id"] = form_id

    try:
        raw_completed = form_data["entity"]["completed"][0]["value"]
    except (KeyError, IndexError, TypeError):
        raw_completed = None

    completed = _unix_time(raw_completed)

    if completed is None:
        logger.warning(
            "Formular %s har ingen brugbar completed-dato - bevillingen oprettes uden ansøgningsdato",
            form_id,
        )
    else:
        payload["completed"] = completed

    return payload


def create_bevilling(cpr: str, payload: dict) -> dict:
    """Create the bevilling for one submission.

    Args:
        cpr:
            The student's CPR.

        payload:
            The flattened submission from build_payload.

    Returns:
        The API's JSON response. "status" is "created" or "already_exists".

    Raises:
        requests.HTTPError:
            If Befordringssystemet answers with an error status. The body is
            included, because it carries the real reason — an unmatched
            address, an unknown school — while the status code alone never
            says what to correct.
    """

    endpoint, api_key = _api()

    response = requests.post(
        f"{endpoint}/os2forms/create_bevilling/{cpr}",
        data=payload,
        headers={"X-API-Key": api_key},
        timeout=config.API_TIMEOUT,
    )

    if not response.ok:
        raise requests.HTTPError(
            f"{response.status_code} fra create_bevilling: {response.text}",
            response=response,
        )

    try:
        return response.json()
    except ValueError:
        return {"status": "ukendt", "raw": response.text}


def get_bevillinger_missing_esdh() -> list[dict]:
    """Bevillinger missing their ESDH key, their link, or both. Oldest first.

    Returns:
        A list of dictionaries with bevilling_id, cpr_elev, esdh_noegle and
        created_at. esdh_noegle is set on the rows that only need a link.

    Raises:
        requests.HTTPError:
            If Befordringssystemet answers with an error status.
    """

    endpoint, api_key = _api()

    response = requests.get(
        f"{endpoint}/bevilling/mangler_esdh",
        params={"maks_antal": config.ESDH_MAX_PER_RUN},
        headers={"X-API-Key": api_key},
        timeout=config.API_TIMEOUT,
    )

    if not response.ok:
        raise requests.HTTPError(
            f"{response.status_code} fra mangler_esdh: {response.text}",
            response=response,
        )

    return response.json()


def set_esdh_key(
    bevilling_id: int, esdh_noegle: str, esdh_url: str | None = None
) -> dict:
    """Write the resolved case key, and its link, onto a bevilling.

    Args:
        bevilling_id:
            The bevilling to update.

        esdh_noegle:
            The GO case id, e.g. "PPR-2026-123456-001".

        esdh_url:
            The resolved browser link, where GO gave one. Left out of the
            request when None, so the nightly run's backstop still sees the
            bevilling as unresolved and tries again.

    Returns:
        The API's JSON response.

    Raises:
        requests.HTTPError:
            If Befordringssystemet answers with an error status.

    Notes:
        Only this one field is sent. The update endpoint applies exactly what
        it is given (exclude_unset), so nothing else on the bevilling is
        touched — importantly not `final`, which the edit form sends to unlock
        a bevilling and which this process has no business changing.
    """

    endpoint, api_key = _api()

    fields: dict = {"esdh_noegle": esdh_noegle}

    if esdh_url:
        fields["esdh_url"] = esdh_url

    response = requests.put(
        f"{endpoint}/bevilling/{bevilling_id}",
        json=fields,
        headers={"X-API-Key": api_key},
        timeout=config.API_TIMEOUT,
    )

    if not response.ok:
        raise requests.HTTPError(
            f"{response.status_code} fra opdatering af esdh_noegle: {response.text}",
            response=response,
        )

    try:
        return response.json()
    except ValueError:
        return {"raw": response.text}


def get_adresseringsnavn(cpr: str) -> str | None:
    """The child's name as Befordringssystemet knows it, or None.

    MIDLERTIDIG. Fjernes i januar sammen med SharePoint-perioden — se
    helpers/config.py.

    Used for nothing but the SharePoint folder name, and that is the whole
    reason it is read HERE rather than taken from the submission. The citizen
    types their own spelling into the form; the frontend builds its link from
    Elev.adresseringsnavn. The two agree only if we use the same field they
    do, and a folder named after the citizen's spelling would be a folder the
    caseworker's link never reaches.

    Args:
        cpr:
            The child's CPR.

    Returns:
        The name, or None where stamdata has none to give. The caller decides
        what that means — here it means the submission cannot be filed, and
        saying so is better than inventing a folder name.

    Raises:
        requests.HTTPError:
            If Befordringssystemet answers with an error status.
    """

    endpoint, api_key = _api()

    response = requests.get(
        f"{endpoint}/citizen/stamdata/{cpr}",
        headers={"X-API-Key": api_key},
        timeout=config.API_TIMEOUT,
    )

    if not response.ok:
        raise requests.HTTPError(
            f"{response.status_code} fra stamdata: {response.text}",
            response=response,
        )

    stamdata = response.json()

    # The endpoint answers with the row itself, or a list holding it,
    # depending on how the service wraps it. Both shapes are accepted rather
    # than assumed, since a wrong guess here is a folder with the word "None"
    # in its name.
    if isinstance(stamdata, list):
        stamdata = stamdata[0] if stamdata else {}

    if not isinstance(stamdata, dict):
        return None

    navn = str(stamdata.get("adresseringsnavn") or "").strip()

    return navn or None
