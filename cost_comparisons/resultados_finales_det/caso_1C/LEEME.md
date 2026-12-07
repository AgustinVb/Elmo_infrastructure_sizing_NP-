# Teniente 1C, solo red

| | Costo total [USD, VP 14 años] |
|---|---:|
| Battery swapping, modelo (UB) | 4,544,759.42 |
| Battery swapping, ajuste de energía | 4,448,346.47 |
| **Battery swapping, ajustado (comparable)** | **4,458,349.29** |
| **On-board (comparable)** | **4,409,329.83** |
| BS ajustado vs OB | +1.11% |

LB del swap: 4,184,335.71 (lshaped), gap 7.93%.
On-board: LB 4,245,428.58 (cota del Nested Benders (la certificada, 4.238.349,70, es menor)), gap 3.72%.

## Carpetas

- `comparacion/`: costos (modelo, ajustes y OB), infraestructura por año (una
  estación), degradación y operación en régimen (`regimen_Y8_d<dia>.png`: BS ajustado
  contra OB con la ventana de punta y P_pot del año).
- `battery_swapping_modelo/`: `json_plotter.py` de esta rama sobre la solución final.
  **Son gráficos del modelo, antes del ajuste**: cada recarga aparece como el bloque completo
  bmin → 100 %.
- `battery_swapping_ajustado/`: despacho de cada año y día muestreado con BS modelo, BS
  ajustado (energía real de cada swap y red redimensionada) y on-board; `energia_anual.png`
  compara consumo y compra a la red por año.
- `on_board/`: `json_plotter.py` de Elmo_ob sobre la solución on-board.

## Fuentes

- Swap: `output/Resultados_finales_tesis/DET/casos_finales_v4_swap_nsc/1C/RED/lshaped/solucion`
- On-board: `C:\Users\TECNO-MASTER\Desktop\Elmo_ob\output\Resultados_finales_tesis\DET\casos_finales_v4_pmin100\1C\P_red\mejorar_ub_1\solucion`

Generado por `cost_comparisons/resultados_finales_det.py`; el detalle está en
`../resumen_swap_vs_ob_det.xlsx`.
