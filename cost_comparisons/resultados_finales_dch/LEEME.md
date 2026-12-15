# Resultados finales DCH: battery swapping vs on-board

Costo total del horizonte (USD, VP 11 años, solo red, tres estaciones, días 15 y 196).
Swap: solución final de cada tasa **después** de los dos ajustes (energía real de cada
swap y red redimensionada); on-board: su solución final por el mismo LP. Misma
metodología que `resultados_finales/` de la mina modelo.

**Energía común.** Todas las soluciones cumplen la misma meta de producción, pero swap
consumía ~1,6 % más energía de red, con la misma razón red/tracción que on-board (~1,10):
la diferencia viene de elegir puntos de extracción más lejanos (su modelo cobra cada recarga
como un bloque fijo y no ve el kWh en la factura), no de la muestra de días. Como en Teniente,
se reporta en todas la energía de red de la asignación de menor consumo, 1,406,100 USD
(la menor de OB), y el total se ajusta por la diferencia (columnas "energía común"; BS vs OB
se calcula con ellas).

| Tasa | BS modelo (UB) | BS LB | Gap BS | BS ajustado | On-board | OB LB | Gap OB | BS energía común | OB energía común | BS vs OB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0,5C | 6,392,693 | 5,402,526 | 15.49% | 6,100,952 | inviable bajo las condiciones de carga | – | – | 6,077,560 | – | – |
| 1C | 6,290,483 | 5,418,602 | 13.86% | 6,078,106 | 7,915,048 | 7,908,253 | 0.09% | 6,053,667 | 7,915,048 | -23.52% |
| 2C | 9,804,695 | 9,636,679 | 1.71% | 9,583,141 | 9,671,883 | 9,646,547 | 0.26% | 9,559,550 | 9,670,969 | -1.15% |

On-board 0,5C: inviable bajo las condiciones de carga: 2 cargadores de 241 kW por estación no recargan 4 LHD en el año 7 con las pausas DCH, sin cargar en mantención.

On-board 1C y 2C: versión con los ciclos de degradación por energía de tracción (Elmo_ob
9bdbcf5f7, como swap), `casos_finales_traccion_Carga_libre`. La versión anterior contaba
10,8 % más ciclos y adelantaba los reemplazos; sus resultados quedaron en
`cost_comparisons/historico/resultados_finales_dch_ob_v4/`.

Gaps de swap 0,5C y 1C: la LB no demuestra que el año 7 (12 LHD) necesita la segunda
batería por estación (con una batería no se encontró operación, pero la cota de producción
por estación queda en 54,50 contra una meta de 54,44). En 2C el mismo método cierra al 1,7 %.

## Contenido

- `resumen_swap_vs_ob_dch.xlsx`: hojas Resumen, Costos (variantes por tasa), Infraestructura
  (evolución por estación y total), Infraestructura anual, Energía (MWh del horizonte),
  Degradación, Consumer (todas las tablas de consumer.py de los dos lados) y Notas.
- `costo_total_dch.png`: BS vs OB con energía común, desagregado.
- `caso_<tasa>/`: `comparacion/`, `battery_swapping_modelo/` (json_plotter, antes del ajuste),
  `battery_swapping_ajustado/` y `on_board/` (json_plotter de Elmo_ob); ver el LEEME.md de
  cada caso.

## Regenerar

Cada solución necesita `parameters.json` y `consumer.log`:

    python -u escribir_parameters.py --n_years 11 --days_per_year 2 --consumption_model wp2 \
        --pause_scheme dch data/Tesis_final/DCH/Bateria_482/Costo_fijo/<tasa>/RED <solucion>
    python consumer.py <solucion> > <solucion>/../consumer.log
    (Elmo_ob) python -u escribir_parameters.py --data_folder \
        data/Resultados_finales_tesis/DCH/Bateria_482/Costo_fijo/<tasa>/P_red --n_years 11 \
        --days_per_year 2 --consumption_model wp2 --pause_scheme dch --free_charging \
        --free_maintenance <solucion OB>
    python cost_comparisons/resultados_finales_dch.py --jobs 6
