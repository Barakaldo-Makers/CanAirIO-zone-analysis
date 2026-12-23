# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# Textos en inglés de state.json (1.11.0).
#
# La web tiene botón ES/EN. Cada frase que publica el motor lleva al lado su
# versión inglesa en «<campo>_en», redactada aquí con los MISMOS números; si
# falta, la web cae al español. Se comprueba:
#   A. el informe por reglas (alertas, histéresis, tendencias, predicción,
#      calidad de datos) en los dos idiomas, con las mismas cifras
#   B. tablas cerradas: tiempo (WMO), rumbos, CAQI, etiquetas de métricas
#   C. notas de la rosa y de las correlaciones con lluvia y presión
#   D. store_analysis guarda los textos en inglés de la zona
#   E. publish_site los publica (zona, sensores, aerosoles)
#
#   cd tests && python3 test_ingles.py
import os
import re
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import app  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


NUM = re.compile(r"[-+]?\d+(?:\.\d+)?")


def cifras(txt):
    return sorted(NUM.findall(txt or ""))


ESPANOL = re.compile(r"\b(supera|umbral|histéresis|Tendencias|creciente|"
                     r"decreciente|Proximas|viento|lluvia|fiables|dudosa|"
                     r"cabina|sin |del |de la|frente)\b")

# ─────────────────────────────────────────────────────────────────────────────
print("== A. informe por reglas ==")
zs = {
    "confidence": {"pm25": {"label": "fiable"}, "no2": {"label": "no_fiable"},
                   "hum": {"label": "dudoso"}},
    "alerts": [
        {"parameter": "no2", "value": 84.49, "level": "warning", "threshold": 40},
        {"parameter": "hum", "value": 72.16, "level": "warning", "threshold": 80,
         "hysteresis": True, "exit_below": 70},
    ],
    "metrics": {
        "pm25": {"trend": "creciente", "p_value": 0.003, "slope_per_hour": 0.21,
                 "last_value": 14.0},
        "tmp": {"trend": "decreciente", "p_value": 0.0009,
                "slope_per_hour": -0.123, "last_value": 9.5},
        "hum": {"trend": "estable", "p_value": 0.4, "slope_per_hour": 0.01,
                "last_value": 72.16},
    },
}
w = {"next12h": {"wind_mean_kmh": 3.4, "precip_total_mm": 3.3}}
r = app.rules_summary(zs, w)
al = r["alerts"]
check("A1 cada alerta trae message_en", all(a.get("message_en") for a in al))
check("A2 alerta normal: «exceeds the warning threshold»",
      al[0]["message_en"] == "NO2 (µg/m³) at 84.49 exceeds the warning threshold (40).",
      al[0]["message_en"])
check("A3 histéresis: dice que ya está por debajo y hasta cuándo sigue",
      al[1]["message_en"] == ("Humidity (%) at 72.16: already below the warning "
                              "threshold (80), but the alert stays active until "
                              "it drops below 70 (hysteresis)."), al[1]["message_en"])
check("A4 mismas cifras en las alertas en los dos idiomas",
      all(cifras(a["message"]) == cifras(a["message_en"]) for a in al),
      [(cifras(a["message"]), cifras(a["message_en"])) for a in al])
check("A5 tendencias en inglés, con las mismas cifras",
      r["trend_en"].startswith("Significant trends: ")
      and "PM2.5 (µg/m³) increasing" in r["trend_en"]
      and "Temperature (°C) decreasing" in r["trend_en"]
      and cifras(r["trend"]) == cifras(r["trend_en"]), (r["trend"], r["trend_en"]))
check("A6 predicción en inglés, con las mismas cifras",
      r["prediction_6h_en"] == ("Next hours: particles have been rising; light "
                                "wind forecast (3.4 km/h) favours accumulation; "
                                "forecast rain (3.3 mm) will help wash out "
                                "particles.")
      and cifras(r["prediction_6h"]) == cifras(r["prediction_6h_en"]),
      r["prediction_6h_en"])
check("A7 nota de calidad de datos en inglés",
      r["data_quality_note_en"] == (
          "Unreliable, excluded from alerts (validated against references): "
          "NO2 (µg/m³). Doubtful reliability, use with caution: Humidity (%)"),
      r["data_quality_note_en"])
check("A8 recomendaciones en inglés, tantas como en español",
      len(r["recommendations_en"]) == len(r["recommendations"]) > 0)
check("A9 ninguna frase inglesa lleva palabras en español",
      not any(ESPANOL.search(x) for x in
              [a["message_en"] for a in al] + [r["trend_en"], r["prediction_6h_en"],
                                               r["data_quality_note_en"]]))
r0 = app.rules_summary({"confidence": {}, "alerts": [], "metrics": {}}, None)
check("A10 sin tendencias, sin meteo y sin notas: frases fijas en inglés",
      r0["trend_en"] == "No statistically significant trends in the window."
      and r0["prediction_6h_en"] == "No weather data to make a forecast."
      and r0["data_quality_note_en"] is None
      and r0["recommendations_en"] == ["No restrictions: air quality within thresholds."],
      (r0["trend_en"], r0["prediction_6h_en"]))
