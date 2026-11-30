"""Reading submissions from the journalization database.

What this reads, and what it deliberately does not:

    [RPA].[journalizing].[view_Journalizing] is a PUBLISHED VIEW. The tables
    behind it belong to the journalization service and carry its own state
    machine — status transitions, attempt counts, the response JSON it writes
    as it goes. Those are its internals and are not read here.

    The view answers one question: which submissions exist. That is a fact
    about the world rather than about their process, which is why it is safe
    to depend on. service-tandplejen-procesoverblik reads it the same way.

Status is deliberately NOT filtered on:

    A bevilling does not depend on the journalization having succeeded. They
    are separate obligations — the bevilling is a citizen's application that a
    caseworker must act on, the journalization is a records-management duty.

    Filtering on status would also mean adopting their status vocabulary: if
    'Successful' were renamed or a state added, this process would quietly
    stop seeing applications. Worse, a bug on their side would silently
    withhold citizens' applications from caseworkers, invisible from both
    sides.

That holds for the bevilling check. The journalization check is the exception,
and a TEMPORARY one:

    While GetOrganized is being replaced by SBSYS the three transport forms
    are out of go_journalisering's HANDLE_FORMS, so nothing else is going to
    journalize them. This process does it instead, and then it DOES have to
    read their status and write it back - the status is the only record of
    whether anyone has filed a submission, and marking a row handled is what
    stops the service replaying a month of backlog into a GO that no longer
    exists once the forms go back in.

    It reads that status the same way the bevilling query does, though: by
    EXCLUDING the finished ones rather than requiring 'New'. Requiring a
    status would fail the dangerous way - see _SELECT_UJOURNALISEREDE.

    So get_new_submissions and set_status deliberately break the rule above.
    They go away with the rest of the SharePoint period - see
    helpers/config.py.
"""

import json
import logging
import os
import re

import pyodbc

from ats_framework.helpers import config

logger = logging.getLogger(__name__)


# form_submitted_date rather than anything status-derived: it is when the
# citizen applied, which is the only date this process has an opinion about.
_SELECT_FORMULARER = f"""
    SELECT
        form_id,
        form_type,
        form_data,
        CAST(form_submitted_date AS datetime) AS form_submitted_date
    FROM
        [RPA].[journalizing].[view_Journalizing]
    WHERE
        form_type IN ({", ".join("?" for _ in config.SUBMISSION_FORM_TYPES)})
    AND form_submitted_date >= ?
    /* ISNULL so a row with no status is KEPT. Written plainly as
       "status <> 'Manual'" the comparison would be UNKNOWN for NULL and the
       row would be dropped — turning a guard that is meant to fail open into
       one that silently discards applications. */
    AND ISNULL(status, N'') NOT IN ({", ".join("?" for _ in config.EXCLUDED_STATUSES)})
    ORDER BY
        form_submitted_date ASC
"""


def _connection_string() -> str:
    """The journalizing database connection string from the environment."""

    # Both spellings: .env.example declares DBConnectionString, while the
    # deployed services set it uppercase. Windows does not care, Linux does,
    # and this runs on both.
    conn_string = os.getenv("DBCONNECTIONSTRINGPROD")

    if not conn_string:
        raise OSError("DBCONNECTIONSTRINGPROD is not set in the environment")

    return conn_string


