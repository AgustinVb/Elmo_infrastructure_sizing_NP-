#!/bin/bash
# DCH swap 1C: segundo intento de la prueba del gap (2026-11-13), dentro del tope de
# cola_dch_gap.sh (09:12). Los cortes de capacidad de 1C salieron triviales (N >= 1):
# con 1 bateria una estacion opera si las otras producen mas. Lo que falta es el acople
# entre estaciones, que da el corte de produccion:
#   1. cortes_capacidad.py --produccion N_batteries:1-2 en los años 5-8: lo mas que
#      produce cada estacion con n baterias (cota MILP con todo lo demas libre, valida);
#   2. lshaped.py --cortes_capacidad --corte_produccion desde la solucion actual (misma
#      configuracion que lshaped_v2, sin la mejora final de la UB), hasta el tope.
#
#   bash cola_dch_gap_1c.sh
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
PY=${PY:-.venv_elmo/Scripts/python.exe}
DATA=data/Tesis_final/DCH/Bateria_482/Costo_fijo
V=output/Resultados_finales_tesis/DCH/casos_finales_v4_swap_2d
REG="--n_years 11 --days_per_year 2 --consumption_model wp2 --pause_scheme dch"
LOG=$V/cola_gap.log
FIN=$(date -d '2026-11-13 09:12:04' +%s)
R=$V/1C/RED
SOL=$R/lshaped_v2/solucion
msg() { echo "[gap 1C prod] $(date '+%F %T') $1" | tee -a $LOG; }

con_tope() {   # con_tope <segundos> <log> <comando...>: al tope mata todo el arbol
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

# 1. Tabla de produccion (hasta 1 h 45 min)
for intento in 1 2; do
  msg "tabla de produccion N_batteries 1-2, año 7, b_bar 482/440/400 (intento $intento)"
  con_tope 6300 $R/corte_produccion.log $PY -u cortes_capacidad.py --data_folder $DATA/1C/RED $REG \
      --produccion N_batteries:1-2 --anios 7 --niveles_bbar 482,440,400 --t 600 --foco 3 --jobs 6 --cpu 16 \
      --out $R/corte_produccion.json
  grep -aq 'listo' $R/corte_produccion.log && break
  msg "sin terminar: $(grep -a 'Traceback\|Error\|tope' $R/corte_produccion.log | tail -1)"
done
grep -a "meta .* cota por estacion" $R/corte_produccion.log | tee -a $LOG
[ -f $R/corte_produccion.json ] || { msg "sin tabla de produccion, fin"; exit 0; }

# 2. L-shaped con los cortes de capacidad y de produccion, hasta el tope
UB=$($PY -c "import json; print(repr(json.load(open('$SOL/../resumen.json'))['ub_final']))")
for intento in 1 2; do
  RESTA=$((FIN - $(date +%s) - 300))
  [ $RESTA -lt 3600 ] && { msg "queda menos de 1 h, no se corre el L-shaped"; break; }
  HORAS=$($PY -c "print(max(0.5, ($RESTA - 5400) / 3600))")
  msg "L-shaped con cortes de capacidad y produccion (UB $UB), B&C $HORAS h, tope $RESTA s, intento $intento"
  con_tope $RESTA $R/lshaped_cap.log $PY -u lshaped.py --data_folder $DATA/1C/RED $REG --solucion $SOL \
      --ub_esperado $UB --cortes_capacidad $R/cortes_capacidad.json --corte_produccion $R/corte_produccion.json \
      --mejora "" --horas $HORAS --jobs 8 --cpu 16 --hilos_maestro 4 --out $R/lshaped_cap
  grep -aq '\[LS\] Fase 1\|\[LS\] FINAL\|ABORTA' $R/lshaped_cap.log && break
  msg "fallo al inicio: $(grep -a 'Error' $R/lshaped_cap.log | tail -1)"
done
msg "fin: $(grep -a '\[LS\] cortes de capacidad\|\[LS\] Fase 1\|\[LS\] FINAL\|ABORTA\|tope' $R/lshaped_cap.log | tail -3 | tr '\n' ' ')"
