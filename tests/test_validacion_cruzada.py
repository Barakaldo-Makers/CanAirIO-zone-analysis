# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# P0 (1.8.0): validación cruzada sin consultas de posición en los bucles.
#
# Antes, cross_sensor_validation() llamaba a _sensor_distance() por cada
# sensor, hora, vecino y métrica, y cada llamada abría un cliente y lanzaba
# DOS consultas last("geo"). Ahora: una consulta agrupada por "mac" por
# validación y una distancia por pareja.
#
# Este fichero lleva una COPIA LITERAL de las funciones de 5c53a8f (REF_SRC)
# para comparar salidas sobre las mismas entradas: con posiciones válidas
# tienen que coincidir exactamente.
#
#   cd tests && python3 test_validacion_cruzada.py
#
# Hermético: InfluxDB simulado; cuenta las consultas por tipo.
import collections
import math
import os
import random
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import app  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


# ── geohash (codificador mínimo, el decodificador es el de app.py) ───────────
_B32 = "0123456789bcdefghjkmnpqrstuvwxyz"


def gh_encode(lat, lon, prec=7):
    la, lo = [-90.0, 90.0], [-180.0, 180.0]
    out, bits, ch, even = [], 0, 0, True
    while len(out) < prec:
        rng, v = (lo, lon) if even else (la, lat)
        mid = (rng[0] + rng[1]) / 2
        if v > mid:
            ch = ch * 2 + 1
            rng[0] = mid
        else:
            ch = ch * 2
            rng[1] = mid
        even = not even
        bits += 1
        if bits == 5:
            out.append(_B32[ch])
            bits, ch = 0, 0
    return "".join(out)


# ── InfluxDB simulado ────────────────────────────────────────────────────────
class RS:
    """Imita el ResultSet de influxdb-python: items() -> ((medida, tags), pts)."""

    def __init__(self, filas):
        self.filas = filas

    def items(self):
        return self.filas


ESC = {}                      # escenario: series, geo, fallo
CUENTA = collections.Counter()
CONSULTAS_POS = []


class Cli:
    def __init__(self):
        CUENTA["clientes"] += 1

    def close(self):
        CUENTA["cerrados"] += 1

    def query(self, q, epoch=None):
        if 'last("geo")' in q:
            CUENTA["posicion"] += 1
            CONSULTAS_POS.append(q)
            if ESC.get("falla_posiciones"):
                raise ConnectionError("InfluxDB no responde")
            macs = re.findall(r'"mac" = \'([^\']*)\'', q)
            filas = []
            for mac in macs:
                hist = ESC["geo"].get(mac, [])          # [(t, geo3, geo)]
                ok = [x for x in hist if x[0] >= ESC["ahora"] - 48 * 3600]
                if not ok:
                    continue
                g = max(ok)[2]                          # el más reciente
                tags = {"mac": mac} if "GROUP BY" in q else None
                filas.append((("m", tags), [{"time": 0, "geo": g}]))
            return RS(filas)
        if 'GROUP BY time(1h), "mac"' in q:
            CUENTA["series"] += 1
            filas = []
            for mac, mets in ESC["series"].items():
                horas = sorted({h for m in mets.values() for h in m})
                pts = []
                for h in horas:
                    p = {"time": h}
                    for m, serie in mets.items():
                        if h in serie:
                            p[m] = serie[h]
                    pts.append(p)
                filas.append((("m", {"mac": mac}), pts))
            return RS(filas)
        if 'last("name_1")' in q:
            CUENTA["nombres"] += 1
            return RS([(("m", {"mac": k}), [{"sname": f"S-{k[-2:]}"}])
                       for k in ESC["series"]])
        CUENTA["otras"] += 1
        return RS([])


app.influx_client = lambda *a, **k: Cli()

