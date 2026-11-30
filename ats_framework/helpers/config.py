"""Module for general configurations of the process"""

import os

MAX_RETRY = 10

# ----------------------
# Queue population settings
# ----------------------
MAX_CONCURRENCY = 100  # tune based on backend capacity
MAX_RETRIES = 3  # transient failure retries per item
RETRY_BASE_DELAY = 0.5  # seconds (exponential backoff)


# ----------------------
# Hvilke submissions kontrolleres
# ----------------------
# The three school-transport application forms. A submission to any of them is
# an application for kørsel and must become a bevilling in Befordringssystemet.
SUBMISSION_FORM_TYPES = (
    "ansoegning_om_koersel_med_skoleb",
    "ny_ansoegning_om_koersel_af_skol",
    "ny_ansoegning_om_midlertidig_koe",
)


# ----------------------
# How far back to look
# ----------------------
# THE MOST IMPORTANT SETTING IN THIS FILE.
#
# [RPA].[journalizing] holds every submission ever made to these forms. Without
# a cutoff the first run enqueues all of them and creates a bevilling for each
# — years of applications, every one of them landing on a caseworker's screen
# as new work.
#
# Set this to the moment the OS2Forms remote post handler is switched OFF.
# Before that moment OS2Forms creates the bevilling itself, and those rows
# carry no os2forms_id (the handler does not send one), so the duplicate guard
# in Befordringssystemet cannot recognise them — this process would create a
# second bevilling for every application already handled.
#
# Format: YYYY-MM-DD. The date itself is included.
EARLIEST_SUBMISSION_DATE = "2026-10-01"


# ----------------------
# Statuses that are skipped
# ----------------------
# A SECOND net under EARLIEST_SUBMISSION_DATE, not a replacement for it.
#
# Every submission handled before this process existed carries status
# 'Manual', so excluding it is an independent guard against the one mistake
# that matters here: a wrong cutoff date backfilling years of applications.
#
# Note the direction. This EXCLUDES a status rather than requiring one, and
# that is deliberate: if the journalization service renames a status or adds a
# state, this filter stops excluding and the run sees MORE rows — which the
# date cutoff and the os2forms_id guard then catch. An inclusion filter
# ('status must be Successful') would fail the other way and silently drop a
# citizen's application, which nothing downstream would ever notice.
#
# For the same reason the query treats a NULL status as "not excluded".
EXCLUDED_STATUSES = ("Manual",)


# ----------------------
# Check types
# ----------------------
# Each check contributes work items under its own prefix, so one workqueue
# serves all of them and process_item can dispatch on the type rather than
# guessing from the shape of the data. Named here because the prefix is part
# of the item reference and therefore part of the queue's dedup.
TYPE_CREATE_BEVILLING = "opret"
TYPE_ESDH_KEY = "esdh"

# MIDLERTIDIG, FJERNES I JANUAR — se SharePoint-afsnittet nedenfor.
TYPE_JOURNALISER = "journal"


# ----------------------
# ESDH-key-kontrollen
# ----------------------
# A bevilling created from an OS2Forms submission has no ESDH key — the
# submission does not know the GO case. The nightly run derives esdh_url FROM
# the key, so without one the bevilling never gets a link into its case
# either, and nobody can set it by hand.
#
# Cheap today (a handful of rows), but it grows with every new application, so
# the cap is here from the start: each row costs a GO lookup.
ESDH_MAX_PER_RUN = 100

# The RPA database environment the GO credentials are read from.
RPA_DB_ENV = "PROD"


# ----------------------
# JOURNALISERING I SHAREPOINT  —  MIDLERTIDIG, FJERNES I JANUAR
# ----------------------
# GetOrganized udskiftes med SBSYS. Mens det står på, er GO lukket, og
# go_journalisering journaliserer derfor ikke befordringsansøgningerne: de tre
# formularer er taget ud af dens HANDLE_FORMS. I perioden lægger denne proces
# bilagene i barnets egen mappe på Befordrings teamsite i stedet, hvorfra de
# senere flyttes manuelt over i SBSYS.
#
#     Delte dokumenter/Periode fra GO til SBSYS/<cpr>/
#
# Samme mapper som rpa-afgoerelsesbreve lægger afgørelsesbrevene i, og derfor
# skal CPR staves ens begge steder: ti cifre, ingen bindestreg.
#
# NÅR PERIODEN ER SLUT: sæt de tre formularer tilbage i go_journalisering og
# fjern hele denne kontrol — konstanterne her, TYPE_JOURNALISER,
# processes/sharepoint_journalisering.py, journaliserings-grenene i
# queue_handler og process_item, og journalizing.set_status. Resten af
# processen er urørt.
JOURNALISER_TIL_SHAREPOINT = True

