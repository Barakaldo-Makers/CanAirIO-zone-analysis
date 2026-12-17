# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.8.1: la referencia oficial de PM2.5 en history.json.
#
# _load_ref_history() hacía int(p["time"]) sobre una fecha RFC 3339
# ('2026-11-17T16:00:00Z'): el ValueError vaciaba la serie entera, y aunque
# no hubiera fallado, publish_site() buscaba con la fecha en texto del
# histórico de análisis, así que las claves nunca habrían coincidido. Desde
# el 14-oct-2026 ningún punto de history.json llevó ref_pm25 (el del
# 17-dic a las 15:35 UTC: 3.604 puntos, 0 con referencia).
#
# Ahora los dos lados se cruzan por (zona, hora UTC) con _hora_utc(); "t" se
# publica sin cambiar.
#
#   cd tests && python3 test_ref_history.py
import calendar
import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import app  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


def epoch(txt):
    """Independiente de app: 'AAAA-MM-DDTHH:MM:SSZ' -> segundos."""
    return calendar.timegm(time.strptime(txt, "%Y-%m-%dT%H:%M:%SZ"))


def rfc(e, estilo="Z"):
    t = time.gmtime(e)
    if estilo == "Z":
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", t)
    if estilo == "+00:00":
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", t)
    if estilo == "+01:00":                       # misma hora, otra zona
        return time.strftime("%Y-%m-%dT%H:%M:%S+01:00", time.gmtime(e + 3600))
    if estilo == "ns":
        return time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z", t)
    raise ValueError(estilo)


class RS:
    def __init__(self, filas):
        self.filas = filas

    def items(self):
        return self.filas


LOGS = []


class Captura(logging.Handler):
    def emit(self, rec):
        LOGS.append((rec.levelname, rec.getMessage()))


app.log.addHandler(Captura())
app.log.setLevel(logging.INFO)

# ─────────────────────────────────────────────────────────────────────────────
print("== A. la clave común: hora UTC en punto ==")
H = epoch("2026-11-17T16:00:00Z")
casos = {"Z": "2026-11-17T16:00:00Z", "+00:00": "2026-11-17T16:00:00+00:00",
         "+01:00 (la misma hora)": "2026-11-17T17:00:00+01:00",
         "-05:00 (la misma hora)": "2026-11-17T11:00:00-05:00",
         "nanosegundos": "2026-11-17T16:00:00.123456789Z",
         "minutos dentro de la hora": "2026-11-17T16:59:59Z",
         "epoch en segundos (int)": H, "epoch en segundos (texto)": str(H)}
mal = {k: app._hora_utc(v) for k, v in casos.items() if app._hora_utc(v) != H}
check("A1 todas las formas de escribir las 16:00 UTC dan la misma clave",
      not mal, str(mal))
check("A2 lo ilegible da None, sin excepción: basura, vacío, None, fecha sin "
      "zona horaria (ambigua)",
      all(app._hora_utc(x) is None for x in
          ("no-es-fecha", "", None, "2026-11-17T16:00:00", "2026-13-45T99:00:00Z", True)))

# ─────────────────────────────────────────────────────────────────────────────
print("== B. _load_ref_history ==")
ESC = {"filas": [], "falla": False}
CLI = {"creados": 0, "cerrados": 0}


class CliRef:
    def __init__(self):
        CLI["creados"] += 1

    def close(self):
        CLI["cerrados"] += 1

    def query(self, q, epoch=None):
        if ESC["falla"]:
            raise ConnectionError("InfluxDB no responde")
        assert 'FROM "ref_history"' in q and "\"metric\" = 'pm25'" in q
        assert 'GROUP BY "geo3", "provider", time(1h)' in q
        return RS(ESC["filas"])


app._esod_db = CliRef


def serie(g, prov, pares):
    return (("ref_history", {"geo3": g, "provider": prov}),
            [{"time": t, "v": v} for t, v in pares])


