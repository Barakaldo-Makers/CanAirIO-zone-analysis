# Por qué hace falta validar: ocho fallos que solo aparecen al contrastar

**CanAirIO-zone-analysis** · caso real, septiembre de 2026

> Este documento es el argumento del proyecto. Todos los fallos que describe
> estuvieron activos durante semanas en una red real sin que nada los
> señalara, y solo salieron a la luz al comparar contra cabinas oficiales.
> Las cifras son medidas, no estimaciones.

Lo que empezó como «no veo el NH3 en la web» destapó ocho fallos de fondo, cuatro
de ellos silenciosos desde hacía semanas. El séptimo no lo encontró una queja
sino una lectura: una tesis doctoral sobre calidad de datos en redes IoT
describía exactamente el fallo que teníamos. Este documento recoge qué pasaba, cómo
se detectó y qué se cambió, por orden de descubrimiento.

---

## Resumen

| | antes | después |
|---|---|---|
| Zonas validadas contra estaciones reales | 1 de 5 | **5 de 6** |
| PM2.5 de la zona `ezt` | 0,33 µg/m³ | **5,36 µg/m³** |
| PM2.5 vs cabina oficial | rho 0,39 · sesgo −95,4 % | **rho 0,64 · sesgo −19,0 %** |
| PM10 vs cabina oficial | rho 0,13 · sesgo −97,0 % | **rho 0,58 · sesgo −51,8 %** |
| Etiqueta de PM2.5 | `dudoso` (vs CAMS) | **`fiable`** (vs cabina) |
| Factor de corrección PM2.5 | x0,664 (empeoraba) | **x1,233** |
| Episodios detectados | 2, de humedad | **0** |
| Métricas que desaparecían sin avisar | sí | no |
| Episodios de PM detectables en una zona tranquila | **ninguno** | todos |
| Persistencia e histéresis de avisos | código muerto | activas |
| Historial de factores | mezclaba CAMS y cabina | separado por base |

Las cifras de arriba son medidas reales de la zona `ezt`, no estimaciones.

---

## 1. Referencia oficial automática (red vasca + OpenAQ)

**Antes:** tres estaciones escritas a mano en el compose
(`EUSKADI_STATIONS=BARAKALDO,UNIDAD_MOVIL_10,UNIDAD_MOVIL_2`) y una lista de
zonas con referencia (`ZONE_HAS_OFFICIAL=ezt`). Las otras cuatro zonas activas
—Berlín, Calgary, Cali, Bogotá— se validaban **solo contra CAMS, que es un
modelo**, no estaciones.

**Ahora:** cadena de referencia automática.

```
zone_sensor_center(geo3[, mac])      posición REAL de los sensores
        ▼
fetch_official_any()
        ├─ 1. euskadi.py   ¿cabina vasca a menos de 25 km?   → la usa
        ├─ 2. openaq.py    ¿cabina oficial a menos de 25 km? → la usa
        └─ 3. (ninguna)    → CAMS, como antes
```

### Por qué el centroide y no el centro del geohash

Una celda geohash de 3 caracteres mide ~156 km de lado. Su centro geométrico
puede quedar a 100 km de los sensores, así que buscar cabinas «en 25 km
alrededor del centro de la celda» daba resultados sin sentido.
`zone_sensor_center()` promedia las posiciones del geohash fino de 7 caracteres
de los sensores que están emitiendo.

**Y con `mac`, la posición es la de ESE sensor.** El análisis por sensor usaba
el centroide de la zona: en Bilbao/Barakaldo ese punto cae entre ambas
localidades, así que un sensor de Barakaldo se comparaba contra una media que
incluía Mazarredo (Guggenheim), a 7 km. Ahora cada sensor busca sus cabinas.

### Por qué `url.txt` y no construir el nombre de fichero

El slug **no se deduce del nombre** de forma consistente:

| Estación | Fichero |
|---|---|
| `AÑORGA` | `ANORGA.csv` |
| `ALGORTA (BBIZI2)` | `ALGORTA_BBIZI2.csv` |
| `ZIERBENA (Puerto)` | `ZIERBENA_Puerto.csv` |
| `BANDERAS (meteo)` | `BANDERAS_meteo.csv` |
| `ZUBIETA METEO` | `ZUBIETA_METEO.csv` |
| `LASARTE-ORIA` | `LASARTE-ORIA.csv` |

Mayúsculas y minúsculas cambian según el caso. `url.txt` es la fuente de verdad
(61 estaciones con CSV publicado, de 62 en `estaciones.csv`).

### Selección por cobertura, no solo por distancia

Por pura distancia, Barakaldo elegía BARAKALDO, ERANDIO, SESTAO y MUNOA — y
**dejaba fuera las unidades móviles de Zorroza y Elorrieta, las únicas que
miden NH3 y O3**. Habríamos perdido esa validación justo después de añadirla.

La solución: recorrer las candidatas por distancia y seguir descargando
mientras falten métricas de `EUSKADI_TARGET_METRICS`, con tope
`EUSKADI_MAX_FETCH`. Medido: 6 CSV y las 7 métricas cubiertas.

### OpenAQ: dos decisiones que importan

- **`monitor=true`** — solo monitores de referencia regulatorios. Sin ese filtro
  entrarían sensores de bajo coste de la propia red OpenAQ: validaríamos un
  sensor barato contra otro sensor barato.
- **Conversión de unidades con T y P reales.** OpenAQ devuelve cada parámetro en
  la unidad del proveedor (µg/m³, ppm o ppb según el país). Verificado contra
  los valores de referencia a 25 °C: NO2 20 ppb → 37,61 µg/m³; O3 50 ppb →
  98,09; CO 1 ppm → 1,145 mg/m³. Si la unidad no se reconoce, el punto se
  descarta en vez de inventarlo.

### Sellado horario del CSV vasco

La etiqueta «H» del CSV es el promedio del intervalo `[H-1, H)`. El código
usaba `h0 = hh` (todo desplazado **+1 h**) y `24 → 0` del mismo día
(**−23 h**). Ahora `EUSKADI_HOUR_OFFSET`, por defecto `-1`. También se cambió
`time.mktime` por `calendar.timegm`, que no depende de la zona horaria del
servidor. Verificado: el rho de PM2.5 subió, así que el ajuste era correcto.

---

## 2. Los nodos sin sensor de PM hundían la zona

**El hallazgo más grave.** Medido en `ezt` sobre 48 h:

| sensor | media PM2.5 | puntos |
|---|---|---|
| EZTTTGOTD0BBBA | **0** | 5.724 |
| EZTTTGOTD0CC4E | **0** | 5.724 |
| EZTTTGOTDFF196 | **0** | 5.724 |
| EZTXIAOS355532 | **0** | 5.723 |
| EZTESP32C3071A6 | **0** | 2.862 |
| EZTXIAOS361222 | **0** | 2.862 |
| EZTTTGOT7ECCA2 | 5,81 | 804 |
| EZTTTGOT7D5CFE | 4,45 | 790 |
| EZTTTGOT770076 | 4,08 | 492 |

Seis nodos dan **exactamente 0** y acumulan 28.619 de 30.697 puntos (93 %).
La consulta agregaba con un solo `mean()` sobre todos los puntos:

```
(5,81×804 + 4,45×790 + 4,08×492) / 30.697 = 0,332 µg/m³
```

Exactamente el valor que devolvía InfluxDB.

**No eran sensores averiados leyendo bajo: son nodos que no llevan sensor de
PM** — el módulo de ruido C3 y los nodos XIAO de gases. El firmware de CanAirIO
publica 0 en las métricas cuyo sensor no está conectado, en vez de omitir el
campo. Y explica por qué los números empeoraron con el tiempo: cuantos más
nodos de gases y ruido se añadían, más se diluía el PM.

**Importante:** la mediana sola no lo arregla. Con 6 ceros de 9 valores, la
mediana también es 0. Hay que **excluir**, no promediar de otra forma.

El arreglo, en tres partes:

