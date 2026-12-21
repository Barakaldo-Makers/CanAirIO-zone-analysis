# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.10.0: aerosoles en la tarjeta de zona (brief del 20-dic). Reparto del
# AOD a 550 nm por componente (NASA GEOS-CF, análisis) y polvo cerca del
# suelo (CAMS vía Open-Meteo). Contexto de MODELO: no entra en el análisis.
#
#   cd tests && python3 test_aerosoles.py
#
# Hermético: ni la NASA ni Open-Meteo; caché en una carpeta temporal.
import json
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

CACHE = tempfile.mkdtemp(prefix="aerosoles-test-")
os.environ["GEOSCF_CACHE_DIR"] = CACHE

import logging  # noqa: E402

import app  # noqa: E402
import geoscf  # noqa: E402

logging.disable(logging.CRITICAL)
FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


H = 3600
FIN = 1766145600               # 2025-12-19T12:00Z, inicio de la última hora
COMP = ("sulfato_nitrato", "organico", "polvo", "sal_marina", "carbono_negro")
BASE = {"sulfato_nitrato": 0.045, "organico": 0.030, "polvo": 0.015,
        "sal_marina": 0.007, "carbono_negro": 0.003}


def serie(valor, horas=24, fin=FIN, faltan=()):
    return {fin - i * H: valor for i in range(horas) if i not in faltan}


def comp_completo(escala=1.0, horas=24, fin=FIN):
    return {k: serie(v * escala, horas, fin) for k, v in BASE.items()}


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ─────────────────────────────────────────────────────────────────────────────
print("== A. resumen del AOD (geoscf.resumen_aod) ==")
r = geoscf.resumen_aod(comp_completo(), umbral=0.05)
check("A1 24 h completas: estado ok, ventana y fechas",
      r["status"] == "ok" and r["common_hours"] == 24
      and r["valid_from"] == FIN - 23 * H and r["valid_until"] == FIN + H, r)
check("A2 AOD total = suma de las medias (0,1)", abs(r["aod_total"] - 0.1) < 1e-9,
      r["aod_total"])
check("A3 fracciones correctas y con los nombres publicados",
      r["fractions"] == {"sna": 0.45, "organic": 0.3, "dust": 0.15,
                         "sea_salt": 0.07, "black_carbon": 0.03}, r["fractions"])
check("A4 las fracciones suman 1", abs(sum(r["fractions"].values()) - 1) < 0.005)
check("A5 dominante: sulfato-nitrato-amonio (sna)", r["dominant"] == "sna")

# horas sueltas que faltan en algún componente: solo se usan las comunes
c = comp_completo()
c["polvo"] = serie(0.015, faltan=(3, 4))          # faltan 2 h de polvo
c["organico"] = {t: (0.9 if t in (FIN - 3 * H, FIN - 4 * H) else v)
                 for t, v in serie(0.030).items()}  # y en esas, orgánico raro
r = geoscf.resumen_aod(c, umbral=0.05)
check("A6 horas desalineadas: medias sobre las 22 comunes, no sobre cada serie",
      r["common_hours"] == 22 and r["aod"]["organic"] == 0.03, r)
check("A7 cobertura por componente", r["coverage"]["dust"] == 22
      and r["coverage"]["sna"] == 24, r["coverage"])
check("A8 con 22 >= 18 horas comunes no es 'partial'", r["status"] == "ok", r["status"])
c = comp_completo()
c["sal_marina"] = serie(0.007, faltan=tuple(range(0, 24, 3)))   # 16 de 24
r = geoscf.resumen_aod(c, umbral=0.05)
check("A9 con 16 de 24 horas comunes: 'partial' y lo dice",
      r["status"] == "partial" and r["common_hours"] == 16
      and "partial" in r["flags"], r)
c = comp_completo()
c["polvo"] = serie(0.015, fin=FIN - 2 * H)       # polvo acaba 2 h antes
r = geoscf.resumen_aod(c, umbral=0.05)
check("A10 la ventana acaba en la última hora COMÚN (no la de cada serie)",
      r["valid_until"] == FIN - 2 * H + H, iso(r["valid_until"]))

