#!/bin/bash
# DCH swap propio, evaluaciones cruzadas de diseño (prioridad sobre BAAS 1C y 2C, 2026-11-12):
#   0. espera el final de BAAS 0,5C (lanzado por cola_dch_baas.sh, cuya cola se corto para
#      dar esta prioridad) y le escribe parameters.json y consumer.log
#   1. 0,5C con el diseño de 1C (lshaped_v2): mismos equipos, cargadores de 241 kW. Si es
#      factible, ~5,46 M ajustado contra 6,10 M de la solucion actual de 0,5C
#   2. 1C con el diseño de 2C (lshaped): 1 bateria por estacion; probabilidad baja
#   3. BAAS 1C y 2C (cola_dch_baas.sh 1C 2C)
# Cada cruzada: recortar_holgada.py --diseno (la inversion de la otra tasa con su operacion
# como semilla) y despues punta, tope, ssee y retrasar. Salida en $V/<destino>/RED/cruzada_<origen>.
# Las cotas de presupuestos (rangos_presupuestos.json) no dependen de los costos ni de gamma:
# se reusan entre RED y RED_BAAS de la misma tasa (ahorra ~1 h por corrida).
#
#   bash cola_dch_bs_cruzada.sh
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
PY=${PY:-.venv_elmo/Scripts/python.exe}
DATA=data/Tesis_final/DCH/Bateria_482/Costo_fijo
V=output/Resultados_finales_tesis/DCH/casos_finales_v4_swap_2d
REG="--n_years 11 --days_per_year 2 --consumption_model wp2 --pause_scheme dch"
HORAS=${HORAS:-3}; JOBS=${JOBS:-11}; T=${T:-300}
LOG=$V/cola_bs_cruzada.log
msg() { echo "[cruzada $1] $(date '+%F %T') $2" | tee -a $LOG; }

post() {   # parameters.json y consumer.log de una solucion: <datos> <solucion>
  [ -d "$2" ] || return
  $PY -u escribir_parameters.py $REG "$1" "$2"
  $PY consumer.py "$2" > "$2/../consumer.log" 2>&1
}

cruzada() {   # <destino> <origen> <solucion origen> <cache de rangos o "">
  dst=$1; org=$2; sol=$3; cache=$4
  R=$V/$dst/RED/cruzada_$org
  if grep -aq 'FINAL: UB' $R.log 2>/dev/null; then
    msg $dst "ya terminada, se salta: $(grep -a 'FINAL' $R.log | tail -1)"
    return
  fi
  mkdir -p $R
  if [ -n "$cache" ] && [ -f "$cache" ] && [ ! -f $R/rangos_presupuestos.json ]; then cp "$cache" $R/; fi
  # Hasta 3 intentos: este equipo tiene caidas por access violation (CPU inestable, ver
  # memoria del proyecto) que no son del codigo; se reintenta solo si el log no llego a FINAL.
  for intento in 1 2 3; do
    msg $dst "diseño de $org ($sol), $HORAS h, intento $intento"
    [ -f $R.log ] && mv $R.log $R.intento_$(date +%H%M).log
    $PY -u recortar_holgada.py --data_folder $DATA/$dst/RED $REG --solucion $sol --diseno \
        --por_estacion --grupos 'station_1|station_2|station_3' --movs punta,tope,ssee,retrasar \
        --t $T --gap 0.01 --horas $HORAS --jobs $JOBS --out $R > $R.log 2>&1
    grep -aq 'FINAL' $R.log && break
    msg $dst "sin FINAL: $(grep -a 'Error\|exception' $R.log | head -1)"
  done
  msg $dst "fin: $(grep -a 'FINAL' $R.log | tail -1)"
  post $DATA/$dst/RED $R/solucion
}

# 0. BAAS 0,5C
msg 05C_BAAS "esperando el final de BAAS 0,5C"
until grep -aq 'FINAL' $V/05C/RED_BAAS/baas.log; do sleep 60; done
sleep 60
msg 05C_BAAS "fin: $(grep -a 'FINAL' $V/05C/RED_BAAS/baas.log | tail -1)"
post $DATA/05C/RED_BAAS $V/05C/RED_BAAS/baas/solucion
echo "[baas 05C] $(date '+%F %T') fin: $(grep -a 'FINAL' $V/05C/RED_BAAS/baas.log | tail -1)" >> $V/cola_baas.log

# 1 y 2. Cruzadas de swap propio
cruzada 05C 1C $V/1C/RED/lshaped_v2/solucion $V/05C/RED_BAAS/baas/rangos_presupuestos.json
cruzada 1C 2C $V/2C/RED/lshaped/solucion ""

# 3. BAAS 1C (con las cotas de la cruzada 1C) y 2C
mkdir -p $V/1C/RED_BAAS/baas
if [ -f $V/1C/RED/cruzada_2C/rangos_presupuestos.json ] && [ ! -f $V/1C/RED_BAAS/baas/rangos_presupuestos.json ]; then
  cp $V/1C/RED/cruzada_2C/rangos_presupuestos.json $V/1C/RED_BAAS/baas/
fi
msg BAAS "sigue con cola_dch_baas.sh 1C 2C"
bash cola_dch_baas.sh 1C 2C
msg fin "cola terminada"
