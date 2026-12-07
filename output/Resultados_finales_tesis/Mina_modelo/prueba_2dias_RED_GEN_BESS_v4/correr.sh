#!/bin/bash
# Prueba: UNA iteracion de Nested Benders (forward + backward) con 2 dias representativos
# (15 y 196) en el caso base norte 05C RED_GEN_BESS de la v4 de swap, con las mismas
# opciones de cola_tesis_swap.sh (cota operacional, corte de cargas por LHD, caja,
# corte fortalecido, start por dias, pulido) salvo --days_per_year 2, --max_iter 1 y sin
# --skip_last_backward (para que la iteracion llegue al backward).
cd "$(dirname "$0")/../../../.."
export PYTHONIOENCODING=utf-8
PY=${PY:-.venv_elmo/Scripts/python.exe}
D=data/Tesis_final/Mina_modelo_v4/Produccion_base/zona_norte/05C/RED_GEN_BESS
R=output/Resultados_finales_tesis/Mina_modelo/prueba_2dias_RED_GEN_BESS_v4
echo "[prueba] $(date '+%F %T') corte de cargas por LHD (2 dias)"
[ -f $R/corte_cargas_lhd.json ] || $PY -u corte_cargas_op.py --data_folder $D --days_per_year 2 \
    --out $R/corte_cargas_lhd.json --tmp $R/_corte_cargas_op > $R/corte_cargas_op.log 2>&1
EXTRA=""; [ -f $R/corte_cargas_lhd.json ] && EXTRA="--corte_cargas_lhd $R/corte_cargas_lhd.json" \
    || echo "[prueba] corte_cargas_op fallo (ver corte_cargas_op.log): Benders sin el corte"
echo "[prueba] $(date '+%F %T') Nested Benders, 1 iteracion"
mkdir -p $R/benders
$PY -u setup.py --data_folder $D --solver gurobi --days_per_year 2 --free_charging --free_maintenance \
    --block_build_jobs 1 --output_folder $R/benders --mode decomposed --n_years 10 --gap_tol 0.01 --max_iter 1 \
    --max_hours 8 --operational_bound --op_bound_gap 1e-4 --op_bound_timelimit 5400 \
    --no_monolithic_lp_bound --stabilization box --stab_center operational --box_delta_int 1 \
    --cut_type strengthened --strengthened_timelimit 300 --block_mip_focus 1 --solve_timelimit 120 \
    --day_warm_start always --day_timelimit 120 --day_gap 0.05 --day_jobs 4 \
    --polish_each_iter $EXTRA > $R/benders.log 2>&1
echo "[prueba] $(date '+%F %T') fin (codigo $?)"