r = geoscf.resumen_aod(comp_completo(escala=0.0))
check("A11 AOD cero: sin división por cero, fracciones nulas, low_signal",
      r["aod_total"] == 0 and r["fractions"] is None
      and r["status"] == "low_signal", r)
r = geoscf.resumen_aod(comp_completo(escala=0.5))    # total 0,05 < 0,1
check("A12 AOD bajo (0,05 < 0,1): low_signal, con total y fracciones",
      r["status"] == "low_signal" and abs(r["aod_total"] - 0.05) < 1e-9
      and r["fractions"]["sna"] == 0.45, r)
check("A13 en ningún caso dice 'aire limpio'",
      "limpio" not in json.dumps(r, ensure_ascii=False).lower())
c = comp_completo()
del c["sal_marina"]
r = geoscf.resumen_aod(c)
check("A14 falta un componente entero: unavailable con el motivo",
      r["status"] == "unavailable" and "sea_salt" in r["reason"], r)
r = geoscf.resumen_aod({})
check("A15 sin nada: unavailable", r["status"] == "unavailable")

# ─────────────────────────────────────────────────────────────────────────────
print("== B. tarea de fondo (refresca_aerosoles) ==")
EJE = {"t0": FIN - 1000 * H, "n_tiempo": 1001, "paso_s": 3600.0,
       "lat0": -90.0, "dlat": 0.25, "nlat": 721,
       "lon0": -180.0, "dlon": 0.25, "nlon": 1440, "dims": {}}
PUNTOS = {"ezt": (43.29, -2.99), "ezx": (43.31, -2.98),   # misma celda 0,25°
          "u33": (52.52, 13.40)}
PEDIDAS = []
RESPUESTA = {"modo": "ok", "fin": FIN, "parcial": None, "pausa": 0.0}


def fake_fetch_components(hours=48, lat=None, lon=None, presupuesto=None):
    PEDIDAS.append({"lat": lat, "lon": lon, "hours": hours,
                    "presupuesto": presupuesto})
    if RESPUESTA["pausa"]:
        time.sleep(RESPUESTA["pausa"])
    geoscf._ultima[geoscf.GEOSCF_XGC] = {"parcial": RESPUESTA["parcial"]}
    if RESPUESTA["modo"] == "error":
        raise TimeoutError("la NASA no contesta")
    if RESPUESTA["modo"] == "vacio":
        return {}
    return comp_completo(fin=RESPUESTA["fin"])


def no_aqc(*a, **k):
    raise AssertionError("no se debe pedir la colección AQC")


geoscf.eje = lambda col, forzar=False: EJE
geoscf.fetch_components = fake_fetch_components
geoscf.fetch_series = no_aqc
app._punto_ref = lambda g, mac=None: PUNTOS[g]


def reinicia(memoria_tambien=True):
    PEDIDAS.clear()
    RESPUESTA.update(modo="ok", fin=FIN, parcial=None, pausa=0.0)
    if memoria_tambien:                 # proceso nuevo y sin nada en disco
        app._aerosoles["zonas"].clear()
        app._aerosoles["cargado"] = False
        try:
            os.remove(os.path.join(CACHE, "aerosoles.json"))
        except FileNotFoundError:
            pass


AHORA = FIN + 30 * H
reinicia()
out = app.refresca_aerosoles(zonas=["ezt", "ezx", "u33"], ahora=AHORA)
z = out["zonas"]
check("B1 tres zonas, dos celdas: dos consultas a la NASA, no tres",
      len(PEDIDAS) == 2 and out["celdas"] == 2, PEDIDAS)
check("B2 las dos zonas de la misma celda comparten el resultado",
      z["ezt"]["valid_until"] == z["ezx"]["valid_until"]
      and z["ezt"]["cell"] == z["ezx"]["cell"], (z["ezt"], z["ezx"]))