1. La consulta agrupa por `mac`: media horaria de **cada** sensor primero. Antes
   ponderaba por frecuencia de publicación — un nodo que publica cada 30 s pesaba
   diez veces más que uno de cada 5 min.
2. Si un sensor da 0 exacto en **todas** sus lecturas de una métrica, no lleva
   ese sensor: se excluye (`ZERO_MEANS_ABSENT`).
3. Entre sensores, **mediana** (`ZONE_AGG`), para que un sensor descalibrado pero
   con lecturas reales no arrastre la zona.

Resultado: 0,332 → **5,36 µg/m³**. La temperatura sigue agregándose con los 9,
porque esa sí la miden todos.

El análisis expone ahora un bloque `aggregation` con quién se usó y a quién se
excluyó por métrica, para que esto no vuelva a pasar en silencio.

### El mismo fallo en la tabla de la web

`collect_sensors()` usaba `last()` con comprobación de rango, y el rango de
`pm25`, `pm10`, `no2`, `o3`, `nh3`, `co` y `db` **empieza en 0**, así que un 0
pasaba como medida buena: nueve filas con PM2.5 = 0 y CO = 0. Ahora la consulta
trae también la media de la ventana y, si es 0 exacto, la celda queda vacía.

---

## 3. Las métricas desaparecían sin decir por qué

`zone_statistics` hacía `if len(vc) < 6: continue` **sin dejar registro**. Caso
real: el nodo de gases lee NH3 entre 1.419 y 1.651 µg/m³ (mediana **1.521**),
el filtro de rango (0-400) descartaba los 48 puntos y el NH3 se esfumaba del
análisis sin que nada lo explicara.

**El rango no se ha tocado.** 1.521 µg/m³ no es un valor ambiental posible —la
cabina oficial mide ~2,4. El filtro hace bien su trabajo; el sensor está
descalibrado. Ampliarlo solo metería basura en el análisis.

Lo que se añadió es visibilidad: `discarded_metrics` con el motivo y las cifras.

```json
"nh3": { "reason": "fuera_de_rango_fisico", "raw_points": 48, "kept": 0,
         "dropped_range": 48, "raw_median": 1520.93, "valid_range": [0, 400],
         "note": "el sensor lee ~1520.93 µg/m³, por encima del rango físico…" }
```

Motivos: `fuera_de_rango_fisico`, `pocos_datos_tras_limpieza`, `sin_datos`.

---

## 4. La referencia se elegía por rho, no por veredicto

`merge_confidence` tomaba la referencia con mayor rho. Con PM2.5, la cabina
oficial decía `fiable` (rho 0,64, sesgo −19 %) pero ganaba CAMS con `dudoso`
por tener rho 0,70 y un sesgo mucho peor. Se publicaba el veredicto **peor**
teniendo el mejor a mano.

Ahora compara la **calidad del veredicto** (`fiable > dudoso > no_fiable`) y
solo desempata por rho. En empate gana la oficial: es aire real del sitio.

### Y el umbral de sesgo era demasiado laxo

`CONF_BIAS_FAIR` pasa de 100 a **50**. Con 100, el O3 con −85 % de sesgo salía
`fiable` solo porque correlacionaba. Un sensor que lee el 15 % del valor real no
es fiable por bien que siga la forma de la curva. `dudoso` **no silencia las
alertas** (eso solo lo hace `no_fiable`).

---

## 5. Los factores de corrección iban al revés

`pm_corrections` derivaba el factor de CAMS aunque hubiera cabina oficial.
Medido: PM2.5 factor **x0,664**, o sea **reduciendo** un sensor que ya
subestima un 19 %: 5,47 → 3,63 µg/m³, alejándolo de los 6,6 de la cabina.
Contra la cabina sale **x1,235** → 6,76. En PM10, x1,04 cuando el −51,8 % pide
~x2,07.

Ahora el factor se recalcula con la referencia oficial cuando existe, y `basis`
dice cuál se usó.

### Jerarquía de corrección: una sola cifra

Quedaban **dos correcciones contradictorias** publicadas a la vez:

```
pm25: factor x1.233 -> 6.74     Malm(HR) -> 3.47
pm10: factor x2.073 -> 14.57    Malm(HR) -> 4.46
```

Una multiplica por 1,23 y la otra divide por 1,575 (con HR 70,56 % y k=0,24:
1 + 0,24 × 70,56/29,44 = 1,575; 5,47/1,575 = 3,47 exacto). La web mostraba las
dos sin decir cuál creer.

La causa es conceptual: **la fórmula EPA/Malm asume que el óptico sobreestima
con humedad alta** (las partículas absorben agua). Contra la cabina, estos
sensores **subestiman**. La hipótesis de la fórmula ya está desmentida por los
datos de este emplazamiento.

Jerarquía implementada:

| Prioridad | Corrección | Cuándo |
|---|---|---|
| 1 | factor contra cabina oficial | siempre que haya cabina |
| 2 | fórmula EPA/Malm por humedad | solo si **no** hay cabina (p. ej. Cali) |
| 3 | factor contra CAMS | **nunca se aplica**, queda informativo |

El análisis publica `applied`, `applied_value`, `applied_source` y
`applied_note`: una sola cifra, sin ambigüedad. Malm se conserva como dato y,
cuando el signo no cuadra, se marca con `malm_consistent: false` — que eso pase
es información útil: dice que la humedad no explica el sesgo de estos equipos.

---

## 6. Episodios de humedad

`detect_episodes` recorría toda métrica con umbral, y `hum` tiene umbral 80 %.
En Bilbao eso es un día normal: salían «2 episodios sostenidos» de humedad
(82 % de media durante 9 h) que no dicen nada de la calidad del aire. Ahora
solo contaminantes y ruido, vía `EPISODE_METRICS`.


## 7. El limpiador borraba los episodios antes de detectarlos

Este no lo destapó un síntoma, sino la lectura de una tesis: Allka, X. (UPC,
2025), *Enhancing Data Quality in IoT Monitoring Sensor Networks*, capítulo 6.
Su figura 6.1 describe un fallo concreto de los detectores de atípicos que
trabajan solo con una ventana deslizante (que la tesis llama **ESOD-W**): marcan
un punto como atípico **porque es extremo en esa ventana**, cuando es
perfectamente normal **en la distribución histórica**.

Es exactamente lo que hacía `clean_series()`: MAD sobre las 168 h, `MAD_FACTOR=5`,
y nada más. Con la mediana real de la zona `ezt` eso pone el techo aquí:

| | valor |
|---|---|
| Mediana de PM2.5 en la ventana | 5,4 µg/m³ |
| Techo que impone el MAD | **~13,5 µg/m³** |
| Umbral de episodio de PM2.5 (`THRESHOLDS`) | 25 |
| Umbral crítico de PM2.5 | 75 |

Y el orden de las operaciones remata el problema: `detect_episodes()` recibe
`series_clean`, y `detect_alerts()` usa `last_value`, que también sale de la
serie ya limpia. Es decir, **toda hora que superara el umbral se borraba antes
de que el detector pudiera verla**. Medido sobre una ventana sintética con la
mediana real de la zona:

```
episodio  6 h a 25 ug/m3 -> techo MAD 13.5 -> BORRADO por clean_series
episodio  6 h a 50 ug/m3 -> techo MAD 13.5 -> BORRADO por clean_series
episodio  6 h a 75 ug/m3 -> techo MAD 13.5 -> BORRADO por clean_series
pm10, zona mediana 11: episodio a 150 -> techo 24.4 -> BORRADO
```

Ni los episodios de la web ni los avisos de Telegram podían dispararse por PM en
una zona tranquila. No es que no hubiera episodios: es que no había forma de
verlos. Y el fallo es invisible desde dentro, porque cada pieza por separado
funciona bien.

### Lo que se cambió: ESOD-WH

La tesis propone añadir un **segundo repositorio** con el histórico y descartar
el punto solo si es atípico en **ambos** (mide 10–30 % de mejora en precisión por
ese añadido). Aquí se implementa con dos rescates:

