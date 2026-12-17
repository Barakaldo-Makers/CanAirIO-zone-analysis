# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.8.2: OpenAQ sin estaciones muertas y con espera en los 429.
#
# El 17-dic-2026, de las 6 estaciones con PM2.5 que OpenAQ daba para Berlín,
# 2 llevaban años sin datos (DEBE064 desde 2021, DEBE063 desde 2023) y se
# pedían en cada ciclo; y los 429 (20 de /locations y 16 de sensores en 72 h)
# se daban por perdidos sin mirar cuándo se reiniciaba el límite.
#
#   cd tests && python3 test_openaq_fuentes.py
import os
import sys
import time

os.environ.setdefault("OPENAQ_API_KEY", "prueba")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import requests  # noqa: E402
import openaq    # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


def iso(horas_atras):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(time.time() - horas_atras * 3600))


def loc(i, nombre, horas_atras):
    d = {"id": i, "name": nombre, "coordinates": {"latitude": 52.5, "longitude": 13.4},
         "country": {"code": "DE"},
         "sensors": [{"id": i * 10, "parameter": {"name": "pm25", "units": "µg/m³"}}]}
    if horas_atras is not None:
        d["datetimeLast"] = {"utc": iso(horas_atras), "local": "x"}
    return d


class Resp:
    def __init__(self, code, js=None, headers=None):
        self.status_code = code
        self._js = js or {}
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


COLA = []
PEDIDAS = []
ESPERAS = []


def get_falso(url, params=None, headers=None, timeout=None):
    PEDIDAS.append(url)
    return COLA.pop(0)


openaq.requests.get = get_falso
openaq.time.sleep = lambda s: ESPERAS.append(s)
openaq.OPENAQ_MIN_INTERVAL = 0


def reinicia(*respuestas):
    COLA[:] = list(respuestas)
    PEDIDAS.clear()
    ESPERAS.clear()
    openaq._loc_cache.clear()


# ─────────────────────────────────────────────────────────────────────────────
print("== A. estaciones muertas ==")
reinicia(Resp(200, {"results": [
    loc(1, "DEBE064", 24 * 365 * 5),          # 2021
    loc(2, "DEBE063", 24 * 350),              # 2023
    loc(3, "Berlin Mitte", 2),
    loc(4, "Sin fecha", None),
    loc(5, "Bernau", 24 * 3)]}))
r = openaq.find_locations(52.5373, 13.437)
nombres = [x["name"] for x in r]
check("A1 fuera las que llevan más de 7 días sin datos; se quedan las vivas y "
      "las que no dicen fecha", nombres == ["Berlin Mitte", "Sin fecha", "Bernau"],
      str(nombres))
openaq.OPENAQ_MAX_LOCATIONS, orig_max = 2, openaq.OPENAQ_MAX_LOCATIONS
reinicia(Resp(200, {"results": [loc(1, "Muerta 1", 9000), loc(2, "Muerta 2", 9000),
                                loc(3, "Viva 1", 1), loc(4, "Viva 2", 1)]}))
r = openaq.find_locations(52.5373, 13.437)
openaq.OPENAQ_MAX_LOCATIONS = orig_max
check("A2 las muertas ya no ocupan los huecos de OPENAQ_MAX_LOCATIONS",
      [x["name"] for x in r] == ["Viva 1", "Viva 2"], str([x["name"] for x in r]))
reinicia(Resp(200, {"results": [loc(1, "Todas paradas 23-nov", 24 * 25)]}))
check("A3 si todas están paradas, lista vacía: la cadena pasa a EEA sin "
      "gastar peticiones de sensores", openaq.find_locations(52.5373, 13.437) == [])
check("A4 fechas raras no rompen nada",
      openaq._edad_horas({"utc": "no-es-fecha"}) is None
      and openaq._edad_horas(None) is None
      and openaq._edad_horas({"utc": "2026-11-23T07:00:00"}) is None)

print("== B. 429 ==")
ok = Resp(200, {"results": []})
reinicia(Resp(429, headers={"x-ratelimit-reset": "5"}), ok)
openaq._get("/locations")
check("B1 x-ratelimit-reset en segundos: espera y reintenta una vez",
      len(PEDIDAS) == 2 and ESPERAS == [6.0], f"{PEDIDAS} {ESPERAS}")
reinicia(Resp(429, headers={"x-ratelimit-reset": str(int(time.time()) + 10)}), ok)
openaq._get("/locations")
check("B2 x-ratelimit-reset como instante: espera hasta él",
      len(PEDIDAS) == 2 and len(ESPERAS) == 1 and 9 <= ESPERAS[0] <= 12, str(ESPERAS))
reinicia(Resp(429, headers={"Retry-After": "3", "x-ratelimit-reset": "50"}), ok)
openaq._get("/locations")
check("B3 si viene Retry-After, manda", ESPERAS == [4.0], str(ESPERAS))
reinicia(Resp(429, headers={"x-ratelimit-reset": "3000"}))
try:
    openaq._get("/locations")
    r = "sin error"
except openaq.OpenAQError as e:
    r = str(e)
check("B4 si hay que esperar más de OPENAQ_RETRY_MAX_S (límite por hora), "
      "falla al momento, sin dormir", "429" in r and "3001" in r and not ESPERAS
      and len(PEDIDAS) == 1, f"{r} {ESPERAS}")
reinicia(Resp(429, headers={"x-ratelimit-reset": "2"}),
         Resp(429, headers={"x-ratelimit-reset": "2"}))
try:
    openaq._get("/locations")
    r = "sin error"
except openaq.OpenAQError as e:
    r = str(e)
check("B5 un solo reintento: si vuelve el 429, falla", "429" in r
      and len(PEDIDAS) == 2 and len(ESPERAS) == 1, f"{r} {PEDIDAS}")
reinicia(Resp(429))
try:
    openaq._get("/locations")
    r = "sin error"
except openaq.OpenAQError as e:
    r = str(e)
check("B6 sin cabeceras de límite, falla como antes y no espera a ciegas",
      r == "429: limite de peticiones alcanzado" and not ESPERAS, r)

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