# el fallo de producción, tal cual, con la versión de be3b0f8
VIEJA = r'''
def _load_ref_history(days):
    """{geo3: {epoch_s: {pm25, source, n}}} desde ref_history."""
    out = {}
    try:
        c = _esod_db()
        w = f'WHERE time > now() - {days}d AND "metric" = \'pm25\''
        res = c.query(f'SELECT mean("v") AS v FROM "ref_history" {w} '
                      f'GROUP BY "geo3", "provider", time(1h) fill(none)')
        for (_m, tags), pts in res.items():
            if not tags or not tags.get("geo3"):
                continue
            g = tags["geo3"]
            prov = tags.get("provider") or "oficial"
            for p in pts:
                t = int(p["time"])
                v = p.get("v")
                if v is None:
                    continue
                entry = out.setdefault(g, {}).setdefault(t, {})
                entry["pm25"] = round(float(v), 2)
                entry["source"] = prov
                entry["n"] = entry.get("n", 0) + 1
        c.close()
    except Exception as e:
        log.warning("ref_history no disponible: %s", e)
    return out
'''
ESC["filas"] = [serie("ezt", "euskadi", [("2026-11-17T16:00:00Z", 5.5)])]
ns = dict(vars(app))
exec(VIEJA, ns)
LOGS.clear()
viejo = ns["_load_ref_history"](30)
check("B1 reproduce el fallo de producción con la versión anterior: serie "
      "vacía y 'invalid literal for int() ... 2026-11-17T16:00:00Z'",
      viejo == {} and any("invalid literal for int()" in m and
                          "2026-11-17T16:00:00Z" in m for _, m in LOGS), str(LOGS))
nuevo = app._load_ref_history(30)
check("B2 la nueva lee esa misma fila",
      nuevo == {"ezt": {H: {"pm25": 5.5, "source": "euskadi", "n": 1}}}, str(nuevo))

ESC["filas"] = [
    serie("ezt", "euskadi", [("2026-11-17T15:00:00Z", 0.0),        # cero: cuenta
                             ("2026-11-17T16:00:00Z", None),       # nulo: no
                             ("fecha-rota", 9.9),                  # se descarta
                             ("2026-11-17T17:00:00+00:00", 7.126)]),
    serie("d2g", "openaq", [("2026-11-17T17:00:00Z", 21.967)]),   # otra zona, misma hora
]
diag = {}
r = app._load_ref_history(30, diag=diag)
check("B3 el cero se conserva y el nulo se omite",
      r["ezt"][H - 3600]["pm25"] == 0.0 and H not in r["ezt"], str(r))
check("B4 una fecha corrupta no aborta las siguientes",
      r["ezt"][H + 3600]["pm25"] == 7.13 and diag["fechas_descartadas"] == 1, str(diag))
check("B5 dos zonas a la misma hora, cada una con lo suyo",
      r["d2g"][H + 3600] == {"pm25": 21.97, "source": "openaq", "n": 1})
check("B6 diagnóstico: estado, horas válidas, descartadas y nulos",
      diag["estado"] == "ok" and diag["horas_validas"] == 3
      and diag["valores_nulos"] == 1 and diag["error"] is None, str(diag))

ESC["filas"] = [serie("ezt", "openaq", [("2026-11-17T16:00:00Z", 6.0)]),
                serie("ezt", "euskadi", [("2026-11-17T16:00:00Z", 5.5)]),
                serie("ezt", "zz_otro", [("2026-11-17T16:00:00Z", 1.0)])]
r = app._load_ref_history(30)
check("B7 dos o más proveedores en la misma hora: manda el orden de la cadena "
      "(red vasca > OpenAQ > EEA), sin promediar, y n dice cuántos había",
      r["ezt"][H] == {"pm25": 5.5, "source": "euskadi", "n": 3}, str(r))

