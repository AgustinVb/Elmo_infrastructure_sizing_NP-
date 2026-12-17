#!/bin/bash
# Campaña final de la mina modelo (8 casos, OB y battery swapping) con el modelo de
# reemplazo por COHORTES (2026-12-16), esquema hibrido del experimento de algoritmos
# (cola_tesis_experimento.sh), para correr en el servidor (r640-01, 2 sockets).
#
# Cambios del modelo respecto de casos_finales_traccion (acordados con la usuaria):
#   1. OB: potencia minima de carga 0,9 x nominal en TODOS los intervalos de carga
#      (ELMO_POT_MIN_CARGA, 0,9 por defecto).
#   3. Descuento: inversion y reemplazos al INICIO del año (1/(1+r)^(pos-1)); la
#      operacion al final; los valores residuales al final del horizonte.
#   4. Valor residual de las baterias, lineal en la capacidad entre 50 USD/kWh (segunda
#      vida, 24.100 USD) y una nueva (299.000 USD): al reemplazar, al salir con su LHD y
#      al final del horizonte. Las baterias originales de los LHD se cobran al entrar.
#      Reemplazo por cohortes (ELMO_COHORTES=1): cada cohorte con su capacidad y su
#      reemplazo; operacion y ciclos con la mas gastada.
#
# Esquema por trabajo (12 h en total, gap 1 %):
#   BS: corte de cargas -> Nested Benders iteracion 0 (cota operacional + trayectoria
#       reparada con la DP) -> L-shaped desde ese incumbente (las horas que queden) ->
#       validacion en el monolitico -> parameters + consumer + desglose_costos.
#   OB: Nested Benders 1 iteracion (cota operacional + primer forward) -> L-shaped ->
#       validacion en el monolitico -> parameters + consumer + desglose_costos.
# Todo con cohortes (ELMO_COHORTES=1), tambien el Nested Benders (2026-12-17: bloques
# anuales con las cohortes de su año y su capacidad como estado entre años): los tres
# algoritmos optimizan el mismo modelo, y el L-shaped verifica que el incumbente del NB
# cueste en el monolitico lo mismo que reporto el NB (--ub_esperado). El corte de cargas
# por LHD se calcula sin cohortes (solo usa la capacidad sin reemplazo de la cohorte mas
# antigua, que con la flota constante de la mina modelo sigue viva todo el horizonte).
#
# Dos ranuras (una por socket, taskset) toman trabajos de una cola compartida, los
# largos primero. Cada paso se reintenta hasta 3 veces si el proceso muere (codigo
# distinto de 0 y 1); el codigo 1 es un aborto propio y no se reintenta. Si la campaña
# entera se cae (reinicio del servidor), relanzarla con el mismo comando: salta lo que
# ya termino (marca FIN por trabajo) y retoma el paso pendiente.
#
#   nohup bash campana_cohortes.sh > campana_cohortes.out 2>&1 &
#   TRABAJOS="BS:8 OB:8" bash campana_cohortes.sh       # solo algunos trabajos
#   RANURAS=A bash campana_cohortes.sh                  # un solo socket
#   tail -f output/Resultados_finales_tesis/Mina_modelo/casos_finales_cohortes/campana.log
#   cat     output/Resultados_finales_tesis/Mina_modelo/casos_finales_cohortes/resumen.txt
cd "$(dirname "$0")"
SW=$(pwd); OB=${OB:-$SW/../Elmo_ob}
PY=${PY:-$HOME/miniconda3/envs/py310/bin/python}
V=${V:-output/Resultados_finales_tesis/Mina_modelo/casos_finales_cohortes}   # en los dos repos
DATA_SW=data/Tesis_final/Mina_modelo_v4
DATA_OB=data/Resultados_finales_tesis/Mina_modelo_v4
HORAS=${HORAS:-12}; GAP=${GAP:-0.01}; CPU_LS=${CPU_LS:-28}; MIN_LS=${MIN_LS:-2}
CPU_A=${CPU_A:-0-62:2}; CPU_B=${CPU_B:-1-63:2}          # NUMA node0 / node1
RANURAS=${RANURAS:-A B}
# Los largos primero (escalada, 2C/1C), para que no queden solos al final.
TRABAJOS=${TRABAJOS:-"BS:5 OB:5 BS:4 OB:4 BS:8 OB:8 BS:7 OB:7 BS:2 OB:2 BS:6 OB:6 BS:3 OB:3 BS:1 OB:1"}

