#!/bin/bash
# DCH swap 0,5C y 1C: prueba de 6 h para subir la cota inferior (gaps de 15,5 y 13,9 %),
# 2026-11-13. La relajacion del L-shaped compra pocas baterias y cargadores porque no ve
# el calce horario de los swaps; los cortes de capacidad lo corrigen con pruebas exactas.
#   1. cortes_capacidad.py (las dos tasas en paralelo, hasta 2 h): por estacion y año,
#      N[k,y] >= n+1 si con n baterias / cargadores / naves no hay operacion entera con
#      todo lo demas libre (MILP INFACTIBLE). Empieza por los años de mas produccion y
#      guarda los cortes a medida que los prueba.
#   2. lshaped.py --cortes_capacidad desde la solucion actual (la misma configuracion que
#      lshaped_v2, cuya LB es la de hoy), sin la mejora final de la UB: solo interesa la
#      LB. Corre con el tiempo que quede; la LB de la Fase 1 queda en el log aunque se
#      corte antes.
# Espera el FINAL de BAAS 2C para no competir por la CPU. Tope total: 6 h desde ahi.
#
#   bash cola_dch_gap.sh
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
PY=${PY:-.venv_elmo/Scripts/python.exe}
DATA=data/Tesis_final/DCH/Bateria_482/Costo_fijo
V=output/Resultados_finales_tesis/DCH/casos_finales_v4_swap_2d
REG="--n_years 11 --days_per_year 2 --consumption_model wp2 --pause_scheme dch"
LOG=$V/cola_gap.log
msg() { echo "[gap $1] $(date '+%F %T') $2" | tee -a $LOG; }

# con_tope <segundos> <log> <comando...>: corre el comando y al tope mata TODO su arbol
# (el python.exe del venv es un lanzador que abre otro proceso: timeout solo mataria
# el lanzador y el calculo seguiria).
con_tope() {
  s=$1; log=$2; shift 2
  "$@" > "$log" 2>&1 &
  p=$!
  ( sleep $s
    if kill -0 $p 2>/dev/null; then
      w=$(cat /proc/$p/winpid 2>/dev/null)
      [ -n "$w" ] && taskkill //F //T //PID $w > /dev/null 2>&1
      echo "[tope] $(date '+%F %T') cortado a los $s s" >> "$log"
    fi ) &
  wd=$!
  wait $p
  kill $wd 2>/dev/null
}

msg inicio "esperando el final de BAAS 2C"
until grep -aq 'FINAL' $V/2C/RED_BAAS/baas.log 2>/dev/null; do sleep 60; done
T0=$(date +%s); FIN=$((T0 + 6 * 3600))
msg inicio "BAAS 2C terminado; tope $(date -d @$FIN '+%F %T')"

# 1. Cortes de capacidad (hasta 2 h)
cap() {
  t=$1; R=$V/$t/RED
  [ -f $R/cortes_capacidad.log ] && mv $R/cortes_capacidad.log $R/cortes_capacidad.$(date +%H%M).log
  msg $t "cortes de capacidad"
  con_tope 7200 $R/cortes_capacidad.log $PY -u cortes_capacidad.py --data_folder $DATA/$t/RED $REG \
      --t 600 --jobs 8 --cpu 16 --out $R/cortes_capacidad.json
  msg $t "cortes: $(grep -a 'listo\|Traceback\|Error' $R/cortes_capacidad.log | tail -1)"
  $PY -c "import json; d=json.load(open('$R/cortes_capacidad.json')); c=d['cortes']; \
print('bloques', d.get('bloques_hechos','todos'), '| cortes >= 2:', {k: v for k, v in c.items() if v >= 2})" \
      2>&1 | tee -a $LOG
}
cap 05C &
sleep 30
cap 1C &
wait

# 2. L-shaped con los cortes, con el tiempo que quede
ls_cap() {
  t=$1; sol=$2; R=$V/$t/RED
  [ -f $R/cortes_capacidad.json ] || { msg $t "sin cortes, no se corre el L-shaped"; return; }
  UB=$($PY -c "import json; d=json.load(open('$sol/../resumen.json')); print(repr(d.get('ub_final', d.get('ub'))))")
  RESTA=$((FIN - $(date +%s) - 300))
  HORAS=$($PY -c "print(max(0.5, ($RESTA - 5400) / 3600))")
  msg $t "L-shaped con cortes desde $sol (UB $UB), B&C $HORAS h, tope $RESTA s"
  con_tope $RESTA $R/lshaped_cap.log $PY -u lshaped.py --data_folder $DATA/$t/RED $REG --solucion $sol \
      --ub_esperado $UB --cortes_capacidad $R/cortes_capacidad.json --mejora "" --horas $HORAS \
      --jobs 8 --cpu 16 --hilos_maestro 4 --out $R/lshaped_cap
  msg $t "fin: $(grep -a '\[LS\] cortes de capacidad\|\[LS\] Fase 1\|\[LS\] FINAL\|ABORTA\|Traceback' $R/lshaped_cap.log | tail -3 | tr '\n' ' ')"
}
ls_cap 05C $V/05C/RED/recorte_macro/solucion &
sleep 30
ls_cap 1C $V/1C/RED/lshaped_v2/solucion &
wait
msg fin "cola terminada (antes: LB 0,5C 5.402.526 / 1C 5.418.602)"
