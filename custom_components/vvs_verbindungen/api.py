"""Schlanker asynchroner Client für die VVS-eigene EFA-Schnittstelle (efa.vvs.de/vvs).

Es wird bewusst kein zusätzliches Python-Paket genutzt, sondern nur die in
Home Assistant ohnehin vorhandene aiohttp-Session, damit die Integration
keine externen Requirements benötigt.

Dies ist dieselbe Schnittstelle, die auch https://efa.vvs.de als öffentliche
Fahrplanauskunft-Website selbst verwendet - unauthentifiziert per HTTPS/JSON
erreichbar, live gegengeprüft (Stopfinder, Koordinatensuche, Trip-Anfrage).

Wichtig: Dies ist keine offiziell dokumentierte/lizenzierte Drittanbieter-API
(anders als z.B. die kostenpflichtige/registrierungspflichtige
EFA-JSON-API/TRIAS-API von MobiData BW für Baden-Württemberg), sondern die
interne Schnittstelle der VVS-Webseite selbst. Sie kann sich daher jederzeit
ohne Ankündigung ändern - siehe README, Abschnitt "Datenquelle".

Bekannte EFA-Eigenheit: Antworten enthalten für Namen mit Sonderzeichen
(ß, Umlaute) gelegentlich doppelt kodierte UTF-8-Bytes ("Mojibake", z.B.
"KriegsbergstraÃŸe" statt "Kriegsbergstraße"). `_fix_mojibake()` korrigiert
das best-effort, ohne bei unerwarteten Eingaben Fehler zu werfen.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import async_timeout
from aiohttp import ClientSession

from .const import DEFAULT_NEARBY_DISTANCE, EFA_BASE_URL

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = 20


class VvsEfaError(Exception):
    """Fehler bei der Kommunikation mit der VVS-EFA-Schnittstelle."""


def _fix_mojibake(value: str | None) -> str | None:
    if not value:
        return value
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return value


def _as_list(node: Any, singular_key: str | None = None) -> list[dict[str, Any]]:
    """Normalisiert EFAs Eigenheit, Listen mit nur einem Eintrag ohne Array
    zurückzugeben (teils sogar unter einem zusätzlichen Singular-Schlüssel)."""
    if node is None:
        return []
    if singular_key is not None and isinstance(node, dict) and singular_key in node:
        node = node[singular_key]
    if isinstance(node, list):
        return node
    if isinstance(node, dict):
        return [node]
    return []


# EFAs feste "MOT" (means of transport)-Typennummerierung, wie sie z.B. auch
# als Filter-Parameter (excludedMeans) in der Trip-Anfrage auftaucht. Wird
# genutzt, um pro Haltestelle anzuzeigen, welche Verkehrsmittel dort
# abfahren (wie auf vvs.de/efa.vvs.de selbst, wo die Haltestellenauswahl
# entsprechende kleine Icons neben jedem Treffer zeigt).
_MOT_CATEGORY: dict[int, str] = {
    0: "zug", 1: "sbahn", 2: "ubahn", 3: "stadtbahn", 4: "tram",
    5: "bus", 6: "bus", 7: "bus", 8: "seilbahn", 9: "schiff",
    10: "bus", 13: "zug", 14: "zug", 15: "zug", 16: "zug",
    17: "bus", 18: "zug", 19: "bus", 20: "bus", 21: "bus",
}


def _stop_modes(codes: str | None) -> list[str]:
    """Wandelt eine kommagetrennte MOT-Codeliste (z.B. "3,5,11") in eine
    deduplizierte Liste bekannter Kategorien um ("sonstige"/unbekannte
    Codes werden verworfen, da dafür kein sinnvolles Icon existiert)."""
    if not codes:
        return []
    result: list[str] = []
    for part in codes.split(","):
        part = part.strip()
        if not part.isdigit():
            continue
        category = _MOT_CATEGORY.get(int(part))
        if category and category not in result:
            result.append(category)
    return result


# Obergrenze für die Zusatzanfragen je Suche (Rücksicht auf den Betreiber).
MAX_CANCEL_CHECKS = 4


def _stop_attr(stop: dict[str, Any], name: str) -> str | None:
    for attr in stop.get("attrs") or []:
        if attr.get("name") == name:
            return attr.get("value")
    return None


class VvsEfaClient:
    """Kapselt die wenigen EFA-Endpunkte, die diese Integration braucht.

    Die Schnittstelle benötigt keine Authentifizierung. Aus Rücksicht auf den
    Betreiber werden Anfragen ausschließlich durch Standortänderung und
    Button-Druck ausgelöst, nie periodisch (siehe coordinator.py).
    """

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def _request(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        query = {"outputFormat": "JSON", **params}
        try:
            async with async_timeout.timeout(REQUEST_TIMEOUT):
                resp = await self._session.get(f"{EFA_BASE_URL}/{path}", params=query)
        except Exception as err:  # noqa: BLE001
            raise VvsEfaError(f"Anfrage an efa.vvs.de fehlgeschlagen: {err}") from err

        if resp.status != 200:
            raise VvsEfaError(f"efa.vvs.de antwortete mit Status {resp.status}")

        try:
            # EFA liefert den Content-Type "text/html", obwohl der Inhalt
            # JSON ist - content_type=None unterdrückt aiohttps deswegen
            # sonst ausgelöste ContentTypeError.
            return await resp.json(content_type=None)
        except Exception as err:  # noqa: BLE001
            raise VvsEfaError(f"Ungültige Antwort von efa.vvs.de: {err}") from err

    async def search_locations(self, query: str, *, results: int = 5) -> list[dict[str, Any]]:
        """Sucht Haltestellen anhand ihres Namens (für die Zielhaltestellen-Auswahl)."""
        data = await self._request(
            "XSLT_STOPFINDER_REQUEST",
            {"locationServerActive": 1, "type_sf": "any", "name_sf": query},
        )
        points = _as_list(data.get("stopFinder", {}).get("points"), singular_key="point")
        stops = [p for p in points if p.get("anyType") == "stop"][:results]
        return [
            {
                "id": stop["ref"]["id"],
                # "name" enthält den Ort ("Wendlingen (N), Bahnhof"),
                # "object" nur "Bahnhof".
                "name": _fix_mojibake(stop.get("name") or stop.get("object")),
                "modes": _stop_modes(stop.get("modes")),
            }
            for stop in stops
            if stop.get("ref", {}).get("id")
        ]

    async def nearby_stops(
        self, latitude: float, longitude: float, *, results: int = 5, distance: int | None = None
    ) -> list[dict[str, Any]]:
        """Liefert die nächstgelegenen Haltestellen zu einer Koordinate, nach Distanz sortiert."""
        data = await self._request(
            "XSLT_COORD_REQUEST",
            {
                "coord": f"{longitude}:{latitude}:WGS84[dd]",
                "coordListOutputFormat": "STRING",
                "max": results,
                "inclFilter": 1,
                "type_1": "STOP",
                "radius_1": distance or DEFAULT_NEARBY_DISTANCE,
            },
        )
        pins = _as_list(data.get("pins"))
        stops = [p for p in pins if p.get("type") == "STOP"]
        return [
            {
                "id": stop["id"],
                "name": _fix_mojibake(stop.get("desc")),
                "modes": _stop_modes(_stop_attr(stop, "STOP_MOT_LIST")),
            }
            for stop in stops
        ]

    async def journeys(
        self,
        origin_id: str,
        destination_id: str,
        *,
        departure: datetime | None = None,
        results: int = 5,
        excluded_mots: tuple[int, ...] = (),
    ) -> list[dict[str, Any]]:
        """Sucht Verbindungen zwischen zwei Haltestellen-IDs."""
        params: dict[str, Any] = {
            "coordOutputFormat": "WGS84",
            "type_origin": "stop",
            "name_origin": origin_id,
            "type_destination": "stop",
            "name_destination": destination_id,
            "itdTripDateTimeDepArr": "dep",
            "calcNumberOfTrips": results,
            # Ohne diesen Parameter liefert EFA nur den Sollfahrplan: keine
            # Verspätungen, Ausfälle oder Echtzeit-Hinweise.
            "useRealtime": 1,
        }
        if departure is not None:
            params["itdDate"] = departure.strftime("%Y%m%d")
            params["itdTime"] = departure.strftime("%H%M")
        if excluded_mots:
            params["excludedMeans"] = "checkbox"
            params.update({f"exclMOT_{mot}": 1 for mot in excluded_mots})
        data, scheduled = await asyncio.gather(
            self._request("XSLT_TRIP_REQUEST2", params),
            # Gleiche Suche nach Sollfahrplan: nur darin stehen ausgefallene
            # Fahrten noch (siehe _cancelled_trips).
            self._request("XSLT_TRIP_REQUEST2", {**params, "useRealtime": 0}),
            return_exceptions=True,
        )
        if isinstance(data, BaseException):
            raise data
        trips = _as_list(data.get("trips"))
        if isinstance(scheduled, BaseException):
            _LOGGER.warning("Sollfahrplan nicht abrufbar, Ausfälle fehlen ggf.: %s", scheduled)
            return trips
        cancelled = await self._cancelled_trips(_as_list(scheduled.get("trips")), trips)
        if cancelled:
            trips = sorted(trips + cancelled, key=_trip_departure)
        return trips

    async def _cancelled_trips(
        self, scheduled: list[dict[str, Any]], realtime: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Findet ausgefallene Fahrten.

        Die Echtzeit-Verbindungssuche lässt sie einfach weg. Fehlt eine Fahrt
        des Sollfahrplans dort, wird an den Abfahrtshaltestellen ihrer Etappen
        nachgesehen. Nur vom Abfahrtsmonitor bestätigte Ausfälle zählen - eine
        Fahrt kann auch aus anderen Gründen fehlen (z.B. verpasster Anschluss).
        """
        if not realtime:
            latest = None
        else:
            latest = max(_trip_departure(t) for t in realtime)
        known = {_trip_key(t) for t in realtime}
        missing = [
            t
            for t in scheduled
            if _trip_key(t) not in known and (latest is None or _trip_departure(t) <= latest)
        ][:MAX_CANCEL_CHECKS]

        boards: dict[tuple[str, str], list[dict[str, Any]]] = {}
        result = []
        for trip in missing:
            found = False
            for leg in _transit_legs(trip):
                stop_id, number, planned = _leg_key(leg)
                if not stop_id or not planned:
                    continue
                if (stop_id, planned) not in boards:
                    boards[(stop_id, planned)] = await self._departures(stop_id, planned)
                entry = next(
                    (d for d in boards[(stop_id, planned)] if _is_departure(d, number, planned)), None
                )
                if entry is None or not _is_cancelled(_status_tokens(entry)):
                    continue
                found = True
                leg["realtimeStatus"] = entry.get("realtimeStatus")
                hints = (entry.get("servingLine") or {}).get("hints")
                leg["hints"] = [{"infoText": h.get("content")} for h in _as_list(hints)]
            if found:
                result.append(trip)
        return result

    async def _departures(self, stop_id: str, planned: str) -> list[dict[str, Any]]:
        """Abfahrtsmonitor einer Haltestelle ab der geplanten Zeit."""
        when = datetime.fromisoformat(planned)
        try:
            data = await self._request(
                "XSLT_DM_REQUEST",
                {
                    "type_dm": "stop",
                    "name_dm": stop_id,
                    "mode": "direct",
                    "useRealtime": 1,
                    "itdDate": when.strftime("%Y%m%d"),
                    "itdTime": when.strftime("%H%M"),
                    "limit": 40,
                },
            )
        except VvsEfaError as err:
            _LOGGER.warning("Abfahrtsmonitor nicht abrufbar: %s", err)
            return []
        return _as_list(data.get("departureList"))