- **`fH`** — el valor cabe en la distribución histórica de su hora del día
  (≤ p95 × `ESOD_HIST_K`, exigiendo al menos `ESOD_HIST_MIN_N` muestras de esa
  hora antes de fiarse de ella).
- **`run`** — el valor forma parte de una excursión sostenida de al menos
  `ESOD_RUN_H` horas seguidas. Un fallo puntual de lectura no dura horas.

Solo se rescatan excursiones **por arriba**: un valor anormalmente bajo en un
sensor de contaminación es avería (óptica sucia, sensor ausente), no un episodio.

El histórico vive en el measurement `esod_history` de la BD de análisis, con tags
`geo3`/`mac`/`metric`/`hod` (hora del día). Se alimenta con lo que pasa el rango
físico, **antes** del MAD: si se alimentara de la serie limpia sería circular y
nunca aprendería que un episodio es posible. Se graba con el timestamp de la
hora, así que reescribir las últimas horas en cada ciclo es idempotente.

**Guard anti-avería.** Una racha de `ESOD_STUCK_H` horas o más con **todos** los
valores idénticos es un sensor atascado y no se rescata. La primera versión
rechazaba cualquier racha de valor constante, y el test lo tumbó: CanAirIO
publica con poca resolución y un episodio corto puede dar cifras repetidas de
forma legítima. Seis horas clavadas en la misma cifra, no.

Comportamiento verificado sobre el `clean_series` real:

| caso | antes | ahora |
|---|---|---|
| Episodio 6 h ~45 µg/m³ | 6 h borradas | **conservadas** (`run`) |
| Episodio 12 h ~75 µg/m³ (crítico) | 12 h borradas | **conservadas** |
| Episodio 2 h ~30 µg/m³ (duración mínima) | 2 h borradas | **conservadas** |
| Episodio 3 h a 45,0 exactos (cuantizado) | 3 h borradas | **conservadas** |
| Pico suelto de 1 h a 60 / 120 / 300 | filtrado | filtrado |
| Pico de 1 h a 60 con histórico p95 = 80 | filtrado | **conservado** (`fH`) |
| Pico de 1 h a 300 con histórico p95 = 80 | filtrado | filtrado |
| Sensor atascado 8 h y 24 h a 40,0 exactos | filtrado | filtrado |
| Ventana normal sin episodio | sin cambios | sin cambios |

El filtro no se ha aflojado: lo que era basura sigue cayendo.

**Limitación honesta:** el repositorio histórico empieza vacío y necesita unas
dos semanas de datos antes de que `fH` aporte algo. Hasta entonces trabaja solo
el rescate por racha, que es el que corrige el fallo desde el primer ciclo. La
fecha en que `fH` entra en juego se ve en `history_hours_ready` de
`/esod-debug/<geo3>`.

---


## 8. Avisos sin persistencia ni histéresis, y un historial que mezclaba referencias

Dos fallos del mismo tipo que el de `statistics` contra `metrics`: el código
existe, parece correcto y no hace lo que dice.

### 8a. `detect_alerts` se llamaba con la mitad de los argumentos

```python
result["alerts"] = detect_alerts(stats_by_metric, confidence)
```

La función acepta además `prev_alerts` y `series_recent`, y son justo los que
activan las dos mejoras documentadas como P1.3:

- **Persistencia**: la comprobación es `if series_recent and m in series_recent
  and PERSIST_H > 1`. Con `series_recent=None` nunca entraba. Y `ALERT_PERSIST_H`
  venía a `1`, que la desactiva por sí solo, así que había dos capas de nada.
- **Histéresis**: `prev_set` se construye de `prev_alerts or []`, luego salía
  vacío y `was_active` era siempre `None`. Peor: **`prev_alerts` no tenía fuente
  en ninguna parte del proyecto**. No era que se olvidara pasarlo; es que nadie
  guardaba las alertas del ciclo anterior.

Resultado: un pico de una sola hora disparaba aviso, y un valor oscilando en el
umbral lo encendía y apagaba en ciclos alternos.

Arreglado: hay un almacén `_last_alerts` por zona y sensor, se pasan los dos
argumentos y `ALERT_PERSIST_H` pasa a 2.

| | antes | ahora |
|---|---|---|
| Pico de **1 hora** a 30 µg/m³ | `warning` | **ninguna** |
| 2 horas seguidas a 30 | `warning` | `warning` |
| Aviso activo, el valor baja a 24 | ninguna (parpadeo) | **`warning`** |
| Aviso activo, el valor baja a 22,4 | ninguna | ninguna |

El límite de histéresis es 25 × 0,9 = 22,5, tal como decía el docstring.

> Si despliegas esto, comprueba que `ALERT_PERSIST_H` no esté fijado a `1` en tu
> `.env` o tu `docker-compose.yml`: el entorno pisa el valor por defecto del
> código, y con `1` la persistencia sigue apagada. Pasó en el despliegue original.

### 8b. `pm_factor_history` mezclaba dos referencias distintas

`_save_pm_factor_history()` se llama **dos veces por ciclo**: una con el factor
derivado de CAMS y otra con el derivado de la cabina oficial. Las dos escribían
con los mismos tags (`{"geo3": geo3}`) y sin timestamp explícito, así que
quedaban como dos puntos distintos y ambos se conservaban.

El detector de deriva hacía la mediana diaria **sobre la mezcla**. Para PM2.5 de
la zona de referencia eso es la mediana de una distribución con dos modas:

| | factor |
|---|---|
| Derivado de CAMS | ×0,664 |
| Derivado de la cabina oficial | ×1,233 |
| **Lo que reportaba el detector** | **×0,732** |

Ni el valor ni su variabilidad significan nada. Y como la mezcla es muy
dispersa, la banda salía tan ancha que se tragaba cualquier cambio: el informe
daba «−17,2 %» y «estable» en la misma línea.

Arreglado: el measurement gana el tag `basis` y el detector juzga **una sola
base** — la oficial si existe, CAMS como respaldo advirtiendo de que entonces
mide deriva frente a un modelo y no frente a una medida, y nunca la mezcla. Los
puntos anteriores al tag no se pueden atribuir, así que quedan fuera del
veredicto y el detector lo dice con esas palabras en vez de dar una cifra.

Y un cambio grande que cae dentro de la banda ya no se llama «estable»: pasa a
`sin_concluir` con la banda a la vista y la explicación de que es ruido.

### El detector, y por qué α-de-W

Viene del capítulo 4 de la tesis, que declara deriva cuando **α** muestras de una
ventana **W** salen de banda, en vez de reaccionar a una sola. Su mecanismo de
recalibración exige re-coubicar el sensor junto a una cabina; aquí no hace falta,
porque la referencia llega por API y el factor se recalcula en cada ciclo. Lo que
faltaba era la señal: `pm_factor_history` se escribía y **no lo leía nadie**.

Se agrega por día, no por ciclo: el envejecimiento de un sensor pasa en semanas,
y con ciclos de 30 minutos una ventana de 6 muestras serían 3 horas. La banda se
calcula sobre el historial anterior a la ventana reciente, con suelo relativo del
10 %: si el factor lleva doce días clavado el MAD es 0, y sin suelo cualquier
variación sería «deriva».

`factor = referencia / sensor`. Si **sube**, el sensor lee cada vez más bajo
frente a la cabina: óptica sucia o sensor envejecido. Si **baja**, conviene mirar
si cambió la estación de referencia antes de culpar al sensor.

| historial simulado | veredicto |
|---|---|
| 8 días | `sin_historial_suficiente` (8/12) |
| 30 días estables | `estable`, 0/6 fuera |
| 30 días clavados en la misma cifra | `estable` (el suelo de banda hace su trabajo) |
| **1 día anómalo suelto** | **`estable`**, 1/6 fuera |
| ×1,233 → ×1,660 progresivo | `deriva`, 5/6, +34,2 % |
| Ruidoso, −17,5 %, banda [0,731, 1,767] | `sin_concluir`: es ruido |

El cuarto caso es lo que compra la regla: un día anómalo no es deriva.

### El retardo δ: no implementado, a propósito

