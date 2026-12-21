# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.8.2: estaciones vascas que no miden nada nuestro (Munoa).
#
# El CSV de MUNOA trae benceno, etilbenceno, ortoxileno, tolueno y
# meteorología: ninguna métrica del proyecto. Se descargaba (550 KB) cada
# hora, salía «sin series parseables» y además contaba como una de las
# EUSKADI_MAX_FETCH descargas, así que podía dejar fuera a una estación que
# sí mide. Ahora se aparta 24 h y no cuenta.
#
#   cd tests && python3 test_euskadi_sin_metricas.py
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import euskadi  # noqa: E402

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


euskadi.log.addHandler(Captura())
euskadi.log.setLevel(logging.INFO)


def filas(cols_valor):
    """Las últimas 5 horas en el formato de Open Data Euskadi."""
    out = []
    for h in range(1, 6):
        t = time.gmtime(time.time() - h * 3600)
        out.append(time.strftime("%d/%m/%Y;%H:00", t) + ";" + ";".join(cols_valor))
    return "\n".join(out)


CAB_MUNOA = ("Date;Hour  (GMT);Benceno (µg/m3);Etilbenceno (µg/m3);Ortoxileno (µg/m3);"
             "Tolueno (µg/m3);D.vien (grados);H (%);P (mBar);Precipitación (l/m2);"
             "R (w/m2);Tº (ºC);V.vien (m/s)")
CSV = {
    "MUNOA": CAB_MUNOA + "\n17/12/2026;24:00\n" + filas(["1,2", "0,4", "0,3", "2,1",
                                                       "200", "80", "1010", "0", "5", "9", "2"]),
    "VACIA": "Date;Hour  (GMT);PM10 (µg/m3);PM2,5 (µg/m3)\n" + filas(["-", "-"]),
}
for i, n in enumerate(("A", "B", "C", "D")):
    CSV[n] = "Date;Hour  (GMT);PM10 (µg/m3);PM2,5 (µg/m3)\n" + filas([f"{20 + i},0", f"{10 + i},0"])

DESCARGAS = []


def http_falso(url, fetch_url=None):
    slug = url.rsplit("/", 1)[-1].replace(".csv", "")
    DESCARGAS.append(slug)
    return CSV[slug]


euskadi._http_get = http_falso
euskadi.EUSKADI_ENABLED = True
euskadi.EUSKADI_STATIONS = []
euskadi.EUSKADI_TARGET_METRICS = ["pm25", "pm10"]
euskadi.EUSKADI_MIN_STATIONS = 3
euskadi.EUSKADI_MAX_FETCH = 3


def est(slug, d):
    return {"name": slug, "slug": slug, "csv_url": f"https://x/{slug}.csv", "dist_km": d}


SEL = [est("MUNOA", 0.5), est("A", 1.0), est("B", 2.0), est("C", 3.0), est("D", 4.0)]
euskadi.resolve_stations = lambda lat=None, lon=None, fetch_url=None: SEL


def reinicia():
    euskadi._cache.clear()
    euskadi._sin_metricas.clear()
    DESCARGAS.clear()
    LOGS.clear()


# ─────────────────────────────────────────────────────────────────────────────
print("== A. Munoa ==")
reinicia()
serie, fuente = euskadi.fetch_official_series(48, lat=43.26, lon=-2.93)
check("A1 Munoa se descarga una vez, se aparta y NO gasta hueco: entran A, B "
      "y C (antes Munoa contaba y quedaban solo A y B)",
      fuente.get("pm25") == ["A", "B", "C"] and DESCARGAS == ["MUNOA", "A", "B", "C"],
      f"{fuente} {DESCARGAS}")
check("A2 el log dice por qué, con sus columnas, como INFO y no como aviso",
      any(n == "INFO" and "MUNOA no mide ninguna métrica" in m and "Benceno" in m
          for n, m in LOGS)
      and not any(n == "WARNING" and "MUNOA" in m for n, m in LOGS), str(LOGS))
euskadi._cache.clear()                      # pasa la hora de caché de series
DESCARGAS.clear()
serie, fuente = euskadi.fetch_official_series(48, lat=43.26, lon=-2.93)
check("A3 en las siguientes 24 h ni se descarga", "MUNOA" not in DESCARGAS
      and fuente.get("pm25") == ["A", "B", "C"], f"{DESCARGAS} {fuente}")
euskadi._sin_metricas["MUNOA"] = (time.time() - euskadi.EUSKADI_SIN_METRICAS_TTL - 1,
                                  euskadi._sin_metricas["MUNOA"][1])
euskadi._cache.clear()
DESCARGAS.clear()
euskadi.fetch_official_series(48, lat=43.26, lon=-2.93)
check("A4 pasadas 24 h se vuelve a mirar (por si la estación empieza a medir algo)",
      DESCARGAS[:1] == ["MUNOA"], str(DESCARGAS))

print("== B. lo que NO se aparta ==")
reinicia()
SEL[:] = [est("VACIA", 0.5), est("A", 1.0), est("B", 2.0), est("C", 3.0)]
serie, fuente = euskadi.fetch_official_series(48, lat=43.26, lon=-2.93)
check("B1 una estación que SÍ mide PM pero viene sin valores es un hueco, no "
      "se aparta y cuenta como antes", "VACIA" not in euskadi._sin_metricas
      and fuente.get("pm25") == ["A", "B"]
      and any(n == "WARNING" and "sin series parseables" in m for n, m in LOGS),
      f"{fuente} {LOGS}")
reinicia()
euskadi.fetch_official_series(48, stations=[est("MUNOA", 0.5), est("A", 1.0)])
euskadi._cache.clear()
DESCARGAS.clear()
serie, fuente = euskadi.fetch_official_series(48, stations=[est("MUNOA", 0.5), est("A", 1.0)])
check("B2 estaciones forzadas a mano: se respetan y se descargan igual",
      "MUNOA" in DESCARGAS and fuente.get("pm25") == ["A"], f"{DESCARGAS} {fuente}")

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