# ── la versión anterior, literal ─────────────────────────────────────────────
REF_SRC = r'''
def _sensor_distance(mac_a, mac_b):
    """Distancia haversine entre dos sensores por su posición geo (7 chars)."""
    try:
        c = influx_client()
        positions = {}
        for mac in (mac_a, mac_b):
            q = (f'SELECT last("geo") AS geo FROM "{MEASUREMENT}" '
                 f'WHERE "mac" = \'{mac}\' AND time > now() - 48h')
            res = c.query(q)
            for (_m, _t), pts in res.items():
                p0 = next(iter(pts), {})
                g = p0.get("geo")
                if g:
                    try:
                        positions[mac] = geohash_center(g)
                    except Exception:
                        pass
        c.close()
        if mac_a not in positions or mac_b not in positions:
            return None
        (la1, lo1), (la2, lo2) = positions[mac_a], positions[mac_b]
        R = 6371.0
        dla, dlo = math.radians(la2 - la1), math.radians(lo2 - lo1)
        a = math.sin(dla/2)**2 + math.cos(math.radians(la1)) * math.cos(math.radians(la2)) * math.sin(dlo/2)**2
        return 2 * R * math.asin(math.sqrt(a))
    except Exception:
        return None


def cross_sensor_validation(geo3, hours):
    """
    Para cada métrica medida por >= CROSS_MIN_SENSORS sensores, coteja cada
    sensor contra la mediana de los DEMÁS (consenso), hora a hora.
    Etiquetas: coherente / dudoso / divergente / sin_pares.
    """
    data = fetch_series_by_sensor(geo3, hours)
    if len(data) < CROSS_MIN_SENSORS:
        return None
    names = _sensor_names()
    # métricas con suficientes sensores y varianza real
    metric_sensors = {}
    for mac, mm in data.items():
        for m, pts in mm.items():
            if len(pts) >= CROSS_MIN_N and np.std(list(pts.values())) > 1e-9:
                metric_sensors.setdefault(m, []).append(mac)
    evaluated = [m for m, macs in metric_sensors.items()
                 if len(macs) >= CROSS_MIN_SENSORS]
    if not evaluated:
        return None
    sensors_out = {}
    notes = []
    for m in evaluated:
        macs = metric_sensors[m]
        for mac in macs:
            mine = data[mac][m]
            pairs = []
            for h, v in mine.items():
                others = [data[o][m][h] for o in macs
                          if o != mac and h in data[o][m]
                          and _sensor_distance(mac, o) <= CROSS_MAX_KM]
                if len(others) >= 2:      # consenso necesita >=2 vecinos
                    pairs.append((v, float(np.median(others))))
            if len(pairs) < CROSS_MIN_N:
                label, det = "sin_pares", {"n": len(pairs)}
            else:
                sv = np.array([p[0] for p in pairs])
                cv = np.array([p[1] for p in pairs])
                rho, _p = sps.spearmanr(sv, cv)
                rho = float(rho) if rho == rho else 0.0
                cm = float(np.mean(cv))
                dif_db = float(np.mean(sv - cv))
                if m in LOG_METRICS:
                    # El ruido va en dB: una escala logaritmica con cero
                    # arbitrario. Medir el sesgo como porcentaje del nivel medio
                    # no significa nada, y con los umbrales de concentracion
                    # (150/300 %) un nodo de ruido no podia salir divergente
                    # NUNCA: con un consenso de 40 dB, el 300 % exige una
                    # diferencia de 120 dB, o sea leer 160 dB, por encima del
                    # rango fisico. Ademas la rho de Spearman es ciega a un
                    # desplazamiento constante (el mismo patron desplazado
                    # 42 dB da rho = 1,000), que es justo el fallo tipico de un
                    # microfono. Asi que aqui manda la diferencia en dB.
                    a = abs(dif_db)
                    if a > acustica.ACU_DIV_DB or rho < 0.2:
                        label = "divergente"
                    elif a <= acustica.ACU_COH_DB and rho >= 0.5:
                        label = "coherente"
                    else:
                        label = "dudoso"
                    det = {"rho_consenso": round(rho, 2),
                           "dif_db": round(dif_db, 1),
                           "umbral_coherente_db": acustica.ACU_COH_DB,
                           "umbral_divergente_db": acustica.ACU_DIV_DB,
                           "n": len(pairs)}
                else:
                    bias_pct = (round(100.0 * dif_db / cm, 1)
                                if cm > 0 else None)
                    if rho >= 0.5 and (bias_pct is None or abs(bias_pct) <= 150):
                        label = "coherente"
                    elif rho < 0.2 or (bias_pct is not None
                                       and abs(bias_pct) > 300):
                        label = "divergente"
                    else:
                        label = "dudoso"
                    det = {"rho_consenso": round(rho, 2), "bias_pct": bias_pct,
                           "n": len(pairs)}
            s = sensors_out.setdefault(mac, {"name": names.get(mac, mac[-6:]),
                                             "labels": {}, "detail": {}})
            s["labels"][m] = label
            s["detail"][m] = det
            if label == "divergente":
                lbl = METRICS.get(m, {}).get("label", m)
                if m in LOG_METRICS:
                    notes.append(f"{s['name']}: {lbl} divergente del consenso "
                                 f"local ({det.get('dif_db'):+} dB, "
                                 f"rho={det.get('rho_consenso')})")
                else:
                    notes.append(f"{s['name']}: {lbl} divergente del consenso "
                                 f"local (rho={det.get('rho_consenso')}, "
                                 f"sesgo {det.get('bias_pct')}%)")
    return {"metrics_evaluated": evaluated, "min_sensors": CROSS_MIN_SENSORS,
            "sensors": sensors_out, "notes": notes or None,
            "excluded": _cross_excluded(data, sensors_out, names) or None}
'''