ESC["filas"] = []
diag = {}
r = app._load_ref_history(30, diag=diag)
check("B8 respuesta vacía: {} y estado 'vacia'", r == {} and diag["estado"] == "vacia")
ESC["falla"] = True
CLI.update(creados=0, cerrados=0)
diag = {}
r = app._load_ref_history(30, diag=diag)
check("B9 fallo de la consulta: None (no {}) y estado 'error' con el motivo",
      r is None and diag["estado"] == "error" and "ConnectionError" in diag["error"],
      str(diag))
check("B10 el cliente se cierra también en el fallo", CLI["cerrados"] == CLI["creados"] == 1,
      str(CLI))
ESC["falla"] = False

# ─────────────────────────────────────────────────────────────────────────────
print("== C. history.json de punta a punta ==")
# Histórico de análisis: 6 horas por zona, en 'Z' como lo da InfluxDB.
T0 = epoch("2026-12-17T09:00:00Z")
HORAS = [T0 + i * 3600 for i in range(6)]                  # 09:00 .. 14:00
ZONAS = ["c3n", "d29", "d2g", "ezt", "u33"]
ANALISIS = {g: {h: {"aqi": 40 + i, "pm25": 10.123 + i, "noise_db": None,
                    "status": 0.0} for i, h in enumerate(HORAS)} for g in ZONAS}
# Referencia: formatos mezclados; d29 sin nada; u33 con una hora que no está
# en el histórico de análisis (fuera de la ventana: no se exporta)
REF = {
    ("ezt", "euskadi"): {T0 + 4 * 3600: 5.5, T0 + 3 * 3600: 0.0},        # 13:00, 12:00
    ("d2g", "openaq"): {T0 + 5 * 3600: 21.967, T0: 18.0},                # 14:00, 09:00
    ("c3n", "openaq"): {T0 + 4 * 3600: 2.55},
    ("u33", "openaq"): {T0 - 600 * 3600: 2.523},                         # 23 nov
}
ESTILOS = ["Z", "+00:00", "+01:00", "ns"]


class CliAnalisis:
    def close(self):
        pass

    def query(self, q, epoch=None):
        if 'last("status_code")' in q:
            return RS([(("analysis", {"geo3": g}), [{"sc": 0}]) for g in ZONAS])
        if 'GROUP BY "geo3", time(1h)' in q:
            return RS([(("analysis", {"geo3": g}),
                        [{"time": rfc(h), **v} for h, v in sorted(ANALISIS[g].items())])
                       for g in ZONAS])
        return RS([])


filas_ref = []
for i, ((g, prov), vals) in enumerate(REF.items()):
    filas_ref.append(serie(g, prov, [(rfc(h, ESTILOS[(i + j) % 4]), v)
                                     for j, (h, v) in enumerate(sorted(vals.items()))]))
ESC["filas"] = filas_ref
app.analysis_db_client = CliAnalisis
app._sensor_names = lambda: {}
app.zone_sensors = lambda g: []
app._ultimas_lecturas = lambda c=None: {}
app.zone_statistics = lambda g, h, mac=None: None
app.rosas_publicables = lambda g, fresco=False: None
app.collect_sensors = lambda last_times=None: []
EXPORT = {}
app.publisher.export_json = lambda zones, points, meta=None: EXPORT.update(points=points)
app.publisher.export_sensors = lambda rows, ranges=None: None
app.publisher.git_publish = lambda: None
LOGS.clear()
app.publish_site()
pts = EXPORT["points"]

# Conjunto esperado, calculado aparte: claves (zona, hora) del análisis ∩ de
# la referencia no nula, con su proveedor y valor redondeado a 2.
esperado = {}
for (g, prov), vals in REF.items():
    for h, v in vals.items():
        if h in ANALISIS[g] and v is not None:
            esperado[(g, h)] = (prov, round(v, 2))
exportado = {(p["geo3"], epoch(p["t"])): (p["ref_source"], p["ref_pm25"])
             for p in pts if "ref_pm25" in p}
check("C1 las referencias exportadas son exactamente las esperadas: claves, "
      "proveedor y valor", exportado == esperado,
      f"\n  esperado {sorted(esperado.items())}\n  exportado {sorted(exportado.items())}")
