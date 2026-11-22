#!/bin/bash
# Casos Teniente (DET) multiaño en SWAP (0,5C / 1C / 2C, caso red) con el L-shaped entero
# (lshaped.py), el esquema final de swap de la mina modelo: con 1 estacion la UB inicial sale
# de la DP de degradacion; Fase 1 (maestro continuo y entero, cortes LP), Fase 2
# (branch-and-cut con cortes enteros) y mejorar UB. Despues parameters.json + consumer.log
# de la solucion, que lee el posproceso de la comparacion.
#
# Datos en data/Tesis_final/DET (armar_datos_det_swap.py): plan DET de 14 años y 8 LHD con el
# regimen subido a 30.000 t/dia, produccion, turnos y FleetByYear IGUALES a los de OB, consumo
# WP2, cargadores y degradacion de la mina modelo swap por tasa, estacion swap DET (4 bahias,
# 2 baterias y 2 cargadores por bahia, 2.400 kW) y p_peak 3.000 kW.
#
# Decisiones de la usuaria (2026-11-18), iguales en OB (cola_det_ob_v4.sh de carga_ob_multiaño):
#   - pausas DET reales (--mantencion_det_real): en mantencion el LHD no opera ni hace swap
#     (los cargadores de la estacion siguen cargando); swap libre fuera de ella. La mina
#     modelo deja operar y hacer swap en mantencion;
#   - 2 dias representativos por año (15 y 196);
#   - 14 años, solo red.
#   - esquema NORMAL (sin --autonomous_mode, decision 2026-11-18): en la colacion el LHD solo
#     hace swap o esta detenido;
#   - precio de la energia de Teniente (0,0876 USD/kWh plano).
#   - esquema de detenciones NUEVO (--pause_scheme det_v2, 2026-11-18): por dia 3 colaciones +
#     salida de turno de 64 min, 6 mantenciones de 32/48 min, 3 despejes de 56 min, 840 min
#     operativos (_PAUSAS_DET_V2 en functions.py; det sigue siendo el de la mina modelo).
#   - naves compartidas (ELMO_NAVES_COMPARTIDAS=1, 2026-11-18): una nave carga una bateria O
#     atiende un swap, swaps + baterias cargando <= N_bays (bays_limit_swap en functions.py).
#     Va por entorno: lo hereda todo lo que arma el modelo (L-shaped, sus procesos y
#     escribir_parameters).
#   - naves sin cargador (ELMO_NAVES_SIN_CARGADOR=1, 2026-11-20): se quita bays_le_chargers, una
#     nave puede ser solo de swap. RE-CORRIDA (decision de la usuaria 2026-11-20): orden 1C, 0,5C,
#     2C, en casos_finales_v4_swap_nsc, partiendo de la solucion final de la corrida anterior
#     (INICIO, casos_finales_v4_swap: sigue siendo factible sin la regla) con --solucion y
#     --ub_esperado = su ub_final. Si no se reconstruye (ABORTA) el intento siguiente parte de cero.
#     Si el L-shaped no la mejora no escribe solucion/: se copia la de partida.
# --p_ssee_max 2400: tope de la subestacion del maestro, el p_max_ssee de DET (4 modulos).
#
#   bash cola_det_swap.sh                 # los 3 casos, HORAS h cada uno
#   bash cola_det_swap.sh 2C 1C           # solo algunos, en ese orden
#   HORAS=6 CPU=16 bash cola_det_swap.sh
#   INICIO= bash cola_det_swap.sh         # sin solucion de partida
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
export ELMO_NAVES_COMPARTIDAS=1
export ELMO_NAVES_SIN_CARGADOR=1   # naves de solo swap sin cargador (2026-11-20)
PY=${PY:-.venv_elmo/Scripts/python.exe}
DATA=data/Tesis_final/DET/Bateria_482/Costo_fijo
V=${V:-output/Resultados_finales_tesis/DET/casos_finales_v4_swap_nsc}
INICIO=${INICIO-output/Resultados_finales_tesis/DET/casos_finales_v4_swap}
HORAS=${HORAS:-10}; JOBS=${JOBS:-4}; MAX_IT=${MAX_IT:-8,60}; CPU=${CPU:-16}
REG="--n_years 14 --days_per_year 2 --consumption_model wp2 --mantencion_det_real --pause_scheme det_v2"
CASOS=${@:-1C 05C 2C}

