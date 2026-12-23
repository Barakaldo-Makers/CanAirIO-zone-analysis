# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/es/1.1.0/).
Versionado semántico.

## [1.11.0] — 2026-12-23

La web en inglés. Un solo `index.html` con selector ES/EN, y el motor
publica en `state.json` cada frase también en inglés.

### Añadido
- **Textos en inglés en `state.json`.** Cada frase lleva al lado un campo
  `<campo>_en`, redactado en el motor con los mismos números que el español.
  La web no traduce frases del motor.
  - Zona: `alerts_en`, `trend_en`, `prediction_en`, `peer_notes_en`,
    `rose_note_en`, `wind_dir_txt_en` (la O pasa a W) y
    `weather_now.weather_desc_en` (tabla WMO en inglés).
  - Sensor: `alerts_en`, `trend_en`, `prediction_en`,
    `data_quality_note_en` y `metrics.<m>.label_en`.
    `pm_corrections.<m>.applied_note_en`, `malm_note_en` y
    `malm_conflict_note_en`; `discarded_metrics.<m>.note_en`.
  - `caqi.<m>.label_en`, `env_correlations.<x>.note_en` y, en los
    aerosoles, `reason_en`.
  - Si falta un `_en` (un `state.json` anterior o el informe del LLM), la web
    cae al español.
- **Tres campos nuevos de texto en `zone_analysis`:** `alerts_txt_en`,
  `trend_txt_en` y `prediction_txt_en`. Las frases de la zona que publica la
  web se leen de la BD (`last()` de las últimas 6 h), igual que las
  españolas. Son tres textos cortos más por zona y ciclo; no cambia nada más
  de la BD. Hasta el primer ciclo con la 1.11.0, las frases de la zona salen
  en español también en la versión inglesa.
- `rules_summary()` devuelve además `trend_en`, `prediction_6h_en`,
  `recommendations_en`, `data_quality_note_en` y `message_en` en cada alerta.
- Etiquetas inglesas para las métricas con palabras (`tmp`, `hum`, `prs`,
  `db`: `METRICS[m]["label_en"]`) y la función `_etq(m, en)`.
- `tests/test_ingles.py`: informe por reglas en los dos idiomas con las
  mismas cifras, tablas cerradas (WMO, rumbos, CAQI), notas de rosa y
  correlaciones, `store_analysis` y `publish_site`.

### Sin cambios
- Telegram, el log y los endpoints de diagnóstico siguen en español.
- Los nombres de columna de los CSV no se traducen: son datos.

### Web (repo `CanAirIO-analysis`, `index.html`)
- **Selector ES / EN en la cabecera.** Son dos enlaces `?lang=es` y
  `?lang=en`, así que una versión se puede enlazar.
  - El idioma elegido se recuerda en el navegador.
  - Sin elección previa, manda el idioma del navegador: español, euskera,
    catalán o gallego abren en español; cualquier otro, en inglés.
- **Un solo archivo para los dos idiomas.**
  - Los textos fijos del HTML llevan `data-i18n`: el español sigue en el
    HTML y el inglés va en `I18N_EN`.
  - En el código, `T(es, en)` pone los dos textos juntos (no se llama `L`
    porque `L` es Leaflet).
  - `tx(obj, campo)` usa el `_en` del motor si viene.
- **Números y fechas con el formato de cada idioma:** `es-ES` en español y
  `en-GB` en inglés, también en los ejes de Chart.js.
- **Rosas:**
  - Los rumbos pasan a inglés (O → W).
  - En inglés, las categorías llevan los nombres del Índice Europeo de
    Calidad del Aire de la EEA (Good, Fair, Moderate, Poor, Very poor,
    Extremely poor), del que el ICA es la traducción.
  - Las clases Beaufort llevan sus nombres ingleses.
- **Corregido, también en español:** la fiabilidad salía como `no_fiable`
  (el código interno) en la tarjeta y en los tooltips. Ahora dice
  «no fiable».

## [1.10.5] — 2026-12-23

El PM2.5 del modelo CAMS, en la gráfica y en el CSV. Hasta ahora la gráfica
solo tenía la referencia oficial (red vasca, OpenAQ, EEA). Una zona sin
estación a menos de 25 km, como Cali (`d29`), se valida contra CAMS pero no
veía ninguna línea de referencia.

### Añadido
- **`cams_pm25` en `history.json`.** Es el PM2.5 que estima CAMS (Open-Meteo)
  en cada zona y hora UTC.
  - Se pide en el mismo punto que el análisis (`_punto_ref`) y con la misma
    función (`fetch_reference`), con la ventana del histórico (30 días).
    Open-Meteo da hasta 92 días hacia atrás, así que la serie sale completa
    desde la primera publicación.
  - Caché de `SATCOMP_CACHE_TTL` (1 h): como mucho, una petición por zona y
    hora.
  - No escribe nada en la BD. Solo horas que no son futuras, con 1 decimal.
    Con `SATCOMP_ENABLED=0` no se pide.
  - Tope de tiempo `CAMS_HISTORIAL_BUDGET_S` (60 s). Si Open-Meteo va lento,
    las zonas que no caben se dejan para la siguiente publicación y la web
    se publica igual. Una zona que falla no para a las demás.
  - Va aparte de `ref_pm25`: un modelo no se mezcla con una medida.
- **Línea `[cams_historial]` en el log de cada publicación**: horas del
  modelo y horas cruzadas por zona, segundos, y zonas con error o aplazadas
  si las hay.

### Web (repo `CanAirIO-analysis`, `index.html`)
- **Serie «PM2.5 CAMS (modelo)» en la gráfica de PM2.5**: gris y punteada,
  más fina que la oficial (oscura y discontinua), para que no se confunda
  con una medida.
  - En las zonas sin estación oficial se ve desde el principio y entra en el
    corte del eje.
  - En las zonas con estación sale oculta: se activa pulsando su nombre en la
    leyenda, y la nota lo dice.
- **Nota bajo la gráfica en las zonas sin estación oficial**: horas con dato
  del modelo y, en las horas con los dos datos, mediana de nodo/CAMS y
  correlación de Spearman (mínimo 12 pares, 30 días, sin corregir). Dice que
  CAMS es un modelo de ~11 km en Europa y ~45 km fuera, que orienta pero no
  mide.
- **Columna `cams_pm25` en el CSV** del histórico de zona.
- Con un `history.json` anterior (sin `cams_pm25`) todo queda como estaba.

## [1.10.4] — 2026-12-21

Segunda auditoría externa del 21-dic, sobre el motor `7985a05` y el visor
`18516b7`.

### Cambiado
- **Diagnósticos que llaman a fuentes externas o leen mucho, con token:**
  `/geoscf-debug` (NASA), `/eea-debug`, `/openaq-debug` (gasta la cuota de la
  clave), `/euskadi-debug`, `/punto-debug`, `/lag-scan` y `/official-sources`.
  - Mismo criterio que `/run-cycle` y `/publish`: si `ADMIN_TOKEN` está
    definido, piden la cabecera `X-Admin-Token`; si no, siguen abiertos y el
    arranque lo avisa.
  - Se hace con el decorador `_protegida()`. Las funciones del token se
    definen ahora junto a `app = Flask(...)`.
- **`?hours=` acotado en todas las rutas** a [1, `API_MAX_HOURS`], que por
  defecto son 720 h (30 días).
  - Antes, una sola petición podía pedir años de datos a InfluxDB, a la NASA
    o a OpenAQ.
  - Un valor que no es un número usa el valor por defecto de la ruta, en vez
    de dar un error 500.

### Corregido
- **`CHANGELOG.md` tenía marcadores de conflicto literales** (`<<<<<<<`,
  `=======`, `>>>>>>>`) que dejó una fusión en `7985a05`. Quitados; el
  contenido no cambia.
- **Hashes que no coincidían:** el editor quitaba el salto de línea final, así
  que el sha256 de un fichero subido no coincidía con el entregado (lo vio la
  auditoría con `geoscf.py`). Se añade `.editorconfig` (UTF-8, LF y salto de
  línea final), que respetan VS Code (con la extensión EditorConfig) y la
  mayoría de editores.

### Web (repo `CanAirIO-analysis`, `index.html`)
- **La línea de fiabilidad de cada tarjeta da los mismos números que la
  tabla.** Seguía con rho y n a `null` y el sesgo deducido del factor: la
  tarjeta de `d29` decía «rho — · sesgo +1 % · n —» y la tabla, «+0,16 ·
  −5,9 % · 49».
- **El factor de corrección se muestra con dos decimales.** Antes salía con
  decimales flotantes.
- **Un 0 bajo la resolución del sensor se escribe igual en la tarjeta y en la
  tabla:**
  - «<1» en PM, que el sensor da en enteros;
  - «≈0» en gases;
  - «<0.1» para una media positiva muy pequeña.
- **El polvo de CAMS se presenta como lo que es: polvo desértico.**
  - **El problema:** la tarjeta ponía «0,0 µg/m³» todos los días, y se leía
    como un fallo. La variable `dust` es polvo mineral del desierto (calima,
    intrusiones saharianas), no el PM2.5 total, y fuera de los episodios vale
    prácticamente 0. GEOS-CF coincide: el 21-dic el polvo era el 0,3–1,5 % del
    AOD en las cuatro zonas.
  - **Ahora:** la línea se titula «Polvo desértico cerca del suelo». Por
    debajo de 1 µg/m³ dice «no apreciable» y el valor exacto queda en el
    tooltip; el número solo aparece cuando hay algo que contar.
  - La nota explica también que la NASA publica su análisis un día entero de
    golpe.

### Añadido
- Pruebas: sección D de `test_auditoria.py`.

## [1.10.3] — 2026-12-21

Hallazgos de la auditoría externa del 21-dic sobre lo publicado.

### Corregido
- **Alertas mantenidas por histéresis.**
  - **El problema:** el mensaje decía «Humedad (%) en 72.16 supera el umbral
    warning (80)», cuando 72,16 no supera 80. Lo vio la auditoría en dos
    nodos de `d29`, con 72,16 % y 76,1 %. El estado era correcto: un aviso
    activo se mantiene hasta bajar del umbral × (1 − `ALERT_HYSTERESIS`), es
    decir, de 72. La frase era falsa.
  - **Ahora:** `detect_alerts()` marca esas alertas con `hysteresis: true` y
    `exit_below`, y el mensaje dice «… ya está por debajo del umbral warning
    (80), pero el aviso sigue activo hasta que baje de 72.0 (histéresis)». El
    mismo texto llega a la web y a Telegram.