export PYTHONIOENCODING=utf-8
# Convenciones del modelo: las por defecto (ver functions.py). ELMO_COHORTES se activa
# en cada paso (NB, L-shaped, validacion y post-proceso), no en el corte de cargas.
unset ELMO_COHORTES ELMO_INVERSION_FIN_ANIO ELMO_SEGUNDA_VIDA_USD_KWH ELMO_POT_MIN_CARGA ELMO_CARGA_MIN

# Numeracion de la tesis (cola_tesis_swap.sh / cola_tesis_ob_v4.sh). BS 4 y 5: con 1C si
# el NB no encuentra solucion con 0,5C. OB 4 y 5 son 1C (como en las campañas anteriores).
SW_CASOS=(
  "Produccion_base/zona_norte/05C/RED"
  "Produccion_base/zona_norte/05C/RED_GEN_BESS"
  "Produccion_base/zona_norte/05C/RED_GEN"
  "Produccion_escalada20/zona_norte/05C/RED|alt:Produccion_escalada20/zona_norte/1C/RED"
  "Produccion_escalada20/zona_norte/05C/RED_GEN_BESS|alt:Produccion_escalada20/zona_norte/1C/RED_GEN_BESS"
  "Produccion_base/zona_centro/05C/RED_GEN_BESS"
  "Produccion_base/zona_norte/1C/RED_GEN_BESS"
  "Produccion_base/zona_norte/2C/RED_GEN_BESS"
)
OB_CASOS=(
  "Produccion_base/zona_norte/05C/P_red"
  "Produccion_base/zona_norte/05C/P_red_gen_bat"
  "Produccion_base/zona_norte/05C/P_red_gen"
  "Produccion_escalada20/zona_norte/1C/P_red"
  "Produccion_escalada20/zona_norte/1C/P_red_gen_bat"
  "Produccion_base/zona_centro/05C/P_red_gen_bat"
  "Produccion_base/zona_norte/1C/P_red_gen_bat"
  "Produccion_base/zona_norte/2C/P_red_gen_bat"
)
NB_COMUN="--solver gurobi --days_per_year 4 --n_years 10 --free_charging --free_maintenance --block_build_jobs 1 \
  --mode decomposed --gap_tol $GAP --no_monolithic_lp_bound --block_mip_focus 1 \
  --solve_timelimit 120 --day_warm_start always --day_timelimit 120 --day_gap 0.05 --day_jobs 4 \
  --polish_each_iter --skip_last_backward --stab_free_every 3 --stabilization box \
  --operational_bound --op_bound_gap 1e-4 --op_bound_timelimit 5400 --stab_center operational"
NB_BS="--max_iter 0 --box_delta_int 2 --cut_type strengthened --strengthened_timelimit 300 \
  --fijar_R op --evaluar_trayectoria_op --reparar_dp"
NB_OB="--max_iter 1 --box_delta_int 1 --strengthen --strengthened_timelimit 300"
FLAGS_OB="--free_charging --free_maintenance"

mkdir -p $SW/$V $OB/$V
LOG=$SW/$V/campana.log
msg() { echo "[cohortes $1] $(date '+%F %T') $2" | tee -a $LOG; }

exec 8> $SW/$V/.campana.lock
if ! flock -n 8; then echo "ya hay una campaña corriendo (lock $SW/$V/.campana.lock)"; exit 1; fi

# gurobi.env (Threads 16 = nucleos fisicos de un socket; Gurobi no respeta taskset): se
# repone mientras dure la campaña y se borra al final.
for r in $SW $OB; do
  if [ -f $r/gurobi.env ] && ! grep -qx "Threads 16" $r/gurobi.env; then
    msg "-" "ABORTO: $r/gurobi.env ya existe con otro contenido"; exit 1
  fi
done
touch $SW/$V/.activa
( while [ -f $SW/$V/.activa ]; do for r in $SW $OB; do [ -f $r/gurobi.env ] || echo "Threads 16" > $r/gurobi.env; done; sleep 30; done ) &

