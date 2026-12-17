#!/usr/bin/env python3
"""Weather Agent: scheduled weather briefings using Open-Meteo, Groq and Gmail."""

from __future__ import annotations

import argparse
import datetime as dt
import email.message
import getpass
import html
import json
import math
import os
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from email.utils import formatdate
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


GROQ_BASE = "https://api.groq.com/openai/v1"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
STATE_FILE = Path.home() / ".weather_agent_state.json"

HTTP_TIMEOUT = 25
GPS_WAIT_SECONDS = 30
MAX_LOCATION_ACCURACY_M = 100.0


WEATHER_CODES = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
}


# ---------------------------------------------------------
# GENERAL UTILITIES
# ---------------------------------------------------------

def log(message: str) -> None:
    stamp = dt.datetime.now().astimezone().strftime(
        "%Y-%m-%d %H:%M:%S %Z"
    )
    print(f"[{stamp}] {message}", flush=True)


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = HTTP_TIMEOUT,
) -> dict[str, Any]:

    data = (
        None
        if payload is None
        else json.dumps(payload).encode("utf-8")
    )

    # Descriptive User-Agent and JSON headers.
    # This may help with services that reject Python's default User-Agent.
    request_headers = {
        "User-Agent": "WeatherTravelAgent/1.0",
        "Accept": "application/json",
    }

    if headers:
        request_headers.update(headers)

    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=request_headers,
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=timeout,
        ) as response:
            raw = response.read().decode("utf-8")

        parsed = json.loads(raw)

        if not isinstance(parsed, dict):
            raise RuntimeError(
                "The API returned an unexpected JSON response."
            )

        return parsed

    except urllib.error.HTTPError as exc:
        body = exc.read().decode(
            "utf-8",
            errors="replace",
        )

        try:
            detail = (
                json.loads(body)
                .get("error", {})
                .get("message")
                or body
            )
        except (ValueError, AttributeError):
            detail = body

        raise RuntimeError(
            f"HTTP {exc.code}: {str(detail)[:500]}"
        ) from None

    except urllib.error.URLError as exc:
        hostname = urllib.parse.urlsplit(url).hostname
        raise RuntimeError(
            f"Network error contacting {hostname}: {exc.reason}"
        ) from None

    except (TimeoutError, socket.timeout):
        hostname = urllib.parse.urlsplit(url).hostname
        raise RuntimeError(
            f"Request timed out contacting {hostname}."
        ) from None

    except json.JSONDecodeError:
        raise RuntimeError(
            "The API returned invalid JSON."
        ) from None


def parse_coordinate(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"The location provider returned an invalid {label}."
        ) from None

    limit = 90.0 if label == "latitude" else 180.0

    if not math.isfinite(number) or not -limit <= number <= limit:
        raise RuntimeError(
            f"The location provider returned an out-of-range {label}."
        )

    return number


# ---------------------------------------------------------
# LOCATION PROVIDERS
# ---------------------------------------------------------

def location_from_environment() -> dict[str, Any]:
    lat_text = os.getenv(
        "WEATHER_LATITUDE", ""
    ).strip()

    lon_text = os.getenv(
        "WEATHER_LONGITUDE", ""
    ).strip()

    if not lat_text and not lon_text:
        raise RuntimeError(
            "WEATHER_LATITUDE and WEATHER_LONGITUDE are not configured."
        )

    if not lat_text or not lon_text:
        raise RuntimeError(
            "Set both WEATHER_LATITUDE and WEATHER_LONGITUDE."
        )

    return {
        "latitude": parse_coordinate(
            lat_text, "latitude"
        ),
        "longitude": parse_coordinate(
            lon_text, "longitude"
        ),
        "accuracy_m": None,
        "source": "user-configured coordinates",
    }


def location_from_ip() -> dict[str, Any]:
    providers = (
        ("https://ipapi.co/json/", "ipapi"),
        ("https://ipwho.is/", "ipwho"),
        ("https://ipinfo.io/json", "ipinfo"),
    )
    errors = []

    for url, provider_name in providers:
        try:
            data = http_json(url)

            if provider_name == "ipinfo":
                location = str(data.get("loc", "")).split(",", 1)
                latitude = location[0] if len(location) == 2 else None
                longitude = location[1] if len(location) == 2 else None
            else:
                latitude = data.get("latitude")
                longitude = data.get("longitude")

            if (
                data.get("error")
                or data.get("success") is False
                or latitude is None
                or longitude is None
            ):
                raise RuntimeError(
                    "IP location service did not return coordinates."
                )

            return {
                "latitude": parse_coordinate(
                    latitude, "latitude"
                ),
                "longitude": parse_coordinate(
                    longitude, "longitude"
                ),
                "accuracy_m": None,
                "source": (
                    "Approximate IP location "
                    "(not GPS; may identify only the city or region)"
                ),
            }
        except Exception as exc:
            errors.append(f"{provider_name}: {exc}")

    raise RuntimeError(
        "IP location is unavailable: " + "; ".join(errors)
    )