El δ de dESOD-WH (capítulo 6) existe porque ESOD es un algoritmo de streaming en
el borde: decide una vez, de forma irrevocable, conforme llega cada muestra. Este
proyecto recalcula la ventana entera de 168 h en cada ciclo, así que un punto que
hoy está en el borde mañana está en mitad de ella y se juzga con contexto por los
dos lados. **El δ ya existe, y se llama recálculo.**

Donde sí faltaba contexto era en los avisos, que se deciden sobre `last_value`.
Eso es el apartado 8a.

### Historial de cabina: el requisito de TPB-D

TPB-D (capítulo 3) construye un subespacio con los perfiles **diarios** de
cabinas cercanas y proyecta sobre él el día del sensor. El §3.2.4 demuestra que
**no necesita instrumento co-ubicado**, lo que encaja con este proyecto (O3 MOX:
RMSE 15,24 → 13,1; R² 0,57 → 0,68).

Lo que sí necesita es historial. El umbral de κ de Gavish-Donoho usa β = D/M con
D = 24 h, y β debe ser ≤ 1: hacen falta **M ≥ 24 días completos**, y de 40 a 60
para ir cómodo. El proyecto pedía 168 h de cabina en cada ciclo y las tiraba.

Ahora se guardan en el measurement `ref_history` (tags `geo3`/`provider`/
`metric`), y `/ref-history` calcula los días completos y la β. Un día cuenta si
trae al menos 20 de sus 24 horas, porque TPB-D trabaja con vectores diarios de
dimensión 24.

**TPB-D no está implementado**, y es una decisión, no un olvido: hasta que haya
24 días completos no hay nada que valorar, y cuando los haya será solo para
**O3**. La tesis dice sin rodeos que PM2.5 y NO son demasiado irregulares para
este método, y PM2.5 es precisamente la métrica fiable de este despliegue.

---

## 9. El factor de corrección era un cociente de dos medias

**Qué pasaba.** El factor de PM se calculaba como
`reference_mean / sensor_mean`: se usaban las ~46 parejas horarias de la
ventana para calcular dos números y dividirlos. Un cociente de dos medias
pequeñas (PM2.5 de zona limpia ronda los 5 µg/m³) tiene una varianza relativa
enorme, y además la media es ilimitadamente sensible a las horas de episodio
local que la cabina no ve: cada pico del sensor infla `sensor_mean` y hunde el
factor **justo los días en que la corrección más importa**.

**Cómo se vio.** En el despliegue real el factor diario de `ezt` pasó de
+23,5 % (pm10) y +17,9 % (pm25) el 15 de octubre a **−17,5 % y −20,4 % el
19**, sin que cambiara nada físico: una deriva real no invierte el signo en
cuatro días. Y la banda del detector de deriva salía `[0.087, 3.707]` —42
veces más ancha que el propio factor— porque medía el ruido del estimador, no
el sensor. La cobertura no era la causa: 45–46 de las 48 horas de la ventana
estaban emparejadas (94–96 %).

**Qué se hizo.** El factor es ahora la **mediana de los cocientes horarios**
`referencia/sensor`, con IC 95 % por estadísticos de orden (sin supuestos de
distribución). Medido con simulación (`tests/experimento_estimadores.py`),
contra el mecanismo real —episodios locales en número variable, Poisson—:

```
                    cociente de medias    mediana de cocientes
ruido limpio          sd 0.059  ses +0.00   sd 0.065  ses -0.00
episodios Poisson     sd 0.164  ses -0.15   sd 0.065  ses -0.01
nivel bajo + picos    sd 0.197  ses -0.13   sd 0.072  ses -0.03
```

Empate donde el cociente es óptimo, 2,3–2,7 veces menos ruido y sin sesgo
donde no lo es. La mediana **ponderada** por nivel también se probó y se
descartó con datos: el peso es el propio valor del sensor, así que un pico se
auto-asigna el peso máximo y vuelve a colarse.

**La lección de la mezcla, otra vez.** Cambiar el estimador dentro de
`pm_factor_<m>` habría mezclado dos definiciones en una serie, igual que antes
se mezclaban dos bases (caso 8). El estimador nuevo se guarda en
`pm_factor_med_<m>` (con su IC en `pm_fci_lo/hi_<m>`), el campo antiguo
conserva su definición, y el detector de deriva se pasa a la serie nueva
cuando acumula `DRIFT_MIN_DAYS` días, anunciándolo en `estimador` y en la
nota. Si el IC de un día es más ancho que `PM_FACTOR_CI_MAX` (sup/inf), el
factor se publica marcado `incierto`.

---

## 10. Un módulo de respaldo tumbó el servicio

**Qué pasó.** La primera versión de `eea.py` pedía los datos con
`POST /ParquetFile`: un ZIP con **todos** los ficheros del país. Para tres
días de España eso son **2310 ficheros y ~220 MB** (medido con
`/DownloadSummary`), que el código cargaba entero en memoria con
`r.content`… para acabar usando las dos o tres estaciones a menos de 25 km
de la zona. En el primer `/eea-debug` real, el servidor tardó más que el
`timeout` del cliente con el hilo de Flask bloqueado, el healthcheck de
Docker se quedó sin respuesta (hueco de 35 s entre dos `GET /health` en el
log) y el contenedor se reinició a mitad de la petición
(`RestartCount=1`; `dmesg` limpio: no fue memoria, fue el bloqueo).

**Por qué es el caso más grave hasta ahora.** La cadena de referencia está
pensada para degradar con elegancia: si una fuente falla, se pasa a la
siguiente. Un eslabón de RESPALDO que puede tirar el proceso entero invierte
esa lógica: añadirlo restaba fiabilidad en vez de sumarla.

**Qué se hizo.**
- Los datos se piden con `/ParquetFile/urls` (la LISTA de ficheros, unos KB
  de texto) y se descargan **solo los de las estaciones elegidas**: un
  parquet por punto de muestreo, ~100 kB cada uno. De 220 MB a menos de 1 MB.
- El emparejamiento fichero↔estación usa el id del punto y, de respaldo, el
  **código nacional de estación** que el nombre del fichero lleva dentro
  (`SP_01055001_9_49.parquet`), porque el id del metadato no tiene por qué
  coincidir con el del blob. Si no casa nada, se avisa en el log con
  ejemplos de los dos lados: el fallo silencioso es el enemigo aquí.
- Los datos vuelven **agrupados por estación**, decididos por quien eligió
  el fichero. La primera corrección emparejaba al elegir y volvía a cruzar
  ids al leer: la serie de una estación emparejada por código nacional salía
  vacía, en silencio. Lo cazó la prueba D1 (promedio 10 en vez de 15).
- Streaming a disco, filtrado temporal AL PARSEAR (cada fichero trae el
  histórico completo del punto desde 2023), y topes `EEA_MAX_FILES` /
  `EEA_MAX_MB`: si algún día la lista se dispara, el módulo se aparta y la
  cadena sigue a CAMS.

**El desenlace, que no era ninguna de las dos hipótesis.** Con la descarga
ya arreglada, el proceso siguió muriendo: siempre ~4 s después de construir
el índice, sin traceback, con `dmesg` limpio. El número que faltaba estaba
en `docker events`: **`exitCode=132` = SIGILL, instrucción ilegal**. Los
binarios oficiales de **pyarrow se compilan exigiendo SSE4.2** (CPUs de 2008
en adelante) sin comprobarlo en tiempo de ejecución, y el servidor es un
Core 2 Quad Q6600 de 2007: al primer uso de la librería, el kernel mata el
proceso. numpy y scipy llevan meses en esa máquina sin quejarse porque
eligen su ruta SIMD al arrancar; Arrow no lo hace. La primera respuesta fue
una guarda: mirar `/proc/cpuinfo` antes de importar pyarrow y usar
**fastparquet** sin SSE4.2. La guarda funcionó —el log dijo «se usa
fastparquet»— y el proceso murió igual, otro `exitCode=132`: **fastparquet
también trae instrucciones ilegales** para esa CPU.

