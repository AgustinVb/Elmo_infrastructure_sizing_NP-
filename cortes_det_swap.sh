#!/bin/bash
# Cortes de capacidad de Teniente swap (cortes_capacidad.py) para las tasas dadas, con tope.
# Pedido de la usuaria (2026-11-19) para 1C y 2C: en el 0,5C la Fase 2 del L-shaped pasaba
# horas evaluando planes del maestro con 2 naves en los años pico que no tienen operacion
# entera (con naves compartidas, una nave que carga no atiende swaps, y la relajacion no lo
# ve). cortes_capacidad.py prueba por año y dia, con todo lo demas libre, que con N = n
# baterias / cargadores / naves el MILP del dia es INFACTIBLE, y deja N[k,y] >= n+1 como
# cota del maestro (lshaped.py --cortes_capacidad). Guarda los cortes a medida que los
# prueba, asi que los que alcance antes del tope valen igual.
#
# Mismo regimen que cola_det_swap.sh (det_v2, normal, mantencion real, naves compartidas).
# Marca $R/cortes_capacidad.hecho cuando termina o llega al tope: la cola no lo repite.
#
#   bash cortes_det_swap.sh 1C 2C
#   CAP_SEG=3600 bash cortes_det_swap.sh 2C
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
export ELMO_NAVES_COMPARTIDAS=1
export ELMO_NAVES_SIN_CARGADOR=1   # naves de solo swap sin cargador (2026-11-20)
PY=${PY:-.venv_elmo/Scripts/python.exe}
DATA=data/Tesis_final/DET/Bateria_482/Costo_fijo
V=${V:-output/Resultados_finales_tesis/DET/casos_finales_v4_swap}
REG="--n_years 14 --days_per_year 2 --consumption_model wp2 --mantencion_det_real --pause_scheme det_v2"
CAP_SEG=${CAP_SEG:-7200}; CAP_T=${CAP_T:-600}; CAP_JOBS=${CAP_JOBS:-8}; CAP_CPU=${CAP_CPU:-16}
LOG=$V/cola_lshaped.log
mkdir -p $V
msg() { echo "[det swap $1] $(date '+%F %T') $2" | tee -a $LOG; }

# con_tope <segundos> <log> <comando...>: al tope mata TODO el arbol (el python.exe del venv
# es un lanzador que abre otro proceso). Igual que cola_dch_gap.sh.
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

for t in "$@"; do
  R=$V/$t/RED; mkdir -p $R
  if [ -f $R/cortes_capacidad.hecho ]; then msg $t "cortes de capacidad ya hechos"; continue; fi
  # Candado: si otro proceso ya los esta calculando (adelantados en paralelo a la cola), se
  # espera a que termine en vez de lanzar otro calculo sobre los mismos archivos.
  CAND=$R/cortes_capacidad.corriendo
  if [ -f $CAND ] && kill -0 $(cat $CAND) 2>/dev/null; then
    msg $t "cortes de capacidad ya corriendo (pid $(cat $CAND)): espero"
    while [ -f $CAND ] && kill -0 $(cat $CAND) 2>/dev/null; do sleep 60; done
    [ -f $R/cortes_capacidad.hecho ] && continue
  fi
  echo $$ > $CAND
  T0=$(date +%s)
  # La CPU bota procesos al armar modelos: hasta 3 intentos dentro del mismo tope.
  for intento in 1 2 3; do
    RESTA=$((CAP_SEG - ($(date +%s) - T0)))
    [ $RESTA -lt 1800 ] && break
    [ -f $R/cortes_capacidad.log ] && mv $R/cortes_capacidad.log $R/cortes_capacidad.$(date +%H%M%S).log
    msg $t "cortes de capacidad, intento $intento (tope $RESTA s, $CAP_T s por MILP)"
    con_tope $RESTA $R/cortes_capacidad.log $PY -u cortes_capacidad.py --data_folder $DATA/$t/RED $REG \
        --p_ssee_max 2400 --anio_pico 8 --t $CAP_T --jobs $CAP_JOBS --cpu $CAP_CPU \
        --out $R/cortes_capacidad.json
    if grep -aq 'listo ->\|^\[tope\]' $R/cortes_capacidad.log; then
      touch $R/cortes_capacidad.hecho; break
    fi
    msg $t "cortes de capacidad: el proceso murio ($(grep -a 'fatal\|Traceback\|Error' $R/cortes_capacidad.log | head -1))"
  done
  [ -f $R/cortes_capacidad.hecho ] || touch $R/cortes_capacidad.hecho
  rm -f $CAND
  msg $t "cortes:$($PY -c "import json; d=json.load(open('$R/cortes_capacidad.json')); c=d.get('cortes', {}); \
print('bloques', d.get('bloques_hechos', 'todos'), '|', {k: v for k, v in c.items() if v >= 1})" 2>&1 | tail -1)"
done