def location_from_gpsd() -> dict[str, Any]:
    host = os.getenv(
        "GPSD_HOST", "127.0.0.1"
    )

    try:
        port = int(
            os.getenv("GPSD_PORT", "2947")
        )

        with socket.create_connection(
            (host, port),
            timeout=5,
        ) as sock:

            sock.settimeout(1.0)

            sock.sendall(
                b'{"class":"WATCH","enable":true,"json":true}\n'
            )

            deadline = (
                time.monotonic() + GPS_WAIT_SECONDS
            )

            buffer = b""

            while time.monotonic() < deadline:
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue

                if not chunk:
                    break

                buffer += chunk

                while b"\n" in buffer:
                    line, buffer = buffer.split(
                        b"\n", 1
                    )

                    try:
                        obj = json.loads(
                            line.decode(
                                "utf-8",
                                errors="ignore",
                            )
                        )
                    except ValueError:
                        continue

                    if (
                        obj.get("class") != "TPV"
                        or int(obj.get("mode", 0)) < 2
                    ):
                        continue

                    lat = parse_coordinate(
                        obj.get("lat"),
                        "latitude",
                    )

                    lon = parse_coordinate(
                        obj.get("lon"),
                        "longitude",
                    )

                    accuracy = None

                    if (
                        obj.get("epx") is not None
                        and obj.get("epy") is not None
                    ):
                        accuracy = math.hypot(
                            float(obj["epx"]),
                            float(obj["epy"]),
                        )

                        if accuracy > MAX_LOCATION_ACCURACY_M:
                            raise RuntimeError(
                                f"GPS accuracy is too low: "
                                f"{accuracy:.0f} m."
                            )

                    return {
                        "latitude": lat,
                        "longitude": lon,
                        "accuracy_m": accuracy,
                        "source": f"GPSD ({host}:{port})",
                    }

    except RuntimeError:
        raise

    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"GPSD unavailable: {exc}"
        ) from None

    raise RuntimeError(
        f"No GPS fix received within {GPS_WAIT_SECONDS} seconds."
    )