- **rho, sesgo y n en la web (issues #4 y #5).**
  - **rho:** `state.json` ya lo publicaba (`metrics_conf`; `ezt` PM2.5 +0,83,
    `u33` −0,06), pero el visor lo fijaba a `null` y decía que el backend aún
    no lo publicaba.
  - **Sesgo y n:** nunca se guardaban. `build_confidence()` perdía la `n` de
    la comparación y `store_analysis()` solo guardaba el rho. Ahora guarda
    `{m}_bias` y `{m}_n`, de la misma comparación que da la etiqueta.
  - **`metrics_conf` por zona:** cada zona publicaba el diccionario de todas
    las zonas, con una consulta por zona. Ahora hay una sola consulta y cada
    zona publica solo lo suyo: `{metrica: {rho, bias_pct, n}}`. La web acepta
    las dos formas.
- **Web: un 0 de PM o gases ya no se marca «sin dato».**
  - **El problema:** el nodo de `d2g` leía 0 µg/m³ (la zona, de media,
    0,02) y la tabla lo pintaba como centinela «∅».
  - **Por qué no es un centinela:** desde `ZERO_MEANS_ABSENT`, un nodo sin ese
    sensor ya llega como `null` («—»). Un 0 que llega es una lectura real por
    debajo de la resolución del sensor.
  - **Ahora:** la tabla muestra «<1» con su explicación. Solo el 0 dB de
    ruido sigue siendo centinela. En la tarjeta, un valor positivo que
    redondea a 0 se muestra como «<0.1».
- **Web: el reparto del AOD suma 100 %.** Antes cada porcentaje se redondeaba
  por separado y el total podía dar 98–102 %. Ahora se reparten por el
  método del mayor resto.

### Añadido
- **Web, tabla de contraste:**
  - rho, sesgo y n de `metrics_conf`;
  - el sesgo explícito tiene prioridad sobre el deducido del factor, y el
    tooltip dice de dónde sale.
- **Web, punto de fiabilidad de la tarjeta:** el tooltip lleva el rho y las
  horas emparejadas.
- **Pruebas:** `test_auditoria.py` (11).

## [1.10.2] — 2026-12-20

Lo que encontró la auditoría externa del 20-dic sobre los repositorios
publicados (motor `8e61304`, visor `cf53c38`).

### Corregido
- **El repositorio no tenía la `geoscf.py` de la 1.10.0.** `app.py` llama a
  `geoscf.resumen_aod()`, pero el `geoscf.py` subido era el de la 1.9.1, así
  que `test_aerosoles.py` fallaba con `AttributeError`.
  - El servidor sí tenía la buena: su refresco del 20-dic a las 11:43 UTC
    generó los resúmenes que salen en el log.
  - Esta entrega vuelve a incluir `geoscf.py` y
    `scripts/sonda-polvo-cams.sh`, que tampoco estaba en el repositorio.
    (La nota citaba el sha256 del fichero entregado, `c85c1002…`; el del
    repositorio, `fb1354a0…`, difiere solo en el salto de línea final que
    quitó el editor. Ver 1.10.4.)

### Cambiado
- **Acciones caras, que publican o que envían avisos, con token
  (`ADMIN_TOKEN`).** El puerto 5000 no tiene autenticación. Las rutas
  afectadas piden la cabecera `X-Admin-Token`, que se compara en tiempo
  constante:
  - `/aerosoles-debug?refrescar=1` (hasta 240 s contra la NASA) **exige el
    token siempre**: sin `ADMIN_TOKEN` está desactivado. Ver el estado, sin
    `refrescar`, sigue abierto.
  - `/run-cycle`, `/publish`, `/telegram/test` y `/summary/daily` lo exigen
    **si está definido**. Si no lo está, siguen abiertas como hasta ahora,
    para no romper el uso actual, y el arranque lo avisa en el log.
  - `CHANGE_ME`, el valor de `.env.example`, cuenta como no definido.
  - La respuesta 403 no repite el token.
  - La línea de arranque dice `admin: token` o `admin: sin token`.
- `docker-compose.yml`: `ADMIN_TOKEN=${ADMIN_TOKEN:-}`. `.env.example`:
  `ADMIN_TOKEN=CHANGE_ME`, con cómo generarlo.
- Pruebas: sección E de `test_aerosoles.py`.

### Aclaración sobre las fechas
- **La fecha es la real.** La auditoría daba por hecho que el día era el
  17-dic, pero era el 20-dic-2026: es la fecha de los logs del servidor
  (`2026-12-20 11:43:36`) y la de los commits.
- **Las cifras de producción son de ese día:** el primer refresco y la sonda
  del polvo.

## [1.10.1] — 2026-12-20

### Corregido
- **Aerosoles: `stale` solo cuando falta lo nuevo.**
  - **Qué pasó:** en el primer refresco en producción, `d2g` (Bogotá) salió
    `stale` («presupuesto de 75 s agotado») con 24 de 24 horas comunes y el
    mismo «hasta» que las demás zonas. Pasó porque la caché empezaba vacía y
    la NASA tardó unos 10 s por petición.
  - **Por qué no lo era:** el llenado va de lo más nuevo a lo más antiguo, así
    que lo que había faltado eran las horas viejas de las 48 pedidas, y el
    dato estaba al día.
  - **Ahora:** un llenado a medias solo es `stale` si el resumen no llega a la
    última hora que la NASA tiene en XGC (`newer_until`). Si llega, queda una
    nota (`fill_note`) y el estado no cambia.
- **`retrieved_at` es la hora de descarga de cada celda.** Antes era la hora
  de inicio de la tarea, y una ejecución dura hasta 4 minutos.

### Medido en producción (20-dic, primer refresco)
- 4 zonas en 4 celdas, 145,9 s de 240, con 14 peticiones a la NASA.
- **Retraso del análisis:** el «hasta» era el 19-dic a las 09:00 UTC, 26,7 h
  antes.
- **AOD total:** Cali 0,18, Berlín 0,20, Bogotá 0,08 y Barakaldo 0,09, este
  último `low_signal`.
- **Polvo CAMS:** 0,0 µg/m³ en las cuatro zonas.

## [1.10.0] — 2026-12-20

Aerosoles en la tarjeta de zona, según el brief
`BRIEF_AEROSOLES_GEosCF_CAMS.md` del 20-dic. Es **contexto de modelo**,
separado de todo lo demás: no entra en el AQI, en las lecturas de CanAirIO, en
la referencia oficial, en los factores, en la confianza ni en las alertas, y no
se presenta como medida local ni como diagnóstico.

### Añadido
- **Reparto del AOD a 550 nm por componente** según NASA GEOS-CF, con el flujo
  de análisis: sulfato-nitrato-amonio (SNA), orgánico, sal marina, polvo y
  carbono negro. Lo calcula `geoscf.resumen_aod()`:
  - **Ventana:** 24 h que acaban en la última hora con los cinco
    componentes. No acaba «ahora», porque el análisis llega con retraso.
  - **Medias:** sobre las horas comunes, para que el reparto no mezcle
    ventanas distintas. Se publica la cobertura de cada componente,
    `aod_total` y las fracciones (0..1).
  - **Estados:** `ok`, `partial` (menos de 18 h comunes), `low_signal` (AOD
    < 0,1: «reparto poco concluyente», nunca «aire limpio»), `stale` y
    `unavailable`.
- **Tarea aparte a las :20** (`AEROSOLES_MINUTE`), `refresca_aerosoles()`:
  - nunca dos a la vez (`max_instances=1`, `coalesce` y un cerrojo propio);
  - 240 s para toda la ejecución (`AEROSOLES_BUDGET_S`);
  - una consulta por celda GEOS-CF: las zonas de la misma celda la comparten;
  - si la NASA falla, reutiliza el último resultado bueno con **sus** fechas
    (`valid_from`, `valid_until`, `retrieved_at`) y lo marca `stale`; si no
    había ninguno, `unavailable` con el motivo;
  - guarda en `GEOSCF_CACHE_DIR/aerosoles.json` con escritura atómica, así que
    el resultado sobrevive a un reinicio.
- **Quién llama a la NASA:** solo esa tarea. El ciclo y la publicación leen el
  último resultado.
- **Polvo cerca del suelo según CAMS** (`dust` de Open-Meteo, a 10 m):
  - llega en la misma petición que la referencia CAMS, pero se guarda aparte
    y no entra en la comparación;
  - se publica la última hora modelada que no es futura, con su `valid_at`;
  - nulo o ausente = `unavailable`, nunca 0;
  - si Open-Meteo rechazara la variable, se repite sin ella y la referencia
    CAMS no se ve afectada.
  - Comprobado el 20-dic con `sonda-polvo-cams.sh` desde el servidor:
    - en Albacete, Cali y Calgary, `dust` llega con 72 h y 0 nulos, en μg/m³;
    - `auto` usa `cams_europe` en Albacete y `cams_global` en Cali y
      Calgary, donde `cams_europe` contesta HTTP 400;
    - fuera de Europa el polvo es del modelo global, más grueso;
    - `cams_europe` no da AOD (72 nulos), pero `auto` lo completa con el
      global.
- **`state.json` → `zones[].aerosoles`**, con dos bloques:
  `{geos_cf_aod, cams_dust_surface}`. El esquema está en
  [`docs/ARQUITECTURA.md`](docs/ARQUITECTURA.md).
- **Web:** un bloque aparte en la tarjeta, con las dos fuentes separadas:
  - el AOD total y la barra del reparto;
  - el periodo y su edad, calculada al mostrar;
  - avisos de `low_signal`, `partial` y `stale`;
  - el polvo con «hora actual» o «última hora modelada»;
  - una nota de qué es y qué no es.
- **`/aerosoles-debug[/<zona>]`:** qué se publicaría, dónde se guarda y qué
  devolvió CAMS para el polvo. Con `?refrescar=1` refresca en el momento.
- **`scripts/sonda-polvo-cams.sh`:** comprueba con peticiones reales, para
  Albacete, Cali y Calgary y para cada dominio (`auto`, `cams_europe`,
  `cams_global`), si llega el polvo, su unidad, las horas, los nulos y qué
  dominio usa `auto`.
- **Pruebas:** `test_aerosoles.py` (46), más D4b en `test_escrituras`
  (publicar lleva el bloque y no llama a la NASA).

### Cambiado
- **Caché de GEOS-CF en un volumen:** `./cache/geoscf:/cache/geoscf` con
  `GEOSCF_CACHE_DIR=/cache/geoscf`. Antes estaba en `/tmp/geoscf-cache` y se
  perdía al recrear el contenedor. Si la carpeta no se puede escribir, vuelve
  a `/tmp` y lo avisa en el log, como la caché de la EEA.
- **«Ciclos omitidos» solo cuenta ciclos.** Una ejecución omitida de la tarea
  de aerosoles o del resumen diario se avisa en el log, pero no suma.

### Corregido
- **Retraso de GEOS-CF:** el comentario de `/geoscf-debug` fijaba ~36 h,
  mientras `geoscf.py` hablaba de un día. Ya no se da ninguna cifra: la edad
  se mide en cada dato (`retraso_h`, `valid_until`).

## [1.9.1] — 2026-12-20

### Cambiado
- **El ciclo corre a minutos fijos: las :05 y las :35.** Antes corría cada
  `ANALYSIS_INTERVAL` segundos contados desde el arranque, así que su hora
  dependía de cuándo se reiniciaba el contenedor.
  - El 19-dic los ciclos iban a las :18 y las :48, y `canairio-sync` importaba
    a las :25. El de las :48 veía la tanda nueva y el de las :18 no veía nada
    nuevo de los nodos.
  - Así, la mitad de las publicaciones repetían datos, y la web llegaba a
    enseñar lecturas de 83 minutos.
  - Se ve en las métricas medidas con la 1.9.0:
    - ciclos de las :48: 112–125 llamadas de escritura;
    - ciclos de las :18: 12–25 llamadas de escritura.
- **Cómo se programa ahora:**
  - `ANALYSIS_MINUTES` (sintaxis cron; por defecto `5,35`) fija los minutos,
    cinco después de que el sync importe a las :00 y las :30.
  - Al arrancar se lanza un ciclo a los 15 s, pero solo si el siguiente
    programado queda a más de 10 minutos. Así nunca coinciden dos (el más
    largo medido duró 193 s).
  - Con `ANALYSIS_MINUTES` vacío o no válido, se programa como antes.
  - Si el planificador llega tarde, el ciclo corre igual, una sola vez:
    `coalesce` y 5 minutos de margen.
- **Lo que cuesta:** el historial horario de los nodos se escribe en todos los
  ciclos, no en uno de cada dos. Se esperan unos 350–500 puntos por ciclo,
  todavía un 95 % menos que con la 1.8.2.

### Sincronizador (`canairio-sync`, fuera de este repositorio)
- **Importa a las :00 y las :30** (`SYNC_MINUTES`, por defecto `0,30`) en
  lugar de dormir 3600 s tras cada importación. Esa espera se corría 1–2 s
  por hora y cambiaba con cada reinicio. Con `SYNC_MINUTES` vacío vuelve a
  `INTERVAL_SECONDS`.
- **Repasa los últimos 5 minutos ya importados** (`OVERLAP_SECONDS=300`).
  Una lectura que llegara al remoto después de cerrarse la ventana se
  perdía para siempre, porque la siguiente empezaba justo después. Al
  sincronizar el doble de veces hay el doble de cortes, así que el solape
  hace más falta. Reimportar un punto lo sobrescribe igual, sin duplicar.

### Añadido
- Pruebas `test_programacion.py` (16): minutos fijos, ciclo de arranque,
  vuelta al intervalo y APScheduler real en pausa.

### Web (repo `CanAirIO-analysis`, `index.html`)
- **La referencia oficial de PM2.5, en la gráfica y en el CSV.** `history.json`
  trae `ref_pm25`, `ref_source` y `ref_n` desde la 1.8.1, pero el visor no
  los usaba.
  - La gráfica de PM2.5 dibuja la referencia con una línea discontinua, sin
    unir huecos. El tooltip dice de qué proveedor es cada hora.
  - Una nota bajo la gráfica dice en cuántas horas hay referencia y de
    quién. En las horas con los dos datos da la mediana de nodo/oficial y
    la correlación de Spearman, con un mínimo de 12 pares, como el backend.
    Son valores de los 30 días publicados, sin corregir.
  - Si un pico aplasta la escala (433 µg/m³ en `ezt` el 2-dic), el eje se
    corta en 1,5 × el percentil 99 y la nota lo dice. El tooltip da el valor
    real.
  - El CSV del histórico de zona añade `ref_pm25`, `ref_source` y `ref_n`,
    vacías en las horas sin referencia.
- **La EEA en las etiquetas de fuente.** `u33` se valida contra la EEA desde
  la 1.8.2, pero la tarjeta y la tabla de contraste decían «modelo CAMS».
- **«Sin cabina a menos de 25 km» solo cuando es verdad.** `state.json` pone
  `ref_source = "cams"` cuando la zona no se ha podido validar contra una
  cabina, también si sus nodos no miden nada comparable (`c3n`: solo ruido,
  con OpenAQ disponible). Si `history.json` tiene referencia para la zona, la
  tarjeta lo dice.

## [1.9.0] — 2026-12-18

Segunda tanda de `REVISION_FINAL_CANAIRIO.md`: separar el cálculo de la
escritura y no repetir trabajo. Ningún cálculo cambia. Cambian tres cosas:
quién escribe en la historia, qué se escribe y cuántas veces se calcula lo
mismo en un ciclo.

### Cambiado
- **Solo el ciclo escribe historia.** `zone_statistics()` escribía en
  InfluxDB (`esod_history`, dos puntos de `pm_factor_history`,
  `ref_history`) y actualizaba el estado de las alertas cada vez que se
  llamaba. Eso incluía los nueve endpoints de consulta (`/stats`,
  `/analysis`, `/analysis/all`, `/analysis-sensor`, `/analysis-sensors`,
  `/compare`, `/compare-official`, `/pollution-rose`, `/narrativa`). Así,
  una consulta con otra ventana (`/analysis/u33?hours=720`) metía en la
  historia puntos calculados con esa ventana. Y cualquier consulta entre dos
  ciclos contaba como una observación más para la persistencia de las
  alertas.
  - Ahora esas escrituras pasan por `_persistir()`, que solo escribe dentro
    de `_contexto_ciclo()`: el ciclo programado y `/run-cycle`.
  - Fuera del ciclo se calcula y se responde igual, sin escribir.
  - `/publish` a mano no es un ciclo: publica la web, pero no escribe
    historia.
- **`ref_history`: la referencia de cada sensor va en su propia serie.**
  Desde la 1.6.0, el análisis de cada sensor busca cabinas alrededor de ese
  sensor. Su referencia se guardaba con los mismos tags que la de la zona,
  e InfluxDB sobrescribía la serie de la zona. El `ref_pm25` de una hora en
  `history.json` era el del último sensor analizado. Ahora la serie de cada
  sensor lleva el tag `mac`. Los lectores de zona (`ref_history_state`, y
  `_load_ref_history` para `history.json`) filtran `"mac" = ''`.
- **`esod_history` y `ref_history`: solo se escribe lo que cambia.** Cada
  ciclo reescribía las 48 h de la ventana con los mismos valores, en el
  mismo instante; InfluxDB los sobrescribía sin cambiar nada.
  - Ahora se recuerda lo escrito (measurement + tags + hora → campos) y se
    omiten los puntos idénticos. Solo se escriben las horas nuevas y las que
    cambian por datos que llegaron tarde.
  - Un punto se recuerda solo cuando la escritura sale bien, así que una
    escritura fallida se reintenta en el ciclo siguiente.
  - La memoria guarda solo las horas que el ciclo puede volver a escribir:
    la ventana más larga más un día (3 días por defecto, unas 16.000
    entradas y ~10 MB con la red actual). Tope: 50.000 entradas (~32 MB).
  - Esa memoria se pierde al reiniciar: el primer ciclo tras un arranque lo
    escribe todo una vez, como antes.
- **La publicación reutiliza la estadística de zona del análisis.**
  `publish_site()` recalculaba `zone_statistics()` de cada zona, aunque el
  análisis del mismo ciclo acababa de calcularla con la misma ventana
  (`DEFAULT_HOURS` y `PUBLISH_HOURS` valen 48). Eso repetía la validación
  cruzada, CAMS, la cabina, la rosa, el CAQI... y escribía otra vez los
  factores de PM.
  - Dentro del ciclo, la publicación toma una copia de lo ya calculado. La
    clave es zona, sensor y ventana.
  - Si no hay copia, se calcula como antes. Es el caso de `/publish` a mano,
    de una zona cuyo tier no tocaba en este ciclo y de una ventana distinta.
  - Con las mismas entradas, `/publish` (que recalcula) da los mismos campos
    de zona que el ciclo (que reutiliza).

### Diferencias funcionales
- **Las consultas ya no rellenan la historia.** `/analysis/<geo3>?hours=720`
  y similares ya no escriben `ref_history`, `esod_history` ni
  `pm_factor_history`. Si se usaba así para rellenar huecos, eso deja de
  funcionar.
- **Las alertas solo avanzan con el ciclo.** Las alertas que devuelve un
  endpoint se calculan contra el estado del último ciclo, pero ya no lo
  modifican.
- **`ref_history` de zona.** El primer ciclo tras el despliegue reescribe
  las últimas 48 h con la referencia de la zona. Las horas anteriores que
  quedaron mezcladas con referencias de sensor (en `ezt`, por ejemplo)
  siguen así hasta que salgan de los 30 días de `history.json`. No se tocan
  datos históricos.
- **`pm_factor_history` de zona.** Ahora entran 2 puntos por ciclo en vez
  de 4. Los que desaparecen eran los mismos factores, calculados sobre la
  misma ventana un minuto después. La mediana diaria se calcula sobre la
  mitad de puntos, con los mismos valores.
- **Validaciones cruzadas.** Desaparecen las de la publicación para las
  zonas ya analizadas en el ciclo: de ~9 por ciclo a ~5.
- **Coherencia entre análisis y web.** En un ciclo, la web muestra la misma
  validación cruzada, nota de la rosa, CAQI, episodios y correlaciones
  ambientales que el análisis. Antes se recalculaban un momento después y
  podían diferir si entraba una lectura nueva entre medias.

### Añadido
- Línea `[métricas]`:
  - las escrituras se desglosan como
    `(N puntos, X sin cambios; Y fuera del ciclo)`;
  - nuevo campo `| estadísticas de zona reutilizadas al publicar N`.
- Pruebas: `test_escrituras.py` (32).
  - A: `ref_history` por sensor.
  - B: solo el ciclo escribe.
  - C: solo lo que cambia, memoria acotada y dos ciclos a la vez.
  - D: reutilización en la publicación.

## [1.8.2] — 2026-12-17

Fuentes de referencia oficial, tras revisar u33, d29 y ezt con los datos
del servidor del 17-dic. Ningún cálculo cambia; cambia qué estaciones
llegan a usarse.

### Corregido
- **EEA: sin lista de estaciones no había respaldo europeo.** El AQViewer
  devolvía 503 (32 veces en 72 h) y la caché de metadatos estaba vacía:
  vivía en `/tmp` del contenedor y cada despliegue la borraba. Así, cuando
  OpenAQ dejó de recibir los datos alemanes (el 23-nov, las cuatro
  estaciones de Berlín y Brandeburgo a la vez), `u33` se quedó sin
  referencia: la EEA no llegaba a pedir datos, aunque su servicio de datos
  sí respondía (1.547 ficheros de Alemania en 48 h, 50 de Berlín).
  - Si la descarga falla, se usa la copia del disco aunque haya caducado
    (las estaciones casi nunca se mueven), con un aviso.
  - No se reintenta en cada llamada: una vez por `EEA_METADATA_RETRY` (1 h).
  - La caché va al volumen `./cache/eea` (`EEA_CACHE_DIR=/cache/eea`); si
    no se puede escribir, vuelve a `/tmp` con un aviso.
  - `scripts/semilla-eea.py` genera una copia inicial a partir del
    `stations.rds` del paquete de R EEAaq (mismas columnas que el
    AQViewer), con el propio parser de `eea.py`. Se ejecuta en un PC
    (~2,5 GB de RAM), no en el servidor.
- **OpenAQ pedía estaciones muertas.** OpenAQ conserva estaciones paradas
  hace años (en Berlín, DEBE064 desde 2021 y DEBE063 desde 2023).
  `find_locations()` descarta las que llevan más de `OPENAQ_MAX_AGE_H`
  (168 h) sin datos, antes del tope de `OPENAQ_MAX_LOCATIONS`.
- **OpenAQ daba por perdidos los 429.** Ahora espera lo que digan
  `Retry-After` o `x-ratelimit-reset` y reintenta una vez si la espera no
  pasa de `OPENAQ_RETRY_MAX_S` (30 s).
- **Euskadi gastaba una descarga en Munoa**, que solo mide benceno,
  etilbenceno, ortoxileno, tolueno y meteorología. Una estación cuya
  cabecera no trae ninguna métrica del proyecto se aparta
  `EUSKADI_SIN_METRICAS_TTL` (24 h) y no cuenta para `EUSKADI_MAX_FETCH`.

### Diferencias funcionales
- Donde una estación muerta (OpenAQ) o sin métricas (Euskadi) ocupaba un
  hueco, ahora puede entrar otra estación en el promedio de la referencia.
  Con los datos de prueba: antes A y B, ahora A, B y C.
- `u33` puede volver a tener referencia, por la EEA, si se siembra la
  caché o vuelve el AQViewer.
- `d29` (Cali) no cambia: OpenAQ no tiene ninguna estación oficial a menos
  de 25 km (el máximo de su API) y la EEA solo cubre Europa; sigue con CAMS.

### Añadido
- Pruebas: `test_eea_metadatos.py` (12), `test_openaq_fuentes.py` (10),
  `test_euskadi_sin_metricas.py` (6).

## [1.8.1] — 2026-12-17

### Corregido
- **La referencia oficial de PM2.5 no llegaba nunca a `history.json`.**
  `_load_ref_history()` hacía `int(p["time"])` sobre fechas RFC 3339
  (`'2026-11-17T16:00:00Z'`): el `ValueError` vaciaba la serie entera
  («ref_history no disponible: invalid literal for int()…» en el log). Y
  aunque no hubiera fallado, `publish_site()` buscaba con la fecha en texto
  del histórico de análisis: las claves no habrían coincidido nunca. Pasaba
  desde que se añadió la serie (14-oct-2026, `5bf0cf1`): el `history.json`
  del 17-dic a las 15:35 UTC tenía 3.604 puntos y ninguno con referencia,
  con unos 2.200 valores horarios guardados en `ref_history`.
  - Los dos lados se cruzan ahora por **(zona, hora UTC)** con
    `_hora_utc()`, que acepta «Z», «+00:00», otros desplazamientos,
    nanosegundos y epoch en segundos. `t` se publica sin cambiar.
  - Igual que antes: media horaria de `v` por zona y proveedor, PM2.5,
    µg/m³, 2 decimales. Los ceros cuentan, los nulos no.
  - Una fecha ilegible se descarta sin abortar el resto; el cliente se
    cierra siempre; una consulta fallida (`None`) se distingue de una
    respuesta vacía (`{}`).
  - **`ref_n`** = cuántos proveedores tenían dato en esa zona y hora
    (normalmente 1). Si hay más de uno, se publica el primero según el
    orden de la cadena de referencia ya documentada (red vasca → OpenAQ →
    EEA) y no se promedian. Antes ganaba, sin regla escrita, el último por
    orden alfabético; como no se exportaba nada, no hay salida publicada que
    cambie.
- Las pruebas que suplantaban `_load_ref_history` aceptan el parámetro
  nuevo `diag`.

### Añadido
- Una línea `[ref_history]` por publicación: horas de referencia válidas,
  fechas descartadas, cruces por zona, referencias sin punto de análisis y
  errores. `WARNING` si hay referencia y análisis y ninguna hora coincide
  (el fallo de hasta ahora) o si había cruces esperados y no se exportó
  ninguno.
- `tests/test_ref_history.py` (24): reproduce el fallo con la versión
  anterior, cubre los formatos de fecha, cero, nulo, fecha corrupta, dos
  zonas, dos proveedores, respuesta vacía y fallo, y comprueba el
  `history.json` final contra el conjunto esperado calculado aparte.

## [1.8.0] — 2026-12-17

Primera tanda de la revisión de rendimiento (informe de DeepSeek y segunda
revisión del 17-dic). Ningún resultado científico cambia con posiciones
válidas; las diferencias que sí hay están abajo, justificadas.

### Corregido
- **El `app.py` de la 1.7.0 no estaba en el repo.** El commit de la 1.7.0
  subió documentación y pruebas pero no `ai-bridge/app.py`: GitHub seguía
  con el motor 1.6.0 mientras el servidor corría la 1.7.0. Sincronizado en
  un commit aparte, sin optimizaciones.
- **Validación cruzada: consultas de posición dentro de los bucles (P0).**
  `cross_sensor_validation()` llamaba a `_sensor_distance()` por cada
  sensor, hora, vecino y métrica; cada llamada abría un cliente y lanzaba
  dos consultas `last("geo")`. Con 10 sensores, 48 h y 2 métricas, 17.280
  consultas para 45 distancias fijas; en un InfluxDB simulado, una zona
  como `d29` (10 sensores, 5 métricas) hacía unas 37.000-43.000 por
  validación, y la validación se hace dos veces por ciclo. Ahora: **una
  consulta agrupada por `mac` por validación** y una distancia por pareja.
  Se conserva la selección (48 h sea cual sea la ventana, sin filtrar por
  zona), el haversine, `<= CROSS_MAX_KM`, los ≥ 2 vecinos, la mediana, los
  umbrales y las etiquetas. Cifras simuladas: no son medidas del servidor.
- **Una posición ausente dejaba la zona entera sin validación.** `None <=
  5.0` lanzaba `TypeError`. Ahora se excluyen las parejas de ese sensor,
  el resto se evalúa, y la ausencia sale en `positions_missing` y en el
  log. Si falla la consulta de posiciones entera, la validación queda «no
  disponible» (`/cross-validation` responde 503), que no es lo mismo que
  «sin pares». Un error inesperado se registra con traza, aparte.
- **Resumen diario:** una zona cuya validación falla ya no se lleva por
  delante la «Salud de la red» de las demás.
- **`last_time` de cada sensor en `state.json` salía siempre `null`.**
  `_sensor_last_time()` usaba `timezone.utc` sin importar `timezone`; el
  `NameError` se tragaba. Además consultaba 1.152 h (48 días) por sensor y
  no cerraba el cliente cuando encontraba dato. Ahora sale del mismo mapa
  que la tabla de sensores (`_ultimas_lecturas()`: PM2.5 y, si no hay,
  ruido; dos consultas agrupadas por publicación), asociado por MAC. Un
  sensor que no esté en el mapa sale `null`. `sensors.json` no cambia.

### Añadido
- **Métricas de ejecución:** una línea `[métricas]` por ciclo, ciclo
  manual, publicación manual y resumen diario, con tiempo total y reparto
  (InfluxDB por categoría de consulta, clientes, escrituras y puntos;
  proveedores externos; json; git; resto), validaciones, incidencias y
  ciclos omitidos por el planificador. Para medir antes y después.
- Pruebas: `test_metricas.py` (17), `test_validacion_cruzada.py` (27, con
  una copia literal de la versión anterior para comparar salidas) y
  `test_last_time.py` (12).

### Diferencias funcionales (justificadas)
- `cross_sensor.positions_missing`: clave nueva, **solo** cuando falta
  alguna posición. Con todas bien, la salida es idéntica a la de antes.
- Zonas que antes perdían la validación entera por una posición ausente
  ahora la tienen, salvo para ese sensor (`sin_pares`).
- `last_time` de las fichas de sensor: de `null` siempre a la hora real
  (formato RFC 3339 con «Z», el mismo de `sensors.json`).

## [1.7.1] — 2026-12-10

### Web (repo `CanAirIO-analysis`, `index.html`)
- **La rosa del mapa ya no tapa los sensores.** El punto del viento es el
  centroide de los sensores redondeado a 0,05°, y en zonas con grupos
  separados (Barakaldo y Galdakao en `ezt`) cae entre ellos: a zoom 10 la
  rosa de 170 px tapaba los dos grupos y sus nombres. Ahora se coloca en el
  hueco libre más cercano, buscando en 12 rumbos y varias distancias sin
  tapar sensores, controles ni otras rosas y sin salirse del mapa, con una
  línea punteada hasta el punto del viento. Si en el punto no estorba (zoom
  alto), se queda en él. Se recoloca al hacer zoom o cambiar el tamaño.
- En el móvil la rosa no pasa del 40 % del ancho del mapa.

## [1.7.0] — 2026-12-10

### Añadido
- **Rosas de contaminación y de vientos para la web**, las clásicas de las
  plataformas de gestión de redes de calidad del aire (las de `openair`:
  `pollutionRose` y `windRose`). Hasta ahora `pollution_rose()` solo daba
  la concentración *media* por sector (8 + calma) y la web la enseñaba como
  una línea de texto; no había ningún dibujo.
  - **Rosa de contaminación** (PM2.5 y PM10): cada pétalo es el % de horas
    con viento *de* ese rumbo, apilado por las **seis categorías del ICA**
    (Orden TEC/351/2019, metodología de la Resolución de 2-sep-2020) con
    sus **colores oficiales del MITECO**. Se clasifica cada hora, porque es
    lo que se puede asociar a un viento; el ICA oficial usa medias de 24 h
    para PM, y la web lo dice. Por encima del último límite (800 / 1200
    µg/m³) el ICA da el dato por erróneo: esas horas se cuentan aparte
    (`horas_fuera_de_escala`) y no se pintan.
  - **Rosa de vientos**: lo mismo con la **escala Beaufort** en m/s (OMM) y
    los nombres de AEMET (ventolina … fresco o más).
  - **16 sectores** de 22,5°, **calma por debajo de 0,5 m/s** en el centro;
    pétalos y calma suman 100 %. Ventanas de **7 y 30 días**, con el viento
    de Open-Meteo en el punto de los sensores (`_punto_ref`, como desde la
    1.6.0) y las series limpiadas en solo lectura, sin tocar el histórico
    ESOD. Una consulta y una petición de viento por zona cada 3 h
    (`ROSA_TTL`): la ventana corta sale de la larga.
  - Se publican en `state.json` como `zones[].rosas` y en el endpoint nuevo
    **`/rosas/<geo3>`** (`?fresco=1` salta la caché).
- **`fetch_wind_series` admite ventanas de más de 7 días** pidiendo por
  fechas (`start_date`/`end_date`) a la Historical Forecast API. **No se ha
  podido probar contra la API real desde el entorno de desarrollo**: si la
  petición larga falla, las rosas publican al menos la semana y lo dejan en
  el log (`rosas: viento de 720 h no disponible`).
- `tests/test_rosas.py`: 22 comprobaciones (sectores, límites del ICA,
  Beaufort, calma, suma 100, ventanas, horas de previsión fuera, petición
  por fechas, respaldo de 7 días, caché, endpoint y publicación).

### Web (repo `CanAirIO-analysis`, `index.html`)
- Las rosas, dibujadas en SVG sin librerías nuevas: en cada tarjeta de zona
  (desplegable con PM2.5 / PM10 / Viento y 7 / 30 días, leyenda, una frase
  con lo que dice la rosa y la letra pequeña) y **sobre el mapa**, en el
  punto de los sensores, como las de D-Nota sobre la estación, con un
  control para elegir la rosa. Cada pétalo enseña su porcentaje al pasar el
  ratón, y las rosas van por debajo de los sensores para no tapar sus fichas.
- El mapa ya no se reencuadra en cada refresco (cada 5 min): devolvía a la
  vista mundial a quien estaba mirando una zona de cerca.

### Configuración
- `ROSA_CALMA_MS` (0.5), `ROSA_VENTANAS_H` (`168,720`), `ROSA_TTL` (10800).

## [1.6.0] — 2026-11-24

### Añadido
- **`geoscf.py`: segundo modelo de referencia, NASA GEOS-CF v2**, junto a
  CAMS. Es el modelo de composición del GMAO: global, 0,25° (~25 km),
  horario, con los seis contaminantes que ya cotejamos (PM2.5, PM10, NO2,
  O3, SO2, CO) y además el **AOD por componente** —polvo, sal marina,
  carbono negro, orgánico, sulfato-nitrato-amonio—, que dice *qué* es un
  episodio. Dos modelos independientes en el mismo punto dan por fin una
  medida de la incertidumbre de la referencia de modelo, que con uno solo no
  existía. Sin clave ni registro.
  **Se lee en texto plano**: el servidor OPeNDAP de la NASA (GrADS Data
  Server) devuelve con `.ascii` el recorte de un punto (unos KB). No hace
  falta netCDF4, HDF5 ni ninguna librería compilada, así que no puede
  repetir el SIGILL de la 1.5.0 en el Q6600: solo `requests`. Verificado
  en el servidor el 24-nov con `curl` (celda de Barakaldo, `[533][708]`).
  Trampas cubiertas, cada una con su prueba: los **corchetes no pueden ir
  codificados** (`%5B` → "wrong URL or bad injection", y el servidor lo
  dice con HTTP 200: se detecta); las **dimensiones se leen del `.dds`**
  porque no son iguales en todas las colecciones (`aqc` lleva nivel
  vertical, `xgc` no); el **eje de tiempo sale de la página de
  información** de la colección, con `GEOSCF_T0` de respaldo; las medias
  horarias se **sellan en el centro de la hora** (09:30 = media de 09:00 a
  10:00) y van al cubo de las 09:00, el convenio del motor, con
  `GEOSCF_HOUR_OFFSET` por si `/lag-scan` dijera otra cosa; los gases
  llegan en **mol/mol** y se pasan a µg/m³ a 293,15 K y 101,325 kPa (las
  condiciones de la Directiva 2008/50/CE con las que publican las
  cabinas), **CO a mg/m³**; el PM llega a **35 % de humedad con el agua
  incluida** (`pm25_rh35`), no seco; el relleno `1.0E15` se descarta. Si el
  servidor rechaza una petición con varias variables o devuelve solo
  alguna, las que faltan se piden de una en una y la colección queda
  marcada para no volver a intentarlo; `/geoscf-debug` lo cuenta en
  `peticiones`. El de la NASA las devuelve todas, pero **en orden
  inverso** (a `pm25_rh35,no2` contesta `no2` primero): se leen por nombre. **El eje de tiempo está contrastado por dos vías**: la
  página de información y el mapa de tiempo que acompaña a cada respuesta
  (`739944.2708` para el índice 11421 = 23-nov 06:30Z: la hora coincide
  exacta; la fecha va 2 días por delante con `date.fromordinal` por el
  calendario de GrADS en "días desde 1-1-1", y por eso ese mapa no se usa
  para fechar).
  **Descarga por bloques con presupuesto y caché incremental.** El primer
  despliegue pidió 168 h × 6 variables de golpe y agotó el timeout de 60 s
  (el eje y la celda sí salieron bien). Medido después con la sonda, para
  una variable: 6 h → 3,6 s, 24 h → 6,6 s, 72 h → 26,7 s; unos 3 s fijos
  más 0,3–0,4 s por hora. Ahora se pide en bloques de
  `GEOSCF_CHUNK_H` horas (24), **del más reciente al más antiguo**; un
  timeout parte el bloque por la mitad hasta `GEOSCF_CHUNK_MIN_H` (6) y el
  tamaño reducido **se recuerda** —si no, cada llamada perdería 60 s en el
  mismo timeout—; dos seguidos con el mínimo paran. Cada llamada gasta como mucho
  `GEOSCF_BUDGET_S` (75 s) y devuelve lo que haya, marcado `parcial`; lo
  bajado queda en una **caché en disco** por celda (`GEOSCF_CACHE_DIR`), así
  que la siguiente llamada sigue donde lo dejó y, con la caché llena, el
  refresco horario es **una petición de una hora**. La caché va atada al t0
  del eje: si la NASA lo rebasara, se descarta en vez de mezclarse. Un solo
  llenado a la vez. `/geoscf-debug` publica cada petición con su duración y
  su resultado (`peticiones`), también cuando falla: la primera versión no
  guardaba la traza si la petición moría, y salía `peticiones: null`. La
  traza es la del **último llenado y su celda** (la segunda versión heredaba
  peticiones del anterior, y `/geoscf-debug/d29` enseñaba las de Bilbao), y
  lo que el módulo aprende del servidor —bloque vigente, colecciones que se
  piden de una en una— se publica aparte, en `llenado`, como estado.
  **El eje se valida entero**: fin − inicio tiene que ser (n − 1) horas al
  minuto. La primera versión miraba el paso medio con 1 s de tolerancia, y
  en 11 424 horas una hora de descuadre cambia el paso medio en 0,3 s: se
  colaba y desplazaba el final. Lo cazó un test.
  **Validado en producción el 24-nov y descartado como referencia**: no
  entra en la cadena ni en las etiquetas de confianza. CAMS queda más cerca
  de las cabinas en Bilbao (4 de 5; ahí no es justo, porque CAMS Europa
  asimila esas estaciones) y en Bogotá (3 de 5), y GEOS-CF tiene sesgos
  sistemáticos: O3 alto en las tres ciudades (×1,5 en Bilbao, ×4,4 en
  Bogotá), NO2 bajo en ciudad, PM2.5 alto en los Andes y **PM10 igual a su
  PM2.5** (sin fracción gruesa). En Cali, sin cabinas, su PM2.5 era 5,7
  veces el de CAMS, y los 13 sensores de la zona (6,6 µg/m³) dieron la razón
  a CAMS. Usar el desacuerdo entre modelos como incertidumbre habría rebajado
  la confianza justo donde CAMS acierta, así que se descarta. Se queda en
  solo lectura por el AOD por componente, la forma horaria del NO2 y el CO,
  y como segundo reloj en `/lag-scan`. Todo en
  [`docs/VALIDACION.md`, caso 11](docs/VALIDACION.md#11-un-segundo-modelo-para-medir-la-incertidumbre-de-cams).
- Endpoint **`/geoscf-debug[/<geo3>]`** (`?hours=168`, `?mac=`): eje,
  celda, series, AOD por componente de las últimas 24 h y un cotejo
  contra las cabinas oficiales del punto, contra **CAMS pedido en el mismo
  punto**, y cuál de los dos modelos queda más cerca de las cabinas en cada
  métrica (error absoluto mediano, empate por debajo del 10 %).
- Endpoint **`/punto-debug[/<geo3>]`** (`?hours=168`, `?mac=`): mide cuánto
  cuesta pedir CAMS, la meteo y el viento en el centro de la celda geo3 (lo
  que hace el análisis) en vez de en el centroide de los sensores. Pide todo
  en los dos sitios y publica: CAMS frente a las cabinas en cada punto y
  cuál se acerca más; las **etiquetas de confianza que publicaría el
  análisis con cada uno** —solo CAMS y finales, tras combinar con la
  cabina— y cuáles cambian; el factor de PM contra CAMS; la diferencia de
  dirección del viento hora a hora y si cambia el sector dominante de la
  rosa de PM2.5; la presión del modelo frente a la que miden los sensores
  (delata el desnivel), y la meteo de ahora frente a lo último medido.
  **Solo lectura**: limpia las series igual que el análisis (rango, MAD con
  rescate ESOD-WH, interpolación) pero sin grabar en el histórico ESOD, ni
  en el de factores, ni en el de cabina.
- **`/lag-scan` fecha también GEOS-CF** contra los sensores, como a las
  cabinas, con su propia variable de corrección (`GEOSCF_HOUR_OFFSET`).
- `scripts/sonda-geoscf.sh`: sonda de solo lectura del servidor de la NASA
  (eje, dimensiones, proyección múltiple, componentes y **cuánto tarda
  según las horas pedidas**, para ajustar `GEOSCF_CHUNK_H`), sin
  dependencias más allá de `curl` y `python3`.
- `tests/test_punto.py`: 34 comprobaciones de `/punto-debug`, del punto
  de referencia en producción y de la deriva por sensor, con
  Open-Meteo suplantado en la frontera HTTP y respuestas que dependen del
  punto pedido: sin punto todo sigue pidiéndose en el centro de la celda,
  con punto llega a la API y se cachea aparte, y el endpoint no escribe en
  ningún histórico. Con cabina manda la cabina y la etiqueta final no
  cambia; sin ella (Cali), sí. Y en producción: el análisis pide CAMS,
  viento y meteo en el centroide redondeado; dos sensores a 1 km comparten
  una petición; `REF_POINT_MODE=celda` restaura lo anterior; el detector de
  deriva nunca mezcla `cams` con `cams_sensores` ni trata esta como cabina.
  Y la deriva por sensor: el historial anterior a la separación no se
  juzga; la deriva de un sensor se ve en su serie con la zona estable;
  `/drift` da la lista de los que derivan con una sola consulta; el análisis
  de zona y el de cada sensor llevan cada uno la suya. `tests/test_cambios.py`
  comprueba además el tag `mac` al guardar.
- `tests/test_geoscf.py`: 67 comprobaciones, con las respuestas **reales**
  del servidor como fixtures (el `.ascii` del primer `curl`, los pasos 3 y
  4 de la sonda y la página de información con su `&nbsp;`), la URL
  exacta del `curl` verificado, las conversiones de unidades, la degradación (página ilegible, proyección
  rechazada, servidor caído, módulo apagado sin una sola llamada de red),
  el llenado por bloques (timeouts, presupuesto, reinicio con caché en
  disco, refresco de una hora, eje rebasado, dos llenados a la vez) y
  el endpoint de extremo a extremo con Flask.

### Documentación
- `docs/VALIDACION.md`, **caso 11**: la validación de GEOS-CF en Bilbao,
  Bogotá y Cali, y por qué no entra. **Caso 12**: CAMS y la meteo pedidos a
  62 km, lo que costaba y cómo se corrigió. **Caso 13**: el historial de
  factores mezclaba la zona con cada sensor. `docs/REFERENCIAS_OFICIALES.md` deja de
  decir que las cinco zonas se validan contra cabinas: **Cali no tiene
  ninguna en OpenAQ** a menos de 25 km.

### Cambiado
- `fetch_reference`, `fetch_weather`, `fetch_wind_series` y
  `pollution_rose` admiten un punto (`lat`, `lon`). Sin él se comportan
  exactamente igual que antes —centro de la celda geo3, y pedir ese centro
  explícitamente comparte caché con producción—; la clave de caché incluye
  el punto.

### Corregido
- **El historial de factores mezclaba la zona con cada sensor.** El ciclo
  de publicación analiza sensor a sensor, y cada análisis guardaba su
  factor de PM en `pm_factor_history` con los mismos tags que el de la
  zona. En `ezt`, con 7 sensores, unas 7 de cada 8 entradas diarias eran de
  sensores sueltos: la mediana diaria que juzgaba el detector de deriva era
  la del «sensor típico del día», cambiaba sola cuando un sensor se apagaba
  —ruido que ensancha la banda— y la deriva de **un** sensor, que es lo que
  el detector existe para cazar (óptica sucia, láser envejecido), se diluía
  en la mediana de los demás. Es el error del caso 8b otra vez: dos cosas
  distintas en una serie. Ahora cada punto lleva el tag **`mac`** (`zona`
  para el análisis de zona) y el detector juzga cada serie por separado:
  la zona en `/drift/<geo3>`, el resumen de cada sensor en `sensores` con
  la lista `sensores_en_deriva`, y el detalle de uno con `?mac=`. El
  análisis de cada sensor lleva **su** `factor_drift`, con una sola
  consulta por zona y ciclo (caché de `DRIFT_CACHE_TTL`, 10 min). El
  historial anterior no se puede repartir y no se juzga: `/drift` dice
  cuántos días hay (`sin_etiqueta_sensor_dias`) y el primer veredicto llega
  con `DRIFT_MIN_DAYS` días. `scripts/comprobar-deriva.sh` enseña los
  sensores con su nombre.
- **CAMS, la meteo y el viento se pedían en el centro de la celda geo3, no
  donde están los sensores.** La celda mide ~156 km: en `ezt` su centro cae
  en 42,89, −3,52, **a 62 km de Barakaldo**, al otro lado de la divisoria
  cantábrica; en `d2g` (Bogotá), a 43 km; en `d29` (Cali), a 18 km. La
  cadena oficial pasó al centroide de los sensores hace tiempo; CAMS y la
  meteo se quedaron atrás. Medido con `/punto-debug` antes de tocar nada: en
  Bilbao, CAMS en los sensores casa con las 12 cabinas (NO2 ×1,00, PM2.5
  ×1,03) y en el centro no (×0,12 y ×0,47); el **sesgo del sensor contra
  CAMS salía con el signo cambiado** (PM2.5 +109 % en vez de −24 %, que es
  lo que dicen las cabinas) y en Cali +156 % en vez de +18 %; la rosa de
  contaminación de Bilbao usaba el viento de la meseta (19 km/h de mediana
  frente a 8, el 28 % de las horas a más de 45°) y su sector dominante
  pasaba de SE a O. Las etiquetas finales no cambiaban en ninguna zona: en
  Bilbao manda la cabina, en Bogotá los dos puntos caen en la misma celda
  del CAMS global y en Cali la ρ es baja en los dos.
  Ahora se piden en `_punto_ref()`: el centroide de los sensores, o el del
  propio sensor al analizar uno, **redondeado a `REF_POINT_GRID_DEG`**
  (0,05° ≈ 5 km) para que los sensores cercanos compartan caché —el ciclo
  de publicación analiza sensor a sensor y, sin redondeo, multiplicaría las
  llamadas a Open-Meteo—. `REF_POINT_MODE=celda` vuelve al comportamiento
  anterior. El análisis publica el punto en `reference_point`.
  **El factor de PM contra CAMS se guarda con una base nueva,
  `cams_sensores`**, para no mezclar dos referencias en una serie (la
  lección del caso 8b). El detector de deriva trata toda base `cams*` como
  modelo —con cabina manda la cabina— y, sin cabina, se pasa a la nueva en
  cuanto tiene `DRIFT_MIN_DAYS` días; hasta entonces juzga la antigua y lo
  dice. En la práctica solo afecta a Cali: el factor contra CAMS salía
  vacío en las tres zonas en la semana medida (ρ < 0,5).

## [1.5.0] — 2026-11-12

### Añadido
- **`eea.py`: referencia oficial europea** vía el Download Service de la
  Agencia Europea de Medio Ambiente (datos UTD/E2a horarios, parquet, sin
  clave). Tercer eslabón de la cadena: euskadi → OpenAQ → **EEA** → CAMS. La
  red vasca reporta a la EEA, así que es el respaldo automático de
  `euskadi.py` si Open Data Euskadi se cae, y cubre cualquier zona europea
  futura sin escribir un módulo por país. Los datos se bajan **fichero a
  fichero y solo los de las estaciones elegidas**: se pide la lista de URLs
  (`/ParquetFile/urls`, unos KB de texto), se eligen las de los puntos
  cercanos —por id, y por código nacional de estación como respaldo, porque
  el id del metadato no tiene por qué coincidir con el del fichero— y se
  descargan en streaming a disco, con topes `EEA_MAX_FILES`/`EEA_MAX_MB` y
  filtrado temporal al parsear. Los datos vuelven agrupados por estación,
  para que nadie tenga que volver a cruzar identificadores.
  El primer despliegue en el servidor (antes de publicarse aquí) usaba
  `POST /ParquetFile` a secas: un ZIP con TODO el país —2310 ficheros y
  ~220 MB para tres días de España— cargado en memoria con `r.content`, y
  **tumbó el contenedor** con el hilo de Flask bloqueado. Y el segundo
  incidente no era ni memoria ni timeout: los binarios de **pyarrow exigen
  SSE4.2** y en una CPU anterior (el servidor es un Core 2 Quad de 2007)
  matan el proceso con **SIGILL, exit 132**, al primer uso y sin traceback.
  Y fastparquet **también** murió con SIGILL: desde la **2026.5.0** su
  `setup.py` fuerza `-march=x86-64-v2` siempre que el compilador lo acepte,
  sin mirar la CPU, así que ni compilarlo del fuente lo arregla. Se fija
  **`fastparquet<2026.5`** (verificado bajo QEMU con CPU Core 2 *Conroe*:
  numpy, pandas, cramjam y fastparquet 2026.3.0 arrancan; 2026.5.0 en
  adelante y pyarrow mueren). Y como la protección no puede depender de un
  pin, **la lectura de parquet corre en un subproceso** — una instrucción
  ilegal mata al hijo (código −4), el padre veta ese motor, lo publica en
  `/eea-debug` (`lectores_vetados`) y el servicio sigue intacto pase lo que
  pase. Verificado también en producción: con el fastparquet malo dentro,
  `/eea-debug` respondió con `lectores_vetados: ["fastparquet"]` en vez de
  caerse. pyarrow es opcional y se prefiere cuando la CPU lo aguanta. Detalle de todo en
  [`docs/VALIDACION.md`](docs/VALIDACION.md#10-un-módulo-de-respaldo-tumbó-el-servicio). Las coordenadas de estación salen
  del metadato del AQViewer (la API de descargas no las da): es un **ZIP con
  un CSV dentro** y **rechaza con 403 las peticiones sin User-Agent**; la URL
  está verificada contra la implementación del paquete R `EEAaq` (CRAN). Se
  cachea en disco compactado. El **contaminante de cada punto lo pone el
  parquet de datos, no el metadato**: el parquet trae su propia columna
  `Pollutant` y es la autoritativa, así que un cambio de nombre en esa columna
  del metadato ya no puede tumbar el módulo. Y queda `EEA_FORCE_SPOS` para
  fijar sampling points a mano si el metadato se mueve de sitio: con eso el
  módulo funciona sin metadato y sin coordenadas. Unidades: las del sistema,
  igual que `openaq.py` y `euskadi.py` —µg/m³ para todo salvo **CO, en
  mg/m³**—; cualquier otra unidad descarta la fila y se cuenta.
  `Validity < 1` se descarta. **Zona horaria por estación**: la EEA no
  documenta en qué zona van `Start`/`End` (formato sin desfase), pero el
  metadato declara una por estación (`Timezone`, p. ej. `UTC+01`); si el
  parquet trae la hora sin zona se interpreta en la de su estación
  (`EEA_TZ_MODE=metadato`, por defecto; `utc` para leerla como UTC). Un
  desfase global no serviría en Europa: Portugal va a UTC+0, España a UTC+1
  y Grecia a UTC+2.
- Endpoint `/eea-debug[/<geo3>]` con **cotejo estación a estación contra
  Euskadi**: cada cabina vasca se empareja con la estación EEA en su mismo
  sitio (< 500 m) y se compara serie contra serie. Mide el desfase horario
  **relativo** entre las dos fuentes y no recomienda ajustes: que discrepen
  no dice cuál tiene razón. Una serie demasiado plana para fechar (SO₂ en
  enteros bajos, que empata en todos los desfases) se marca
  `fechable: false` y no vota. La primera versión comparaba los *promedios*
  de cada fuente, que mezclan cabinas distintas, y su nota recomendaba
  ajustar `EEA_HOUR_OFFSET`, lo que habría sido un error. Aun así cazó dos
  cosas reales: **el CO salía mil veces alto** (`eea.py` lo pasaba a µg/m³
  y el sistema lo usa en mg/m³; `mediana_dif` 169,86), y el O₃ coincidía
  *exactamente* con una hora de desfase. El cotejo estación a estación lo
  confirmó en seis cabinas y cinco métricas sin excepción: **la EEA etiqueta
  los mismos valores 1 h más tarde que `euskadi.py`**. No era la zona
  horaria: el metadato declara UTC para todas. `/official-sources` enseña
  `eea` como proveedor cuando es quien cubriría la zona.
- **Endpoint `/lag-scan[/<geo3>]`: los sensores arbitran la hora.** Correla
  la serie horaria de la zona con cada fuente oficial desplazada de −3 a
  +3 h, sobre niveles y sobre diferencias hora a hora (estas afilan el
  máximo seis veces en la prueba sintética). La incertidumbre se mide con
  **remuestreo por días**: una métrica solo vota si su mejor desfase gana en
  al menos el 80 % de 200 remuestreos, y hacen falta dos de acuerdo para
  dictaminar (`hora_buena` o `desfasada`, con el valor exacto del ajuste);
  con una sola es `indicio`. La primera versión decidía con un umbral de
  margen fijo y en producción dio `hora_buena` a partir de un voto de margen
  0,07, dentro del error típico (~0,055 con n = 330). `?mac=` barre un solo
  sensor. Solo lectura: no pasa por `zone_statistics`, que escribe en el
  histórico ESOD. Por defecto 14 días (`?hours=`).
- **`EEA_HOUR_OFFSET=-1` para la red vasca.** La EEA publica los mismos
  valores que Open Data Euskadi una hora más tarde (cotejo: 23
  comparaciones idénticas al dato, sin excepción). El CSV vasco etiqueta de
  01:00 a 24:00, así que su etiqueta es el final de la hora y el sellado
  −1 de `euskadi.py` es correcto; la EEA toma ese final como `Start`. Los
  sensores no lo deciden con 14 días (márgenes dentro del ruido), pero no
  hace falta: el formato lo resuelve, y como la EEA es el respaldo de
  Euskadi, alinearlas evita que la referencia salte una hora en silencio el
  día que tome el relevo.
- **El código de país se saca del código EoI, no del nombre.** El metadato
  trae una columna `Country` con el NOMBRE (`Spain`, `Andorra`), no el ISO, y
  la API de descargas exige códigos: recortar el nombre a dos letras daba
  `SP` y `AN`, ambos inválidos, y el fallo habría sido **silencioso** —
  descarga vacía y caída a CAMS sin un solo error en el log. El código EoI
  lleva el ISO delante por convenio (`ES0001A`, `AD0942A`), y el Sampling
  Point Id también (`SPO-ES0001A-0001`). Lo encontró `sonda-eea.sh` al
  mirar la primera fila real del fichero.
- **Se descartan los puntos dados de baja.** La tabla tiene una fila por punto
  **y año**; sin filtrar, el índice incluía sampling points retirados hace
  años, que podían desplazar a estaciones vivas al recortar a
  `EEA_MAX_STATIONS`. Ahora gana la fila del año más alto de cada punto y se
  conservan solo los dos últimos años.
- **Una respuesta HTML se detecta y se dice.** Sin User-Agent el AQViewer no
  responde 403: responde **200 con una página HTML**, que es peor, porque se
  intentaría parsear como CSV. Ahora se reconoce y el error lo explica.
- `sonda-eea.sh`: comprueba de solo lectura si el metadato de la EEA se puede
  descargar y si trae las columnas que el módulo necesita, con y sin
  User-Agent. Sirve para resolver en dos minutos un cambio de URL sin tocar
  código.

### Repositorio
- **`scripts/pre-publish-check.sh` comprueba que cada `import` tiene su
  fichero.** Dos veces se publicó un `app.py` que importaba un módulo nuevo
  sin subir el módulo (`acustica` en la 1.3.0, `eea` en la 1.5.0): el
  servidor funcionaba, porque allí los ficheros se copiaron a mano, y el
  repo no arrancaba. Ahora todo import que no es de la biblioteca estándar
  ni de `requirements.txt` tiene que ser un fichero de `ai-bridge/`, o el
  audit falla. Además compila **todos** los `.py` (la lista fija de cuatro
  dejaba fuera `eea.py`, `acustica.py` y `narrador.py`) y revisa también la
  cabecera SPDX de `tests/`.
- `docker-compose.yml`: `ALERT_PERSIST_H=2` (seguía a 1, que desactiva la
  persistencia de avisos) y `EEA_HOUR_OFFSET=-1`.
- `tests/test cambios.py` y `tests/esperimento estimadores.py` pasan a
  `tests/test_cambios.py` y `tests/experimento_estimadores.py`: llevaban
  espacios en el nombre, y el segundo una errata que rompía su enlace en
  `docs/VALIDACION.md`. Se borra un `validacion.md` suelto en la raíz, copia
  de la 1.4.0 subida fuera de `docs/`.
- README (inglés y castellano), `docs/ARQUITECTURA.md` y
  `docs/REFERENCIAS_OFICIALES.md` describen la cadena con la EEA y los
  endpoints que faltaban: `/eea-debug`, `/lag-scan`, `/acustica` y
  `/narrativa`.

## [1.4.0] — 2026-11-11

### Corregido
- **El factor de corrección de PM era un cociente de dos medias.**
  `reference_mean / sensor_mean` usaba las ~46 parejas horarias de la ventana
  para calcular dos números y dividirlos; con niveles de ~5 µg/m³ el factor
  diario invertía el signo en cuatro días (+23,5 % → −17,5 % en `ezt`) y la
  banda del detector de deriva salía 42 veces más ancha que el propio factor,
  porque medía el ruido del estimador. Ahora el factor es la **mediana de los
  cocientes horarios** referencia/sensor, con IC 95 % por estadísticos de
  orden: medido por simulación, empata con el cociente de medias con ruido
  limpio y tiene 2,3–2,7 veces menos ruido —y ningún sesgo— cuando hay
  episodios locales, que es cuando el cociente además se sesgaba a corregir de
  menos. Detalle y cifras en
  [`docs/VALIDACION.md`](docs/VALIDACION.md#9-el-factor-de-corrección-era-un-cociente-de-dos-medias).
  El estimador nuevo se guarda en su propio campo (`pm_factor_med_<m>`, con IC
  en `pm_fci_lo/hi_<m>`): cambiarlo dentro de `pm_factor_<m>` habría mezclado
  dos definiciones en una serie, igual que antes se mezclaban dos bases. El
  detector de deriva juzga la serie nueva cuando acumula `DRIFT_MIN_DAYS`
  días y hasta entonces sigue con la antigua, anunciándolo en `estimador`.
  Un día con IC más ancho que `PM_FACTOR_CI_MAX` se publica como `incierto`.

### Añadido
- **`en_el_limite` en los veredictos acústicos.** Un nodo real pasó de
  `no_saludable` (Lden 53,6) a `saludable` (52,5) en cuatro días con un cambio
  de 1,1 dB: a esa distancia del umbral, los dos veredictos eran igual de
  indefendibles. A menos de `ACU_LIMITE_DB` (2 dB por defecto; la tolerancia
  de un sonómetro de clase 2 ya es ±1,5 dB y estos nodos no llegan) del
  objetivo del RD 1367/2007 o de la recomendación OMS, el estado es
  `en_el_limite` y la nota dice que decidirlo exige una medición ISO 1996-2.
  Un exceso claro en un periodo sigue dominando sobre otro en la franja.
- **Emergencia Lden−L90 por nodo** en el diagnóstico acústico. Un error de
  ganancia desplaza Lden y L90 por igual y se **cancela en la resta**, así que
  es la única magnitud comparable entre nodos sin calibrador. En el despliegue
  real los Lden abarcaban 23,3 dB entre nodos y las emergencias solo 6,6 dB:
  buena parte de aquel recorrido era calibración, no calle. No se publica
  cuando el L90 es de firmware (`l90_no_utilizable`), porque entonces la resta
  es tan falsa como él.

## [1.3.0] — 2026-10-15

### Añadido
- **`acustica.py`: indicadores acústicos de largo plazo.** Lee los Ld/Le/Ln/Lden
  y el L90 que ya publican los nodos —no los recalcula— y los contrasta con el
  RD 1367/2007 (objetivos por periodo y tipo de área) y con la guía de la OMS
  2018 (Lden y Lnight). Autodetecta el nombre de los campos en InfluxDB en vez
  de darlo por supuesto. Endpoint `/acustica[/<geo3>]`.
  El L90 sirve para separar dos cosas que el Lden no distingue: si los nodos
  concuerdan en el ruido de FONDO y discrepan en Lden, están bien calibrados y
  miden calles distintas; si discrepan ya en el fondo, es calibración o
  emplazamiento. Los veredictos se publican como ORIENTATIVOS: el RD se refiere
  a valores anuales y una evaluación formal exige el procedimiento de la
  ISO 1996-2 con equipo calibrado.
- **`narrador.py`: redacción en castellano vía API remota** (cualquier endpoint
  compatible con OpenAI). El modelo no calcula: recibe las cifras hechas y solo
  las redacta. Después se extrae **cada número** del texto y se comprueba que
  esté en los datos de entrada; si aparece una cifra inventada, el texto se
  descarta y el sistema sigue con el motor de reglas. Apagado por defecto
  (`NARRA_ENABLE=0`): sin activarlo no se llama a ninguna API.
  Endpoint `/narrativa/<geo3>`.
- Endpoints `/ref-history[/<geo3>]`, que se quedó sin portar en la 1.2.0.

### Corregido
- **El cotejo entre sensores medía el ruido en porcentaje.** `bias_pct` es
  `100·(sensor−consenso)/consenso`, y eso no significa nada en una escala
  logarítmica con cero arbitrario. Con los umbrales de concentración
  (150 % dudoso, 300 % divergente) y un consenso de 40 dB, salir `divergente`
  exigía una diferencia de 120 dB: leer 160 dB, por encima del rango físico.
  **Ningún nodo de ruido podía marcarse como divergente.** Y la rho de Spearman
  es ciega a un desplazamiento constante: el mismo patrón diario desplazado
  42 dB da rho = 1,000 exacto, que es justo el fallo típico de un micrófono.
  Ahora `LOG_METRICS` desvía esas métricas a umbrales acústicos: ≤3 dB
  coherente (3 dB es un doblaje de energía; 1,5 dB la tolerancia de un
  sonómetro de clase 2), >6 dB divergente, y el sesgo se reporta en dB.
  En el despliegue real, cuatro nodos que salían `coherente` con 13–27 dB de
  discrepancia pasaron a `divergente`.
- **`ai-bridge/app.py` tenía 1165 líneas duplicadas verbatim.** Un bloque
  contiguo de 32 funciones —`clean_series`, `detect_alerts`,
  `cross_sensor_validation`, `pm_corrections`, `detect_episodes`…— aparecía dos
  veces, desde el commit `b184175`. Las dos copias eran idénticas, así que no
  había fallo de comportamiento (en Python gana la última definición), pero era
  un tercio del fichero y una trampa: quien editara la primera copia no vería
  ningún efecto. Verificado antes de limpiar que las dos regiones eran iguales
  línea a línea, y después que las 97 funciones efectivas, las 27 rutas y las
  79 constantes son byte a byte las de antes.
- `.gitignore` vuelve a excluir `*.code-workspace` y `parche-*.sh`: las reglas
  se perdieron en un merge y por eso se colaron al repo un script de parche con
  payload embebido y el workspace del editor.

## [1.2.0] — 2026-09-24

### Añadido
- **Detector de deriva del factor de corrección** (regla α-de-W, de Allka 2025,
  cap. 4): hay deriva cuando al menos `DRIFT_ALPHA` de los `DRIFT_W` días
  recientes salen de la banda del historial anterior. Se agrega por día, no por
  ciclo, y la banda lleva suelo relativo para que un factor muy estable no dé
  falsos positivos. Endpoint `/drift[/<geo3>]` y bloque `factor_drift`.
- **Repositorio de referencia oficial** (`ref_history`): guarda la serie horaria
  de cabina que antes se descartaba. Es el requisito previo de TPB-D, que
  necesita M ≥ 24 días completos porque β = 24/M debe ser ≤ 1. Endpoint
  `/ref-history[/<geo3>]` con los días acumulados y la β de Gavish-Donoho.

### Corregido
- **La persistencia y la histéresis de avisos eran código muerto.**
  `detect_alerts()` se llamaba sin `series_recent` ni `prev_alerts`, así que la
  comprobación de persistencia nunca entraba y la histéresis partía siempre de
  vacío; `prev_alerts` además no tenía fuente en ninguna parte del proyecto.
  Ahora hay un almacén `_last_alerts` por zona/sensor y `ALERT_PERSIST_H` pasa
  a 2. Un pico de una sola hora ya no dispara aviso.
- **`pm_factor_history` mezclaba dos referencias.** Se escribe dos veces por
  ciclo, una con el factor derivado de CAMS y otra con el de la cabina, y sin
  tag que las distinguiera la mediana diaria combinaba ×0,664 con ×1,233 y
  reportaba ×0,732. El measurement gana el tag `basis` y el detector juzga una
  sola base: la oficial si existe, CAMS como respaldo advirtiéndolo, nunca la
  mezcla.
- Un cambio grande dentro de la banda ya no se etiqueta «estable»: pasa a
  `sin_concluir`, con la banda a la vista.
- `ref_history_state()` recorría dos veces el generador de puntos que devuelve
  `ResultSet.items()` de influxdb-python, y el segundo cómputo salía a 0
  («1 día, 0 horas»).

## [1.1.0] — 2026-09-24

### Añadido
- **ESOD-WH: repositorio histórico junto a la ventana deslizante.** Adaptado de
  Allka, X. (UPC, 2025), *Enhancing Data Quality in IoT Monitoring Sensor
  Networks*, cap. 6. Un punto que el MAD de la ventana marcaría como atípico se
  conserva si cabe en la distribución histórica de su hora del día (`fH`) o si
  forma parte de una excursión sostenida (`run`). Solo se rescatan excursiones
  por arriba. Una racha de `ESOD_STUCK_H` horas con valores idénticos se sigue
  descartando: es un sensor atascado, no un episodio.
- Measurement `esod_history` en la BD de análisis (tags `geo3`/`mac`/`metric`/
  `hod`), alimentado con lo que pasa el rango físico, antes del MAD.
- Endpoint `/esod-debug/<geo3>`: antes/después del filtrado en la misma llamada
  y estado del repositorio histórico.
- `cleaning[<métrica>]` publica `rescued_history`, `rescued_run` y `rescue_note`.

### Corregido
- **El limpiador borraba los episodios antes de detectarlos.** `clean_series()`
  filtraba con MAD sobre la ventana de 168 h y nada más. Con la mediana real de
  la zona de referencia (5,4 µg/m³) el techo quedaba en ~13,5 µg/m³, por debajo
  del umbral de episodio de PM2.5 (25) y muy por debajo del crítico (75). Como
  `detect_episodes()` trabaja sobre `series_clean` y `detect_alerts()` sobre
  `last_value`, **ningún episodio de PM podía dispararse en una zona tranquila**.
  Mismo caso en PM10: techo ~24, umbral 50. Detalle y cifras en
  [`docs/VALIDACION.md`](docs/VALIDACION.md#7-el-limpiador-borraba-los-episodios-antes-de-detectarlos).

## [1.0.0] — 2026-09-19

Primera publicación. Motor de análisis extraído del despliegue de Barakaldo
Makers, con las correcciones de validación documentadas en
[`docs/VALIDACION.md`](docs/VALIDACION.md).

### Añadido
- Cadena de referencia oficial automática: red local → OpenAQ → CAMS, con la
  posición real de los sensores en vez del centro de la celda geohash.
- `openaq.py`: estaciones oficiales de referencia en ~100 países, con filtro de
  monitores regulatorios y conversión de unidades a la T y P reales.
- `euskadi.py` reescrito: descubre la red desde el portal de datos abiertos y
  selecciona estaciones por cercanía **y cobertura de métricas**.
- Bloques `aggregation` y `discarded_metrics` en el análisis: ninguna métrica
  desaparece sin motivo.
- Endpoints `/official-sources`, `/openaq-debug`, `/euskadi-debug`.
- `scripts/check.sh`: verificación de solo lectura.

### Corregido
- **Agregación de zona.** Era un único `mean()` sobre todos los puntos, lo que
  ponderaba por frecuencia de publicación y dejaba que los nodos sin sensor de
  PM (que publican 0) hundieran la zona: PM2.5 pasó de 0,33 a 5,36 µg/m³.
  Ahora media por sensor y mediana entre sensores, excluyendo a quien lee 0 en
  toda la ventana.
- **Elección de referencia.** Se tomaba la de mayor correlación aunque su
  veredicto fuera peor; ahora manda la calidad del veredicto.
- **Factores de corrección de PM.** Se derivaban de CAMS aunque hubiera cabina
  oficial, con el resultado de reducir lecturas que ya subestimaban.
  Jerarquía nueva: cabina > Malm (humedad) > nada.
- **Sellado horario** de los CSV horarios: la etiqueta «H» cubre `[H-1, H)`.
- **Episodios** de humedad y temperatura, que no son episodios de contaminación.
- La tabla web marcaba los valores fuera de rango con el rojo de «crítico», que
  se lee como contaminación alta cuando significa sensor averiado.