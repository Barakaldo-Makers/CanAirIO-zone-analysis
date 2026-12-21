# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.8.2: la lista de estaciones de la EEA cuando el AQViewer no responde.
#
# El 17-dic-2026 el AQViewer devolvía 503 (32 veces en 72 h) y la caché
# estaba vacía: vivía en /tmp del contenedor y cada despliegue la borraba. Sin
# lista de estaciones la EEA no llega a pedir datos, y u33 (Berlín) se quedó
# sin referencia oficial cuando OpenAQ dejó de recibir los datos alemanes.
# Ahora: si la descarga falla se usa la copia del disco aunque haya caducado,
# no se reintenta en cada llamada, y la caché puede vivir en un volumen.
#
#   cd tests && python3 test_eea_metadatos.py
import csv
import logging
import os
import shutil
import sys
import tempfile
import time

DIR = tempfile.mkdtemp(prefix="eea-meta-")
os.environ["EEA_CACHE_DIR"] = os.path.join(DIR, "cache")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import requests  # noqa: E402
import eea       # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


LOGS = []


class Captura(logging.Handler):
    def emit(self, rec):
        LOGS.append((rec.levelname, rec.getMessage()))


eea.log.addHandler(Captura())
eea.log.setLevel(logging.INFO)

PEDIDAS = []
RESPUESTA = {"modo": "503"}


def get_falso(url, *a, **k):
    PEDIDAS.append(url)
    if RESPUESTA["modo"] == "503":
        raise requests.HTTPError("503 Server Error: Service Temporarily Unavailable")
    raise AssertionError("modo de prueba no previsto")


eea.requests.get = get_falso

CABECERA = ["spo", "pais", "eoi", "natcode", "lat", "lon", "metrica", "tipo",
            "area", "fin_op", "tz"]
BERLIN = [["SPO.DE_DEBE034_PM2_dataGroup1", "DE", "DEBE034", "", 52.4895, 13.4308,
           "pm25", "background", "urban", "", "UTC+01"],
          ["SPO.DE_DEBE068_PM2_dataGroup1", "DE", "DEBE068", "", 52.5196, 13.4040,
           "pm25", "background", "urban", "", "UTC+01"]]


def escribe_compacto(filas, edad_dias):
    ruta = eea._cache_file("spos_compacto_v3.csv")
    with open(ruta, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CABECERA)
        w.writerows(filas)
    t = time.time() - edad_dias * 86400
    os.utime(ruta, (t, t))
    return ruta


def reinicia():
    eea._meta_cache.update(t=0.0, spos=None, fallo=0.0, error=None)
    PEDIDAS.clear()
    LOGS.clear()


# ─────────────────────────────────────────────────────────────────────────────
print("== A. copia fresca: ni se descarga ==")
reinicia()
escribe_compacto(BERLIN, 1)
r = eea.fetch_station_index()
check("A1 con copia de hace 1 día se usa la copia, sin pedir nada",
      len(r) == 2 and not PEDIDAS, str(PEDIDAS))

print("== B. copia caducada y AQViewer caído ==")
reinicia()
escribe_compacto(BERLIN, 30)
r = eea.fetch_station_index()
check("B1 se intenta descargar una vez y, al fallar, se usa la copia de hace "
      "30 días", len(r) == 2 and len(PEDIDAS) == 1, f"{len(r)} {PEDIDAS}")
check("B2 queda un aviso con el motivo y la edad de la copia",
      any(n == "WARNING" and "503" in m and "hace 30.0 días" in m for n, m in LOGS),
      str(LOGS))
r = eea.fetch_station_index()
check("B3 la siguiente llamada no vuelve a llamar al AQViewer (antes: en "
      "cada llamada)", len(r) == 2 and len(PEDIDAS) == 1, str(PEDIDAS))
cerca = eea.nearest_stations(52.5373, 13.437)
check("B4 con esa copia, nearest_stations encuentra las estaciones de Berlín",
      {s["eoi"] for s in cerca} == {"DEBE034", "DEBE068"}, str(cerca)[:200])
# pasa el tiempo de reintento
eea._meta_cache["fallo"] -= eea.EEA_METADATA_RETRY + 1
eea._meta_cache["t"] -= eea.EEA_METADATA_RETRY + 1
r = eea.fetch_station_index()
check("B5 pasado EEA_METADATA_RETRY se vuelve a intentar (y, si sigue caído, "
      "otra vez la copia)", len(r) == 2 and len(PEDIDAS) == 2, str(PEDIDAS))

print("== C. sin copia y AQViewer caído ==")
reinicia()
os.remove(eea._cache_file("spos_compacto_v3.csv"))
try:
    eea.fetch_station_index()
    r1 = "sin error"
except Exception as e:
    r1 = str(e)
try:
    eea.fetch_station_index()
    r2 = "sin error"
except Exception as e:
    r2 = str(e)
check("C1 sin copia, el fallo sale como antes (la cadena sigue a CAMS)",
      "503" in r1, r1)
check("C2 y la siguiente llamada falla sin volver a pedir nada",
      "último intento hace" in r2 and len(PEDIDAS) == 1, f"{r2} {PEDIDAS}")
cerca = None
try:
    cerca = eea.nearest_stations(52.5373, 13.437)
except Exception as e:
    cerca = f"excepción: {e}"
check("C3 nearest_stations propaga el fallo (fetch_official_any lo registra "
      "y sigue)", isinstance(cerca, str) and "excepción" in cerca, str(cerca))

print("== D. la descarga vuelve ==")
reinicia()
NUEVO = eea._lee_compacto(escribe_compacto(BERLIN[:1], 0))
escribe_compacto(BERLIN, 30)


def descarga_ok(compacto):
    escribe_compacto(BERLIN[:1], 0)
    return NUEVO


eea._descarga_metadatos = descarga_ok
r = eea.fetch_station_index()
check("D1 si la descarga funciona, se usa lo nuevo y se olvida el fallo",
      len(r) == 1 and eea._meta_cache["fallo"] == 0.0 and eea._meta_cache["error"] is None,
      str(eea._meta_cache)[:200])

print("== E. carpeta de caché ==")
eea._dir_cache_efectivo[0] = None
orig = eea.EEA_CACHE_DIR
eea.EEA_CACHE_DIR = "/proc/no-se-puede-escribir-aqui"
LOGS.clear()
d = eea._dir_cache()
check("E1 si EEA_CACHE_DIR no se puede escribir, se usa /tmp/eea-cache con "
      "un aviso (no se pierde la EEA entera)",
      d == "/tmp/eea-cache" and any(n == "WARNING" and "no puedo escribir" in m
                                    for n, m in LOGS), f"{d} {LOGS}")
eea.EEA_CACHE_DIR = orig
eea._dir_cache_efectivo[0] = None
check("E2 si se puede, se usa la configurada (el volumen)",
      eea._dir_cache() == orig)

shutil.rmtree(DIR, ignore_errors=True)
print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