def location_from_geoclue() -> dict[str, Any]:
    try:
        client_out = subprocess.run(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                "org.freedesktop.GeoClue2",
                "--object-path",
                "/org/freedesktop/GeoClue2/Manager",
                "--method",
                "org.freedesktop.GeoClue2.Manager.GetClient",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    except FileNotFoundError:
        raise RuntimeError(
            "gdbus is not installed."
        ) from None

    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "GeoClue did not respond in time."
        ) from None

    if client_out.returncode:
        raise RuntimeError(
            (
                client_out.stderr
                or client_out.stdout
                or "Could not create GeoClue client"
            ).strip()[:400]
        )

    match = re.search(
        r"(/org/freedesktop/GeoClue2/Client/[^'(),\s]+)",
        client_out.stdout,
    )

    if not match:
        raise RuntimeError(
            "Could not read GeoClue client path."
        )

    client = match.group(1)

    def call(
        method: str,
        *args: str,
        timeout: int = 12,
    ) -> str:

        command = [
            "gdbus",
            "call",
            "--system",
            "--dest",
            "org.freedesktop.GeoClue2",
            "--object-path",
            client,
            "--method",
            method,
            *args,
        ]

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
            )

        except subprocess.TimeoutExpired:
            raise RuntimeError(
                "GeoClue request timed out."
            ) from None

        if result.returncode:
            raise RuntimeError(
                (
                    result.stderr
                    or result.stdout
                    or "GeoClue request failed"
                ).strip()[:400]
            )

        return result.stdout.strip()

    try:
        call(
            "org.freedesktop.DBus.Properties.Set",
            "org.freedesktop.GeoClue2.Client",
            "DesktopId",
            "<'weather-agent'>",
        )

        call(
            "org.freedesktop.DBus.Properties.Set",
            "org.freedesktop.GeoClue2.Client",
            "RequestedAccuracyLevel",
            "<uint32 8>",
        )

        call(
            "org.freedesktop.GeoClue2.Client.Start"
        )

        deadline = time.monotonic() + 35
        last_error = "No location available yet."

        while time.monotonic() < deadline:
            try:
                loc_out = call(
                    "org.freedesktop.DBus.Properties.Get",
                    "org.freedesktop.GeoClue2.Client",
                    "Location",
                )

                loc_match = re.search(
                    r"objectpath '([^']+)'",
                    loc_out,
                )

                if not loc_match:
                    time.sleep(1)
                    continue

                location_path = loc_match.group(1)

                props = subprocess.run(
                    [
                        "gdbus",
                        "call",
                        "--system",
                        "--dest",
                        "org.freedesktop.GeoClue2",
                        "--object-path",
                        location_path,
                        "--method",
                        "org.freedesktop.DBus.Properties.GetAll",
                        "org.freedesktop.GeoClue2.Location",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

                if props.returncode:
                    last_error = (
                        props.stderr
                        or "Unable to read GeoClue coordinates"
                    ).strip()[:300]

                    time.sleep(1)
                    continue

                output = props.stdout

                lat_match = re.search(
                    r"'Latitude':\s*<([-+0-9.eE]+)>",
                    output,
                )

                lon_match = re.search(
                    r"'Longitude':\s*<([-+0-9.eE]+)>",
                    output,
                )

                acc_match = re.search(
                    r"'Accuracy':\s*<([-+0-9.eE]+)>",
                    output,
                )

                if not (
                    lat_match
                    and lon_match
                    and acc_match
                ):
                    last_error = (
                        "GeoClue did not report coordinates and accuracy."
                    )
                    time.sleep(1)
                    continue

                lat = parse_coordinate(
                    lat_match.group(1),
                    "latitude",
                )

                lon = parse_coordinate(
                    lon_match.group(1),
                    "longitude",
                )

                accuracy = float(
                    acc_match.group(1)
                )

                if (
                    not math.isfinite(accuracy)
                    or accuracy <= 0
                    or accuracy > MAX_LOCATION_ACCURACY_M
                ):
                    raise RuntimeError(
                        f"GeoClue accuracy is {accuracy:.0f} m; "
                        f"maximum accepted is "
                        f"{MAX_LOCATION_ACCURACY_M:.0f} m."
                    )

                return {
                    "latitude": lat,
                    "longitude": lon,
                    "accuracy_m": accuracy,
                    "source": "Linux GeoClue",
                }

            except RuntimeError as exc:
                last_error = str(exc)

                if "accuracy is" in last_error:
                    raise

                time.sleep(1)

        raise RuntimeError(
            f"GeoClue location unavailable: {last_error}"
        )

    finally:
        try:
            call(
                "org.freedesktop.GeoClue2.Client.Stop",
                timeout=5,
            )
        except Exception:
            pass


def get_current_location() -> dict[str, Any]:
    providers = [
        location_from_environment,
        location_from_ip,
    ]

    if not sys.platform.startswith("win"):
        providers.extend([
            location_from_gpsd,
            location_from_geoclue,
        ])

    errors = []

    for provider in providers:
        try:
            result = provider()

            accuracy = result.get("accuracy_m")

            if accuracy is not None:
                log(
                    f"Location acquired from {result['source']} "
                    f"(accuracy: {accuracy:.0f} m)."
                )
            else:
                log(
                    f"Location acquired from {result['source']} "
                    "(accuracy not guaranteed)."
                )

            return result

        except Exception as exc:
            errors.append(
                f"- {provider.__name__}: {exc}"
            )

    raise RuntimeError(
        "Could not determine location.\n"
        "Allow internet access for approximate IP location or "
        "configure WEATHER_LATITUDE and WEATHER_LONGITUDE "
        "in your environment.\n"
        + "\n".join(errors)
    )


# ---------------------------------------------------------
# WEATHER DATA
# ---------------------------------------------------------

def get_weather(
    location: dict[str, Any],
) -> dict[str, Any]:

    params = {
        "latitude": f"{location['latitude']:.7f}",
        "longitude": f"{location['longitude']:.7f}",

        "current": ",".join([
            "temperature_2m",
            "relative_humidity_2m",
            "apparent_temperature",
            "is_day",
            "precipitation",
            "rain",
            "showers",
            "snowfall",
            "weather_code",
            "cloud_cover",
            "wind_speed_10m",
            "wind_direction_10m",
            "wind_gusts_10m",
        ]),

        "hourly": ",".join([
            "precipitation_probability",
            "precipitation",
            "temperature_2m",
            "weather_code",
            "wind_gusts_10m",
        ]),

        "forecast_hours": "12",
        "timezone": "auto",
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
        "cell_selection": "land",
    }

    url = (
        OPEN_METEO_URL
        + "?"
        + urllib.parse.urlencode(params)
    )

    data = http_json(url)

    if (
        "current" not in data
        or "latitude" not in data
        or "longitude" not in data
    ):
        raise RuntimeError(
            "Open-Meteo did not return expected weather fields."
        )

    data["_requested_coordinates"] = {
        "latitude": location["latitude"],
        "longitude": location["longitude"],
    }

    data["_location_accuracy_m"] = location.get(
        "accuracy_m"
    )

    data["_location_source"] = location.get(
        "source"
    )

    return data


# ---------------------------------------------------------
# GROQ MODEL DISCOVERY
# ---------------------------------------------------------

def is_chat_model(model_id: str) -> bool:
    name = model_id.lower()

    excluded = (
        "whisper",
        "tts",
        "speech",
        "orpheus",
        "guard",
        "safeguard",
        "embedding",
        "moderation",
    )

    return bool(model_id) and not any(
        word in name for word in excluded
    )


def groq_headers(
    api_key: str,
) -> dict[str, str]:

    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def list_groq_models(
    api_key: str,
) -> list[dict[str, Any]]:

    response = http_json(
        GROQ_BASE + "/models",
        headers=groq_headers(api_key),
    )

    models = response.get("data")

    if not isinstance(models, list):
        raise RuntimeError(
            "Groq model-list response did not contain a model list."
        )

    return [
        model
        for model in models
        if isinstance(model, dict)
        and is_chat_model(
            str(model.get("id", ""))
        )
    ]


def test_groq_model(
    api_key: str,
    model_id: str,
) -> tuple[bool, str]:

    try:
        result = http_json(
            GROQ_BASE + "/chat/completions",
            method="POST",
            headers=groq_headers(api_key),

            payload={
                "model": model_id,
                "messages": [
                    {
                        "role": "user",
                        "content": "Reply with the word OK.",
                    }
                ],
                "max_completion_tokens": 48,
                "temperature": 0,
            },

            timeout=35,
        )

        choices = result.get("choices") or []

        content = (
            choices[0]
            .get("message", {})
            .get("content")
            if choices
            else None
        )

        if not isinstance(content, str) or not content.strip():
            return (
                False,
                "API responded, but returned no message text",
            )

        return True, "working"

    except Exception as exc:
        return False, str(exc)[:200]


def scan_groq_models(
    api_key: str,
) -> tuple[list[str], list[tuple[str, str]]]:

    models = list_groq_models(api_key)

    ids = sorted({
        str(model.get("id"))
        for model in models
        if model.get("id")
    })

    if not ids:
        raise RuntimeError(
            "No chat-capable models were listed for this Groq API key."
        )

    log(
        f"Groq lists {len(ids)} chat-capable models. "
        "Testing each model..."
    )

    good = []
    bad = []

    for index, model_id in enumerate(ids, 1):
        print(
            f"  [{index}/{len(ids)}] {model_id} ... ",
            end="",
            flush=True,
        )

        ok, message = test_groq_model(
            api_key,
            model_id,
        )

        if ok:
            good.append(model_id)
            print("working")
        else:
            bad.append(
                (model_id, message)
            )
            print(
                f"not verified ({message})"
            )

        time.sleep(0.15)

    log(
        f"Model check complete: {len(good)} working; "
        f"{len(bad)} failed or not chat-compatible."
    )

    return good, bad


def choose_model(
    api_key: str,
    working_models: list[str],
) -> str:

    configured = os.getenv(
        "GROQ_MODEL", ""
    ).strip()

    if configured:
        if configured not in working_models:
            raise RuntimeError(
                f"GROQ_MODEL={configured!r} was not verified. "
                "Choose a model from the verified model list."
            )

        return configured

    preference = [
        "llama-3.3-70b-versatile",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "llama-3.1-8b-instant",
    ]

    for preferred in preference:
        if preferred in working_models:
            return preferred

    if not working_models:
        raise RuntimeError(
            "No Groq model passed the chat-completion health check."
        )

    return working_models[0]


# ---------------------------------------------------------
# AI WEATHER RECOMMENDATIONS
# ---------------------------------------------------------

def strip_emoji(text: str) -> str:
    kept = []

    for char in text:
        cp = ord(char)

        if (
            unicodedata.category(char) == "So"
            or 0x1F000 <= cp <= 0x1FAFF
            or 0x2600 <= cp <= 0x27BF
        ):
            continue

        kept.append(char)

    return "".join(kept)


def groq_recommendations(
    api_key: str,
    model: str,
    weather: dict[str, Any],
    mode: str,
    fallback_models: list[str] | None = None,
) -> str:

    current = weather.get("current", {})
    hourly = weather.get("hourly", {})

    summary = {
        "api_current_conditions": current,
        "next_12_hour_forecast": hourly,

        "location": {
            "requested_coordinates": weather.get(
                "_requested_coordinates"
            ),

            "weather_grid_coordinates": {
                "latitude": weather.get("latitude"),
                "longitude": weather.get("longitude"),
            },

            "grid_elevation_m": weather.get("elevation"),
            "timezone": weather.get("timezone"),

            "location_accuracy_m": weather.get(
                "_location_accuracy_m"
            ),

            "location_source": weather.get(
                "_location_source"
            ),
        },

        "weather_code_descriptions": WEATHER_CODES,

        "travel_mode": (
            mode or "general outdoor travel"
        ),
    }

    system = (
        "You are a careful outdoor travel weather assistant. "
        "Base every claim only on the supplied forecast data. "
        "Do not invent conditions, road closures, or certainty. "
        "Distinguish current conditions from forecast. "
        "Give concise, actionable advice for umbrella/rainwear, "
        "car or bike preparation as applicable, clothing, "
        "visibility/wind, and timing. "
        "If precipitation risk is low, say so. "
        "Mention forecast uncertainty when relevant. "
        "Use plain text with short labeled lines; "
        "no emojis, no markdown tables, and no unsupported "
        "safety guarantees. Include the data timestamp/timezone."
    )

    user = (
        "Create a personalized pre-travel weather briefing "
        "from this live data:\n"
        + json.dumps(
            summary,
            ensure_ascii=False,
        )
    )

    candidates = []
    for candidate in [model] + (fallback_models or []):
        if candidate not in candidates:
            candidates.append(candidate)

    for candidate_index, candidate in enumerate(candidates):
        for attempt in (1, 2):
            try:
                response = http_json(
                    GROQ_BASE + "/chat/completions",
                    method="POST",
                    headers=groq_headers(api_key),

                    payload={
                        "model": candidate,

                        "messages": [
                            {
                                "role": "system",
                                "content": system,
                            },
                            {
                                "role": "user",
                                "content": user,
                            },
                        ],

                        "max_completion_tokens": (
                            900 if candidate_index == 0 else 600
                        ),
                        "temperature": (
                            0.2 if attempt == 1 else 0.0
                        ),
                    },

                    timeout=60,
                )

                choices = response.get("choices") or []
                message = (
                    choices[0].get("message", {})
                    if choices
                    else {}
                )
                content = message.get("content")

                if isinstance(content, str) and content.strip():
                    if candidate != model:
                        log(
                            f"Groq fallback model {candidate} "
                            "returned the recommendation."
                        )
                    return strip_emoji(content.strip())

                finish_reason = (
                    choices[0].get("finish_reason")
                    if choices
                    else None
                )
                log(
                    f"Groq returned no recommendation text from "
                    f"{candidate} (attempt {attempt}, "
                    f"finish_reason={finish_reason or 'unknown'}). "
                    f"{'Retrying.' if attempt == 1 else 'Trying fallback.'}"
                )

            except Exception as exc:
                log(
                    f"Groq recommendation request failed for "
                    f"{candidate} (attempt {attempt}): "
                    f"{str(exc)[:200]}"
                )

    raise RuntimeError(
        "Groq returned no usable recommendation after retries "
        "and fallback models."
    )


# ---------------------------------------------------------
# WEATHER FORMATTING
# ---------------------------------------------------------

def weather_description(
    weather: dict[str, Any],
) -> str:

    current = weather.get("current", {})

    try:
        code = int(
            current.get("weather_code")
        )
    except (TypeError, ValueError):
        return "Not available"

    return WEATHER_CODES.get(
        code,
        "Unknown weather code",
    )


def format_value(
    value: Any,
    unit: str = "",
) -> str:

    if value is None:
        return "Not available"

    return f"{value}{unit}"


# ---------------------------------------------------------
# GMAIL CONFIGURATION
# ---------------------------------------------------------

def get_mail_settings() -> tuple[str, str, str]:

    recipient = os.getenv(
        "RECEIVER_EMAIL",
        os.getenv("WEATHER_EMAIL_TO", ""),
    ).strip()

    if not recipient:
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Set RECEIVER_EMAIL in the environment."
            )
        recipient = input("Recipient email address: ").strip()

    sender = os.getenv(
        "SENDER_EMAIL",
        os.getenv("GMAIL_ADDRESS", ""),
    ).strip()

    if not sender:
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Set SENDER_EMAIL in the environment."
            )
        sender = input("Gmail sender address: ").strip()

    password = os.getenv(
        "GMAIL_APP_PASSWORD", ""
    )

    if not password:
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Set GMAIL_APP_PASSWORD in the environment."
            )

        password = getpass.getpass(
            "Gmail App Password (input hidden): "
        ).strip()

    if (
        not recipient
        or "@" not in recipient
        or not sender
        or "@" not in sender
    ):
        raise RuntimeError(
            "A valid recipient and Gmail sender address are required."
        )

    if not password:
        raise RuntimeError(
            "Gmail App Password is empty."
        )

    return sender, recipient, password


