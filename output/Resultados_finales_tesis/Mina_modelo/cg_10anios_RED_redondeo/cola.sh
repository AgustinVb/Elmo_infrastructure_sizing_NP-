#!/usr/bin/bash
# CG a 10 años con la heuristica de las rondas en variante "redondeo" (capacidad
# del maestro al entero mas cercano). Espera a que termine cg_10anios_RED.
cd /c/Users/TECNO-MASTER/Desktop/Elmo_infrastructure_sizing_NP-
export PYTHONIOENCODING=utf-8
A=output/Resultados_finales_tesis/Mina_modelo/cg_10anios_RED
O=output/Resultados_finales_tesis/Mina_modelo/cg_10anios_RED_redondeo
# (lanzado por comparacion_cg_4anios/cola_hibridos.sh al terminar los hibridos)
echo "cg $(date '+%F %T')" >> $O/cola.estado
.venv_elmo/Scripts/python.exe -u cg_propia.py --data_folder data/Tesis_final/Mina_modelo/RED \
    --n_years 10 --out $O --tiempo_max 21600 --ub_cada 15 > $O/cg.log 2>&1
echo "fin $(date '+%F %T')" >> $O/cola.estado
