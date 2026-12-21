# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# 1.9.1: el ciclo corre a minutos fijos de la hora (ANALYSIS_MINUTES, por
# defecto :05 y :35), cinco minutos después de que canairio-sync importe.
#
#   cd tests && python3 test_programacion.py
#
# Hermético: un planificador falso apunta lo que se programa; al final, uno
# real (en pausa) comprueba que APScheduler acepta esa programación.
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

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


UTC = timezone.utc


def t(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(2026, 12, 20, h, m, s, tzinfo=UTC)


class Sch:
    timezone = UTC

    def __init__(self):
        self.trabajos = []

    def add_job(self, func, trigger, **kw):
        self.trabajos.append((func, trigger, kw))

    def de(self, id_):
        return [x for x in self.trabajos if x[2].get("id") == id_]


def programa(minutos, ahora):
    app.ANALYSIS_MINUTES = minutos
    s = Sch()
    texto = app._programa_ciclos(s, ahora=ahora)
    return s, texto


print("== A. minutos fijos (por defecto :05 y :35) ==")
check("A0 el valor por defecto es '5,35'",
      'os.getenv("ANALYSIS_MINUTES", "5,35")' in open(app.__file__, encoding="utf-8").read())
s, texto = programa("5,35", t("10:20:00"))
(func, disparo, kw), = s.de("ciclo")
check("A1 un trabajo 'ciclo' con disparo cron", func is app.scheduled_analysis
      and type(disparo).__name__ == "CronTrigger", s.trabajos)
check("A2 coalesce y 5 min de margen si el planificador llega tarde",
      kw.get("coalesce") is True and kw.get("misfire_grace_time") == 300, kw)
disparos, momento = [], t("10:00:00")
for _ in range(4):
    f = disparo.get_next_fire_time(None, momento)
    disparos.append(f.strftime("%H:%M"))
    momento = f + timedelta(seconds=1)
check("A3 corre a las :05 y las :35", disparos == ["10:05", "10:35", "11:05", "11:35"],
      disparos)
arr = s.de("ciclo_arranque")
check("A4 a las 10:20 el siguiente queda a 15 min: uno al arrancar, a los 15 s",
      len(arr) == 1 and arr[0][1] == "date"
      and arr[0][2]["run_date"] == t("10:20:15"), arr)
check("A5 y el log lo dice", texto == "minutos 5,35 + uno al arrancar", texto)

s, texto = programa("5,35", t("10:30:00"))
check("A6 a las 10:30 el siguiente queda a 5 min: no hay ciclo de arranque",
      not s.de("ciclo_arranque") and len(s.de("ciclo")) == 1
      and texto == "minutos 5,35", (s.trabajos, texto))
s, _ = programa("5,35", t("10:25:00"))
check("A7 justo a 10 min (10:25): tampoco, para que nunca coincidan dos",
      not s.de("ciclo_arranque"), s.trabajos)
s, _ = programa("5,35", t("10:24:59"))
check("A8 a 10 min y 1 s: sí", len(s.de("ciclo_arranque")) == 1, s.trabajos)

s, _ = programa("*/30", t("10:01:00"))
d = s.de("ciclo")[0][1]
check("A9 vale la sintaxis cron ('*/30')",
      d.get_next_fire_time(None, t("10:01:00")) == t("10:30:00"))

print("== B. lo de antes ==")
s, texto = programa("", t("10:20:00"))
(func, disparo, kw), = s.de("ciclo")
check("B1 ANALYSIS_MINUTES vacío: cada ANALYSIS_INTERVAL desde el arranque",
      disparo == "interval" and kw["seconds"] == app.ANALYSIS_INTERVAL
      and kw["next_run_time"] == t("10:20:15") and not s.de("ciclo_arranque"),
      s.trabajos)
check("B2 y el log lo dice", texto == f"cada {app.ANALYSIS_INTERVAL} s", texto)
for malo in ("0,75", "cada media hora"):
    s, texto = programa(malo, t("10:20:00"))
    check(f"B3 '{malo}' no vale: no se cae, vuelve al intervalo",
          s.de("ciclo")[0][1] == "interval" and texto.startswith("cada"),
          (s.trabajos, texto))

print("== C. con APScheduler de verdad ==")
from apscheduler.schedulers.background import BackgroundScheduler  # noqa: E402

app.ANALYSIS_MINUTES = "5,35"
real = BackgroundScheduler(timezone=UTC)
texto = app._programa_ciclos(real)
real.start(paused=True)
try:
    j = real.get_job("ciclo")
    check("C1 lo acepta y el siguiente ciclo cae en :05 o :35",
          j is not None and j.next_run_time.minute in (5, 35)
          and j.next_run_time.second == 0, j and j.next_run_time)
    a = real.get_job("ciclo_arranque")
    falta = (j.next_run_time - datetime.now(UTC)).total_seconds()
    check("C2 el de arranque está si y solo si el siguiente queda a más de 10 min",
          (a is not None) == (falta > app.ARRANQUE_MARGEN_S), (a, falta))
finally:
    real.shutdown(wait=False)

print()
if FALLOS:
    print(f"{len(FALLOS)} FALLOS: {FALLOS}")
    sys.exit(1)
print("TODAS BIEN")