El primer diagnóstico de esa segunda muerte fue erróneo y conviene dejarlo
escrito. Un triaje dentro del contenedor (`import numpy`, `pandas`,
`cramjam`, `fastparquet` uno a uno) señaló a fastparquet, y la hipótesis fue
«su wheel está compilada para CPUs modernas; compilado del fuente en la
propia máquina saldrá genérico». Antes de mandar al servidor un build largo
se probó **emulando la CPU con QEMU** (`qemu-x86_64 -cpu Conroe`, la
microarquitectura del Q6600): el control reprodujo el triaje al milímetro
—numpy, pandas y cramjam arrancan, fastparquet de wheel muere con 132— y el
fastparquet **compilado del fuente murió igual**. `-X importtime` señaló la
extensión `fastparquet.cencoding`, y el `setup.py` explicó por qué: desde la
**2026.5.0** fuerza `-march=x86-64-v2` siempre que el *compilador* acepte la
opción, sin mirar la *CPU*. Compilarlo en el propio Q6600 habría producido
el mismo binario roto. Revisando los `setup.py` de cada versión publicada, la
**2025.12.0** es la última genérica, y la 2026.3.0 —que es la que resuelve
pip con `fastparquet<2026.5` para Python 3.11— arranca en Conroe y lee, con
el lector hijo literal de `eea.py`, parquets con el esquema de la EEA en los
cuatro códecs (snappy, zstd, gzip, sin comprimir). De ahí el pin en
`requirements.txt`.

La lección de método: con una CPU antigua, **QEMU en modo usuario reproduce
un SIGILL en segundos y sin tocar producción**. Cada hipótesis de esta
noche que no se midió fue falsa; las que se midieron, no.

Pero un pin se puede subir sin querer. La protección de fondo: **la
lectura de parquet corre en un subproceso**.
Una instrucción ilegal mata al hijo con código −4; el padre lo ve, veta ese
motor en esa máquina, lo cuenta en el log (`/eea-debug` lo publica en
`lectores_vetados`) y prueba el siguiente; si ninguno sobrevive, la EEA se
queda honradamente sin datos y la cadena sigue a CAMS. El hijo además filtra
por ventana temporal y devuelve solo esas filas en JSON, así que el aislante
sale casi gratis. La lección operativa, ahora de verdad: *un import no tiene
permiso para matar el proceso* — y eso no se garantiza con listas de CPUs,
se garantiza con aislamiento. Las pruebas F1–F3 cubren el motor alternativo
(idéntico resultado) y la muerte por señal de todos los motores. Y quedó
probado en producción antes que en el papel: con el fastparquet malo
instalado, `/eea-debug` respondió con `lectores_vetados: ["fastparquet"]`
en lugar de tumbar el contenedor.

**El primer cotejo contra Euskadi: dos hallazgos y una recomendación
falsa.** Con el lector ya funcionando en el Q6600 (9 estaciones, 6
métricas, 42 h, 4 MB), `/eea-debug` comparó la serie EEA con la de Open
Data Euskadi. Comparaba los **promedios** de cada fuente, y eso fue un error
de diseño: la EEA promediaba hasta 8 cabinas a 25 km y Euskadi su propia
selección, así que salían desfases de −2 a +2 h según la métrica. Un error
de etiquetado horario sería **el mismo para todas**; esa dispersión solo
decía que se comparaban cosas distintas. La nota del endpoint recomendaba
ajustar `EEA_HOUR_OFFSET`, y hacerle caso habría sido romper algo que no
estaba roto.

Pero entre el ruido había dos señales reales:

- **CO: `mediana_dif` 169,86.** El proyecto guarda el CO en mg/m³
  (`euskadi.py` y `openaq.py` lo documentan), y `eea.py` era el único
  proveedor que lo pasaba a µg/m³. Si la EEA hubiera tomado el relevo de
  Euskadi, la referencia de CO habría salido mil veces alta, y con ella el
  factor de corrección y las alertas.
- **O₃: `mediana_dif` 0,0 exacto con 1 h de desfase.** Cuarenta y una horas
  idénticas al dato no son casualidad: son las mismas cabinas, etiquetadas
  una hora más tarde.

**Qué se hizo, y qué hipótesis cayó.** El CO va en mg/m³ como en el resto
de proveedores. Para el O₃, la primera explicación fue la zona horaria: la
documentación de la EEA no dice en qué zona va `Start` (formato
`yyyy-mm-dd H:M:S`, sin desfase), y el metadato declara una por estación
(`UTC+01` en Andorra). Se implementó leer la hora sin zona en la zona de su
estación (`EEA_TZ_MODE=metadato`), y el cotejo se rehízo para comparar **la
misma cabina por los dos caminos**: cada estación vasca con la EEA en su
mismo sitio, serie contra serie.

El resultado tumbó la hipótesis y dejó un hallazgo más limpio. Seis cabinas
emparejadas a 1–4 m, veintitrés comparaciones, **todas idénticas al dato**,
y el metadato declara **UTC** para todas (`tz_declarada_h: 0.0`): la zona
horaria no explicaba nada. Lo que quedaba era uniforme: CO, NO₂, O₃, PM10 y
PM2,5 salían **+1 h en las seis cabinas, sin una excepción**. El SO₂ daba
−3 h, pero era un artefacto: sus series son casi planas (enteros de 1 a 5
µg/m³), todos los desfases empatan a diferencia cero y la función se quedaba
con el primero que probaba. Ahora un empate se marca `fechable: false` y no
vota.

**Y lo que ese +1 no puede decir.** Que dos fuentes discrepen en una hora no
dice cuál de las dos tiene razón. La nota del cotejo habría recomendado
`EEA_HOUR_OFFSET=-1`, dando por hecho que `euskadi.py` está bien. Pero su
sellado (−1 h, sección «Sellado horario del CSV vasco») se validó con «el rho
de PM2.5 subió», corrigiendo **a la vez** un error de −23 h en la hora 24
que por sí solo ya habría subido el rho. La hora en sí nunca se aisló. Si la
que se equivoca es `euskadi.py`, la referencia de `ezt` lleva desde la 1.0.0
emparejada con una hora de desfase contra los sensores: afecta al rho, al
factor de corrección y al detector de deriva.

El árbitro tiene que ser independiente de las dos fuentes: **los propios
sensores**, que fechan en UTC desde InfluxDB. `/lag-scan` correla la serie
horaria de la zona con cada fuente oficial desplazada de −3 a +3 h, y el
máximo cae en la alineación buena. Correla niveles y, sobre todo,
**diferencias hora a hora**: los niveles de PM varían despacio y su máximo
sale romo, mientras que las diferencias quitan la tendencia y lo afilan (en
la prueba H4, margen 0,712 frente a 0,110). Solo votan las métricas con
correlación y margen suficientes, y el endpoint es de solo lectura: no pasa
por `zone_statistics`, que escribe en el histórico ESOD.

**El primer barrido, y por qué no decidió nada.** Catorce días sobre la zona
`ezt` (n ≈ 330 horas). Cada métrica reprodujo por su cuenta la hora de
diferencia entre fuentes (PM2,5: Euskadi 0, EEA +1; PM10: Euskadi −1, EEA
0), pero en sentidos opuestos sobre quién tiene razón, y con márgenes de
0,012 a 0,07 entre desfases contiguos. El error típico de una rho con
n = 330 ronda 1/√330 ≈ 0,055: **todos esos márgenes están dentro del
ruido**. La herramienta, aun así, dictaminó `hora_buena` para la EEA con un
solo voto de margen 0,07, porque decidía con un umbral fijo (0,02) puesto
sin pensar en el error de muestreo.

Se rehízo con **remuestreo por días** (*bootstrap* por bloques, 200
repeticiones, que respeta la autocorrelación dentro del día): una métrica
solo vota si su mejor desfase gana en al menos el 80 % de los remuestreos, y
hacen falta dos de acuerdo para dictaminar. Medido en simulación con la
verdad en lag 0:

```
ruido del sensor   rho de diferencias   margen   gana el mejor   mejor lag
      1,0                0,42           0,081        97 %           0
      2,0                0,22           0,027        68 %           0
      4,0                0,10           0,004        42 %          −1
```

