# Resultados finales Teniente (DET): battery swapping vs on-board

Costo total del horizonte (USD, VP 14 años, 8 LHD, régimen 30.000 t/día, solo red, una
estación, días 15 y 196). Swap: solución final de cada tasa **después** de los dos ajustes
(energía real de cada swap y red redimensionada), con naves compartidas y naves sin
cargador; on-board: su solución final, cargando a la potencia del cargador, por el mismo LP.
Misma metodología que `resultados_finales_dch/`.

**Energía común.** Las seis soluciones cumplen la misma meta de producción, pero swap
consumía ~2,5 % más energía de tracción por elegir puntos de extracción más lejanos (su
modelo cobra cada recarga como un bloque fijo y no ve el kWh en la factura). Se reporta en
todas la energía de red de la asignación de menor consumo, 1,117,810 USD (OB 1C), y el
total se ajusta por la diferencia (columnas "energía común"; BS vs OB se calcula con ellas).

| Tasa | BS modelo (UB) | BS LB | Gap BS | BS ajustado | On-board | OB LB | Gap OB | BS energía común | OB energía común | BS vs OB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0,5C | 3,812,653 | 3,497,236 | 8.27% | 3,600,868 | 4,215,883 | 4,177,081 | 0.92% | 3,570,870 | 4,215,049 | -15.28% |
| 1C | 4,544,759 | 4,184,336 | 7.93% | 4,458,349 | 4,409,330 | 4,245,429 | 3.72% | 4,430,909 | 4,409,330 | +0.49% |
| 2C | 6,978,543 | 6,501,955 | 6.83% | 6,893,123 | 6,694,443 | 6,660,971 | 0.50% | 6,864,732 | 6,694,415 | +2.54% |

Swap 0,5C y 1C: solución final = la de la corrida anterior sin el cargador que nunca
cargaba (con un módulo de 500 kW no cabían dos cargadores cargando a la vez); la re-corrida
sin la regla de un cargador por nave no la mejoró, pero su LB es la válida.

Gaps de swap (7-8 %): la LB es floja porque el maestro acepta planes con pocas naves que no
operan. Las diferencias de 1C y 2C quedan dentro de ese gap.

## Baterías por tecnología

| | 0,5C BS | 0,5C OB | 1C BS | 1C OB | 2C BS | 2C OB |
|---|---:|---:|---:|---:|---:|---:|
| Baterías en operación (máx.) | 12 (8 LHD + 4) | 8 | 10 (8 LHD + 2) | 8 | 10 (8 LHD + 2) | 8 |
| Baterías por LHD (promedio) | 1.68 | 1.00 | 1.35 | 1.00 | 1.38 | 1.00 |
| Ciclos por batería al año (promedio) | 363 | 597 | 444 | 589 | 429 | 579 |
| Vida útil hasta el 80 % [ciclos] | 5,128 | 5,128 | 3,531 | 3,531 | 2,137 | 2,137 |
| Años de vida a ritmo promedio | 14.1 | 8.6 | 7.9 | 6.0 | 5.0 | 3.7 |
| Ciclos de la flota en el horizonte | 49,132 | 47,490 | 48,293 | 46,880 | 47,726 | 45,944 |
| Reemplazos | ninguno | 2041 | 2041 | 2039, 2043 | 2039, 2042, 2046 | 2037, 2040, 2042, 2045 |
| Baterías compradas en el horizonte | 12 | 16 | 20 | 22 | 34 | 33 |
| Capacidad al final del horizonte | 80.2% | 85.1% | 84.3% | 86.9% | 98.2% | 90.8% |

Lectura: los ciclos de la flota (el uso total) son casi iguales en las dos tecnologías, porque
los fija la producción; swap no degrada menos en total, reparte el mismo uso entre más
baterías (las de la estación, que necesita para operar mientras otras cargan). Cada batería
hace menos ciclos al año y tarda más años en llegar al 80 %. A 0,5C la estación necesita 4
baterías (cada carga dura ~2 h) y el reparto alcanza para los 14 años; a 1C y 2C bastan 2 y
swap también reemplaza. Supuestos del modelo detrás de esto: degradación solo por ciclos (sin
envejecimiento calendario) y rotación uniforme de las baterías de swap.

## Contenido

- `resumen_swap_vs_ob_det.xlsx`: hojas Resumen, Costos (variantes por tasa), Infraestructura,
  Infraestructura anual, Energía (MWh del horizonte), Degradación, Consumer y Notas.
- `costo_total_det.png`: BS vs OB con energía común, desagregado.
- `ciclos_det.png`: ciclos por batería por año y tasa (acumulados desde el último reemplazo y
  del año), contra la vida útil hasta el 80 %.
- `caso_<tasa>/`: `comparacion/`, `battery_swapping_modelo/` (json_plotter, antes del ajuste),
  `battery_swapping_ajustado/` y `on_board/` (json_plotter de Elmo_ob); ver el LEEME.md de
  cada caso.

## Regenerar

Cada solución necesita `parameters.json` y `consumer.log` (swap con
ELMO_NAVES_COMPARTIDAS=1 y ELMO_NAVES_SIN_CARGADOR=1; on-board con ELMO_POT_MIN_CARGA=1.0):

    python -u escribir_parameters.py --n_years 14 --days_per_year 2 --consumption_model wp2 \
        --mantencion_det_real --pause_scheme det_v2 data/Tesis_final/DET/Bateria_482/Costo_fijo/<tasa>/RED <solucion>
    python consumer.py <solucion> > <solucion>/../consumer.log
    (Elmo_ob) python -u escribir_parameters.py --data_folder \
        data/Resultados_finales_tesis/DET/Bateria_482/Costo_fijo/<tasa>/P_red --n_years 14 \
        --days_per_year 2 --consumption_model wp2 --pause_scheme det_v2 --free_charging <solucion OB>
    python cost_comparisons/resultados_finales_det.py --jobs 6