horas_desde() { $PY -c "print(round(($(date +%s) - $1)/3600, 2))"; }

# Un paso con reintentos: hasta 3 veces si el proceso muere (codigo distinto de 0 y 1).
reintentar() {  # reintentar <log> <comando...>
  local LOGF=$1; shift; local k rc
  for k in 1 2 3; do
    "$@" > "$LOGF" 2>&1; rc=$?
    [ $rc = 0 ] && return 0
    [ $rc = 1 ] && { msg "$TAG" "$(basename $LOGF): aborto (codigo 1), no se reintenta"; return 1; }
    cp "$LOGF" "$LOGF.murio$k"
    msg "$TAG" "$(basename $LOGF): el proceso murio (codigo $rc, intento $k); se reintenta"
  done
  return 1
}

ub_nb() {  # UB final del NB: swap "termino en ...: UB=1,234.5", OB "NestedBenders...: UB=1234.5"
  [ -f $1 ] || return
  $PY -c "
import re,sys;t=open(sys.argv[1],encoding='utf-8',errors='replace').read()
m=re.findall(r'termino en[^\n]*: UB=([\d,.]+)',t) or re.findall(r'NestedBenders[^\n]*: UB=([\d.]+)',t)
print(m[-1].replace(',','') if m else '')" "$1" | tr -d '\r'
}
campo() {  # campo <json> <clave>
  [ -f $1 ] && $PY -c "import json,sys;v=json.load(open(sys.argv[1])).get(sys.argv[2]);print('' if v is None else repr(v))" "$1" "$2" | tr -d '\r'
}

# NB (con cohortes). Devuelve 0 si dejo incumbente.
nb() {  # nb <T> <repo> <datos> <R> <cpus>
  local T=$1 REPO=$2 DAT=$3 R=$4 CPUS=$5
  if [ -n "$(ub_nb $R/benders.log)" ] && [ -f $R/benders/X.json ]; then return 0; fi
  local t0=$(date +%s)
  mkdir -p $R/benders
  if [ $T = BS ] && [ ! -f $R/corte_cargas_lhd.json ]; then
    msg "$TAG" "corte de cargas por LHD"
    (cd $REPO && taskset -c $CPUS $PY -u corte_cargas_op.py --data_folder $DAT --n_years 10 \
        --out $R/corte_cargas_lhd.json --tmp $R/_corte_cargas_op) > $R/corte_cargas_op.log 2>&1
    rm -rf $R/_corte_cargas_op
  fi
  local EXTRA=$NB_OB
  if [ $T = BS ]; then
    EXTRA=$NB_BS
    if [ -f $R/corte_cargas_lhd.json ]; then EXTRA="$EXTRA --corte_cargas_lhd $R/corte_cargas_lhd.json"
    else msg "$TAG" "corte_cargas_op fallo (ver corte_cargas_op.log): NB sin el corte"; fi
  fi
  msg "$TAG" "Nested Benders ($([ $T = BS ] && echo 'iteracion 0 + DP' || echo '1 iteracion'), con cohortes)"
  reintentar $R/benders.log bash -c "cd $REPO && ELMO_COHORTES=1 taskset -c $CPUS $PY -u setup.py --data_folder $DAT \
      --output_folder $R/benders --max_hours $HORAS $NB_COMUN $EXTRA"
  echo $(horas_desde $t0) > $R/nb_horas.txt
  [ -n "$(ub_nb $R/benders.log)" ] && [ -f $R/benders/X.json ]
}

