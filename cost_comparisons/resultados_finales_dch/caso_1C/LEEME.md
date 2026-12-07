# DCH 1C, solo red

| | Costo total [USD, VP 11 años] |
|---|---:|
| Battery swapping, modelo (UB) | 6,290,483.39 |
| Battery swapping, ajuste de energía | 6,078,105.87 |
| **Battery swapping, ajustado (comparable)** | **6,078,105.88** |
| **On-board (comparable)** | **7,915,048.09** |
| BS ajustado vs OB | -23.21% |

LB del swap: 5,418,601.78 (lshaped_v2), gap 13.86%.
On-board: LB 7,908,252.61 (Nested Benders (gap del Benders, sin certificado)), gap 0.09%.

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

- Swap: `output/Resultados_finales_tesis/DCH/casos_finales_v4_swap_2d/1C/RED/lshaped_v2/solucion`
- On-board: `C:\Users\TECNO-MASTER\Desktop\Elmo_ob\output\Resultados_finales_tesis\DCH\casos_finales_traccion_Carga_libre\1C\P_red\benders`

Generado por `cost_comparisons/resultados_finales_dch.py`; el detalle está en
`../resumen_swap_vs_ob_dch.xlsx`.