La fila de ruido 2,0 es el régimen de producción: la estimación acierta,
pero solo en dos de cada tres remuestreos, así que no vota. La de ruido 4,0
enseña el peligro que evita: la estimación puntual sale **equivocada** y el
umbral fijo la habría podido votar.

**La decisión, que no depende de los sensores.** El desfase relativo es
seguro: 23 comparaciones idénticas al dato, seis cabinas, cinco métricas,
ninguna excepción. Quién tiene razón lo decide el propio formato: el CSV
vasco etiqueta las horas de **01:00 a 24:00** (la 1.0.0 tuvo que corregir
un fallo con la hora «24», así que no es una suposición), y una etiqueta
«24:00» solo puede ser el final de una hora. Sellar al inicio con −1 es
correcto, y la EEA está tomando ese final de hora como `Start`. La métrica
con mejor correlación, PM2,5, apunta en el mismo sentido sin ser
concluyente. Y hay una razón práctica independiente de quién tenga razón:
la EEA es el **respaldo** de Euskadi, y si tomara el relevo con una hora de
diferencia la referencia saltaría una hora en silencio. Por todo ello,
`EEA_HOUR_OFFSET=-1`. El valor está medido para la red vasca: una zona
europea nueva con red local propia se comprueba con el mismo cotejo.

Lo que estaba en juego, por cierto, era poco: el rho de PM2,5 en niveles
pasa de 0,872 a 0,838 o 0,877 al mover una hora, y la mediana de cocientes
horarios del factor apenas se inmuta. La alarma inicial —«si el sellado de
Euskadi estuviera mal, afectaría al rho, al factor y a la deriva»— era
cierta en la dirección y exagerada en la magnitud.

**Verificación en el servidor.** `bash scripts/sonda-eea.sh` comprueba el
metadato (descarga, formato ZIP, columnas); `curl localhost:5000/eea-debug/ezt`
publica el bloque `descarga` (URLs en el país, casadas, bajadas, lector) y el
`cotejo_euskadi`, que mide el desfase **relativo** entre las dos fuentes
(`alineado`, `desfase_relativo`, `no_fechable`, `inconcluso`,
`inconsistente` o `sin_parejas`) sin recomendar ajustes. `curl localhost:5000/lag-scan/ezt` correla los sensores con cada fuente
y dice por fuente `hora_buena`, `desfasada`, `indicio`, `inconsistente` o
`inconcluso`, con la `estabilidad` de cada métrica en el remuestreo por días;
`?mac=` lo hace con un solo sensor, que si está junto a una cabina da mucha
más señal que la mediana de la zona.

## 11. Un segundo modelo para medir la incertidumbre de CAMS

**La pregunta.** Donde no hay cabina, la única referencia es CAMS, y un modelo
solo no dice cuánto fiarse de él. La idea era añadir un segundo modelo
independiente —GEOS-CF v2, de la NASA: global, 0,25°, horario, los mismos
seis contaminantes y el AOD por componente— y leer su acuerdo con CAMS como
incertidumbre: si coinciden, más confianza; si discrepan, menos. Antes de
meterlo en nada se validó en solo lectura con `/geoscf-debug`, que en el
mismo punto compara GEOS-CF con las cabinas y con CAMS. Medido el 24-nov-2026
en tres zonas, con 35 a 72 horas comunes.

**Primero, que llegue.** `geoscf.py` lee el servidor OPeNDAP de la NASA en
texto plano (`.ascii`), sin netCDF ni HDF5: nada compilado que pueda repetir
el SIGILL del caso 10. El primer despliegue pidió 168 h × 6 variables de golpe
y agotó el timeout de 60 s. La sonda midió el coste, que crece con las horas:
para una variable, 6 h → 3,6 s, 24 h → 6,6 s, 72 h → 26,7 s; con las seis, un
bloque de 24 h tardó de 24 a 37 s y uno 61,6 s. Ahora se pide por bloques
(24 h, que bajan a 12 h tras ese timeout y se quedan ahí: 11–30 s cada uno),
del más reciente al más antiguo, con un presupuesto por llamada y una caché en
disco que continúa donde se quedó. Y el análisis de GEOS-CF llega con **36 h
de retraso**: no sirve como referencia en tiempo real, solo a posteriori.

**Bilbao (`ezt`, 12 cabinas vascas a menos de 7 km, 72 h).**

| | GEOS-CF / cabinas | ρ | error GEOS-CF · CAMS | más cerca |
|---|---|---|---|---|
| NO2 | 0,59 | 0,77 | 3,4 · 3,2 | empate |
| O3 | 1,51 | 0,42 | 33,6 · 6,0 | CAMS |
| PM10 | 0,83 | 0,42 | 2,3 · 1,6 | CAMS |
| PM2.5 | 1,36 | −0,15 | 1,6 · 1,1 | CAMS |
| SO2 | 0,18 | 0,56 | 2,9 · 2,1 | CAMS |
| CO | 0,76 | 0,35 | — (CAMS no da CO) | — |

CAMS gana 4 de 5, pero aquí la competición no es justa: CAMS Europa parte de
análisis que asimilan las estaciones europeas, entre ellas las vascas vía la
EEA, y GEOS-CF no asimila estaciones de suelo. El O3 alto de GEOS-CF es un
sesgo que la propia NASA documenta en la v2, y encaja con su NO2 bajo: en una
celda de 25 km el NO2 se diluye y el modelo destruye menos ozono que la
ciudad real. Días limpios (PM2.5 de 3 µg/m³ en las cabinas, 46 % del AOD de
sal marina): a esos niveles la ρ de PM es ruido.

**Bogotá (`d2g`, 8 cabinas de OpenAQ, 35 h).**

| | GEOS-CF / cabinas | ρ | error GEOS-CF · CAMS | más cerca |
|---|---|---|---|---|
| NO2 | 0,77 | 0,88 | 13,8 · 10,8 | CAMS |
| CO | 0,67 | 0,78 | — | — |
| O3 | 4,4 | 0,80 | 37,2 · 18,5 | CAMS |
| PM2.5 | 1,40 | 0,06 | 13,3 · 9,4 | CAMS |
| PM10 | 0,92 | 0,54 | 8,4 · 21,5 | GEOS-CF |
| SO2 | 0,88 | −0,16 | 2,3 · 5,8 | GEOS-CF |

Fuera de Europa GEOS-CF compite (2 de 5), pero su acierto en PM10 es
casualidad: **su PM10 es igual a su PM2.5** (31,56 y 31,56; en Cali 25,31 y
25,28). No tiene fracción gruesa —el polvo de calzada que hace que el PM10
real de Bogotá sea 1,5 veces el PM2.5—, y un PM2.5 alto compensa por azar el
grueso que falta.

**Cali (`d29`, sin cabinas: OpenAQ no tiene ninguna a menos de 25 km).**
Solo modelo contra modelo: el PM2.5 de GEOS-CF es **5,7 veces** el de CAMS
(25,3 frente a 4,4 µg/m³) y el NO2 2,6 veces; en O3 coinciden (ρ 0,84). Parecía
exactamente la incertidumbre que se buscaba. El desempate lo dieron los 13
sensores de la zona: **6,6 µg/m³** de media en 48 h (`/compare/d29`), con
CAMS en 3,4. Los sensores de bajo coste suelen leer por encima, y más con la
humedad de Cali, así que el PM2.5 real está en ese orden o por debajo:
**GEOS-CF va unas cuatro veces alto**, no CAMS bajo. Las ventanas no
coincidían del todo (GEOS-CF acababa el 23 a las 08Z), pero un factor 4 no
sale de un día de diferencia. En Colombia el 81–85 % del AOD de GEOS-CF es
sulfato; la desgasificación volcánica andina, que el modelo incluye en sus
emisiones, es una hipótesis sin comprobar.