correr() {  # correr <BS|OB> <n> <cpus>
  local T=$1 n=$2 CPUS=$3 c REPO DAT R alt="" caso
  if [ $T = BS ]; then c=${SW_CASOS[$((n-1))]}; REPO=$SW; else c=${OB_CASOS[$((n-1))]}; REPO=$OB; fi
  [ -z "$c" ] && { msg "$T $n" "no existe el caso"; return; }
  caso=${c%%|*}; [[ "$c" == *"|alt:"* ]] && alt=${c##*|alt:}
  # BS 4/5: si la alternativa ya se uso, seguir con ella.
  [ -n "$alt" ] && [ -f $REPO/$V/$caso/USAR_ALT ] && caso=$alt
  while :; do
    R=$REPO/$V/$caso; TAG="$T $n $caso"
    if [ $T = BS ]; then DAT=$DATA_SW/$caso; else DAT=$DATA_OB/$caso; fi
    if [ -f $R/FIN ]; then msg "$TAG" "ya hecho, se salta: $(cat $R/FIN)"; return; fi
    mkdir -p $R
    msg "$TAG" "inicio (cpus $CPUS)"
    if ! nb $T $REPO $DAT $R $CPUS; then
      if [ -n "$alt" ] && [ "$caso" != "$alt" ]; then
        msg "$TAG" "el NB no encontro solucion: se corre la alternativa $alt"
        touch $R/USAR_ALT; caso=$alt; continue
      fi
      msg "$TAG" "el NB no dejo solucion (ver benders.log): se salta"; return
    fi
    break
  done
  local ub=$(ub_nb $R/benders.log) nbh=$(cat $R/nb_horas.txt 2>/dev/null || echo 0)
  local cap=$(grep -ao 'cotas impuestas al anio 1: station_1: >= [0-9]*' $R/benders.log | tail -1 | grep -o '[0-9]*$')
  local resto=$($PY -c "print(round(max($MIN_LS, $HORAS - $nbh), 2))")
  local FL=""; [ $T = OB ] && FL=$FLAGS_OB

  # L-shaped desde el incumbente del NB (mismo modelo: compara su costo con --ub_esperado).
  if [ ! -f $R/lshaped/resumen.json ]; then
    msg "$TAG" "NB: UB $ub ($nbh h); L-shaped $resto h, capacidad station_1>=${cap:-1}"
    mkdir -p $R/lshaped
    reintentar $R/lshaped.log bash -c "cd $REPO && ELMO_COHORTES=1 taskset -c $CPUS $PY -u lshaped.py \
        --data_folder $DAT $FL --n_years 10 --solucion $R/benders --ub_esperado $ub --out $R/lshaped \
        --horas $resto --gap $GAP --cpu $CPU_LS --capacidad station_1=${cap:-1}"
  fi
  local sol=$R/lshaped/solucion ubf=$(campo $R/lshaped/resumen.json ub_final)
  if [ ! -d $sol ] || [ -z "$ubf" ]; then msg "$TAG" "el L-shaped no dejo solucion/ ni resumen.json (ver lshaped.log)"; return; fi

  # Validacion en el monolitico (las dos ramas tienen --solo_validar) y post-proceso, con cohortes.
  local val="-"
  if [ $T = BS ]; then
    (cd $REPO && ELMO_COHORTES=1 taskset -c $CPUS $PY -u lshaped.py --data_folder $DAT --n_years 10 --solucion $sol \
        --ub_esperado $ubf --out $R/lshaped/validacion --solo_validar --cpu 4) > $R/lshaped/validacion.log 2>&1
  else
    (cd $REPO && ELMO_COHORTES=1 taskset -c $CPUS $PY -u lshaped.py --data_folder $DAT $FL --n_years 10 --solucion $sol \
        --ub_esperado $ubf --out $R/lshaped/validacion --solo_validar --cpu 4) > $R/lshaped/validacion.log 2>&1
  fi
  val=$(grep -a 'VALIDADA\|ABORTA' $R/lshaped/validacion.log | tail -1 | cut -c1-120)
  if [ $T = BS ]; then
    (cd $REPO && ELMO_COHORTES=1 $PY -u escribir_parameters.py --n_years 10 $DAT $sol) > $R/escribir_parameters.log 2>&1
    (cd $REPO && ELMO_COHORTES=1 $PY -u desglose_costos.py --n_years 10 $DAT $sol) > $R/desglose_costos.log 2>&1
  else
    (cd $REPO && ELMO_COHORTES=1 $PY -u escribir_parameters.py --data_folder $DAT $FL $sol) > $R/escribir_parameters.log 2>&1
    (cd $REPO && ELMO_COHORTES=1 $PY -u desglose_costos.py --data_folder $DAT $FL $sol) > $R/desglose_costos.log 2>&1
  fi
  (cd $REPO && ELMO_COHORTES=1 $PY consumer.py $sol) > $R/consumer.log 2>&1
  local fin=$(grep -a '\[LS\] FINAL' $R/lshaped.log | tail -1 | cut -c1-160)
  echo "$fin | NB $ub ($nbh h) | validacion: $val" > $R/FIN
  msg "$TAG" "FIN: $(cat $R/FIN)"
  resumen > /dev/null
}

resumen() {
  {
    echo "== Campaña cohortes, mina modelo ($(date '+%F %T')); HORAS $HORAS, gap $GAP"
    printf "%-3s %-2s %-48s %14s %14s %8s %14s %7s %s\n" T n caso UB_LS LB gap costo_modelo horas validacion
    local T n c caso R alt
    for T in BS OB; do
      for n in 1 2 3 4 5 6 7 8; do
        if [ $T = BS ]; then c=${SW_CASOS[$((n-1))]}; R=$SW; else c=${OB_CASOS[$((n-1))]}; R=$OB; fi
        caso=${c%%|*}; alt=""; [[ "$c" == *"|alt:"* ]] && alt=${c##*|alt:}
        [ -n "$alt" ] && [ -f $R/$V/$caso/USAR_ALT ] && caso=$alt
        R=$R/$V/$caso
        local rs=$R/lshaped/resumen.json cm=$R/lshaped/solucion/costos_modelo.json
        if [ ! -f $rs ]; then printf "%-3s %-2s %-48s %s\n" $T $n $caso "$([ -f $R/benders.log ] && echo 'en curso / sin L-shaped' || echo pendiente)"; continue; fi
        $PY - "$rs" "$cm" "$T" "$n" "$caso" "$(grep -a 'VALIDADA\|ABORTA' $R/lshaped/validacion.log 2>/dev/null | tail -1 | grep -o 'VALIDADA\|ABORTA')" <<'EOF'
import json, os, sys
rs, cm, T, n, caso, val = sys.argv[1:7]
r = json.load(open(rs))
tot = json.load(open(cm))["total"] if os.path.exists(cm) else float("nan")
ub, lb, gap = r.get("ub_final"), r.get("lb_final"), r.get("gap_final")
f = lambda v: f"{v:14,.0f}" if isinstance(v, (int, float)) and abs(v) < 1e20 else f"{'-':>14}"
print(f"{T:3s} {n:2s} {caso:48s} {f(ub)} {f(lb)} {(100*gap if gap is not None else float('nan')):7.3f}% {f(tot)} "
      f"{r.get('tiempo_total_s', 0)/3600:7.2f} {val or '-'}")
EOF
      done
    done
  } | tr -d '\r' > $SW/$V/resumen.txt
  cat $SW/$V/resumen.txt
}

# Cola compartida: cada ranura toma el siguiente trabajo libre (flock sobre un contador).
read -r -a LISTA <<< "$(echo $TRABAJOS)"
echo 0 > $SW/$V/.siguiente
ranura() {  # ranura <nombre> <cpus>
  local nom=$1 cpus=$2 i
  while true; do
    i=$( (flock 9; k=$(cat $SW/$V/.siguiente); echo $((k+1)) > $SW/$V/.siguiente; echo $k) 9> $SW/$V/.cola.lock )
    [ $i -ge ${#LISTA[@]} ] && break
    IFS=: read -r T N <<< "${LISTA[$i]}"
    correr $T $N $cpus
  done
  msg "$nom" "ranura terminada"
}

msg "inicio" "ranuras $RANURAS | ${#LISTA[@]} trabajos: ${LISTA[*]} | $HORAS h por trabajo, gap $GAP | swap $(git -C $SW log -1 --format=%h), OB $(git -C $OB log -1 --format=%h)"
PIDS=""
for r in $RANURAS; do
  [ $r = A ] && { ranura A $CPU_A & PIDS="$PIDS $!"; }
  [ $r = B ] && { ranura B $CPU_B & PIDS="$PIDS $!"; }
done
wait $PIDS
rm -f $SW/$V/.activa
sleep 1
rm -f $SW/gurobi.env $OB/gurobi.env
resumen | tee -a $LOG
msg "fin" "campaña terminada (gurobi.env borrados); resumen en $SW/$V/resumen.txt"
