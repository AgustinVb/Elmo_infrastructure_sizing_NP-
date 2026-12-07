# Teniente 2C, solo red

| | Costo total [USD, VP 14 años] |
|---|---:|
| Battery swapping, modelo (UB) | 6,978,542.56 |
| Battery swapping, ajuste de energía | 6,889,801.22 |
| **Battery swapping, ajustado (comparable)** | **6,893,123.19** |
| **On-board (comparable)** | **6,694,443.02** |
| BS ajustado vs OB | +2.97% |

LB del swap: 6,501,954.92 (lshaped), gap 6.83%.
On-board: LB 6,660,970.80 (LB certificada (certificar_inversiones.py)), gap 0.50%.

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

- Swap: `output/Resultados_finales_tesis/DET/casos_finales_v4_swap_nsc/2C/RED/lshaped/solucion`
- On-board: `C:\Users\TECNO-MASTER\Desktop\Elmo_ob\output\Resultados_finales_tesis\DET\casos_finales_v4_pmin100\2C\P_red\mejorar_ub_2\solucion`

Generado por `cost_comparisons/resultados_finales_det.py`; el detalle está en
`../resumen_swap_vs_ob_det.xlsx`.