# ---------------------------------------------------------
# EMAIL CREATION
# ---------------------------------------------------------

def build_email(
    weather: dict[str, Any],
    recommendations: str,
    model: str,
    location: dict[str, Any],
) -> email.message.EmailMessage:

    current = weather.get("current", {})
    units = weather.get("current_units", {})

    local_time = str(
        current.get("time", "Not available")
    )

    requested = weather.get(
        "_requested_coordinates", {}
    )

    accuracy = location.get("accuracy_m")

    if accuracy is not None:
        accuracy_text = f"{accuracy:.0f} m"
    else:
        accuracy_text = "Not reported"

    rows = [
        (
            "Conditions",
            weather_description(weather),
        ),
        (
            "Temperature",
            format_value(
                current.get("temperature_2m"),
                f" {units.get('temperature_2m', '°C')}",
            ),
        ),
        (
            "Feels like",
            format_value(
                current.get("apparent_temperature"),
                f" {units.get('apparent_temperature', '°C')}",
            ),
        ),
        (
            "Precipitation",
            format_value(
                current.get("precipitation"),
                f" {units.get('precipitation', 'mm')}",
            ),
        ),
        (
            "Wind",
            format_value(
                current.get("wind_speed_10m"),
                f" {units.get('wind_speed_10m', 'km/h')}",
            ),
        ),
        (
            "Wind gusts",
            format_value(
                current.get("wind_gusts_10m"),
                f" {units.get('wind_gusts_10m', 'km/h')}",
            ),
        ),
        (
            "Humidity",
            format_value(
                current.get("relative_humidity_2m"),
                f"{units.get('relative_humidity_2m', '%')}",
            ),
        ),
    ]

    plain_rows = "\n".join(
        f"{label}: {value}"
        for label, value in rows
    )

    plain = (
        "WEATHER TRAVEL BRIEFING\n\n"
        f"Current conditions at {local_time} "
        f"({weather.get('timezone', 'local time')})\n"
        f"{plain_rows}\n\n"
        f"Device coordinates: "
        f"{requested.get('latitude')}, "
        f"{requested.get('longitude')}\n"
        f"Location source: {location.get('source')} "
        f"| Reported accuracy: {accuracy_text}\n"
        f"Open-Meteo grid point: "
        f"{weather.get('latitude')}, "
        f"{weather.get('longitude')}\n\n"
        "TRAVEL RECOMMENDATIONS\n"
        f"{recommendations}\n\n"
        f"Prepared using Groq model: {model}\n"
        "Weather data: Open-Meteo. "
        "Forecasts can change; check conditions again before departure.\n"
    )

    row_html = "".join(
        f'<tr><th scope="row" '
        f'style="text-align:left;padding:9px 12px;'
        f'border-bottom:1px solid #e2e8f0;'
        f'color:#475569;font-weight:600;width:34%;">'
        f'{html.escape(label)}</th>'
        f'<td style="padding:9px 12px;'
        f'border-bottom:1px solid #e2e8f0;'
        f'color:#475569;">'
        f'{html.escape(str(value))}</td></tr>'
        for label, value in rows
    )

    reco_html = "<br>".join(
        html.escape(line)
        for line in recommendations.splitlines()
    )

    html_body = f'''<!doctype html>
<html>
<body style="margin:0;background:#f4f6f8;color:#475569;
font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.55;">

<table role="presentation" width="100%" cellspacing="0"
cellpadding="0" style="background:#f4f6f8;padding:24px 12px;">
<tr><td align="center">

<table role="presentation" width="620" cellspacing="0"
cellpadding="0" style="width:100%;max-width:620px;
background:#ffffff;border:1px solid #e2e8f0;
border-collapse:collapse;">

<tr>
<td style="padding:22px 24px;background:#f1f4f6;
border-bottom:1px solid #e2e8f0;">

<div style="font-size:19px;font-weight:600;color:#334155;">
Weather Travel Briefing
</div>

<div style="margin-top:4px;color:#64748b;">
Current conditions at {html.escape(local_time)}
({html.escape(str(weather.get('timezone', 'local time')))}).
</div>

</td>
</tr>

<tr>
<td style="padding:18px 24px 6px;">

<div style="font-size:15px;font-weight:600;
color:#334155;margin-bottom:8px;">
Current weather
</div>

<table role="presentation" width="100%" cellspacing="0"
cellpadding="0" style="border-collapse:collapse;
border:1px solid #e2e8f0;">
{row_html}
</table>

</td>
</tr>

<tr>
<td style="padding:16px 24px 6px;">

<div style="font-size:15px;font-weight:600;
color:#334155;margin-bottom:8px;">
Travel recommendations
</div>

<table role="presentation" width="100%" cellspacing="0"
cellpadding="0" style="border-collapse:collapse;
background:#f8fafb;border:1px solid #e2e8f0;">

<tr>
<td style="padding:13px 14px;color:#475569;">
{reco_html}
</td>
</tr>

</table>
</td>
</tr>

<tr>
<td style="padding:16px 24px 20px;color:#64748b;
font-size:12px;border-top:1px solid #e2e8f0;">

Device coordinates:
{html.escape(str(requested.get('latitude')))},
{html.escape(str(requested.get('longitude')))}.

Location source:
{html.escape(str(location.get('source')))};
reported accuracy:
{html.escape(accuracy_text)}.

<br>

Weather grid point:
{html.escape(str(weather.get('latitude')))},
{html.escape(str(weather.get('longitude')))}.

Model: {html.escape(model)}.

<br>

Weather data from Open-Meteo.
Forecasts may change; check conditions again before departure.

</td>
</tr>

</table>
</td>
</tr>
</table>

</body>
</html>'''

    message = email.message.EmailMessage()

    message["Subject"] = (
        f"Weather travel briefing — {local_time}"
    )

    message["Date"] = formatdate(
        localtime=True
    )

    message.set_content(plain)

    message.add_alternative(
        html_body,
        subtype="html",
    )

    return message