def _transit_legs(trip: dict[str, Any]) -> list[dict[str, Any]]:
    return [leg for leg in _as_list(trip.get("legs")) if not _is_walking_leg(leg.get("mode") or {})]


def _leg_key(leg: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(Abfahrtshaltestelle, Liniennummer, geplante Abfahrt) einer Etappe."""
    point = next((p for p in _as_list(leg.get("points")) if p.get("usage") == "departure"), {})
    return (
        (point.get("ref") or {}).get("id"),
        (leg.get("mode") or {}).get("number"),
        _point_datetime(point, realtime=False),
    )


def _trip_key(trip: dict[str, Any]) -> tuple:
    return tuple(_leg_key(leg)[1:] for leg in _transit_legs(trip))


def _trip_departure(trip: dict[str, Any]) -> str:
    legs = _transit_legs(trip)
    if not legs:
        return ""
    point = next((p for p in _as_list(legs[0].get("points")) if p.get("usage") == "departure"), {})
    return _point_datetime(point, realtime=True) or _point_datetime(point, realtime=False) or ""


def _is_departure(entry: dict[str, Any], number: str | None, planned: str) -> bool:
    dt = entry.get("dateTime") or {}
    try:
        when = datetime(*(int(dt[k]) for k in ("year", "month", "day", "hour", "minute")))
    except (KeyError, TypeError, ValueError):
        return False
    return (entry.get("servingLine") or {}).get("number") == number and when.isoformat() == planned


def _point_datetime(point: dict[str, Any], *, realtime: bool) -> str | None:
    dt = point.get("dateTime") or {}
    date_key, time_key = ("rtDate", "rtTime") if realtime else ("date", "time")
    date, time = dt.get(date_key), dt.get(time_key)
    if not date or not time:
        return None
    try:
        return datetime.strptime(f"{date} {time}", "%d.%m.%Y %H:%M").isoformat()
    except ValueError:
        return None


def _delay_minutes(planned: str | None, real: str | None) -> int:
    if not planned or not real or planned == real:
        return 0
    try:
        return round((datetime.fromisoformat(real) - datetime.fromisoformat(planned)).total_seconds() / 60)
    except ValueError:
        return 0


def _status_tokens(leg: dict[str, Any]) -> set[str]:
    """EFA liefert den Echtzeitstatus je nach Version als String, mit Leerzeichen
    getrennt oder als Liste (z.B. "MONITORED", "TRIP_CANCELLED")."""
    raw = leg.get("realtimeStatus")
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    return {str(token).upper() for token in (raw or [])}


def _is_cancelled(tokens: set[str]) -> bool:
    return any("CANCELLED" in token for token in tokens)


def _clean_text(text: Any, limit: int = 700) -> str:
    cleaned = " ".join(str(text or "").replace("\xa0", " ").split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _leg_notices(leg: dict[str, Any]) -> list[dict[str, Any]]:
    """Störungsmeldungen einer Etappe: kurze Echtzeit-Hinweise ("hints") und
    ausführliche Meldungen ("infos") mit Priorität."""
    notices: list[dict[str, Any]] = []
    hints = leg.get("hints")
    for hint in _as_list(hints, "hint") if hints else []:
        text = _clean_text(_fix_mojibake(hint.get("infoText")))
        if text:
            notices.append({"title": text, "text": "", "priority": "normal"})
    for info in _as_list(leg.get("infos")):
        body = info.get("infoText") if isinstance(info.get("infoText"), dict) else {}
        title = _clean_text(_fix_mojibake(info.get("infoLinkText") or body.get("subtitle")), 200)
        text = _clean_text(_fix_mojibake(body.get("content")))
        if title or text:
            notices.append(
                {
                    "title": title or text[:80],
                    "text": text if text != title else "",
                    "priority": str(info.get("priority") or "normal").lower(),
                }
            )
    return notices


def _is_walking_leg(mode: dict[str, Any]) -> bool:
    # Fußweg-Etappen (z.B. Umstieg zwischen zwei Bahnsteigen) haben zwar ein
    # "mode"-Objekt, aber weder Liniennamen noch -nummer.
    return mode.get("product") == "Fussweg" or not (mode.get("name") or mode.get("number"))


def _platform(point: dict[str, Any]) -> str | None:
    # EFA nennt das Echtzeit-Gleis "platformName" (nicht "platform") -
    # fällt auf das geplante Gleis zurück, falls (noch) keine Echtzeitdaten
    # für diesen Punkt vorliegen.
    return point.get("platformName") or point.get("plannedPlatformName")


def _leg_summary(leg: dict[str, Any]) -> dict[str, Any]:
    """Fasst eine einzelne Etappe (Leg) für die Detail-Ansicht der Route zusammen."""
    mode = leg.get("mode") or {}
    points = _as_list(leg.get("points"))
    departure_point = next((p for p in points if p.get("usage") == "departure"), {})
    arrival_point = next((p for p in points if p.get("usage") == "arrival"), {})

    if _is_walking_leg(mode):
        try:
            duration_minutes = int(leg["timeMinute"]) if leg.get("timeMinute") else None
        except (TypeError, ValueError):
            duration_minutes = None
        return {
            "walking": True,
            "duration_minutes": duration_minutes,
            "departure_stop": _fix_mojibake(departure_point.get("name")),
            "arrival_stop": _fix_mojibake(arrival_point.get("name")),
        }

    planned_departure = _point_datetime(departure_point, realtime=False)
    real_departure = _point_datetime(departure_point, realtime=True) or planned_departure
    planned_arrival = _point_datetime(arrival_point, realtime=False)
    real_arrival = _point_datetime(arrival_point, realtime=True) or planned_arrival

    tokens = _status_tokens(leg)
    cancelled = _is_cancelled(tokens)
    realtime = cancelled or "MONITORED" in tokens

    return {
        "walking": False,
        "cancelled": cancelled,
        "realtime": realtime,
        "notices": _leg_notices(leg),
        "line": mode.get("name") or mode.get("number"),
        "product": mode.get("product"),
        "direction": _fix_mojibake(mode.get("destination")),
        "departure_stop": _fix_mojibake(departure_point.get("name")),
        "departure": real_departure,
        "planned_departure": planned_departure,
        "departure_platform": _platform(departure_point),
        "planned_departure_platform": departure_point.get("plannedPlatformName"),
        "delay_minutes": _delay_minutes(planned_departure, real_departure),
        "arrival_stop": _fix_mojibake(arrival_point.get("name")),
        "arrival": real_arrival,
        "planned_arrival": planned_arrival,
        "arrival_platform": _platform(arrival_point),
        "planned_arrival_platform": arrival_point.get("plannedPlatformName"),
        "arrival_delay_minutes": _delay_minutes(planned_arrival, real_arrival),
    }


def drop_departed(connections: list[dict[str, Any]], earliest: datetime) -> list[dict[str, Any]]:
    """Entfernt Verbindungen, die vor "earliest" (Ortszeit) abgefahren sind.

    Maßgeblich ist die Echtzeit-Abfahrt: verspätete Fahrten bleiben sichtbar,
    bis sie tatsächlich weg sind. Die laufende Minute zählt noch mit."""
    limit = earliest.replace(second=0, microsecond=0, tzinfo=None).isoformat()
    return [c for c in connections if not c["departure"] or c["departure"] >= limit]


def summarize_journey(trip: dict[str, Any]) -> dict[str, Any]:
    """Fasst ein EFA-Trip-Objekt zu einer Timetable-Zeile samt Etappen-Details zusammen."""
    legs = [_leg_summary(leg) for leg in _as_list(trip.get("legs"))]
    transit_legs = [leg for leg in legs if not leg["walking"]]
    first_leg = transit_legs[0] if transit_legs else (legs[0] if legs else {})
    last_leg = transit_legs[-1] if transit_legs else (legs[-1] if legs else {})

    duration_minutes = None
    duration = trip.get("duration")
    if duration and ":" in duration:
        hours, minutes = duration.split(":")[:2]
        duration_minutes = int(hours) * 60 + int(minutes)

    notices: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for leg in transit_legs:
        for notice in leg.get("notices", []):
            key = (notice["title"], notice["text"])
            if key not in seen:
                seen.add(key)
                notices.append(notice)

    return {
        "cancelled": any(leg.get("cancelled") for leg in transit_legs),
        "realtime": any(leg.get("realtime") for leg in transit_legs),
        "notices": notices,
        "line": first_leg.get("line"),
        "product": first_leg.get("product"),
        "direction": first_leg.get("direction"),
        "departure": first_leg.get("departure"),
        "planned_departure": first_leg.get("planned_departure"),
        "delay_minutes": first_leg.get("delay_minutes", 0),
        "platform": first_leg.get("departure_platform"),
        "planned_platform": first_leg.get("planned_departure_platform"),
        "arrival": last_leg.get("arrival"),
        "planned_arrival": last_leg.get("planned_arrival"),
        "arrival_delay_minutes": last_leg.get("arrival_delay_minutes", 0),
        "duration_minutes": duration_minutes,
        "transfers": int(trip.get("interchange", 0) or 0),
        "lines": [leg["line"] for leg in transit_legs if leg.get("line")],
        "legs": legs,
    }
