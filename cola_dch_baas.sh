#!/bin/bash
# Casos DCH BAAS (battery as a service) en SWAP: 0,5C / 1C / 2C, caso red, 11 años, 2 dias por
# año, mismas condiciones que cola_dch_macro.sh (pausas DCH, WP2, macrobloques por estacion).
#
# Datos: <tasa>/RED_BAAS (data/Tesis_final/DCH/armar_datos_baas.py): baterias y cargadores con
# costo 0 (los cubre la cuota) y gamma_coef 0 (degradacion del proveedor). El equipo lo fija el
# proveedor, 1 bateria de estacion y 1 cargador por LHD activo (--baas 1,1): no se optimiza,
# solo se evalua la operacion y se bajan la subestacion y la potencia contratada (ssee, punta).
# La cuota (47.000 USD/mes por LHD activo, menos el 30,9 % de la bateria a bordo para comparar)
# se suma en el postproceso, no esta en el costo del modelo.
#
# Semilla: la solucion propia de cada tasa (la final de resultados_finales_dch.py) da el MIP
# start de la operacion de los LHD y el piso de produccion por estacion; no es incumbente. Sin
# semilla, 0,5C no encontro operacion en (año 7, station_3) en 600 s (2026-11-12).
#
# Por caso: recortar_holgada.py --baas, parameters.json y consumer.log de la solucion.
# Salida en $V/<tasa>/RED_BAAS/baas y baas.log; un caso con 'FINAL: UB' en el log se salta
# (rangos_presupuestos.json queda en baas/ y se reusa al re-correr).
#
#   bash cola_dch_baas.sh               # los 3 casos
#   bash cola_dch_baas.sh 1C 2C         # solo algunos, en ese orden
#   PY=~/miniconda3/envs/py310/bin/python CPU=32 bash cola_dch_baas.sh   # en el servidor
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
PY=${PY:-.venv_elmo/Scripts/python.exe}
DATA=data/Tesis_final/DCH/Bateria_482/Costo_fijo
V=${V:-output/Resultados_finales_tesis/DCH/casos_finales_v4_swap_2d}
HORAS=${HORAS:-8}; JOBS=${JOBS:-11}; T=${T:-300}
CPU_ARG=${CPU:+--cpu $CPU}
REG="--n_years 11 --days_per_year 2 --consumption_model wp2 --pause_scheme dch"
CASOS=${@:-05C 1C 2C}

mkdir -p $V
LOG=$V/cola_baas.log
msg() { echo "[baas $1] $(date '+%F %T') $2" | tee -a $LOG; }

msg inicio "casos $CASOS | $HORAS h por caso, $JOBS en paralelo, $T s por MILP"
for tasa in $CASOS; do
  R=$V/$tasa/RED_BAAS
  case $tasa in
    05C) SOL=$V/05C/RED/recorte_macro/solucion ;;
    1C)  SOL=$V/1C/RED/lshaped_v2/solucion ;;
    2C)  SOL=$V/2C/RED/lshaped/solucion ;;
  esac
  mkdir -p $R
  if grep -aq 'FINAL: UB' $R/baas.log 2>/dev/null; then
    msg $tasa "ya terminado, se salta: $(grep -a 'FINAL' $R/baas.log | tail -1)"
    continue
  fi
  [ -f $R/baas.log ] && mv $R/baas.log $R/baas_$(date +%Y%m%d_%H%M).log
  msg $tasa "diseño BAAS 1,1, semilla $SOL ($HORAS h)"
  $PY -u recortar_holgada.py --data_folder $DATA/$tasa/RED_BAAS $REG \
      --baas 1,1 --solucion $SOL --por_estacion --grupos 'station_1|station_2|station_3' --movs punta,ssee \
      --t $T --gap 0.01 --horas $HORAS --jobs $JOBS $CPU_ARG --out $R/baas 2>&1 | tee $R/baas.log
  msg $tasa "fin: $(grep -a 'FINAL' $R/baas.log | tail -1)"
  if [ -d $R/baas/solucion ]; then
    $PY -u escribir_parameters.py $REG $DATA/$tasa/RED_BAAS $R/baas/solucion
    $PY consumer.py $R/baas/solucion > $R/baas/consumer.log 2>&1
    msg $tasa "parameters.json y consumer.log listos"
  fi
done
msg fin "resumen:"
for tasa in $CASOS; do
  echo "  $tasa: $(grep -a 'FINAL' $V/$tasa/RED_BAAS/baas.log 2>/dev/null | tail -1)" | tee -a $LOG
done