def referencia(geo3, hours):
    ns = dict(vars(app))
    exec(compile(REF_SRC, "ref_5c53a8f", "exec"), ns)
    return ns["cross_sensor_validation"](geo3, hours)


# ── generador de escenarios ──────────────────────────────────────────────────
AHORA = 1_780_000_000 // 3600 * 3600


def escenario(sensores, H=48, huecos=0.0, semilla=1):
    """sensores: lista de (mac, lat, lon, {metrica: (base, sesgo, ruido)})"""
    rnd = random.Random(semilla)
    series, geo = {}, {}
    comun = {h: 10 + 6 * math.sin(h / 7.0) for h in range(H)}
    for mac, lat, lon, mets in sensores:
        geo[mac] = [(AHORA - 3600, "zzz", gh_encode(lat, lon))]
        d = {}
        for m, (base, sesgo, ruido) in mets.items():
            s = {}
            for i in range(H):
                if rnd.random() < huecos:
                    continue
                v = base * (comun[i] / 10) * sesgo + rnd.gauss(0, ruido)
                lo, hi = app.METRICS[m]["range"]
                s[AHORA - (H - i) * 3600] = round(min(max(v, lo), hi), 3)
            d[m] = s
        series[mac] = d
    ESC.clear()
    ESC.update(series=series, geo=geo, ahora=AHORA)


NOTAS_EN = []      # (notas en español, notas en inglés) de cada salida nueva


def corre(func, geo3="zzz", hours=48):
    CUENTA.clear()
    CONSULTAS_POS.clear()
    out = func(geo3, hours)
    # la versión de referencia es anterior a las notas en inglés (1.11.0):
    # se comparan aparte, al final
    if isinstance(out, dict) and "notes_en" in out:
        NOTAS_EN.append((out.get("notes"), out.pop("notes_en")))
    return out, dict(CUENTA)


DIST = collections.Counter()
_dist_original = app._distancia_km


def _dist_contada(p1, p2):
    DIST["n"] += 1
    return _dist_original(p1, p2)


app._distancia_km = _dist_contada

PM = {"pm25": (12, 1.0, 1.5), "pm10": (20, 1.0, 2.0), "pm1": (8, 1.0, 1.0),
      "tmp": (15, 1.0, 0.6), "hum": (70, 1.0, 3.0)}