r1 = app.rules_summary({"confidence": {}, "alerts": [], "metrics": {}},
                       {"next12h": {"wind_mean_kmh": 18, "precip_total_mm": 0}})
check("A11 viento fuerte: «favours dispersion»",
      r1["prediction_6h_en"] == "Next hours: forecast mean wind of 18 km/h favours dispersion.",
      r1["prediction_6h_en"])

# ─────────────────────────────────────────────────────────────────────────────
print("== B. tablas cerradas ==")
check("B1 todas las descripciones del tiempo tienen inglés",
      all(app.weather_desc_en(es) for es, _ in app._WMO.values()))
check("B2 «Llovizna moderada» -> «Moderate drizzle»; desconocida -> None",
      app.weather_desc_en("Llovizna moderada") == "Moderate drizzle"
      and app.weather_desc_en("otra cosa") is None and app.weather_desc_en(None) is None)
check("B3 rumbos: la O pasa a W y el resto no cambia",
      [app.rumbo_en(x) for x in ("N", "SO", "ONO", "NO", "SSO", "ESE", None)]
      == ["N", "SW", "WNW", "NW", "SSW", "ESE", None])
check("B4 CAQI con etiqueta inglesa en cada tramo",
      [app._caqi_label(v)["label_en"] for v in (5, 15, 22, 30, 60, 900)]
      == ["very low", "low", "medium", "high", "very high", "very high"])
check("B5 etiquetas: solo cambian las que llevan palabras",
      app._etq("hum", en=True) == "Humidity (%)" and app._etq("hum") == "Humedad (%)"
      and app._etq("pm25", en=True) == "PM2.5 (µg/m³)"
      and app._etq("db", en=True) == "Noise (dB)" and app._etq("xyz", en=True) == "xyz")
check("B6 motivos de los aerosoles",
      app._motivo_en("todavía no se ha refrescado") == "not refreshed yet"
      and app._motivo_en("sin datos de: dust, oc") == "no data for: dust, oc"
      and app._motivo_en("HTTPError 503") == "HTTPError 503")

# ─────────────────────────────────────────────────────────────────────────────
print("== C. rosa y correlaciones ==")
H0 = 1_780_000_000 // 3600 * 3600
horas = [H0 + i * 3600 for i in range(48)]
# viento del SO (225°) las horas pares, del NE (45°) las impares
viento = {h: (12.0, 225.0 if i % 2 == 0 else 45.0, 0.0, 1015.0)
          for i, h in enumerate(horas)}
app.fetch_wind_series = lambda geo3, hours, lat=None, lon=None: viento
pm = np.array([20.0 if i % 2 == 0 else 4.0 for i in range(48)])
rosa = app.pollution_rose("ezt", 48, {"pm25": (np.array(horas, float), pm)})
check("C1 la nota de la rosa sale en los dos idiomas",
      rosa and rosa.get("note") and rosa.get("note_en"), rosa and rosa.get("note"))
check("C2 en inglés, rumbo inglés (SW) y mismas cifras",
      rosa and "wind from the SW" in rosa["note_en"]
      and cifras(rosa["note"]) == cifras(rosa["note_en"]), rosa and rosa.get("note_en"))
lluvia = {h: (5.0, 90.0, (3.0 if i % 2 == 0 else 0.0), 1010.0 + 3 * np.sin(i / 5))
          for i, h in enumerate(horas)}
pm2 = np.array([3.0 if i % 2 == 0 else 15.0 for i in range(48)]) + np.arange(48) * 0.2
ec = app.env_correlations({"pm25": (np.array(horas, float), pm2)}, lluvia)
check("C3 correlación con la lluvia: nota en inglés",
      ec and ec["pm25_vs_rain"]["note_en"] == "rain washes out PM (normal)",
      ec and ec.get("pm25_vs_rain"))
check("C4 correlación con la presión: nota en inglés",
      ec and ec["pm25_vs_pressure_trend"]["note_en"] in (
          "rising pressure accumulates PM", "no clear pressure effect"),
      ec and ec.get("pm25_vs_pressure_trend"))

# ─────────────────────────────────────────────────────────────────────────────
print("== D. store_analysis ==")
PUNTOS = []


class CliD:
    def write_points(self, pts, *a, **k):
        PUNTOS.extend(pts)
        return True

    def close(self):
        pass

    def query(self, *a, **k):
        return RS([])


class RS:
    def __init__(self, filas):
        self.filas = filas

    def items(self):
        return self.filas


app.analysis_db_client = lambda *a, **k: CliD()
res = dict(r, geo3="ezt", statistics={"pm25": {"last_value": 14.0}})
app.store_analysis(res)
campos = PUNTOS[-1]["fields"] if PUNTOS else {}
check("D1 guarda trend_txt_en, prediction_txt_en y alerts_txt_en",
      campos.get("trend_txt_en") == r["trend_en"]
      and campos.get("prediction_txt_en") == r["prediction_6h_en"]
      and campos.get("alerts_txt_en") == "; ".join(a["message_en"] for a in al),
      {k: v for k, v in campos.items() if k.endswith("_en")})
