# Resultados finales DCH: battery swapping vs on-board

Costo total del horizonte (USD, VP 11 años, solo red, tres estaciones, días 15 y 196).
Swap: solución final de cada tasa **después** de los dos ajustes (energía real de cada
swap y red redimensionada); on-board: su solución final por el mismo LP. Misma
metodología que `resultados_finales/` de la mina modelo.

| Tasa | BS modelo (UB) | BS LB | Gap BS | BS ajustado | On-board | OB LB | Gap OB | BS vs OB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 0,5C | 6,392,693 | 5,402,526 | 15.49% | 6,100,952 | inviable bajo las condiciones de carga | – | – | – |
| 1C | 6,290,483 | 5,418,602 | 13.86% | 6,078,106 | 7,915,048 | 7,908,253 | 0.09% | -23.21% |
| 2C | 9,804,695 | 9,636,679 | 1.71% | 9,583,141 | 9,671,883 | 9,646,547 | 0.26% | -0.92% |

On-board 0,5C: inviable bajo las condiciones de carga: 2 cargadores de 241 kW por estación no recargan 4 LHD en el año 7 con las pausas DCH, sin cargar en mantención.

Gaps de swap 0,5C y 1C: la LB no demuestra que el año 7 (12 LHD) necesita la segunda
batería por estación (con una batería no se encontró operación, pero la cota de producción
por estación queda en 54,50 contra una meta de 54,44). En 2C el mismo método cierra al 1,7 %.

## Contenido

- `resumen_swap_vs_ob_dch.xlsx`: hojas Resumen, Costos (variantes por tasa), Infraestructura
  (evolución por estación y total), Infraestructura anual, Energía (MWh del horizonte),
  Degradación, Consumer (todas las tablas de consumer.py de los dos lados) y Notas.
- `costo_total_dch.png`: BS ajustado vs OB, desagregado.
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