# ─────────────────────────────────────────────────────────────────────────────
print("== A. caso de referencia: 10 sensores, 48 h, 2 métricas ==")
D29 = [(3.4516 + 0.004 * (i % 4), -76.5320 + 0.004 * (i // 4)) for i in range(10)]
sens = [(f"AA:00:00:00:00:{i:02X}", la, lo,
         {"pm25": PM["pm25"], "pm10": PM["pm10"]}) for i, (la, lo) in enumerate(D29)]
escenario(sens)
viejo, cv = corre(referencia)
DIST.clear()
nuevo, cn = corre(app.cross_sensor_validation)
check("A1 la versión anterior hace 2 x 10 x 9 x 48 x 2 = 17.280 consultas de "
      "posición", cv["posicion"] == 17280, str(cv))
check("A2 la nueva hace UNA, con UN cliente más que las series y los nombres",
      cn["posicion"] == 1 and cn["clientes"] == 3, str(cn))
check("A3 como mucho 45 distancias distintas", DIST["n"] <= 45, str(DIST))
check("A4 misma salida, exactamente", nuevo == viejo)
check("A5 todos los clientes se cierran", cn["clientes"] == cn["cerrados"], str(cn))

print("== B. no crece con las horas ni con las métricas ==")
sens = [(f"AA:00:00:00:00:{i:02X}", la, lo, dict(PM)) for i, (la, lo) in enumerate(D29)]
escenario(sens, H=168, huecos=0.1, semilla=2)
nuevo, cn = corre(app.cross_sensor_validation, hours=168)
QP = CONSULTAS_POS[0] if CONSULTAS_POS else ""
check("B1 168 h y 5 métricas: sigue siendo una consulta de posición",
      cn["posicion"] == 1, str(cn))
check("B2 y el resultado evalúa las 5 métricas",
      sorted(nuevo["metrics_evaluated"]) == sorted(PM), str(nuevo["metrics_evaluated"]))
viejo, cv = corre(referencia, hours=168)
check("B3 misma salida que la versión anterior (que hizo "
      f"{cv['posicion']} consultas)", nuevo == viejo)
check("B4 la consulta conserva la selección: last(geo), 48 h aunque la "
      "ventana sea de 168 h, agrupada por mac y SIN filtrar por zona",
      'last("geo")' in QP and "now() - 48h" in QP and 'GROUP BY "mac"' in QP
      and "geo3" not in QP, QP[:160])

print("== C. zonas como las de hoy ==")
# ezt: dos grupos a ~10 km (Barakaldo y Galdakao), umbral 5 km
EZT = [(43.2970, -2.9900), (43.2985, -2.9850), (43.2950, -2.9930),
       (43.2290, -2.8740), (43.2310, -2.8700), (43.2270, -2.8770),
       (43.2330, -2.8800)]
mets_ezt = [{"pm25": PM["pm25"], "pm10": PM["pm10"], "pm1": PM["pm1"], "tmp": PM["tmp"]}] * 3 \
    + [{"db": (45, 1.0, 2.0)}] * 3 + [{"no2": (30, 1.0, 3.0)}]
# un sensor de PM que lee la mitad (degradado) para que haya etiquetas distintas
mets_ezt[1] = {"pm25": (12, 0.05, 0.4), "pm10": PM["pm10"], "pm1": PM["pm1"], "tmp": PM["tmp"]}
sens = [(f"EZ:00:00:00:00:{i:02X}", la, lo, mets_ezt[i]) for i, (la, lo) in enumerate(EZT)]
escenario(sens, huecos=0.05, semilla=3)
viejo, cv = corre(referencia)
DIST.clear()
nuevo, cn = corre(app.cross_sensor_validation)
check(f"C1 ezt: de {cv['posicion']} consultas de posición a {cn['posicion']}",
      cn["posicion"] == 1 and cv["posicion"] > 1000, f"{cv} {cn}")
check("C2 ezt: misma salida, etiquetas incluidas", nuevo == viejo,
      f"{nuevo and nuevo['sensors']}")
etiq = {k: v["labels"] for k, v in nuevo["sensors"].items()}
check("C3 ezt: se evalúan PM, temperatura y ruido, cada grupo consigo mismo",
      sorted(nuevo["metrics_evaluated"]) == ["db", "pm1", "pm10", "pm25", "tmp"]
      and all("db" in etiq[f"EZ:00:00:00:00:{i:02X}"] for i in (3, 4, 5))
      and all("pm25" in etiq[f"EZ:00:00:00:00:{i:02X}"] for i in (0, 1, 2)), str(etiq))
sens = [(f"D2:00:00:00:00:{i:02X}", la, lo, dict(PM)) for i, (la, lo) in enumerate(D29)]
sens[4] = (sens[4][0], sens[4][1], sens[4][2], {**PM, "pm25": (12, 5.0, 1.0)})
escenario(sens, huecos=0.08, semilla=4)
viejo, cv = corre(referencia)
nuevo, cn = corre(app.cross_sensor_validation)
check(f"C4 d29: de {cv['posicion']} consultas a {cn['posicion']}, misma salida",
      cn["posicion"] == 1 and nuevo == viejo)
check("C5 d29: el sensor con sesgo sale en las notas igual que antes",
      nuevo["notes"] == viejo["notes"] and nuevo["notes"], str(nuevo["notes"]))

print("== D. casos límite ==")
# D1 zona sin métricas evaluables: solo 2 sensores por métrica
sens = [(f"AA:00:00:00:01:{i:02X}", la, lo, {"pm25": PM["pm25"]} if i < 2 else {"tmp": PM["tmp"]})
        for i, (la, lo) in enumerate(D29[:4])]
escenario(sens)
nuevo, cn = corre(app.cross_sensor_validation)
viejo, _ = corre(referencia)
check("D1 sin métricas evaluables: None como antes y sin consultar posiciones",
      nuevo is None and viejo is None and cn.get("posicion", 0) == 0, str(cn))

# D2 posición ausente: antes TypeError (la zona entera sin validación)
base = [(f"AA:00:00:00:02:{i:02X}", la, lo, {"pm25": PM["pm25"], "pm10": PM["pm10"]})
        for i, (la, lo) in enumerate(D29[:6])]
escenario(base, semilla=5)
falta = base[2][0]
ESC["geo"][falta] = []
try:
    corre(referencia)
    antes = "sin error"
except TypeError as e:
    antes = "TypeError"
nuevo, cn = corre(app.cross_sensor_validation)
check("D2 antes: una posición ausente tumbaba la validación (TypeError)",
      antes == "TypeError", antes)
# referencia equivalente: el mismo sensor, pero lejos (nunca vecino)
escenario(base, semilla=5)
ESC["geo"][falta] = [(AHORA - 3600, "zzz", gh_encode(40.0, -3.7))]
equiv, _ = corre(referencia)
check("D3 ahora: se evalúa el resto, igual que si ese sensor no fuera vecino "
      "de nadie", {k: v for k, v in nuevo["sensors"].items() if k != falta}
      == {k: v for k, v in equiv["sensors"].items() if k != falta})
check("D4 y ese sensor queda 'sin_pares', nunca coherente por defecto",
      set(nuevo["sensors"][falta]["labels"].values()) == {"sin_pares"},
      str(nuevo["sensors"][falta]))
check("D5 la ausencia queda a la vista en la salida",
      nuevo.get("positions_missing", {}).get(falta, {}).get("reason") == "sin_posicion",
      str(nuevo.get("positions_missing")))

# D6 geohash inválido ('a', 'i', 'l', 'o' no existen en geohash)
escenario(base, semilla=5)
ESC["geo"][falta] = [(AHORA - 3600, "zzz", "ailo123")]
nuevo, cn = corre(app.cross_sensor_validation)
check("D6 geohash inválido: igual que ausente, con su motivo",
      nuevo["positions_missing"][falta]["reason"] == "geohash_invalido"
      and set(nuevo["sensors"][falta]["labels"].values()) == {"sin_pares"},
      str(nuevo.get("positions_missing")))

# D7 falla la consulta de posiciones entera
escenario(base, semilla=5)
ESC["falla_posiciones"] = True
try:
    corre(app.cross_sensor_validation)
    r = "devolvió algo"
except app.ValidacionNoDisponible as e:
    r = "no disponible"
check("D7 si falla la consulta de posiciones: 'no disponible', no una "
      "respuesta sin posiciones", r == "no disponible", r)
check("D8 y el cliente se cierra igual", CUENTA["clientes"] == CUENTA["cerrados"],
      str(dict(CUENTA)))
cli = app.app.test_client()
resp = cli.get("/cross-validation/zzz")
check("D9 el endpoint responde 503 en ese caso", resp.status_code == 503,
      str(resp.status_code))
ESC["falla_posiciones"] = False

# D10 cambio de zona: cuenta la última posición GLOBAL del sensor
escenario(base, semilla=5)
mov = base[0][0]
ESC["geo"][mov] = [(AHORA - 30 * 3600, "zzz", gh_encode(*D29[0])),
                   (AHORA - 2 * 3600, "u33", gh_encode(52.52, 13.40))]
nuevo, cn = corre(app.cross_sensor_validation)
viejo, cv = corre(referencia)
check("D10 sensor que se mudó: se usa su última posición (otra zona), "
      "como antes", nuevo == viejo and set(nuevo["sensors"][mov]["labels"].values())
      == {"sin_pares"}, str(nuevo["sensors"][mov]["labels"]))

# D11 distancia exactamente en el umbral
pa, pb = app.geohash_center(gh_encode(*D29[0])), app.geohash_center(gh_encode(*D29[1]))
d = _dist_original(pa, pb)
orig_max = app.CROSS_MAX_KM
app.CROSS_MAX_KM = d
v1 = app._vecinos({"a": pa, "b": pb}, ["a", "b"])
app.CROSS_MAX_KM = math.nextafter(d, 0)
v2 = app._vecinos({"a": pa, "b": pb}, ["a", "b"])
app.CROSS_MAX_KM = orig_max
check("D11 a la distancia exacta del umbral son vecinos (<=), un pelo por "
      "debajo no", v1 == {"a": {"b"}, "b": {"a"}} and v2 == {"a": set(), "b": set()},
      f"{v1} {v2}")
check("D12 la distancia es simétrica, bit a bit",
      _dist_original(pa, pb) == _dist_original(pb, pa))

# D13 huecos horarios y vecinos insuficientes: 3 sensores que casi nunca
# coinciden en la misma hora
sens = [(f"AA:00:00:00:03:{i:02X}", la, lo, {"pm25": PM["pm25"]})
        for i, (la, lo) in enumerate(D29[:3])]
escenario(sens, huecos=0.7, semilla=6)
nuevo, cn = corre(app.cross_sensor_validation)
viejo, _ = corre(referencia)
check("D13 con huecos y menos de 2 vecinos por hora: 'sin_pares', igual que "
      "antes", nuevo == viejo and all(
          set(s["labels"].values()) == {"sin_pares"} for s in nuevo["sensors"].values()),
      str({k: v["labels"] for k, v in nuevo["sensors"].items()}))

print("== E. notas en inglés (1.11.0) ==")
con = [(es, en) for es, en in NOTAS_EN if es]
check("E1 cada salida con notas trae las mismas en inglés",
      con and all(en and len(en) == len(es) for es, en in con), NOTAS_EN[:2])
check("E2 y sin notas en español, tampoco en inglés",
      all(en is None for es, en in NOTAS_EN if not es))
check("E3 en inglés: «diverges from the local consensus»",
      all("diverges from the local consensus" in x for _, en in con for x in en),
      con[:1])

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")