# ---------------------------------------------------------
# EMAIL SENDING
# ---------------------------------------------------------

def send_email(
    weather: dict[str, Any],
    recommendations: str,
    model: str,
    location: dict[str, Any],
) -> None:

    sender, recipient, password = get_mail_settings()

    message = build_email(
        weather,
        recommendations,
        model,
        location,
    )

    message["From"] = sender
    message["To"] = recipient

    try:
        context = ssl.create_default_context()

        with smtplib.SMTP_SSL(
            "smtp.gmail.com",
            465,
            context=context,
            timeout=30,
        ) as server:

            server.login(
                sender,
                password,
            )

            server.send_message(message)

    except smtplib.SMTPAuthenticationError:
        raise RuntimeError(
            "Gmail SMTP authentication failed. "
            "Use the sender's Google App Password, not the normal "
            "account password. Confirm 2-Step Verification is enabled."
        ) from None

    except (smtplib.SMTPException, OSError) as exc:
        raise RuntimeError(
            f"Gmail SMTP delivery failed: {exc}"
        ) from None

    log(
        f"Weather briefing sent to {recipient} via Gmail SMTP."
    )


# ---------------------------------------------------------
# MAIN WEATHER WORKFLOW
# ---------------------------------------------------------

def run_workflow(
    api_key: str,
    model: str,
    fallback_models: list[str] | None = None,
) -> None:

    log("Acquiring current device location...")

    location = get_current_location()

    log(
        "Fetching current conditions and hourly forecast "
        "from Open-Meteo..."
    )

    weather = get_weather(location)

    current = weather.get("current", {})

    log(
        f"Weather received: {weather_description(weather)}, "
        f"{current.get('temperature_2m', 'n/a')} °C; "
        f"API grid {weather.get('latitude')}, "
        f"{weather.get('longitude')} "
        f"({weather.get('timezone', 'timezone unknown')})."
    )

    mode = os.getenv(
        "TRAVEL_MODE", ""
    ).strip()

    if not mode and sys.stdin.isatty():
        mode = input(
            "Travel mode (car, bike, walking, public transit; optional): "
        ).strip()

    log(
        f"Generating travel recommendations with verified "
        f"Groq model {model}..."
    )

    recommendations = groq_recommendations(
        api_key,
        model,
        weather,
        mode,
        fallback_models,
    )

    print(
        "\n--- Weather recommendations ---\n"
        + recommendations
        + "\n-------------------------------\n",
        flush=True,
    )

    log(
        "Composing plain-text/HTML email and sending through Gmail SMTP..."
    )

    send_email(
        weather,
        recommendations,
        model,
        location,
    )