**Lo que se decidió.** GEOS-CF **no entra** en la cadena de referencia ni en
las etiquetas de confianza, y se descarta usar el desacuerdo entre modelos
como incertidumbre. Con sesgos sistemáticos tan claros —O3 alto en las tres
ciudades, NO2 bajo en ciudad, PM2.5 alto en los Andes, sin PM grueso— el
desacuerdo mide sobre todo el error de GEOS-CF, no la incertidumbre de CAMS:
en Cali habría rebajado la confianza justo donde CAMS casa mejor con los
sensores. Se queda en solo lectura para tres cosas que sí ha demostrado: el
AOD por componente, para decir de qué es un episodio (la sal marina en
Bilbao salió bien; falta verlo con polvo o humo); la forma horaria del NO2 y
el CO (ρ 0,77–0,88); y un segundo reloj en `/lag-scan`.

**Lo que destapó de paso.** `/geoscf-debug` publica dónde pide CAMS el
análisis de producción: en el **centro de la celda geo3**, no en los
sensores. Eso son **62 km** en `ezt` (al otro lado de la divisoria
cantábrica), **43 km** en `d2g` y **18 km** en `d29`. La meteo y el viento,
igual. La cadena oficial pasó al centroide de los sensores hace tiempo (caso
1); CAMS se quedó atrás. Se midió y se corrigió: es el caso 12.

**Verificación en el servidor.** `bash scripts/sonda-geoscf.sh` comprueba eje,
dimensiones, proyección múltiple, componentes y cuánto tarda el servidor según
las horas pedidas. `curl localhost:5000/geoscf-debug/<geo3>` hace el cotejo;
si sale `parcial`, se repite hasta que desaparezca (lo ya bajado queda en
caché). `llenado` publica lo que el módulo ha aprendido del servidor (bloque
vigente, colecciones que se piden de una en una) y `peticiones` la traza del
último llenado, con su celda.

## 12. CAMS y la meteo se pedían a 62 km de los sensores

**Qué pasaba.** La cadena oficial busca las cabinas alrededor del centroide de
los sensores desde el caso 1, pero CAMS, la meteo y el viento se seguían
pidiendo en el **centro de la celda geo3**, que mide ~156 km. En `ezt` ese
centro cae en las Merindades de Burgos, **a 62 km de Barakaldo** y al otro
lado de la divisoria; en `d2g`, a 43 km de Bogotá; en `d29`, a 18 km de Cali.
Lo destapó `/geoscf-debug` (caso 11) al pedir CAMS en el punto real para
comparar modelos.

**Cómo se midió.** `/punto-debug/<geo3>` pide todo en los dos sitios y usa
como árbitros las cabinas y los propios sensores, sin escribir en ningún
histórico. 24-nov-2026, 165 h. Bilbao, CAMS frente a las 12 cabinas
(cociente de medianas · ρ):

| | centro de la celda (62 km) | sensores |
|---|---|---|
| NO2 | ×0,12 · 0,23 | **×1,00** · 0,63 |
| PM2.5 | ×0,47 · 0,39 | **×1,03** · 0,51 |
| PM10 | ×0,40 · 0,34 | ×0,69 · 0,56 |
| SO2 | ×0,03 · 0,19 | ×0,54 · 0,46 |
| O3 | ×1,05 · 0,28 | ×0,90 · 0,58 |

**Lo que costaba.**
- **El diagnóstico frente a CAMS salía al revés.** En Bilbao, «el sensor de
  PM2.5 sobreestima un 109 %» cuando en su sitio subestima un 24 %, que es
  lo que dicen las cabinas (−19 %). PM10: +59 % en vez de −35 %. En Cali,
  donde CAMS es la única referencia: +156 % en vez de +18 %.
- **La rosa de contaminación de Bilbao usaba el viento de la meseta**: 19 km/h
  de mediana frente a 8 junto a la ría, el 28 % de las horas con más de 45°
  de diferencia, y el sector dominante del PM2.5 pasaba de SE a O.
- **La presión del modelo delata el desnivel**: en el centro de la celda, 62
  hPa menos en Bilbao, 34 en Bogotá y 58 en Cali (300–550 m más arriba).
- **Las etiquetas finales no cambiaban en ninguna zona**: en Bilbao manda la
  cabina; en Bogotá los dos puntos caen en la misma celda del CAMS global (los
  números salían idénticos); en Cali la ρ es baja en los dos. Por eso el
  fallo no se veía en las etiquetas: estaba en las notas y en la rosa.

**Qué se cambió.** CAMS, meteo y viento se piden en `_punto_ref()`: el
centroide de los sensores, o el del sensor al analizar uno, redondeado a una
rejilla de 0,05° para que los sensores cercanos compartan caché (el ciclo de
publicación analiza sensor a sensor). El factor de PM contra CAMS se guarda
con la base `cams_sensores`, separada de la antigua `cams`, y el detector de
deriva no las mezcla: sin cabina se pasa a la nueva cuando tiene
`DRIFT_MIN_DAYS` días. `REF_POINT_MODE=celda` restaura el comportamiento
anterior.

**De paso: el sensor de Bogotá.** El único sensor de `d2g` mide 1005 hPa de
mediana a 2600 m, donde el modelo da 757; 28,8 °C y 35 % de humedad; y PM2.5
un 84 % por debajo de CAMS con las cabinas en 27,6 µg/m³. O está en
interior, o su geohash no es el suyo, o el firmware corrige la presión a
nivel del mar. Las etiquetas de `d2g` dependen solo de él: hay que
preguntar a su dueño antes de interpretarlas.

## 13. El historial de factores mezclaba la zona con cada sensor

**Qué pasaba.** El detector de deriva (caso 8) juzga la serie diaria del
factor de PM, `referencia / sensor`: si sube, el sensor lee cada vez más bajo
—óptica sucia, láser envejecido—. El análisis de zona guarda un factor por
ciclo; pero el ciclo de publicación analiza además **sensor a sensor**, y cada
uno de esos análisis guardaba su factor con los **mismos tags** que el de la
zona. En `ezt`, con 7 sensores, unas 7 de cada 8 entradas del día eran de
sensores sueltos.

**Por qué no valía.** La mediana diaria era la del «sensor típico de ese
día», no la de la zona: cambiaba sola cuando un sensor se apagaba, y ese ruido
ensancha la banda del detector. Y una deriva real de **un** sensor —lo que el
detector existe para cazar— se diluía: seis días de un sensor a ×1,6 entre
siete sensores a ×1,2 dejan la mediana en ×1,2. Es el error del caso 8b, que
mezclaba dos referencias en una serie, con otra cosa mezclada.

**Qué se cambió.** Cada punto de `pm_factor_history` lleva el tag `mac`
(`zona` para el análisis de zona) y el detector juzga cada serie por
separado. `/drift/<geo3>` da la serie de la zona, el resumen de cada sensor y
la lista `sensores_en_deriva`; `?mac=` da el detalle de uno, y el análisis de
cada sensor lleva su propio `factor_drift`. Se lee una vez por zona y ciclo:
los análisis de sensor del mismo ciclo comparten la lectura.

**Lo que cuesta.** El historial anterior no dice de qué sensor viene cada
punto y no se puede repartir: no se juzga, y `/drift` dice cuántos días hay
(`sin_etiqueta_sensor_dias`). El primer veredicto, de la zona y de cada
sensor, llega con `DRIFT_MIN_DAYS` días (12). Y solo tienen detector los
sensores que correlacionan con su referencia (ρ ≥ 0,5): sin factor no hay
deriva que medir, como en Cali.

---

## 14. La validación cruzada consultaba posiciones dentro de los bucles

**Qué pasaba.** Para saber si dos sensores son vecinos (≤ 5 km), la
validación cruzada pedía a InfluxDB la última posición de cada uno **por
cada sensor, hora, vecino y métrica**: dos consultas y un cliente nuevo por
pareja y hora. Las posiciones no cambian de una hora a otra, así que eran
miles de consultas para unas pocas decenas de distancias. Y si un sensor no
tenía posición, `None <= 5.0` lanzaba `TypeError` y la **zona entera** se
quedaba sin validación, no solo ese sensor.

