"""WebSocket-Befehle, über die die Lovelace-Karte mit der Integration spricht.

Die gesamte Bedienung (Standort-Gerät und Zielhaltestelle wählen, Verbindung
suchen) läuft in der Karte selbst - es gibt keine Entities. Diese Befehle
sind die einzige Verbindung zwischen Karte und dem VVS-EFA-Client.
"""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from .api import VvsEfaClient, VvsEfaError, drop_departed, summarize_journey
from .const import (
    DEFAULT_NEARBY_DISTANCE,
    DEFAULT_NEARBY_RESULTS,
    DOMAIN,
    JOURNEY_RESULTS,
    MAX_JOURNEY_RESULTS,
    MODE_MOTS,
)

_LOGGER = logging.getLogger(__name__)

# EFA nennt alle Zeiten in deutscher Ortszeit, unabhängig von der HA-Zeitzone.
EFA_TIMEZONE = ZoneInfo("Europe/Berlin")


def _get_client(hass: HomeAssistant) -> VvsEfaClient | None:
    domain_data = hass.data.get(DOMAIN, {})
    return domain_data.get("client")


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/search_stops", vol.Required("query"): str}
)
@websocket_api.async_response
async def ws_search_stops(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    client = _get_client(hass)
    if client is None:
        connection.send_error(msg["id"], "not_configured", "Integration ist nicht eingerichtet.")
        return
    try:
        stops = await client.search_locations(msg["query"])
    except VvsEfaError as err:
        connection.send_error(msg["id"], "efa_error", str(err))
        return
    connection.send_result(msg["id"], {"stops": stops})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/nearby_stops",
        vol.Required("latitude"): vol.Coerce(float),
        vol.Required("longitude"): vol.Coerce(float),
    }
)
@websocket_api.async_response
async def ws_nearby_stops(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    client = _get_client(hass)
    if client is None:
        connection.send_error(msg["id"], "not_configured", "Integration ist nicht eingerichtet.")
        return
    try:
        stops = await client.nearby_stops(
            msg["latitude"],
            msg["longitude"],
            results=DEFAULT_NEARBY_RESULTS,
            distance=DEFAULT_NEARBY_DISTANCE,
        )
    except VvsEfaError as err:
        connection.send_error(msg["id"], "efa_error", str(err))
        return
    connection.send_result(msg["id"], {"stops": stops})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/search_journeys",
        vol.Required("origin_id"): str,
        vol.Required("destination_id"): str,
        vol.Optional("departure"): str,
        vol.Optional("count", default=JOURNEY_RESULTS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MAX_JOURNEY_RESULTS)
        ),
        vol.Optional("modes"): [vol.In(list(MODE_MOTS))],
    }
)
@websocket_api.async_response
async def ws_search_journeys(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    client = _get_client(hass)
    if client is None:
        connection.send_error(msg["id"], "not_configured", "Integration ist nicht eingerichtet.")
        return

    departure = datetime.fromisoformat(msg["departure"]) if msg.get("departure") else None

    count = msg["count"]
    modes = msg.get("modes")
    excluded_mots = tuple(
        mot for mode, mots in MODE_MOTS.items() if modes is not None and mode not in modes for mot in mots
    )

    try:
        journeys = await client.journeys(
            msg["origin_id"],
            msg["destination_id"],
            departure=departure,
            # Reserve: EFA liefert auch bereits abgefahrene bzw. frühere Fahrten,
            # die unten aussortiert werden.
            results=count + 3,
            excluded_mots=excluded_mots,
        )
    except VvsEfaError as err:
        connection.send_error(msg["id"], "efa_error", str(err))
        return

    connections = [summarize_journey(j) for j in journeys]
    # Ohne Wunschzeit zählt "jetzt": EFA liefert auch knapp verpasste Fahrten.
    connections = drop_departed(connections, departure or datetime.now(EFA_TIMEZONE))
    connection.send_result(
        msg["id"],
        {
            "connections": connections[:count],
            "has_more": len(connections) >= count and count < MAX_JOURNEY_RESULTS,
        },
    )


def async_register_commands(hass: HomeAssistant) -> None:
    """Registriert alle WebSocket-Befehle (nur einmal global nötig)."""
    websocket_api.async_register_command(hass, ws_search_stops)
    websocket_api.async_register_command(hass, ws_nearby_stops)
    websocket_api.async_register_command(hass, ws_search_journeys)