# ---------------------------------------------------------
# API KEY
# ---------------------------------------------------------

def get_api_key() -> str:

    key = os.getenv(
        "GROQ_API_KEY", ""
    ).strip()

    if not key and sys.stdin.isatty():
        key = getpass.getpass(
            "Groq API key (input hidden): "
        ).strip()

    if not key:
        raise RuntimeError(
            "Set GROQ_API_KEY in your environment before running the agent."
        )

    return key


# ---------------------------------------------------------
# TIMEZONE AND SCHEDULER
# ---------------------------------------------------------

def get_timezone() -> dt.tzinfo:

    name = os.getenv(
        "WEATHER_TIMEZONE", ""
    ).strip()

    if name:
        try:
            return ZoneInfo(name)
        except ZoneInfoNotFoundError:
            raise RuntimeError(
                f"Unknown WEATHER_TIMEZONE {name!r}. "
                "Use an IANA timezone such as Asia/Kolkata."
            ) from None

    try:
        localtime = Path(
            "/etc/localtime"
        ).resolve()

        marker = "/zoneinfo/"

        if marker in str(localtime):
            return ZoneInfo(
                str(localtime).split(marker, 1)[1]
            )

    except (OSError, ZoneInfoNotFoundError):
        pass

    env_zone = os.getenv(
        "TZ", ""
    ).lstrip(":")

    if env_zone:
        try:
            return ZoneInfo(env_zone)
        except ZoneInfoNotFoundError:
            pass

    return (
        dt.datetime.now().astimezone().tzinfo
        or dt.timezone.utc
    )


