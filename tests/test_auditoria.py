# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.10.3: hallazgos de la auditoría del 21-dic sobre lo publicado.
#   A. Alertas mantenidas por histéresis: el mensaje no puede decir que el
#      valor «supera» un umbral que ya no supera.
#   B. rho / sesgo / n: la confianza lleva n, y se guardan sesgo y n.
#   C. metrics_conf publicado: cada zona, SOLO lo suyo.
#
#   cd tests && python3 test_auditoria.py
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))
import app  # noqa: E402

logging.disable(logging.CRITICAL)
FALLOS = []

def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)

# ─────────────────────────────────────────────────────────────────────────────
print("== A. alertas y histéresis ==")
TH = app.THRESHOLDS["hum"]                     # warn 80, critical 95
H = float(os.getenv("ALERT_HYSTERESIS", "0.10"))
previa = [{"parameter": "hum", "level": "warning", "value": 81.0,
           "threshold": TH["warn"]}]

def alertas(valor, prev=None):
    return app.detect_alerts({"hum": {"last_value": valor}}, prev_alerts=prev)

a = alertas(72.16, previa)
check("A1 72,16 % con aviso previo: sigue en warning por histéresis",
      len(a) == 1 and a[0]["level"] == "warning" and a[0].get("hysteresis") is True
      and a[0]["exit_below"] == round(TH["warn"] * (1 - H), 2), a)
check("A2 sin aviso previo, 72,16 % no avisa", alertas(72.16) == [])
a = alertas(81.46, previa)
check("A3 por encima del umbral: aviso normal, sin marca de histéresis",
      len(a) == 1 and "hysteresis" not in a[0], a)
check("A4 por debajo de la salida (71,9 %): se apaga", alertas(71.9, previa) == [])

def mensajes(lista):
    zs = {"alerts": lista, "metrics": {}, "confidence": {}}
    return [x["message"] for x in app.rules_summary(zs, None)["alerts"]]

m = mensajes(alertas(72.16, previa))[0]
check("A5 el mensaje no dice que 72,16 «supera» 80; explica la histéresis",
      "supera" not in m and "por debajo del umbral" in m and "histéresis" in m
      and "72.0" in m, m)
m = mensajes(alertas(81.46, previa))[0]
check("A6 por encima, el mensaje de siempre",
      m == "Humedad (%) en 81.46 supera el umbral warning (80).", m)

# ─────────────────────────────────────────────────────────────────────────────
print("== B. rho, sesgo y n ==")
comp = {"pm25": {"spearman_rho": 0.83, "bias_pct": -12.5, "n": 46},
        "_ref": {"x": 1}}
c = app.build_confidence(comp)
check("B1 la confianza lleva n (antes se perdía)",
      c["pm25"]["n"] == 46 and c["pm25"]["bias_pct"] == -12.5
      and c["pm25"]["spearman_rho"] == 0.83, c)
fusion = app.merge_confidence(c, {"pm25": {"label": "fiable", "spearman_rho": 0.9,
                                           "bias_pct": -5.0, "n": 40}},
                              official_source="euskadi")
check("B2 y la conserva al elegir referencia", fusion["pm25"]["n"] == 40, fusion)

ESCRITO = []

class Cli:
    def write_points(self, puntos, *a, **k):
        ESCRITO.extend(puntos)
        return True

    def close(self):
        pass

app.analysis_db_client = lambda *a, **k: Cli()
res = {"geo3": "ezt", "aqi": 9, "status": "ok", "summary": "",
       "statistics": {"pm25": {"last_value": 2.3}},
       "confidence": {"pm25": {"label": "fiable", "spearman_rho": 0.83,
                               "bias_pct": -12.5, "n": 46}}}
try:
    app.store_analysis(res)
except Exception as e:                       # campos que no vienen al caso
    print("   (store_analysis:", e, ")")
campos = ESCRITO[-1]["fields"] if ESCRITO else {}
check("B3 se guardan pm25_rho, pm25_bias y pm25_n",
      campos.get("pm25_rho") == 0.83 and campos.get("pm25_bias") == -12.5
      and campos.get("pm25_n") == 46.0, sorted(k for k in campos if "pm25" in k))