check("D2 y los de siempre, sin cambiar",
      campos.get("trend_txt") == r["trend"]
      and campos.get("alerts_txt") == "; ".join(a["message"] for a in al))
PUNTOS.clear()
app.store_analysis({"geo3": "ezt", "status": "ok", "trend": "x", "alerts": [],
                    "generator": "llm"})
campos = PUNTOS[-1]["fields"] if PUNTOS else {}
check("D3 el informe del LLM (sin inglés) no escribe campos _en",
      campos and not any(k.endswith("_en") for k in campos), campos)

# ─────────────────────────────────────────────────────────────────────────────
print("== E. publish_site ==")
FILA = {"sc": 1, "al": "NO2 en 84 supera", "tr": "Tendencias", "pred": "Proximas",
        "al_en": "NO2 at 84 exceeds", "tr_en": "Significant trends",
        "pred_en": "Next hours", "wdir": "SO", "wdeg": 225.0,
        "weather_desc": "Llovizna moderada", "weather_icon": "🌦️"}


class CliE(CliD):
    def query(self, q, *a, **k):
        if 'last("status_code")' in q:
            return RS([(("analysis", {"geo3": "ezt"}), [dict(FILA)])])
        return RS([])


app.analysis_db_client = lambda *a, **k: CliE()
app.influx_client = lambda *a, **k: CliE()
app._load_ref_history = lambda dias, diag=None: {}
app._cams_para_historial = lambda zonas, dias, ahora=None, diag=None: {}
app._sensor_names = lambda: {}
app._ultimas_lecturas = lambda c=None: {}
app.zone_sensors = lambda g: [{"mac": "AA:BB", "points": 10}]
app.analyze_zone_full = lambda g, h, mac=None, skip_weather=False: dict(
    r, statistics={"hum": {"last_value": 72.0, "trend": "estable"}},
    units={"hum": "Humedad (%)"})
app._stats_del_ciclo = lambda g, mac, h: {
    "cross_sensor": {"notes": ["X: PM2.5 divergente"],
                     "notes_en": ["X: PM2.5 diverges"]},
    "pollution_rose": {"note": "nota", "note_en": "note"}}
app.rosas_publicables = lambda g, fresco=False: None
app.polvo_cams_bloque = lambda lat, lon, ahora=None: {
    "status": "unavailable", "reason": "todavía no hay consulta CAMS en este punto"}
app._punto_ref = lambda g, mac=None: (43.3, -3.0)
app.collect_sensors = lambda last_times=None: []
SALIDA = {}
app.publisher.export_json = lambda zones, points, meta=None: SALIDA.update(zones=zones)
app.publisher.export_sensors = lambda rows, ranges=None: None
app.publisher.git_publish = lambda: None
app.publish_site()
z = (SALIDA.get("zones") or [{}])[0]
check("E1 zona: alertas, tendencia y predicción en inglés desde la BD",
      (z.get("alerts_en"), z.get("trend_en"), z.get("prediction_en"))
      == ("NO2 at 84 exceeds", "Significant trends", "Next hours"), z)
check("E2 zona: tiempo y rumbo en inglés",
      z.get("weather_now", {}).get("weather_desc_en") == "Moderate drizzle"
      and z.get("wind_dir_txt_en") == "SW" and z.get("wind_dir_txt") == "SO")
check("E3 zona: notas de consenso y de la rosa en inglés",
      z.get("peer_notes_en") == "X: PM2.5 diverges" and z.get("rose_note_en") == "note")
se = (z.get("sensors") or [{}])[0]
check("E4 sensor: alertas, tendencia, predicción y nota en inglés",
      se.get("alerts_en") == "; ".join(a["message_en"] for a in al)
      and se.get("trend_en") == r["trend_en"]
      and se.get("prediction_en") == r["prediction_6h_en"]
      and se.get("data_quality_note_en") == r["data_quality_note_en"], se)
check("E5 sensor: etiqueta inglesa de cada métrica",
      se.get("metrics", {}).get("hum", {}).get("label_en") == "Humidity (%)")
polvo = (z.get("aerosoles") or {}).get("cams_dust_surface") or {}
check("E6 aerosoles: motivo en inglés",
      polvo.get("reason_en") == "no CAMS query at this point yet", polvo)
FILA.update(al_en=None, tr_en=None, pred_en=None, weather_desc=None, wdir=None)
app.publish_site()
z = (SALIDA.get("zones") or [{}])[0]
check("E7 punto de antes de la 1.11.0: los _en salen null (la web cae al español)",
      (z.get("alerts_en"), z.get("trend_en"), z.get("prediction_en"),
       z.get("wind_dir_txt_en"), z["weather_now"].get("weather_desc_en"))
      == (None, None, None, None, None), z)

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")