def get_submissions() -> list[dict]:
    """Every submission to the three transport forms since the cutoff.

    Returns:
        A list of dictionaries with form_id, form_type, form_data (parsed) and
        form_submitted_date (ISO string).

    Notes:
        Submissions whose form_data will not parse are skipped with an error
        log rather than taking the whole run down. One malformed row must not
        stop the other applications from reaching caseworkers.
    """

    params = [
        *config.SUBMISSION_FORM_TYPES,
        config.EARLIEST_SUBMISSION_DATE,
        *config.EXCLUDED_STATUSES,
    ]

    with pyodbc.connect(_connection_string(), timeout=config.DB_TIMEOUT) as conn:
        cursor = conn.cursor()
        cursor.execute(_SELECT_FORMULARER, params)
        columns = [kolonne[0] for kolonne in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    submissions = []

    for row in rows:
        try:
            form_data = json.loads(row["form_data"])
        except (TypeError, ValueError) as error:
            logger.error(
                "Springer formular %s over - form_data kunne ikke læses: %s",
                row.get("form_id"),
                error,
            )
            continue

        submissions.append(
            {
                "form_id": str(row["form_id"]),
                "form_type": row["form_type"],
                "form_data": form_data,
                "form_submitted_date": str(row["form_submitted_date"]),
            }
        )

    logger.info(
        "Fandt %d formular(er) af typerne %s indsendt %s eller senere (status %s springes over)",
        len(submissions),
        ", ".join(config.SUBMISSION_FORM_TYPES),
        config.EARLIEST_SUBMISSION_DATE,
        ", ".join(config.EXCLUDED_STATUSES),
    )

    return submissions


# ---------------------------------------------------------------------------
# MIDLERTIDIG: journalisering i SharePoint. Fjernes i januar - se config.
# ---------------------------------------------------------------------------

# Excludes what is finished rather than requiring 'New', for the same reason
# the query above excludes rather than requires - and with the same ISNULL, so
# a row with no status is KEPT rather than silently dropped by an UNKNOWN
# comparison. An inclusion filter would fail the dangerous way here: nothing
# downstream notices unfiled documents, because the bevilling is created by a
# different check and the caseworker sees the application either way.
#
# No date cutoff. A count on 30 November 2026 found 596 'Successful' and 93
# 'Manual' and nothing else at all - no 'New', no 'Failed', no NULL - so there
# is no backlog for a cutoff to guard against.
_SELECT_UJOURNALISEREDE = f"""
    SELECT
        form_id,
        form_type,
        form_data
    FROM
        [RPA].[journalizing].[view_Journalizing]
    WHERE
        form_type IN ({", ".join("?" for _ in config.SUBMISSION_FORM_TYPES)})
    AND ISNULL(status, N'') NOT IN ({", ".join("?" for _ in config.JOURNALISER_FAERDIGE_STATUSSER)})
    /* A row somebody may be working on RIGHT NOW is left alone until it has
       sat still for a while - otherwise a submission caught mid-flight at the
       switchover gets filed twice, once in GO and once in SharePoint. Past
       that, nobody is working on it: a service that died mid-journalization
       leaves exactly this row, and it is otherwise never filed anywhere.

       ISNULL on the timestamp for the same reason as on the status: a NULL
       comparison is UNKNOWN and would drop the row silently. Treated as old,
       so it is kept. */
    AND (
            ISNULL(status, N'') <> ?
         OR ISNULL(last_time_modified, '1900-01-01') < DATEADD(MINUTE, -?, GETDATE())
        )
    ORDER BY
        form_submitted_date ASC
"""


# The stored procedure that owns a form's status is named per webform in the
# journalization service's own metadata, so it is read rather than assumed.
_SELECT_STATUS_SP = """
    SELECT
        spUpdateProcessStatus
    FROM
        [RPA].[journalizing].[Metadata]
    WHERE
        os2formWebformId = ?
"""


# A stored procedure name cannot be a query parameter - it is an identifier,
# so it has to be interpolated. The value comes from our own Metadata table
# rather than from anything a citizen touches, but interpolating an unchecked
# identifier is how injections happen, so the shape is verified first.
_SP_NAVN = re.compile(r"^[A-Za-z0-9_\.\[\]]+$")


def get_new_submissions() -> list[dict]:
    """Submissions to the three forms that nobody has journalized yet.

    Returns:
        A list of dictionaries with form_id, form_type and form_data (parsed).

    Notes:
        Status IS filtered on here, unlike get_submissions - see the module
        docstring for why this one is the exception.

        A row whose form_data will not parse is skipped with an error log
        rather than taking the run down, exactly as in get_submissions.
    """

    params = [
        *config.SUBMISSION_FORM_TYPES,
        *config.JOURNALISER_FAERDIGE_STATUSSER,
        config.JOURNALISER_IGANG_STATUS,
        config.JOURNALISER_IGANG_MINUTTER,
    ]

    with pyodbc.connect(_connection_string(), timeout=config.DB_TIMEOUT) as conn:
        cursor = conn.cursor()
        cursor.execute(_SELECT_UJOURNALISEREDE, params)
        columns = [kolonne[0] for kolonne in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    submissions = []

    for row in rows:
        try:
            form_data = json.loads(row["form_data"])
        except (TypeError, ValueError) as error:
            logger.error(
                "Springer formular %s over - form_data kunne ikke laeses: %s",
                row.get("form_id"),
                error,
            )
            continue

        submissions.append(
            {
                "form_id": str(row["form_id"]),
                "form_type": row["form_type"],
                "form_data": form_data,
            }
        )

    logger.info(
        "Fandt %d ujournaliseret(e) formular(er) (status %s springes over)",
        len(submissions),
        ", ".join(config.JOURNALISER_FAERDIGE_STATUSSER),
    )

    return submissions


def set_status(form_id: str, form_type: str, status: str) -> None:
    """Set a form's status through the journalization service's own procedure.

    Args:
        form_id:
            The submission's id.

        form_type:
            Its webform id, which is what names the procedure.

        status:
            The status to write - see config.JOURNALISER_STATUS.

    Raises:
        RuntimeError:
            Where the webform has no procedure configured, or the configured
            name is not a plain identifier. Writing the status is what stops
            the submission being journalized a second time in January, so
            failing to write it must not pass silently.

    Notes:
        The procedure takes @Status and @form_id, the same two arguments
        go_journalisering passes it.
    """

    with pyodbc.connect(_connection_string(), timeout=config.DB_TIMEOUT) as conn:
        cursor = conn.cursor()
        cursor.execute(_SELECT_STATUS_SP, [form_type])
        row = cursor.fetchone()

        sp_navn = (row[0] if row else None) or ""

        if not sp_navn:
            raise RuntimeError(
                f"Ingen spUpdateProcessStatus er sat op for webformularen "
                f"{form_type!r} i [RPA].[journalizing].[Metadata]."
            )

        if not _SP_NAVN.match(sp_navn):
            raise RuntimeError(
                f"Procedurenavnet {sp_navn!r} for {form_type!r} ser ikke ud "
                "som et procedurenavn og bruges ikke."
            )

        cursor.execute(f"EXEC {sp_navn} @Status = ?, @form_id = ?", [status, form_id])
        conn.commit()

    logger.info("Satte status %s paa formular %s via %s", status, form_id, sp_navn)