def parse_run_time(value: str) -> dt.time:

    try:
        parsed = dt.datetime.strptime(
            value.strip(),
            "%H:%M",
        ).time()

    except ValueError:
        raise RuntimeError(
            "Schedule must use 24-hour HH:MM format, "
            "for example 07:30."
        ) from None

    return parsed


def get_run_time() -> dt.time:

    value = os.getenv(
        "WEATHER_RUN_AT", ""
    ).strip()

    if not value:
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Set WEATHER_RUN_AT=HH:MM for scheduled runs."
            )

        value = input(
            "Daily run time, local 24-hour HH:MM (e.g. 07:30): "
        ).strip()

    return parse_run_time(value)


def state_load() -> dict[str, Any]:

    try:
        return json.loads(
            STATE_FILE.read_text(
                encoding="utf-8"
            )
        )

    except (OSError, ValueError):
        return {}


def state_save(
    state: dict[str, Any],
) -> None:

    temp = STATE_FILE.with_suffix(".tmp")

    temp.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8",
    )

    temp.replace(STATE_FILE)


def next_occurrence(
    now: dt.datetime,
    run_time: dt.time,
) -> dt.datetime:

    due = dt.datetime.combine(
        now.date(),
        run_time,
        tzinfo=now.tzinfo,
    )

    if due <= now:
        due = dt.datetime.combine(
            now.date() + dt.timedelta(days=1),
            run_time,
            tzinfo=now.tzinfo,
        )

    return due


