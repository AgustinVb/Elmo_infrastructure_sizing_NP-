# DCH 0,5C, solo red

| | Costo total [USD, VP 11 años] |
|---|---:|
| Battery swapping, modelo (UB) | 6,392,692.68 |
| Battery swapping, ajuste de energía | 6,100,951.68 |
| **Battery swapping, ajustado (comparable)** | **6,100,951.68** |
| **On-board (comparable)** | **inviable bajo las condiciones de carga** |
| BS ajustado vs OB | – |

LB del swap: 5,402,526.08 (lshaped_v2), gap 15.49%.
On-board: inviable bajo las condiciones de carga: 2 cargadores de 241 kW por estación no recargan 4 LHD en el año 7 con las pausas DCH, sin cargar en mantención.

## Carpetas

- `comparacion/`: costos (modelo, ajustes y OB), infraestructura por año (suma de las tres
  estaciones), degradación y operación en régimen (`regimen_Y7_d<dia>.png`: BS ajustado
  contra OB con la ventana de punta y P_pot del año).
- `battery_swapping_modelo/`: `json_plotter.py` de esta rama sobre la solución final.
  **Son gráficos del modelo, antes del ajuste**: cada recarga aparece como el bloque completo
  bmin → 100 %.
- `battery_swapping_ajustado/`: despacho de cada año y día muestreado con BS modelo, BS
  ajustado (energía real de cada swap y red redimensionada) y on-board; `energia_anual.png`
  compara consumo y compra a la red por año.
- `on_board/`: `json_plotter.py` de Elmo_ob sobre la solución on-board.

## Fuentes

- Swap: `output/Resultados_finales_tesis/DCH/casos_finales_v4_swap_2d/05C/RED/recorte_macro/solucion`
- On-board: `-`

Generado por `cost_comparisons/resultados_finales_dch.py`; el detalle está en
`../resumen_swap_vs_ob_dch.xlsx`.
