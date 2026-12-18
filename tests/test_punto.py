# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# Pruebas del punto de referencia (1.6.0): /punto-debug, que midió cuánto
# costaba pedir CAMS, la meteo y el viento en el centro de la celda geo3 en
# vez de donde están los sensores, y la corrección en producción (secciones
# D y E: el análisis pide en los sensores y la deriva no mezcla las bases).
#
#   cd tests && python3 test_punto.py     (necesita flask/numpy/scipy de app.py)
#
# Hermético. El HTTP de Open-Meteo se suplanta en la frontera (requests.get),
# con respuestas que dependen del punto pedido: así se prueba que el punto
# llega de verdad a la API y que, sin punto, todo sigue pidiéndose en el
# centro de la celda como antes. Y que el endpoint NO escribe en ningún
# histórico: es una medida, no un cambio.
import math
import os
import random
import sys
import time

os.environ["TZ"] = "UTC"
time.tzset()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import numpy as np  # noqa: E402
import app  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


GEO3 = "ezt"
CLAT, CLON = app.geohash_center(GEO3)          # 42,89, -3,52: centro de celda
SLAT, SLON = 43.2486, -2.9315                  # centroide real de sensores
H = 168
AHORA = int(time.time() // 3600) * 3600
HORAS = [AHORA - (H - 1 - i) * 3600 for i in range(H)]
rnd = random.Random(7)
BASE = {h: 10 + 6 * math.sin(2 * math.pi * i / 24) + rnd.gauss(0, 0.5)
        for i, h in enumerate(HORAS)}


def cerca(a, b):
    return abs(a - b) < 0.01


# ── Open-Meteo suplantado ──────────────────────────────────────────────────
PEDIDOS = []


class Resp:
    def __init__(self, j):
        self._j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self._j


def falso_get(url, params=None, timeout=None, **k):
    lat, lon = params["latitude"], params["longitude"]
    PEDIDOS.append((url, lat, lon))
    # todo lo que no es el centro de la celda es "donde estan los sensores":
    # produccion pide el centroide redondeado a la rejilla, no el exacto
    en_sensores = not (cerca(lat, CLAT) and cerca(lon, CLON))
    tiempos = [time.strftime("%Y-%m-%dT%H:%M", time.gmtime(h)) for h in HORAS]
    if url == app.OPEN_METEO_AQ_URL:
        if en_sensores:   # el aire de los sensores: casi el de las cabinas
            pm = [round(1.05 * BASE[h], 2) for h in HORAS]
        else:             # 62 km al otro lado de la divisoria: otro ciclo
            pm = [round(10 + 6 * math.sin(2 * math.pi * (i + 8) / 24), 2)
                  for i in range(H)]
        return Resp({"hourly": {"time": tiempos, "pm2_5": pm, "pm10": pm,
                                "aerosol_optical_depth": [0.1] * H}})
    if url == app.OPEN_METEO_HIST_URL:
        return Resp({"hourly": {
            "time": tiempos, "wind_speed_10m": [12.0] * H,
            "wind_direction_10m": [270.0 if en_sensores else 180.0] * H,
            "precipitation": [0.0] * H,
            "surface_pressure": [1012.0 if en_sensores else 950.0] * H}})
    if url == app.OPEN_METEO_URL:
        return Resp({"hourly": {"time": tiempos[-30:],
                                "temperature_2m": [15.0 if en_sensores
                                                   else 9.0] * 30,
                                "relative_humidity_2m": [80.0] * 30,
                                "surface_pressure": [1012.0 if en_sensores
                                                     else 950.0] * 30}})
    raise AssertionError("URL inesperada: " + url)


app.requests.get = falso_get

# ── el resto de la zona, sin red ni base de datos ──────────────────────────
ESCRITURAS = []
for nombre in ("_esod_hist_save", "_save_pm_factor_history", "_ref_hist_save"):
    setattr(app, nombre, lambda *a, _n=nombre, **k: ESCRITURAS.append(
        (_n, k.get("basis"))))
app._esod_hist_load = lambda geo3, mac: {}
# lo que se comprueba aquí es lo que escribe el CICLO (desde la 1.9.0, fuera
# de él zone_statistics calcula pero no escribe)
_CICLO = app._contexto_ciclo()     # con referencia: si no, el GC lo cierra
_CICLO.__enter__()
app.cross_sensor_validation = lambda geo3, hours: None     # sin InfluxDB
app.zone_sensor_center = lambda geo3, hours=168, mac=None: (SLAT, SLON, 7)
t = np.array(HORAS, dtype=float)
SENSORES = {
    "pm25": (t, np.array([1.2 * BASE[h] + rnd.gauss(0, 0.3) for h in HORAS])),
    "tmp": (t, np.array([15 + rnd.gauss(0, 0.5) for _ in HORAS])),
    "prs": (t, np.array([1012 + rnd.gauss(0, 0.5) for _ in HORAS])),
}
app.fetch_zone_series = lambda geo3, hours, mac=None, info=None: {
    m: (a.copy(), b.copy()) for m, (a, b) in SENSORES.items()}
OFICIAL = {"pm25": dict(BASE)}
CON_CABINAS = [True]
app.fetch_official_any = lambda geo3, hours, t_c=None, p_hpa=None, mac=None: (
    (OFICIAL, {"pm25": ["MAZARREDO"]},
     {"provider": "euskadi", "stations": [{"name": "MAZARREDO"}]})
    if CON_CABINAS[0] else ({}, {}, {"provider": None, "stations": []}))


def limpia_caches():
    app._sat_cache.clear()
    app._wind_cache.clear()
    app._weather_cache.clear()
    PEDIDOS.clear()


# ─────────────────────────────────────────────────────────────────────────────
print("== A. sin punto, todo sigue en el centro de la celda (produccion) ==")
limpia_caches()
app.fetch_reference(GEO3, H)
app.fetch_wind_series(GEO3, H)
app.fetch_weather(GEO3)
check("A1 CAMS, viento y meteo se piden en el centro de la celda, como antes",
      len(PEDIDOS) == 3 and all(cerca(la, CLAT) and cerca(lo, CLON)
                                for _u, la, lo in PEDIDOS), str(PEDIDOS))
app.fetch_reference(GEO3, H, lat=CLAT, lon=CLON)
app.fetch_wind_series(GEO3, H, lat=CLAT, lon=CLON)
app.fetch_weather(GEO3, lat=CLAT, lon=CLON)
check("A2 pedir explicitamente el centro comparte cache con produccion",
      len(PEDIDOS) == 3, str(len(PEDIDOS)))
app.fetch_reference(GEO3, H, lat=SLAT, lon=SLON)
app.fetch_wind_series(GEO3, H, lat=SLAT, lon=SLON)
app.fetch_weather(GEO3, lat=SLAT, lon=SLON)
check("A3 con punto, el punto llega a la API y se cachea aparte",
      len(PEDIDOS) == 6 and all(cerca(la, SLAT) and cerca(lo, SLON)
                                for _u, la, lo in PEDIDOS[3:]), str(PEDIDOS[3:]))

# ─────────────────────────────────────────────────────────────────────────────
print("== B. /punto-debug con cabinas (caso Bilbao) ==")
limpia_caches()
cli = app.app.test_client()
r = cli.get(f"/punto-debug/{GEO3}?hours={H}")
j = r.get_json() or {}
check("B1 responde 200", r.status_code == 200, str(r.status_code))
check("B2 distancia centro-sensores ~62 km",
      60 < j.get("puntos", {}).get("distancia_km", 0) < 65, str(j.get("puntos")))
cc = (j.get("cams_contra_cabinas") or {}).get("pm25") or {}
check("B3 CAMS pedido en los sensores se acerca mas a las cabinas",
      cc.get("mas_cerca") == "sensores"
      and cc["sensores"]["rho"] > 0.9 and cc["centro"]["rho"] < 0.5, str(cc)[:300])
ec = (j.get("etiquetas_solo_cams") or {}).get("pm25") or {}
check("B4 la etiqueta solo-CAMS cambia: el sensor no casa con el aire del centro",
      ec.get("centro") != "fiable" and ec.get("sensores") == "fiable"
      and ec.get("cambia"), str(ec))
ef = (j.get("etiquetas_finales") or {}).get("pm25") or {}
check("B5 la etiqueta FINAL no cambia: con cabina, manda la cabina",
      ef.get("centro") == ef.get("sensores") == "fiable" and not ef.get("cambia")
      and ef.get("fuente_centro") == "euskadi", str(ef))
v = j.get("viento") or {}
check("B6 viento: 90 grados de diferencia en todas las horas",
      v.get("dif_direccion_mediana_deg") == 90.0
      and v.get("pct_horas_dif_mayor_45") == 100.0, str(v))
p = j.get("presion_hpa") or {}
check("B7 presion: el modelo en el centro va 60 hPa por debajo de lo medido "
      "(desnivel)", p.get("centro") == 950.0 and p.get("sensores") == 1012.0
      and abs(p.get("medida_por_sensores", 0) - 1012) < 1, str(p))
rs = j.get("rosa_pm25_sector_dominante") or {}
check("B8 la rosa de PM2.5 cambia de sector (S en el centro, O en los sensores)",
      (rs.get("centro") or {}).get("sector") == "S"
      and (rs.get("sensores") or {}).get("sector") == "O"
      and j["resumen"]["rosa_pm25_cambia_de_sector"] is True, str(rs))
check("B9 resumen coherente",
      j["resumen"].get("cams_mas_cerca_de_cabinas") == {"sensores": 1}
      and j["resumen"]["etiquetas_solo_cams_que_cambian"] == ["pm25"]
      and j["resumen"]["etiquetas_finales_que_cambian"] == [], str(j["resumen"]))
m = j.get("meteo_ahora") or {}
check("B11 meteo de ahora en los dos sitios junto a lo medido por los sensores",
      m.get("centro", {}).get("temp_c") == 9.0
      and m.get("sensores", {}).get("temp_c") == 15.0
      and abs((m.get("medido_por_sensores") or {}).get("temp_c", 0) - 15) < 2,
      str(m))
check("B10 SOLO LECTURA: ni ESOD, ni factores, ni historial de cabina",
      ESCRITURAS == [], str(ESCRITURAS))

# ─────────────────────────────────────────────────────────────────────────────
print("== C. sin cabinas (caso Cali): ahi la etiqueta final es la de CAMS ==")
limpia_caches()
CON_CABINAS[0] = False
j = cli.get(f"/punto-debug/{GEO3}?hours={H}").get_json() or {}
ef = (j.get("etiquetas_finales") or {}).get("pm25") or {}
check("C1 sin cabina, el cambio de punto SI cambia la etiqueta final",
      ef.get("cambia") and ef.get("sensores") == "fiable"
      and ef.get("fuente_centro") == "cams", str(ef))
check("C2 sin cabinas no hay cotejo contra cabinas, y no peta",
      not j.get("cams_contra_cabinas") and "errores" not in j, str(j)[:200])
fac = (j.get("factor_pm_contra_cams") or {}).get("pm25") or {}
check("C3 el factor de PM contra CAMS solo sale donde CAMS casa con el sensor",
      fac.get("centro") is None and fac.get("sensores") is not None
      and 0.8 < fac["sensores"] < 0.95, str(fac))
check("C4 sigue sin escribir nada", ESCRITURAS == [], str(ESCRITURAS))

# ─────────────────────────────────────────────────────────────────────────────
print("== D. produccion: CAMS, viento y meteo en los sensores ==")
CON_CABINAS[0] = True
GRID = (43.25, -2.95)          # el centroide redondeado a 0,05 grados
limpia_caches()
ESCRITURAS.clear()
zs = app.zone_statistics(GEO3, H)
aq = [(la, lo) for u, la, lo in PEDIDOS if u == app.OPEN_METEO_AQ_URL]
vi = [(la, lo) for u, la, lo in PEDIDOS if u == app.OPEN_METEO_HIST_URL]
check("D1 el analisis pide CAMS y viento en el centroide redondeado, "
      "no en el centro de la celda",
      aq == [GRID] and vi and all(x == GRID for x in vi)
      and zs["reference_point"] == {"lat": 43.25, "lon": -2.95,
                                    "mode": "sensores"},
      f"{aq} {vi} {zs.get('reference_point')}")
bases = sorted({b for n, b in ESCRITURAS if n == "_save_pm_factor_history"})
check("D2 el factor contra CAMS se guarda con su base nueva, aparte del de "
      "la cabina", bases == ["cams_sensores", "euskadi"], str(bases))
check("D3 y el sesgo contra CAMS sale con el signo de la cabina",
      zs["reference_comparison"]["pm25"]["bias_pct"] > 0
      and abs(zs["reference_comparison"]["pm25"]["bias_pct"] - 14.3) < 3,
      str(zs["reference_comparison"]["pm25"].get("bias_pct")))
app.REF_POINT_MODE = "celda"
limpia_caches()
ESCRITURAS.clear()
zs = app.zone_statistics(GEO3, H)
aq = [(la, lo) for u, la, lo in PEDIDOS if u == app.OPEN_METEO_AQ_URL]
bases = sorted({b for n, b in ESCRITURAS if n == "_save_pm_factor_history"})
# en el centro CAMS no casa con el sensor y no sale factor: la base se
# comprueba en la funcion, que es la que usa zone_statistics
check("D4 REF_POINT_MODE=celda vuelve a lo de antes, con la base antigua",
      len(aq) == 1 and cerca(aq[0][0], CLAT) and cerca(aq[0][1], CLON)
      and app._cams_basis() == "cams" and "cams_sensores" not in bases
      and zs["reference_point"]["mode"] == "celda", f"{aq} {bases}")
app.REF_POINT_MODE = "sensores"

# el ciclo de publicacion analiza SENSOR A SENSOR: los cercanos comparten
# celda de la rejilla y, con ella, la peticion a CAMS
POS = {"A": (43.251, -2.952), "B": (43.259, -2.941), "C": (43.40, -3.10)}
app.zone_sensor_center = lambda geo3, hours=168, mac=None: (
    POS[mac] + (1,) if mac else (SLAT, SLON, 7))
limpia_caches()
for mac in ("A", "B"):
    app.zone_statistics(GEO3, H, mac=mac)
n_ab = len([1 for u, *_ in PEDIDOS if u == app.OPEN_METEO_AQ_URL])
app.zone_statistics(GEO3, H, mac="C")
n_c = len([1 for u, *_ in PEDIDOS if u == app.OPEN_METEO_AQ_URL])
check("D5 dos sensores a 1 km comparten una sola peticion a CAMS; uno a "
      "20 km pide la suya", n_ab == 1 and n_c == 2, f"{n_ab} {n_c}")
app.zone_sensor_center = lambda geo3, hours=168, mac=None: (SLAT, SLON, 7)
limpia_caches()
r = cli.get(f"/weather/{GEO3}")
me = [(la, lo) for u, la, lo in PEDIDOS if u == app.OPEN_METEO_URL]
check("D6 /weather tambien en los sensores", r.status_code == 200
      and me == [GRID], f"{r.status_code} {me}")

# ─────────────────────────────────────────────────────────────────────────────
print("== E. deriva: dos bases de modelo, nunca mezcladas ==")


class _RS:
    def __init__(self, series):
        self._s = series

    def items(self):
        return [((n, t), iter(p)) for (n, t), p in self._s]


class _InfluxBases:
    def __init__(self, por_base):
        self.por_base = por_base       # {basis: [puntos diarios]}

    def query(self, q):
        if "SHOW FIELD KEYS" in q:
            return _RS([(("pm_factor_history", None),
                         [{"fieldKey": "pm_factor_pm25"},
                          {"fieldKey": "pm_factor_pm10"}])])
        return _RS([(("pm_factor_history", {"basis": b, "mac": "zona"}),
                     list(p)) for b, p in self.por_base.items()])

    def close(self):
        pass


dia = lambda f: {"pm25": f, "pm10": f}
viejo_esod_db = app._esod_db
app._esod_db = lambda: _InfluxBases({"cams": [dia(0.6)] * 20,
                                     "cams_sensores": [dia(1.1)] * 5})
d = app.detect_factor_drift("d29") or {}
check("E1 sin cabina, con 5 dias de la base nueva, juzga la antigua y lo dice",
      d.get("basis") == "cams" and "5 de 12" in d.get("note", ""),
      f"{d.get('basis')} {d.get('note', '')[-120:]}")
app._esod_db = lambda: _InfluxBases({"cams": [dia(0.6)] * 20,
                                     "cams_sensores": [dia(1.1)] * 14})
d = app.detect_factor_drift("d29") or {}
check("E2 con 14 dias se pasa a la nueva, sin mezclar",
      d.get("basis") == "cams_sensores"
      and "pedido donde están los sensores" in d.get("note", ""),
      f"{d.get('basis')} {d.get('note', '')[:160]}")
app._esod_db = lambda: _InfluxBases({"cams_sensores": [dia(1.1)] * 20,
                                     "euskadi": [dia(1.2)] * 8})
d = app.detect_factor_drift("ezt") or {}
check("E3 'cams_sensores' es MODELO: con cabina manda la cabina aunque "
      "tenga menos dias", d.get("basis") == "euskadi", str(d.get("basis")))
app._esod_db = lambda: _InfluxBases({"cams_sensores": [dia(1.1)] * 3})
d = app.detect_factor_drift("d29") or {}
check("E4 solo la base nueva (zona nueva) -> la usa", d.get("basis")
      == "cams_sensores", str(d.get("basis")))
# ─────────────────────────────────────────────────────────────────────────────
print("== F. deriva por sensor: la zona y cada sensor, cada uno en su serie ==")


class _InfluxMacs:
    """{(mac, base): [puntos diarios]}; mac None = punto sin etiqueta."""
    def __init__(self, series):
        self.series = series
        self.selects = 0

    def query(self, q):
        if "SHOW FIELD KEYS" in q:
            return _RS([(("pm_factor_history", None),
                         [{"fieldKey": "pm_factor_pm25"},
                          {"fieldKey": "pm_factor_pm10"}])])
        self.selects += 1
        return _RS([(("pm_factor_history",
                      {"basis": b, **({"mac": m} if m else {})}), list(p))
                    for (m, b), p in self.series.items()])

    def close(self):
        pass


estable = [dia(1.2)] * 20
deriva = [dia(1.2)] * 14 + [dia(1.6)] * 6
fake = _InfluxMacs({(None, "euskadi"): [dia(1.2)] * 30})
app._esod_db = lambda: fake
d = app.detect_factor_drift("ezt") or {}
check("F1 historial solo anterior a la separacion: no se juzga y se dice "
      "cuanto hay", d.get("metrics") == {} and
      d.get("sin_etiqueta_sensor_dias") == 30 and "1.6.0" in d.get("note", ""),
      str(d)[:200])
check("F2 y un sensor sin serie propia no tiene veredicto",
      app.detect_factor_drift("ezt", mac="EZTB") is None)
fake = _InfluxMacs({("zona", "euskadi"): estable,
                    ("EZTA", "euskadi"): estable,
                    ("EZTB", "euskadi"): deriva,
                    (None, "euskadi"): [dia(1.2)] * 30})
app._esod_db = lambda: fake
d = app.detect_factor_drift("ezt") or {}
s_ = app.drift_sensores("ezt")
check("F3 la deriva de UN sensor se ve en su serie; la zona sigue estable",
      d["metrics"]["pm25"]["status"] == "estable"
      and s_["EZTB"]["metrics"]["pm25"]["status"] == "deriva"
      and s_["EZTB"]["metrics"]["pm25"]["direction"] == "sensor_lee_mas_bajo"
      and s_["EZTA"]["metrics"]["pm25"]["status"] == "estable",
      f"{d['metrics']['pm25']['status']} {s_}")
# (Con la serie mezclada de antes, los 6 dias de 1,6 de EZTB eran 6 de los
# ~140 puntos diarios de siete sensores: la mediana se quedaba en 1,2 y la
# deriva no se veia. Es el argumento del caso 13; no se prueba aqui porque
# el codigo que lo hacia ya no existe.)
app._sensor_names = lambda: {"EZTB": "Balcon"}
fake.selects = 0
j = cli.get("/drift/ezt").get_json()["zones"]["ezt"]
check("F5 /drift: zona, sensores con nombre y lista de los que derivan, con "
      "UNA consulta", j["sensores_en_deriva"] == ["EZTB"]
      and j["sensores"]["EZTB"]["name"] == "Balcon"
      and j["metrics"]["pm25"]["status"] == "estable" and fake.selects == 1,
      f"{j.get('sensores_en_deriva')} selects={fake.selects}")
j = cli.get("/drift/ezt?mac=EZTB").get_json()["zones"]["ezt"]
check("F6 /drift?mac= da el detalle completo de ese sensor",
      j["mac"] == "EZTB" and j["metrics"]["pm25"]["status"] == "deriva"
      and "note" in j["metrics"]["pm25"], str(j)[:200])
# el ciclo de publicacion: zona y sensores en el mismo ciclo, una lectura
app._DRIFT_CACHE.clear()
fake.selects = 0
app.zone_sensor_center = lambda geo3, hours=168, mac=None: (SLAT, SLON, 7)
z = app.zone_statistics(GEO3, H)
sb = app.zone_statistics(GEO3, H, mac="EZTB")
check("F7 en el analisis, la zona lleva SU deriva y cada sensor la suya, "
      "con una sola consulta", fake.selects == 1
      and z["factor_drift"]["mac"] == "zona"
      and sb["factor_drift"]["mac"] == "EZTB"
      and sb["factor_drift"]["metrics"]["pm25"]["status"] == "deriva",
      f"selects={fake.selects}")
app._esod_db = viejo_esod_db

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")