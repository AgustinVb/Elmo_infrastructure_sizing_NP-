#!/bin/bash
# DCH OB 0,5C con carga en mantencion (2026-11-13, pedido de la usuaria): con las pausas DCH
# 0,5C es infactible en el año 7 (2 cargadores de 241 kW por estacion no recargan 4 LHD).
# Aca el LHD sigue sin operar en las mantenciones DCH (4 ventanas, 464 min/dia) pero puede
# cargar en ellas (--free_maintenance con --pause_scheme dch, maint_stop_or_charge en
# functions.py), como el rack de swap. Misma cola que los casos OB 1C/2C
# (cola_dch_ob_v4.sh: Benders -> mejorar_ub -> consumer -> certificado; ronda 2 si >= 1 %).
#   bash cola_dch_ob_mant.sh > output/Resultados_finales_tesis/DCH/casos_finales_traccion_Carga_mant/cola.out 2>&1
cd "$(dirname "$0")"
export PY=${PY:-../Elmo_infrastructure_sizing_NP-/.venv_elmo/Scripts/python.exe}
export V=output/Resultados_finales_tesis/DCH/casos_finales_traccion_Carga_mant
export FLAGS="--free_charging --free_maintenance --pause_scheme dch"
mkdir -p $V
for ronda in 1 2; do
  for pasada in 1 2; do
    RONDA=$ronda bash cola_dch_ob_v4.sh 1
  done
done