def run_scheduler(
    api_key: str,
    model: str,
    run_time: dt.time,
    timezone: dt.tzinfo,
) -> None:

    zone_name = (
        getattr(timezone, "key", None)
        or str(timezone)
    )

    state = state_load()

    last_key = (
        f"{zone_name}|{run_time.strftime('%H:%M')}"
    )

    last_date = state.get(last_key)

    now = dt.datetime.now(timezone)

    due = next_occurrence(
        now,
        run_time,
    )

    log(
        f"Scheduler active: daily at "
        f"{run_time.strftime('%H:%M')} ({zone_name}). "
        f"Next run: {due.isoformat()}."
    )

    while True:

        now = dt.datetime.now(timezone)

        if now >= due:

            today = now.date().isoformat()

            if last_date == today:
                due = next_occurrence(
                    now,
                    run_time,
                )
                continue

            log(
                f"Scheduled run started for {today}."
            )

            try:
                run_workflow(
                    api_key,
                    model,
                    working,
                )

                state[last_key] = today

                state_save(state)

                last_date = today

                due = next_occurrence(
                    dt.datetime.now(timezone),
                    run_time,
                )

                log(
                    f"Today's run completed. "
                    f"Next scheduled run: {due.isoformat()}."
                )

            except KeyboardInterrupt:
                raise

            except Exception as exc:
                log(
                    f"Run failed: {exc}"
                )

                log(
                    "Will retry in five minutes."
                )

                due = (
                    dt.datetime.now(timezone)
                    + dt.timedelta(minutes=5)
                )

        else:
            remaining = max(
                0.0,
                (due - now).total_seconds(),
            )

            time.sleep(
                min(1.0, remaining)
            )


# ---------------------------------------------------------
# OFFLINE SELF TESTS
# ---------------------------------------------------------

def run_self_tests() -> None:

    assert (
        parse_run_time("07:05").strftime("%H:%M")
        == "07:05"
    )

    try:
        parse_run_time("25:61")
        raise AssertionError(
            "Invalid time accepted"
        )
    except RuntimeError:
        pass

    assert is_chat_model(
        "openai/gpt-oss-20b"
    )

    assert not is_chat_model(
        "whisper-large-v3"
    )

    assert not is_chat_model(
        "meta-llama/llama-prompt-guard-2-22m"
    )

    assert parse_coordinate(
        "51.5",
        "latitude",
    ) == 51.5

    assert weather_description(
        {
            "current": {
                "weather_code": 61
            }
        }
    ) == "Slight rain"

    test_email = build_email(
        {
            "current": {
                "time": "2026-01-01T08:00",
                "weather_code": 0,
            },
            "current_units": {},
            "latitude": 51.5,
            "longitude": -0.1,
            "timezone": "Europe/London",
            "_requested_coordinates": {},
        },

        "Carry a light layer.\nNo umbrella expected.",

        "test-model",

        {
            "latitude": 51.5,
            "longitude": -0.1,
            "source": "test location",
            "accuracy_m": 5.0,
        },
    )

    assert (
        "Weather Travel Briefing"
        in test_email.get_body(
            preferencelist=("html",)
        ).get_content()
    )

    print(
        "Self-test passed: time parsing, model filtering, "
        "coordinate validation, weather mapping, and email template."
    )


# ---------------------------------------------------------
# APPLICATION ENTRY POINT
# ---------------------------------------------------------

def main() -> int:

    parser = argparse.ArgumentParser(
        description=(
            "Weather travel agent using Open-Meteo, Groq and Gmail."
        )
    )

    actions = parser.add_mutually_exclusive_group()

    actions.add_argument(
        "--once",
        action="store_true",
        help="Run the full workflow immediately once.",
    )

    actions.add_argument(
        "--check-models",
        action="store_true",
        help="Discover and test Groq chat models.",
    )

    actions.add_argument(
        "--self-test",
        action="store_true",
        help="Run offline local checks.",
    )

    args = parser.parse_args()

    if args.self_test:
        run_self_tests()
        return 0

    try:

        api_key = get_api_key()

        if args.check_models:

            good, bad = scan_groq_models(
                api_key
            )

            print(
                "\nVerified working models:"
            )

            for model in good:
                print(
                    f"  {model}"
                )

            if bad:
                print(
                    "\nNot verified:"
                )

                for model, reason in bad:
                    print(
                        f"  {model}: {reason}"
                    )

            return 0 if good else 2

        working, _failed = scan_groq_models(
            api_key
        )

        model = choose_model(
            api_key,
            working,
        )

        log(
            f"Selected and verified Groq model: {model}"
        )

        if args.once:
            run_workflow(
                api_key,
                model,
                working,
            )
        else:
            run_time = get_run_time()

            timezone = get_timezone()

            run_scheduler(
                api_key,
                model,
                run_time,
                timezone,
            )

        return 0

    except KeyboardInterrupt:
        print(
            "\nWeather Agent stopped.",
            flush=True,
        )
        return 130

    except Exception as exc:
        print(
            f"\nERROR: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())