**Qué se cambió (1.8.0).** Una consulta por validación,
`last("geo")` de las últimas 48 h agrupada por `mac` y **sin filtrar por
zona** (si un sensor se mudó, cuenta su última posición global, como
antes), y una distancia por pareja. Un sensor sin posición o con geohash
inválido queda fuera de las parejas (`sin_pares`, `positions_missing`) y el
resto se evalúa.

**Cómo se comprobó.** `tests/test_validacion_cruzada.py` lleva una copia
literal de la versión anterior (5c53a8f) y compara salidas sobre las mismas
entradas, en un InfluxDB simulado que cuenta consultas:

| Escenario (simulado) | Antes | Ahora | Salida |
|---|---:|---:|---|
| 10 sensores, 48 h, 2 métricas | 17.280 | 1 | idéntica |
| 10 sensores, 168 h, 5 métricas, 10 % de huecos | 122.792 | 1 | idéntica |
| como `ezt` (7 sensores en dos grupos a ~10 km) | 2.656 | 1 | idéntica |
| como `d29` (10 sensores, 5 métricas, 8 % de huecos) | 36.944 | 1 | idéntica |
| un sensor sin posición | `TypeError`: zona sin validación | 1 | el resto, igual que si ese sensor no fuera vecino de nadie |

También: distancia exactamente en el umbral (vecinos) y un pelo por debajo
(no), simetría bit a bit, huecos horarios y vecinos insuficientes
(`sin_pares`, como antes), zona sin métricas evaluables (sin consultar
posiciones), fallo de la consulta (no disponible, cliente cerrado).

**Lo que no dice.** Son consultas contadas en un simulador, no tiempos del
servidor: cuánto se gana en tiempo de ciclo lo dirá la línea `[métricas]`
antes y después.

**Observación, sin cambiar.** El sesgo se mide en % del consenso, y por
debajo no puede pasar de −100 %: un sensor que lee ×5 de más sale
`divergente`, pero uno que lee ×0,2 (cinco veces menos) y correlaciona sale
`coherente` (sesgo −79 %). Un sensor óptico degradado lee de menos. Cambiar
el criterio (p. ej., la razón en escala logarítmica) es una decisión
científica aparte.

---

## Cambios en la web (`index.html`)

- **Una sola corrección por métrica**, la que el análisis marca como aplicada,
  con su base en letra pequeña. Antes mostraba la de humedad aunque
  contradijera a la cabina.
- **Aviso cuando Malm y la cabina discrepan** en el sentido.
- **Fuente de referencia por zona.** La leyenda decía siempre «vs
  CAMS·Copernicus», y eso ya es falso en 5 de 6 zonas. Ahora: «Validado contra
  red oficial vasca: CASTREJANA, ARRAIZ (Monte), UNIDAD MÓVIL 10».
- **Métricas descartadas** con su motivo en la ficha del sensor, en vez de
  desaparecer.

---

## Variables nuevas

```yaml
# Referencia oficial
ZONE_HAS_OFFICIAL=              # vacío = automático en todas las zonas
EUSKADI_RADIUS_KM=25
EUSKADI_MAX_STATIONS=12         # candidatas del índice
EUSKADI_MAX_FETCH=8             # tope de CSV por zona
EUSKADI_MIN_STATIONS=3
EUSKADI_TARGET_METRICS=pm25,pm10,no2,o3,nh3,co,so2
EUSKADI_HOUR_OFFSET=-1          # la etiqueta "H" cubre [H-1,H)
OPENAQ_API_KEY=${OPENAQ_API_KEY}
OPENAQ_RADIUS_KM=25             # máximo de la API
OPENAQ_MONITOR_ONLY=1           # solo monitores de referencia
OPENAQ_EXCLUDE_MOBILE=1
OPENAQ_MIN_COVERAGE=50
OPENAQ_LOC_GRID=2               # agrupa la caché a ~1,1 km

# Agregación
ZONE_AGG=median
ZERO_MEANS_ABSENT=1

# Etiquetas y episodios
CONF_BIAS_FAIR=50
EPISODE_METRICS=pm25,pm10,pm1,no2,o3,nh3,co,co2,so2,db

# ESOD-WH: ventana deslizante + repositorio histórico
ESOD_ENABLE=1          # 0 = comportamiento anterior (solo ventana)
ESOD_RUN_H=2           # horas seguidas para considerarlo excursión real
ESOD_STUCK_H=6         # horas clavadas en la misma cifra = avería
ESOD_HIST_DAYS=90      # ventana del repositorio histórico
ESOD_HIST_MIN_N=14     # muestras mínimas de una hora para fiarse de ella
ESOD_HIST_K=1.5        # margen sobre el p95 histórico
ESOD_HIST_WRITE_H=48   # horas que se regraban en cada ciclo

# Deriva del factor (regla alpha-de-W)
DRIFT_ENABLE=1
DRIFT_W=6              # días recientes de la ventana
DRIFT_ALPHA=4          # cuántos deben salir de banda
DRIFT_MIN_DAYS=12      # historial mínimo para opinar
DRIFT_K=3.0            # anchura de la banda, en sigmas
DRIFT_BAND_MIN_PCT=10  # suelo relativo de la banda
DRIFT_HIST_DAYS=120

# Historial de cabina (requisito previo de TPB-D)
REF_HIST_ENABLE=1
REF_HIST_DAYS=180

# Avisos
ALERT_PERSIST_H=2      # antes 1, que desactivaba la persistencia

# Estimador del factor de PM (caso 9)
PM_FACTOR_MIN_RATIOS=12  # cocientes horarios mínimos para la mediana
PM_FACTOR_CI_MAX=1.5     # IC95 sup/inf mayor que esto = factor 'incierto'

# Acústica: franja de indecisión de los veredictos
ACU_LIMITE_DB=2.0      # a menos de esto del límite, 'en_el_limite'
```

---

## Endpoints nuevos

```
/official-sources[?max_tier=N]   qué referencia usa cada zona activa
/euskadi-debug[/<geo3>]          índice de la red vasca, selección y cobertura
/openaq-debug[/<geo3>]           estaciones OpenAQ del radio y métricas
/esod-debug/<geo3>               antes/después del filtrado, estado del histórico
/drift[/<geo3>][?mac=]           deriva del factor de la zona y de cada sensor, con su base
/ref-history[/<geo3>]            días de cabina acumulados y si dan para TPB-D
```

`/analysis/<geo3>` añade: `aggregation`, `discarded_metrics`,
`official_provider`, `official_meta`, `applied_*` dentro de `pm_corrections`, y
`rescued_history` / `rescued_run` / `rescue_note` dentro de `cleaning`, y
`factor_drift` con la base de la que sale cada factor.

> **Ojo al leer la API:** las estadísticas por métrica se publican como
> **`statistics`**, no `metrics` (`result["statistics"] = zs["metrics"]`).
> Confundirlas hace que un verificador informe «0 métricas analizadas» con el
> análisis perfectamente correcto.

---

## Verificación

```bash
bash ~/comprobar.sh          # solo lectura: estado completo
bash ~/comprobar.sh u33      # otra zona
```

---

## Pendiente (no es software)

1. **Recalibrar el cero de los tres canales de gas** (`z1`, `z2`, `z3`) en
   exterior y a temperatura real de operación. NH3 lee ~1.521 µg/m³ contra 2,4
   de la cabina; NO2 va +585 %. Antes de recalibrar, comprobar en el log serie
   si el sensor dice ~2,18 ppm: si sí, es calibración; si no, es el firmware.
2. **Revisar `EZTTTGOTD0CC4E`**: su óptico de PM ya no publica nada y la
   validación cruzada lo marcó por temperatura anómala.
3. ~~Revocar el token de Telegram en @BotFather (estuvo en texto plano).~~
   Hecho.
4. **Desplegar el firmware corregido del módulo de ruido C3** (desbordamiento de
   `micros()` cada 71,58 min + watchdog).
5. `d29` (Cali) sigue sin cabina a menos de 25 km, que es el máximo de la API de
   OpenAQ. Ahí la corrección aplicada será la de humedad.