check("C2 control del volcado: ezt a las 13:00 UTC = euskadi 5,5",
      exportado.get(("ezt", epoch("2026-12-17T13:00:00Z"))) == ("euskadi", 5.5))
check("C3 control del volcado: d2g a las 14:00 UTC = openaq 21,97",
      exportado.get(("d2g", epoch("2026-12-17T14:00:00Z"))) == ("openaq", 21.97))
check("C4 el cero de referencia se exporta como 0, no se pierde",
      exportado.get(("ezt", epoch("2026-12-17T12:00:00Z"))) == ("euskadi", 0.0))
check("C5 d29 (sin referencia) y la hora de u33 fuera de la ventana: nada "
      "inventado, ni ceros ni la última lectura",
      not any(p["geo3"] == "d29" and "ref_pm25" in p for p in pts)
      and not any(p["geo3"] == "u33" and "ref_pm25" in p for p in pts))
BASE = {"geo3", "t", "aqi", "pm25", "noise_db", "status"}
ok_campos = all(
    set(p) == BASE or set(p) == BASE | {"ref_pm25", "ref_source", "ref_n"} for p in pts)
ok_valores = all(
    p["aqi"] == app._r(ANALISIS[p["geo3"]][epoch(p["t"])]["aqi"])
    and p["pm25"] == app._r(ANALISIS[p["geo3"]][epoch(p["t"])]["pm25"])
    and p["noise_db"] is None and p["status"] == app._r(0.0) for p in pts)
check("C6 todos los puntos del análisis siguen ahí con sus campos de antes, "
      "y 't' no cambia de formato", len(pts) == len(ZONAS) * len(HORAS)
      and ok_campos and ok_valores and all(p["t"].endswith("Z") for p in pts))
check("C7 ref_n: proveedores con dato esa hora (aquí, 1)",
      all(p["ref_n"] == 1 for p in pts if "ref_pm25" in p))
linea = next((m for _, m in LOGS if m.startswith("[ref_history]")), "")
check("C8 una línea de diagnóstico con horas válidas, descartadas y cruces por "
      "zona", "cruzadas 5 de 5 esperadas" in linea and "ezt 2" in linea
      and "d2g 2" in linea and "c3n 1" in linea and "referencia sin punto de "
      "análisis 1" in linea, linea)
check("C9 sin avisos cuando todo cruza",
      not any(n == "WARNING" and "[ref_history]" in m for n, m in LOGS), str(LOGS))

print("== D. avisos y fallos ==")
LOGS.clear()
ESC["falla"] = True
EXPORT.clear()
app.publish_site()
check("D1 si falla la consulta de referencia, history.json sale igual (sin "
      "referencia) y el diagnóstico dice 'error'",
      len(EXPORT.get("points", [])) == len(ZONAS) * len(HORAS)
      and not any("ref_pm25" in p for p in EXPORT["points"])
      and any(m.startswith("[ref_history] error") for _, m in LOGS), str(LOGS[-2:]))
ESC["falla"] = False
LOGS.clear()
# Lo que pasaba hasta la 1.8.0: hay referencia y análisis pero no cruzan
r = app._diagnostico_ref({"estado": "ok", "horas_validas": 1},
                         {"ezt": {H: {"pm25": 1.0}}}, {("ezt", H + 7200)}, [])
check("D2 aviso si hay referencia y análisis pero ninguna hora coincide",
      any(n == "WARNING" and "ninguna coincide" in m for n, m in LOGS), str(LOGS))
LOGS.clear()
r = app._diagnostico_ref({"estado": "ok", "horas_validas": 1},
                         {"ezt": {H: {"pm25": 1.0}}}, {("ezt", H)},
                         [{"geo3": "ezt", "t": rfc(H)}])
check("D3 aviso si había cruces esperados y no se exportó ninguno",
      any(n == "WARNING" and "no se exportó ninguna" in m for n, m in LOGS)
      and r["esperadas"] == 1 and r["exportadas"] == 0, str(LOGS))

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