check("B3 bloque completo: modelo, AOD550, fechas UTC, fracciones, estado ok",
      z["ezt"]["model"] == "NASA GEOS-CF v2" and z["ezt"]["quantity"] == "AOD550"
      and z["ezt"]["valid_from"] == iso(FIN - 23 * H)
      and z["ezt"]["valid_until"] == iso(FIN + H)
      and z["ezt"]["retrieved_at"] == iso(AHORA)
      and z["ezt"]["fractions"]["sna"] == 0.45 and z["ezt"]["status"] == "ok",
      z["ezt"])
check("B4 la edad sale del 'hasta' de XGC: no se pide la colección AQC",
      True)   # fetch_series lanza si se llamara: B1-B3 no habrían pasado
check("B5 cada celda recibe como mucho el presupuesto que queda",
      all(p["presupuesto"] <= min(geoscf.GEOSCF_BUDGET_S, app.AEROSOLES_BUDGET_S)
          for p in PEDIDAS), PEDIDAS)
ruta = os.path.join(CACHE, "aerosoles.json")
check("B6 guardado en la caché persistente (GEOSCF_CACHE_DIR)",
      os.path.exists(ruta) and not [f for f in os.listdir(CACHE)
                                    if f.endswith(".tmp")], os.listdir(CACHE))

# la NASA falla: se reutiliza el último bueno TAL CUAL, marcado stale
antes = dict(z["ezt"])
PEDIDAS.clear()
RESPUESTA["modo"] = "error"
z = app.refresca_aerosoles(zonas=["ezt", "ezx", "u33"], ahora=AHORA + H)["zonas"]
check("B7 timeout de la NASA: conserva el último resultado y lo marca stale",
      z["ezt"]["status"] == "stale" and "stale" in z["ezt"]["flags"]
      and "no contesta" in z["ezt"]["stale_reason"], z["ezt"])
check("B8 ... sin cambiarle las fechas (valid_* y retrieved_at son los de antes)",
      all(z["ezt"][k] == antes[k] for k in ("valid_from", "valid_until",
                                             "retrieved_at"))
      and z["ezt"]["checked_at"] == iso(AHORA + H), (antes, z["ezt"]))

# sin nada previo y la NASA falla: unavailable
reinicia()
RESPUESTA["modo"] = "error"
z = app.refresca_aerosoles(zonas=["u33"], ahora=AHORA)["zonas"]
check("B9 timeout sin resultado previo: unavailable con el motivo",
      z["u33"]["status"] == "unavailable" and "no contesta" in z["u33"]["reason"],
      z["u33"])

# llenado a medias. Va de lo más nuevo a lo más antiguo: si el resumen ya
# llega a la última hora de la NASA, lo que faltó es viejo y el dato está al
# día (caso real de d2g el 20-dic). Si no llega, sí es stale.
reinicia()
RESPUESTA["parcial"] = "presupuesto de 75s agotado"
z = app.refresca_aerosoles(zonas=["ezt"], ahora=AHORA)["zonas"]
check("B10 llenado a medias pero al día (hasta la última hora de la NASA): "
      "ok, con la nota del llenado",
      z["ezt"]["status"] == "ok" and "stale" not in z["ezt"]["flags"]
      and "presupuesto" in z["ezt"]["fill_note"], z["ezt"])
reinicia()
RESPUESTA.update(parcial="presupuesto de 75s agotado", fin=FIN - 3 * H)
z = app.refresca_aerosoles(zonas=["ezt"], ahora=AHORA)["zonas"]
check("B10b llenado a medias y la NASA tiene horas más nuevas: stale, con "
      "su fecha, el motivo y hasta dónde llega la NASA",
      z["ezt"]["status"] == "stale" and z["ezt"]["valid_until"] == iso(FIN - 2 * H)
      and "presupuesto" in z["ezt"]["stale_reason"]
      and z["ezt"]["newer_until"] == iso(FIN + H), z["ezt"])

# persistencia: se "reinicia el proceso" (memoria vacía) y se lee de disco
reinicia()
app.refresca_aerosoles(zonas=["ezt", "u33"], ahora=AHORA)
guardado = json.load(open(ruta, encoding="utf-8"))["zonas"]
app._aerosoles["zonas"].clear()
app._aerosoles["cargado"] = False
geoscf.fetch_components = lambda *a, **k: (_ for _ in ()).throw(
    AssertionError("publicar no debe llamar a la NASA"))