# ─────────────────────────────────────────────────────────────────────────────
print("== C. metrics_conf por zona ==")

class RS:
    def __init__(self, f=()):
        self.f = list(f)

    def items(self):
        return self.f

class CliMC:
    def query(self, q, *a, **k):
        if '"pm25_rho"' in q:
            return RS([
                (("analysis", {"geo3": "ezt"}),
                 [{"rho25": 0.83, "b25": -12.5, "n25": 46.0}]),
                (("analysis", {"geo3": "u33"}),
                 [{"rho25": -0.06, "b25": None, "n25": 30.0}])])
        return RS()

    def close(self):
        pass

app.analysis_db_client = lambda *a, **k: CliMC()
mc = app._read_metrics_conf(None)
check("C1 _read_metrics_conf: rho, sesgo y n por zona",
      mc["ezt"]["pm25"] == {"rho": 0.83, "bias_pct": -12.5, "n": 46.0}
      and mc["u33"]["pm25"]["rho"] == -0.06, mc)
fuente = open(app.__file__, encoding="utf-8").read()
cuerpo = fuente.split("def publish_site(", 1)[1].split("\ndef ", 1)[0]
check("C2 publish_site consulta una vez y publica solo lo de cada zona",
      cuerpo.count("_read_metrics_conf(") == 1
      and '"metrics_conf": mc_todas.get(tags.get("geo3")) or {}' in cuerpo)

# ─────────────────────────────────────────────────────────────────────────────
print("== D. diagnósticos con token y ?hours= acotado (1.10.4) ==")
# ruta de prueba: se registra antes de la primera petición (Flask lo exige)
LLAMADAS = []


@app._protegida("ruta de prueba")
def _vista_prueba():
    LLAMADAS.append(1)
    return app.jsonify({"ok": True})


app.app.add_url_rule("/_prueba_protegida", "_prueba_protegida", _vista_prueba)
cli = app.app.test_client()
RUTAS = ["/geoscf-debug/ezt", "/lag-scan/ezt", "/eea-debug/ezt",
         "/openaq-debug/ezt", "/euskadi-debug/ezt", "/punto-debug/ezt",
         "/official-sources"]
CLAVE = "prueba-0987654321"   # de prueba, no es una credencial
app.ADMIN_TOKEN = CLAVE
cods = {r: (cli.get(r).status_code,
            cli.get(r, headers={"X-Admin-Token": "otra"}).status_code)
        for r in RUTAS}
check("D1 con ADMIN_TOKEN, los diagnósticos que llaman fuera dan 403 sin "
      "la cabecera o con una equivocada",
      all(v == (403, 403) for v in cods.values()), cods)
r1 = cli.get("/_prueba_protegida")
r2 = cli.get("/_prueba_protegida", headers={"X-Admin-Token": CLAVE})
check("D2 con la cabecera correcta, la ruta se ejecuta; sin ella, no",
      r1.status_code == 403 and r2.status_code == 200 and LLAMADAS == [1],
      (r1.status_code, r2.status_code, LLAMADAS))
check("D3 el 403 no enseña el token", CLAVE not in r1.get_data(as_text=True))
app.ADMIN_TOKEN = ""
LLAMADAS.clear()
r = cli.get("/_prueba_protegida")
check("D4 sin ADMIN_TOKEN, abiertas como antes (y el arranque lo avisa)",
      r.status_code == 200 and LLAMADAS == [1], r.status_code)
for q, esperado in (("hours=99999", app.API_MAX_HOURS), ("hours=0", 1),
                    ("hours=abc", 48), ("", 48), ("hours=72", 72)):
    with app.app.test_request_context("/x?" + q):
        h = app._horas_arg(48)
    check(f"D5 ?{q or '(sin hours)'} -> {esperado}", h == esperado, h)
fuente = open(app.__file__, encoding="utf-8").read()
check("D6 ninguna ruta lee ?hours= sin acotar",
      'int(request.args.get("hours"' not in fuente)

print()
if FALLOS:
    print(f"{len(FALLOS)} FALLOS: {FALLOS}")
    sys.exit(1)
print("TODAS BIEN")