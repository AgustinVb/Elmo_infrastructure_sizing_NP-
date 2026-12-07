# Teniente 0,5C, solo red

| | Costo total [USD, VP 14 años] |
|---|---:|
| Battery swapping, modelo (UB) | 3,812,653.09 |
| Battery swapping, ajuste de energía | 3,600,867.55 |
| **Battery swapping, ajustado (comparable)** | **3,600,867.55** |
| **On-board (comparable)** | **4,215,883.18** |
| BS ajustado vs OB | -14.59% |

LB del swap: 3,497,236.12 (lshaped), gap 8.27%.
On-board: LB 4,177,080.53 (Nested Benders (gap del Benders bajo 1 %, sin certificado)), gap 0.92%.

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

- Swap: `output/Resultados_finales_tesis/DET/casos_finales_v4_swap_nsc/05C/RED/lshaped/solucion`
- On-board: `C:\Users\TECNO-MASTER\Desktop\Elmo_ob\output\Resultados_finales_tesis\DET\casos_finales_v4_pmin100\05C\P_red\benders`

Generado por `cost_comparisons/resultados_finales_det.py`; el detalle está en
`../resumen_swap_vs_ob_det.xlsx`.