geoscf.eje = lambda *a, **k: (_ for _ in ()).throw(
    AssertionError("publicar no debe llamar a la NASA"))
b = app._bloque_aerosoles_zona("ezt", ahora=AHORA + 5 * H)
check("B11 tras reiniciar, el último resultado sigue ahí (leído de disco)",
      b["geos_cf_aod"] == guardado["ezt"], (b, guardado.get("ezt")))
check("B12 y conserva su 'hasta': la edad sigue avanzando en la web",
      b["geos_cf_aod"]["valid_until"] == iso(FIN + H))
check("B13 publicar solo lee: no llama a la NASA (lanzaría)", True)
b = app._bloque_aerosoles_zona("xyz", ahora=AHORA)
check("B14 zona sin refresco todavía: unavailable, sin romper",
      b["geos_cf_aod"]["status"] == "unavailable")
geoscf.eje = lambda col, forzar=False: EJE
geoscf.fetch_components = fake_fetch_components

# sin solapes: con un refresco en marcha, otro no hace nada
reinicia()
app._aerosoles_en_marcha.acquire()
try:
    r = app.refresca_aerosoles(zonas=["ezt"], ahora=AHORA)
finally:
    app._aerosoles_en_marcha.release()
check("B15 con otro refresco en marcha, este no hace nada",
      r == {"omitido": "otro refresco en marcha"} and not PEDIDAS, (r, PEDIDAS))
reinicia()
RESPUESTA["pausa"] = 0.3
res = []
hs = [threading.Thread(target=lambda: res.append(
    app.refresca_aerosoles(zonas=["ezt", "u33"], ahora=AHORA))) for _ in range(3)]
[h.start() for h in hs]
[h.join() for h in hs]
check("B16 tres a la vez: uno trabaja, dos se omiten; dos consultas en total",
      sum(1 for x in res if "omitido" in x) == 2 and len(PEDIDAS) == 2,
      (res, len(PEDIDAS)))

# presupuesto total de la ejecución
reinicia()
RESPUESTA["pausa"] = 0.2
orig_b = app.AEROSOLES_BUDGET_S
app.AEROSOLES_BUDGET_S = 5.1          # tras la 1ª celda quedan < 5 s
z = app.refresca_aerosoles(zonas=["ezt", "u33"], ahora=AHORA)["zonas"]
app.AEROSOLES_BUDGET_S = orig_b
check("B17 presupuesto total agotado: la celda siguiente no se pide",
      len(PEDIDAS) == 1 and z["u33"]["status"] == "unavailable"
      and "presupuesto" in z["u33"]["reason"], (PEDIDAS, z["u33"]))


class Sch:
    timezone = __import__("datetime").timezone.utc

    def __init__(self):
        self.t = []

    def add_job(self, f, trigger, **kw):
        self.t.append((f, trigger, kw))


s = Sch()
txt = app._programa_aerosoles(s)
f, disparo, kw = s.t[0]
from datetime import datetime, timezone  # noqa: E402
sig = disparo.get_next_fire_time(None, datetime(2026, 12, 20, 10, 5, tzinfo=timezone.utc))
check("B18 programada a las :20, max_instances=1, coalesce, id 'aerosoles'",
      f is app.refresca_aerosoles and sig.minute == 20 and sig.hour == 10
      and kw.get("max_instances") == 1 and kw.get("coalesce") is True
      and kw.get("id") == "aerosoles" and txt == "minuto 20", (txt, kw, sig))
orig_m = app.AEROSOLES_MINUTE
app.AEROSOLES_MINUTE = "75"
s = Sch()
txt = app._programa_aerosoles(s)
app.AEROSOLES_MINUTE = orig_m
check("B19 minuto inválido: apagados, sin caerse", not s.t and "apagados" in txt, txt)

# ─────────────────────────────────────────────────────────────────────────────
print("== C. polvo cerca del suelo (CAMS vía Open-Meteo) ==")


