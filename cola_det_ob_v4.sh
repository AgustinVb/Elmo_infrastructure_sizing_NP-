#!/bin/bash
# Casos Teniente (DET) multiaño, OB, caso red (P_red), Bateria_482, costo fijo, tasas de carga
# 0,5C / 1C / 2C. Datos en data/Resultados_finales_tesis/DET (armados por armar_datos_det.py
# sobre la plantilla Mina_modelo_v4: plan DET de 14 años y 8 LHD con el regimen subido a
# 30.000 t/dia, consumo WP2, degradacion y cargadores de la mina modelo).
#
# Mismo esquema que DCH (cola_dch_ob_v4.sh, que es la que corre; esto solo fija el caso).
# Decisiones de la usuaria (2026-11-18) que cambian respecto de DCH:
#   - pausas DET reales: --free_charging SIN --free_maintenance (mantenciones DET sin operar
#     ni cargar; carga libre fuera de ellas). La mina modelo usa ademas --free_maintenance;
#   - 2 dias representativos por año (15 y 196), en las dos tecnologias;
#   - 14 años; mejorar_ub pasada 2 en los años 5-11 (6 a 8 LHD).
#   - esquema NORMAL (sin --autonomous_mode, decision 2026-11-18): en la colacion el LHD solo
#     carga o esta detenido;
#   - precio de la energia de Teniente (0,0876 USD/kWh plano).
#   - esquema de detenciones NUEVO (--pause_scheme det_v2, 2026-11-18): por dia 3 colaciones +
#     salida de turno de 64 min, 6 mantenciones de 32/48 min, 3 despejes de 56 min, 840 min
#     operativos (_PAUSAS_DET_V2 en functions.py; det sigue siendo el de la mina modelo).
# Orden 0,5C, 1C, 2C: primero asegurar un caso en cada tecnologia (cola de swap en paralelo).
#
#   bash cola_det_ob_v4.sh              # ronda 1, los 3 casos
#   bash cola_det_ob_v4.sh 2 3          # solo algunos casos
#   RONDA=2 bash cola_det_ob_v4.sh      # ronda 2
cd "$(dirname "$0")"
export PY=${PY:-../Elmo_infrastructure_sizing_NP-/.venv_elmo/Scripts/python.exe}
export DATA=data/Resultados_finales_tesis/DET/Bateria_482/Costo_fijo
export V=${V:-output/Resultados_finales_tesis/DET/casos_finales_v4}
export NY=14 DIAS=2 ETQ=det
export ANIOS_1=1,2,3,4,5,6,7,8,9,10,11,12,13,14 ANIOS_2=${ANIOS_2:-5,6,7,8,9,10,11}
export FLAGS="--free_charging --pause_scheme det_v2"
exec bash cola_dch_ob_v4.sh ${@:-1 2 3}