mkdir -p $V
LOG=$V/cola_lshaped.log
msg() { echo "[det swap $1] $(date '+%F %T') $2" | tee -a $LOG; }

msg inicio "casos $CASOS | $HORAS h por caso, $JOBS dias en paralelo, $CPU nucleos, max_it $MAX_IT"
for tasa in $CASOS; do
  R=$V/$tasa/RED; S=$R/lshaped
  mkdir -p $R
  if [ -f $S/resumen.json ]; then
    msg $tasa "L-shaped ya terminado: $(grep -a '\[LS\] FINAL' $R/lshaped.log | tail -1)"
  else
    # Solucion de partida (INICIO): la final de la corrida anterior, con su ub_final.
    SOL0=""; SOLARG=""
    if [ -n "$INICIO" ] && [ -f $INICIO/$tasa/RED/lshaped/resumen.json ] && [ -d $INICIO/$tasa/RED/lshaped/solucion ]; then
      SOL0=$INICIO/$tasa/RED/lshaped/solucion
      UB0=$($PY -c "import json; print(repr(json.load(open('$INICIO/$tasa/RED/lshaped/resumen.json'))['ub_final']))")
      SOLARG="--solucion $SOL0 --ub_esperado $UB0"
    fi
    # La CPU de este equipo bota procesos (access violation), a veces varias veces seguidas
    # mientras arma el modelo: el 2026-11-18 el 0,5C murio 2 veces en 12 min. INTENTOS por tasa.
    for intento in $(seq 1 ${INTENTOS:-6}); do
      msg $tasa "L-shaped intento $intento ($HORAS h)${SOLARG:+, desde $SOL0}"
      $PY -u lshaped.py --data_folder $DATA/$tasa/RED $REG --jobs $JOBS --cpu $CPU --horas $HORAS \
          --max_it $MAX_IT --p_ssee_max 2400 $SOLARG --out $S 2>&1 | tee $R/lshaped.log
      [ -f $S/resumen.json ] && break
      if [ -n "$SOLARG" ] && grep -aq "ABORTA" $R/lshaped.log; then
        msg $tasa "la solucion de partida no se reconstruye: el siguiente intento parte de cero"
        SOLARG=""; SOL0=""
      fi
      msg $tasa "el L-shaped murio sin resumen.json (intento $intento)"
      sello=$(date +%Y%m%d_%H%M%S)
      [ -d $S ] && mv $S $S.fallido_$sello && mv $R/lshaped.log $R/lshaped.fallido_$sello.log
    done
    msg $tasa "fin: $(grep -a '\[LS\] FINAL' $R/lshaped.log | tail -1)"
    # Sin mejora sobre la de partida el L-shaped no escribe solucion/: queda la de partida.
    if [ -f $S/resumen.json ] && [ ! -d $S/solucion ] && [ -n "$SOL0" ]; then
      cp -r $SOL0 $S/solucion && msg $tasa "sin mejora: solucion/ = la de partida ($SOL0)"
    fi
  fi
  if [ -d $S/solucion ] && [ ! -s $S/consumer.log ]; then
    $PY -u escribir_parameters.py $REG $DATA/$tasa/RED $S/solucion 2>&1 | tee -a $LOG
    $PY consumer.py $S/solucion > $S/consumer.log 2>&1
    msg $tasa "parameters.json y consumer.log escritos"
  fi
done
msg fin "resumen:"
for tasa in $CASOS; do
  echo "  $tasa: $(grep -a '\[LS\] FINAL' $V/$tasa/RED/lshaped.log 2>/dev/null | tail -1)" | tee -a $LOG
done