SHAREPOINT_SITE_URL = "https://aarhuskommune.sharepoint.com"

SHAREPOINT_SITE_NAME = "BudgetogRegnskab-Samarbejdsprojekter-Befordring"

DOCUMENT_LIBRARY = "Delte dokumenter"

# Navnet står præcis som mappen hedder i SharePoint. Ændres det her, skal det
# ændres samme sted i rpa-afgoerelsesbreve.
PERIODE_FOLDER = "Periode fra GO til SBSYS"

# Certifikat-login til Graph. De fire variabler er allerede sat på robotterne
# — samme opsætning som rpa-afgoerelsesbreve og de øvrige SharePoint-processer.
SHAREPOINT_KWARGS = {
    "tenant": os.getenv("TENANT"),
    "client_id": os.getenv("CLIENT_ID"),
    "thumbprint": os.getenv("APPREG_THUMBPRINT"),
    "cert_path": os.getenv("GRAPH_CERT_PEM"),
    "site_url": f"{SHAREPOINT_SITE_URL}/",
    "site_name": SHAREPOINT_SITE_NAME,
    "document_library": DOCUMENT_LIBRARY,
}

# Statussen, som en journaliseret formular sættes til i
# [RPA].[journalizing].[Journalizing].
#
# 'Successful' er valgt, fordi go_journalisering kun samler rækker op med
# status 'New'. Uden den her ville januar begynde med en måneds efterslæb, som
# tjenesten ville forsøge at journalisere i et GO, der ikke findes mere.
#
# 'Manual' ville være mere ordret sandt, men står i EXCLUDED_STATUSES ovenfor
# og ville dermed afskære de samme ansøgninger fra at blive til bevillinger.
JOURNALISER_STATUS = "Successful"

# Statusser, der betyder "nogen har allerede arkiveret den her".
#
# Bemærk retningen: det her EKSKLUDERER de færdige frem for at kræve 'New', og
# det er med vilje — samme grund som EXCLUDED_STATUSES ovenfor. Et krav om
# 'New' er et inklusionsfilter, og det fejler den farlige vej: omdøber
# tjenesten sin startstatus, eller står den som NULL, ser vi nul rækker og
# holder lydløst op med at journalisere. Intet nedenfor opdager det —
# bevillingen oprettes alligevel af opret-kontrollen, og sagsbehandleren ser
# ansøgningen; kun bilagene mangler, og det opdager ingen.
#
# Den anden vej rundt er forskellen beskeden: journaliserer vi ved en fejl
# noget, der allerede ligger i GO, er prisen et dobbelt dokument i en mappe,
# et menneske alligevel skal flytte videre til SBSYS.
#
# 'Failed' er med vilje IKKE på listen. Det er ansøgninger, go_journalisering
# aldrig fik arkiveret, og de skal med.
#
# Ingen datogrænse. En optælling 30. november 2026 gav 596 'Successful' og 93
# 'Manual' — og ingen 'New', 'Failed' eller NULL overhovedet. Der er altså
# intet efterslæb at afgrænse imod.
JOURNALISER_FAERDIGE_STATUSSER = ("Successful", "Manual")

# 'InProgress' er den ene status, der kan betyde "nogen arbejder på den lige
# nu". Den kan den strengt taget ikke i perioden — de tre formularer er ude af
# go_journaliserings HANDLE_FORMS, så tjenesten rører dem ikke — men der er ét
# vindue: en række, der var undervejs præcis da formularerne blev taget ud.
# Samler vi den op med det samme, ender bilagene både i GO og i SharePoint.
#
# Derfor en frist. Er rækken ældre end det, har ingen rørt den, og så skal den
# med: en tjeneste, der er død midt i en journalisering, efterlader netop en
# sådan række, og den bliver ellers aldrig arkiveret nogen steder.
#
# Samme fremgangsmåde som go_journalisering selv bruger til sine egne
# gentagelser (last_time_modified < DATEADD(MINUTE, -N, GETDATE())).
JOURNALISER_IGANG_STATUS = "InProgress"
JOURNALISER_IGANG_MINUTTER = 30


# ----------------------
# Timeouts
# ----------------------
# Generous: the create call resolves an address and a school, and a slow answer
# is better than a retry that risks a second bevilling.
API_TIMEOUT = 60
DB_TIMEOUT = 60