class Resp:
    def __init__(self, j, status=200):
        self._j, self.status_code, self.text = j, status, json.dumps(j)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise app.requests.HTTPError(str(self.status_code))

    def json(self):
        return self._j


T0 = int(time.time() // 3600) * 3600
HORAS = [T0 + (i - 30) * H for i in range(48)]     # 30 pasadas, 18 futuras
TXT = [time.strftime("%Y-%m-%dT%H:%M", time.gmtime(t)) for t in HORAS]
PETICIONES = []


def respuesta(polvo="ok"):
    h = {"time": TXT, "pm2_5": [5.0] * 48, "pm10": [9.0] * 48,
         "sulphur_dioxide": [1.0] * 48, "nitrogen_dioxide": [10.0] * 48,
         "ozone": [50.0] * 48, "aerosol_optical_depth": [0.1] * 48}
    u = {"dust": "μg/m³"}
    if polvo == "ok":
        h["dust"] = [float(i) for i in range(48)]
    elif polvo == "cero":
        h["dust"] = [0.0] * 48
    elif polvo == "nulos":
        h["dust"] = [None] * 48
    elif polvo == "viejo":
        h["dust"] = [2.0 if i < 20 else None for i in range(48)]
    return {"hourly": h, "hourly_units": u}


def con(polvo, rechazo=False):
    def get(url, params=None, timeout=None):
        PETICIONES.append(params["hourly"])
        if rechazo and "dust" in params["hourly"]:
            return Resp({"error": True, "reason": "Cannot initialize dust"}, 400)
        return Resp(respuesta(polvo))
    return get


def prueba(polvo, rechazo=False, lat=10.0, lon=20.0):
    app._sat_cache.clear()
    app._cams_polvo.clear()
    app._CAMS_POLVO["rechazado"] = False
    PETICIONES.clear()
    app.requests.get = con(polvo, rechazo)
    ref = app.fetch_reference("zzz", 48, lat=lat, lon=lon)
    return ref, app.polvo_cams_bloque(lat, lon, ahora=T0 + 600)


ref, b = prueba("ok")
check("C1 'dust' va en la MISMA petición que la referencia CAMS",
      len(PETICIONES) == 1 and "dust" in PETICIONES[0]
      and "aerosol_optical_depth" in PETICIONES[0], PETICIONES)
check("C2 última hora modelada no futura, su valor y la unidad de la API",
      b["status"] == "ok" and b["valid_at"] == iso(T0) and b["value"] == 30.0
      and b["unit"] == "μg/m³" and b["model"] == "CAMS via Open-Meteo", b)
check("C3 el polvo NO entra en el dict de referencia (ni en la comparación)",
      "dust" not in ref and set(ref) == set(app.SAT_VARS) | {"aod"}, sorted(ref))
_, b = prueba("cero")
check("C4 un 0 que devuelve la API es un 0 válido", b["status"] == "ok"
      and b["value"] == 0.0, b)
_, b = prueba("nulos")
check("C5 todo nulo: unavailable, NUNCA 0", b["status"] == "unavailable"
      and "value" not in b, b)
_, b = prueba("ausente")
check("C6 campo ausente: unavailable, NUNCA 0", b["status"] == "unavailable"
      and "value" not in b and "no trae" in b["reason"], b)
_, b = prueba("viejo")
check("C7 último dato de hace más de 6 h: stale, con su hora de validez",
      b["status"] == "stale" and b["valid_at"] == iso(HORAS[19]), b)
ref, b = prueba("ok", rechazo=True)
check("C8 si la API rechazara 'dust', la referencia CAMS sigue funcionando",
      len(PETICIONES) == 2 and "dust" not in PETICIONES[1]
      and ref.get("pm25") and b["status"] == "unavailable"
      and app._CAMS_POLVO["rechazado"], (PETICIONES, b))
app._sat_cache.clear()
PETICIONES.clear()
app.fetch_reference("zzz", 48, lat=11.0, lon=21.0)
check("C9 ... y no se vuelve a pedir", "dust" not in PETICIONES[0], PETICIONES)
app._CAMS_POLVO["rechazado"] = False
app._cams_polvo.clear()
b = app.polvo_cams_bloque(1.0, 2.0)
check("C10 punto sin consulta CAMS todavía: unavailable",
      b["status"] == "unavailable", b)

# ─────────────────────────────────────────────────────────────────────────────
print("== D. no toca el análisis ==")
fuente = open(app.__file__, encoding="utf-8").read()
cuerpo = fuente.split("def zone_statistics(", 1)[1].split("\ndef ", 1)[0]
check("D1 zone_statistics no usa aerosoles, polvo ni fetch_components",
      not any(x in cuerpo for x in ("aerosol", "polvo", "fetch_components",
                                    "_cams_polvo")))
ciclo = fuente.split("def _ciclo(", 1)[1].split("\ndef ", 1)[0]
check("D2 el ciclo tampoco", not any(x in ciclo for x in
                                     ("aerosol", "fetch_components")))

# ─────────────────────────────────────────────────────────────────────────────
print("== E. acciones caras protegidas (ADMIN_TOKEN) ==")
LLAMADO = []
app.refresca_aerosoles = lambda zonas=None, ahora=None: (
    LLAMADO.append("aerosoles") or {"zonas": {}, "celdas": 0, "segundos": 0})
app.publish_site = lambda: (LLAMADO.append("publicar") or (1, 1))
app.scheduled_analysis = lambda: LLAMADO.append("ciclo")
app.telegram_send = lambda txt: (LLAMADO.append("telegram") or True)
app.daily_summary = lambda: LLAMADO.append("resumen")
cli = app.app.test_client()
CLAVE = "prueba-1234567890"   # de prueba, no es una credencial


def pide(url, token=None):
    LLAMADO.clear()
    h = {"X-Admin-Token": token} if token is not None else {}
    r = cli.get(url, headers=h)
    return r.status_code, list(LLAMADO), r.get_json()


for sin in ("", "CHANGE_ME"):
    app.ADMIN_TOKEN = sin
    nombre = "sin ADMIN_TOKEN" if not sin else "ADMIN_TOKEN=CHANGE_ME"
    st, ll, j = pide("/aerosoles-debug?refrescar=1", token="CHANGE_ME")
    check(f"E1 {nombre}: ?refrescar=1 cerrado (403) y no refresca",
          st == 403 and not ll and "ADMIN_TOKEN" in j["error"], (st, ll, j))
    st, ll, _ = pide("/aerosoles-debug")
    check(f"E2 {nombre}: ver el estado sigue abierto", st == 200 and not ll, st)
    res = [pide(u)[:2] for u in ("/publish", "/run-cycle", "/telegram/test",
                                   "/summary/daily")]
    check(f"E3 {nombre}: /publish, /run-cycle, /telegram/test y "
          "/summary/daily abiertos, como hasta ahora",
          res == [(200, ["publicar"]), (200, ["ciclo"]), (200, ["telegram"]),
                  (200, ["resumen"])], res)

app.ADMIN_TOKEN = CLAVE
for url, que in (("/aerosoles-debug?refrescar=1", "aerosoles"),
                 ("/publish", "publicar"), ("/run-cycle", "ciclo"),
                 ("/telegram/test", "telegram"), ("/summary/daily", "resumen")):
    st0, ll0, _ = pide(url)
    st1, ll1, _ = pide(url, token="otro")
    st2, ll2, _ = pide(url, token=CLAVE)
    check(f"E4 con ADMIN_TOKEN, {url}: sin cabecera 403, mal 403, bien 200",
          (st0, st1, st2) == (403, 403, 200) and not ll0 and not ll1
          and ll2 == [que], ((st0, ll0), (st1, ll1), (st2, ll2)))
st, ll, j = pide("/aerosoles-debug?refrescar=1", token="otro")
check("E5 la respuesta de rechazo no enseña el token",
      CLAVE not in json.dumps(j), j)
app.ADMIN_TOKEN = ""

shutil.rmtree(CACHE, ignore_errors=True)
print()
if FALLOS:
    print(f"{len(FALLOS)} FALLOS: {FALLOS}")
    sys.exit(1)
print("TODAS BIEN")