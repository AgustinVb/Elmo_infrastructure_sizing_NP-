#!/bin/bash
# Espera a que termine la re-corrida de swap de Teniente (casos_finales_v4_swap_nsc: resumen.json de
# 1C, 0,5C y 2C y una linea "[det swap fin]" nueva) y lanza OB 0,5C, 1C y 2C con la potencia de carga
# FIJA en la del cargador (lanzar_det_ob_pmin.ps1 -Casos "1 2 3" -Pmin 1.0, E-cores, salida
# casos_finales_v4_pmin100). Pedidos de la usuaria 2026-11-20: "agrega a la cola correr los casos
# onboard forzando una minima potencia de carga" y "si impongamos al 100%".
SW=/c/Users/TECNO-MASTER/Desktop/Elmo_infrastructure_sizing_NP-/output/Resultados_finales_tesis/DET/casos_finales_v4_swap_nsc
LOG=/c/Users/TECNO-MASTER/Desktop/Elmo_ob/output/Resultados_finales_tesis/DET/espera_ob_pmin100.log
mkdir -p $(dirname $LOG)
n0=$(wc -l < $SW/cola_lshaped.log 2>/dev/null || echo 0)
echo "[espera] $(date '+%F %T') esperando el fin de la re-corrida de swap (desde la linea $n0)" >> $LOG
listo() {
  for t in 1C 05C 2C; do [ -f $SW/$t/RED/lshaped/resumen.json ] || return 1; done
  tail -n +$((n0 + 1)) $SW/cola_lshaped.log | grep -aq '^\[det swap fin\]'
}
until listo; do sleep 60; done
echo "[espera] $(date '+%F %T') swap terminado: se lanzan OB 0,5C, 1C y 2C con la potencia del cargador" >> $LOG
cd /c/Users/TECNO-MASTER/Desktop/Elmo_ob
powershell -NoProfile -Command "Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','lanzar_det_ob_pmin.ps1','-Casos','1 2 3','-Pmin','1.0' -WindowStyle Hidden" >> $LOG 2>&1
echo "[espera] $(date '+%F %T') lanzado" >> $LOG
