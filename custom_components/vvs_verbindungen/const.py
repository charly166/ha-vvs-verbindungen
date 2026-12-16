"""Konstanten für die HA VVS Verbindungen Integration."""

DOMAIN = "vvs_verbindungen"

DEFAULT_NEARBY_RESULTS = 15
DEFAULT_NEARBY_DISTANCE = 2000  # Meter

JOURNEY_RESULTS = 3
MAX_JOURNEY_RESULTS = 30

# Filterbare Verkehrsmittel -> EFA-"MOT"-Codes (siehe _MOT_CATEGORY in api.py).
MODE_MOTS = {
    "bus": (5, 6, 7, 10, 17, 19, 20, 21),
    "ubahn": (2, 3, 4),
    "sbahn": (1,),
    "zug": (0, 13, 14, 15, 16, 18),
}

# VVS' eigener EFA-Server (dieselbe Schnittstelle, die auch efa.vvs.de/vvs
# als öffentliche Fahrplanauskunft-Website selbst nutzt). Bewusst statt
# v6.db.transport.rest gewählt, nachdem die zugrunde liegende DB-HAFAS-API
# dort abgeschaltet wurde (siehe README, Abschnitt "Datenquelle").
EFA_BASE_URL = "https://efa.vvs.de/vvs"

# Keine Entity-Plattformen: alle Bedienung läuft über die Karte, die per
# WebSocket-Befehle (websocket_api.py) mit der Integration spricht.
PLATFORMS: list[str] = []

CARD_FILENAME = "ha-vvs-verbindungen-card.js"
STATIC_BASE_PATH = f"/{DOMAIN}"

# Wird bei jeder inhaltlichen Änderung der Karte hochgezählt, siehe frontend.py.
CARD_VERSION = "21"
