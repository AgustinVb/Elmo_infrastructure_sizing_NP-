import pyomo.environ as pyo
import json
import math
import os
import pandas as pd
import numpy as np
import time
import re
from pyomo.environ import quicksum, value

# Tamanio del modulo de subestacion, en kW. La potencia instalada no es una
# magnitud libre: se compra en modulos de este tamanio, asi que la capacidad de
# la nave k es P_SSEE_STEP * n_ssee_k[k] con n_ssee_k entera.
#
# Es el MISMO paso que usa la rama carga_ob_multianio, y esa es la razon de
# fondo: si cada modelo comprara subestacion con una granularidad distinta --
# alla 500 kW, aca p_charger -- uno de los dos podria ajustar su capacidad mas
# fino y desperdiciar menos, y esa ventaja vendria de como modelamos y no de la
# tecnologia. Comparar swap contra carga on board exige la misma granularidad de
# inversion en los dos.
#
# Reemplaza a N_max_k, que expresaba la capacidad como un conteo de baterias
# cargando en paralelo (paso = p_charger). El corte de factibilidad de la
# descomposicion sigue funcionando igual: n_ssee_k tambien es entera, asi que el
# redondeo de Chvatal-Gomory se aplica sin cambios.
P_SSEE_STEP = 500.0

# Corte de redondeo entero sobre las CARGAS del dia (min_charges_cut, ver
# ConstraintRules.min_charges_n):
#
#     sum_{k, t < tf} X_ini[k, y, d, t]  >=  n_min[y, d]
#               n_min[y, d] = ceil( E_min[y, d] / E_swap )
#
# POR QUE. Cada carga es una bateria completa (p_charger durante t_charge
# intervalos) y es TODO el costo operativo del dia. En la relajacion lineal las
# cargas son divisibles: en Mina_modelo (año 4) el LP hace 16,35 cargas por dia
# y el entero no menos de 17. Ni los cortes de Gurobi ni 60.000 nodos de B&B
# mueven la cota del dia (queda en el LP de la raiz); con este corte la cota
# operacional de 4 años sube de 1.797.007 a 1.824.373.
#
# Activo por defecto. Se apaga con la variable de entorno
# ELMO_SIN_CORTE_CARGAS=1 (setup.py --sin_corte_cargas), para comparar con
# corridas anteriores. Por entorno y no por argumento: asi lo respetan todos los
# constructores del modelo -- OptModel, el monolitico del driver (cotas LP y
# operacional), los bloques anuales y los diarios -- y los procesos hijos.
def corte_cargas_activo():
    return os.environ.get("ELMO_SIN_CORTE_CARGAS", "0") not in ("1", "true", "True")


# PIPELINE DE CARGA CICLICO (2026-10-22, decision de la usuaria; ver
# notas_convencion_estacion.md sec. 3.3). El dia modelado va de 08:30 a 08:30 y
# se repite: la bateria de cada LHD y el inventario de cargadas/descargadas ya
# son ciclicos, pero las baterias EN CARGA no cruzaban el borde (pipeline vacio
# al inicio y nada cargando en tf, que obligaba a terminar toda carga antes de
# las 08:22: con 0,5C la ultima carga empezaba a las 06:38). Con el pipeline
# ciclico, una carga que empieza al final del dia sigue en los primeros
# intervalos del mismo dia (indices modulo T): las ventanas de Sv, el inventario
# de cargadas/descargadas y el corte de cargas pasan a ser circulares. La DP de
# la estacion (dp_estacion.py, ciclo="completo") resuelve exactamente esto.
#
# Desactivado por defecto: ELMO_PIPELINE_CICLICO=1 lo activa (setup.py
# --pipeline_ciclico). Por entorno, como el corte de cargas, para que lo respeten
# todos los constructores (monolitico, bloques anuales y diarios, procesos hijos).
def pipeline_ciclico():
    return os.environ.get("ELMO_PIPELINE_CICLICO", "0") in ("1", "true", "True")


# NAVES COMPARTIDAS (Teniente, decision de la usuaria 2026-11-18): una nave de la
# estacion swap se ocupa para cargar una bateria O para hacer un swap, no para las
# dos cosas a la vez. bays_limit_swap pasa de
#     sum_i Z_swap[k,i,y,d,t] <= N_bays[k,y]
# a
#     sum_i Z_swap[k,i,y,d,t] <= N_bays[k,y] - (baterias cargando en t)
# con las baterias cargando = sum_a Sv[k,y,d,t,a], las mismas de charger_limit_swap
# (incluye la que empieza a cargar en t). Antes las naves solo acotaban los swaps
# y los cargadores las cargas, por separado. Consecuencia: a lo sumo N_bays
# baterias cargan a la vez, asi que mas de un cargador por nave no se puede usar
# simultaneamente.
#
# Desactivado por defecto (mina modelo y DCH no cambian): ELMO_NAVES_COMPARTIDAS=1
# lo activa. Por entorno, como el pipeline ciclico, para que lo respeten todos los
# constructores (monolitico, bloques, procesos hijos y los scripts que
# reconstruyen la solucion: escribir_parameters, mejorar_ub, certificar).
def naves_compartidas():
    return os.environ.get("ELMO_NAVES_COMPARTIDAS", "0") in ("1", "true", "True")


# NAVES SIN CARGADOR (Teniente, decision de la usuaria 2026-11-20): con naves
# compartidas una nave carga una bateria O atiende un swap, asi que una nave que
# solo hace swaps no necesita cargador. Se quita bays_le_chargers (N_bays <=
# N_chargers). Motivo: en swap 1C la segunda nave (dos swaps a la vez en los años
# 7-12) obligaba a un segundo cargador que nunca carga (1 modulo de 500 kW deja
# cargar una sola bateria de 482 kW a la vez): ~302 mil USD en VP; en 0,5C el tercer
# cargador, ~149 mil. Siguen charger_limit_swap (cargando <= cargadores),
# max_chargers_per_bay (cargadores <= 2 por nave) y chargers_le_batteries.
# Apagado por defecto (mina modelo y DCH, donde una nave aloja sus posiciones de
# carga): ELMO_NAVES_SIN_CARGADOR=1 lo activa. La DP de degradacion y la subida
# de naves de lshaped (ub_inicial_dp) lo respetan.
def naves_sin_cargador():
    return os.environ.get("ELMO_NAVES_SIN_CARGADOR", "0") in ("1", "true", "True")


# ESQUEMA DE DETENCIONES DET NUEVO (Teniente, --pause_scheme det_v2; tabla
# "Nivel de produccion" que entrego la usuaria el 2026-11-18). Por dia: 3 bloques
# de colacion + salida de turno de 64 min, 6 mantenciones (32 y 48 min,
# alternadas), 3 despejes de calle (road_clearing) de 56 min y 840 min operativos.
# "meal + shift_exit" va con los dos tipos (between_shifts y meal): en modo normal
# son lo mismo (swap/carga o detenido) y en el autonomo el cambio de turno no
# deja operar. Las horas son de reloj: con base_hour 8:30 caen 2 min despues de
# la grilla de 8 min, y _get_time_intervals_for_pause_type marca los intervalos
# por su punto medio, asi que cada ventana queda con sus duracion/8 intervalos
# exactos. Identico en carga_ob_multiaño (functions.py).
_PAUSAS_DET_V2 = (
    # --- Turno que termina a las 00:32 ---
    ("00:32", "01:36", "between_shifts"), ("00:32", "01:36", "meal"),
    ("02:48", "03:20", "maintenance"),
    ("04:32", "05:28", "road_clearing"),
    ("06:32", "07:20", "maintenance"),
    # --- Turno que termina a las 08:32 ---
    ("08:32", "09:36", "between_shifts"), ("08:32", "09:36", "meal"),
    ("10:48", "11:20", "maintenance"),
    ("12:32", "13:28", "road_clearing"),
    ("14:32", "15:20", "maintenance"),
    # --- Turno que termina a las 16:32 ---
    ("16:32", "17:36", "between_shifts"), ("16:32", "17:36", "meal"),
    ("18:48", "19:20", "maintenance"),
    ("20:32", "21:28", "road_clearing"),
    ("22:32", "23:20", "maintenance"),
)


# VERSION 5 DE LOS RESULTADOS (2026-10-31, decision de la usuaria; salidas en
# casos_finales_v5/). Dos cambios de la operacion de swap, apagados por defecto
# (la version 4 no cambia). Motivo: el modelo cobra cada carga como el bloque
# nominal bmin -> 100 % de una bateria NUEVA, y en v4 eso es un 15-21 % mas que
# la energia real (9 % por degradacion: la bateria del año tiene b_bar[y] < bmax;
# 3 % por redondeo del bloque; el resto por swaps que llegan sobre bmin), y
# ademas ocupa el cargador de mas.
#
#   ELMO_SWAP_SOC_MAX=0.25: el LHD solo hace swap si llega con SOC <= 25 % de la
#     capacidad del año (swap_soc_limit_30, ahora con umbral configurable).
#   ELMO_CARGA_CAPACIDAD_REAL=1: la carga dura los intervalos que pide la
#     capacidad del año y no la nominal (niveles_carga): binarias u_tc[y,d,l],
#     una duracion l por dia, con b_bar[y] <= cap_l y los ultimos intervalos de
#     la ventana condicionados a l (charging_tail_*); la bateria queda cargada
#     cuando su carga termina (inventario de cargadas).
# Por entorno, como el pipeline ciclico, para que lo respeten todos los
# constructores y los procesos hijos.
def swap_soc_max():
    v = os.environ.get("ELMO_SWAP_SOC_MAX", "").strip()
    return float(v) if v else None


def carga_capacidad_real():
    return os.environ.get("ELMO_CARGA_CAPACIDAD_REAL", "0") in ("1", "true", "True")


def carga_parcial():
    """Con cualquiera de los dos cambios de la version 5 se quita
    b_y_link_lower: b_bar[y] <= D[y-1] (cargar bajo la capacidad que quedo) en
    vez de la igualdad. Los dos acotan b_bar POR ARRIBA para una operacion fija
    (con el tope, la llegada al swap siguiente: b_bar - consumo <= tope*b_bar;
    con u_tc, b_bar <= cap_l), y con la igualdad la UB del L-shaped (dias con
    b_bar = capacidad real - holgura, pulido con b_bar = D[y-1]) salia
    infactible casi siempre (medido 2026-11-01: RED v5, 31 % de gap; con el
    modelo v4 la misma inversion cuesta 3.321.560)."""
    return swap_soc_max() is not None or carga_capacidad_real()


def niveles_carga(model, cap_min, cap_max):
    """{l: capacidad que llena una carga de l intervalos} para las duraciones
    posibles con la capacidad del año en [cap_min, cap_max]: desde la menor que
    llena cap_min hasta t_charge (la de v4, sin tope: cap = cap_max). Con
    p_charger durante l intervalos entran l * p_charger * delta_t * eta, y llenar
    desde bmin pide (1 - bmin) * cap (el peor LHD)."""
    L = int(value(model.t_charge))
    e_int = value(model.p_charger) * value(model.delta_t)
    k = min(value(model.eta_charge_i[i]) / (1 - value(model.bmin_b[i])) for i in model.slhd_set)
    cap = {l: l * e_int * k for l in range(1, L + 1)}
    l_min = min((l for l, c in cap.items() if c >= cap_min - 1e-9), default=L)
    niveles = {l: cap[l] for l in range(l_min, L + 1)}
    niveles[L] = max(cap_max, cap[L])
    return niveles


def ventana_carga(t, intervals, t_charge, ciclico=None):
    """Inicios de carga 'a' con la bateria todavia cargando en t: la carga que
    empieza en a ocupa a, a+1, ..., a+t_charge-1. Sin ciclo: [max(t0, t-L+1), t].
    Con ciclo: los L inicios hacia atras modulo T (t, t-1, ..., incluyendo los
    del final del dia anterior)."""
    if ciclico is None:
        ciclico = pipeline_ciclico()
    t = int(t)
    t0 = int(intervals[0])
    if not ciclico:
        return list(range(max(t0, t - t_charge + 1), t + 1))
    T = len(intervals)
    return [((t - j - t0) % T) + t0 for j in range(min(t_charge, T))]


def intervalo_anterior(t, intervals, ciclico=None):
    """t-1, o tf si t es el primero y el pipeline es ciclico (None si no)."""
    if ciclico is None:
        ciclico = pipeline_ciclico()
    t, t0, tf = int(t), int(intervals[0]), int(intervals[-1])
    if t > t0:
        return t - 1
    return tf if ciclico else None


def intervalos_corte_cargas(intervals, ciclico=None):
    """Intervalos que cuentan en el corte de cargas (sum X_ini >= n_min): sin
    ciclo, t < tf (una carga que empieza en tf no alcanza a terminar en el dia);
    con ciclo, todos (la carga sigue al inicio del dia)."""
    if ciclico is None:
        ciclico = pipeline_ciclico()
    tf = intervals[-1]
    return [t for t in intervals if ciclico or t < tf]


# TOPE DE BATERIAS Y CARGADORES POR ESTACION (2026-10-22, decision de la
# usuaria para el experimento de la DP/flujo de la estacion: las combinaciones
# de inversion son 1 <= N_C <= N_bat <= 4). ELMO_TOPE_ESTACION=4 acota
# N_batteries[k,y] y N_chargers[k,y] (y N_max de la degradacion); sin la
# variable no hay tope (la cota fisica es max_bays_k * max_batteries_per_bay_k).
def tope_estacion():
    v = os.environ.get("ELMO_TOPE_ESTACION", "").strip()
    return int(v) if v else None


# RECUPERACION POR REEMPLAZO ENDURECIDA (2026-10-23). b_y_link era
#     b_bar[y] <= D[y-1] + 0,3 * b_max * R[y]   (0,3 * 482 = 144,6 kWh)
# y con R fraccional recuperaba capacidad barata (la relajacion LP de R
# abarata el reemplazo 5-10x: reparacion_reemplazo/README.md). Como D esta
# acotado por abajo en el piso B_L, el coeficiente b_max - B_L (96,4 kWh) basta
# para que R = 1 lleve a b_bar = b_max (D + 96,4 >= 385,6 + 96,4 = 482) y con R
# fraccional recupera solo lo que realmente falta desde el piso. Con R entera
# las dos versiones son identicas (no cambia ninguna solucion entera, ni la
# cota operacional, que deja R entera); cambia la relajacion LP de los bloques
# anuales, o sea los cortes de Benders. El McCormick de D*R con D en
# [B_L, b_max] se proyecta exactamente en esta misma desigualdad (y en
# b_bar <= b_max, que ya esta), asi que no agrega nada mas.
# ELMO_R_ENDURECIDO=1 (setup.py --r_endurecido) lo activa; por defecto, el 0,3.
def r_endurecido():
    return os.environ.get("ELMO_R_ENDURECIDO", "0") in ("1", "true", "True")


def coef_recuperacion_reemplazo(b_max, B_L):
    """Capacidad que un reemplazo puede sumar sobre D[y-1] en b_y_link."""
    return (b_max - B_L) if r_endurecido() else 0.3 * b_max


# MOMENTO DEL PAGO DE LA INVERSION (2026-12-16, decision de la usuaria). Lo que se
# compra para operar un año (estaciones, naves, gruas, cargadores, baterias del pool,
# subestacion, generacion, BESS, reemplazos y baterias de los LHD) se paga al INICIO
# de ese año: factor 1/(1+r)^(pos-1), el primer año sin descontar. La operacion
# (energia, potencia punta, O&M) sigue al final del año, 1/(1+r)^pos, y los valores
# residuales del final del horizonte tambien (final del ultimo año).
# ELMO_INVERSION_FIN_ANIO=1 vuelve a la convencion anterior (todo al final del año).
def inversion_fin_de_anio():
    return os.environ.get("ELMO_INVERSION_FIN_ANIO", "0") in ("1", "true", "True")


# REEMPLAZO POR COHORTES (2026-12-16, diseño acordado con la usuaria). Con
# ELMO_COHORTES=1 la degradacion deja de tener una sola capacidad para toda la
# flota: cada cohorte (baterias que entran el mismo año) lleva su propia cadena de
# capacidad y su propio reemplazo (binario por cohorte y año). Dos familias:
#   L  baterias de los LHD que entran el año c (cantidad conocida por año, de la
#      flota activa; cuando la flota baja salen primero las mas antiguas, FIFO);
#   P  baterias del pool compradas el año p (cantidad = compras del pool ese año,
#      variable; el pool no sale).
# La operacion y los ciclos usan la cohorte mas gastada (b_bar[y] <= capacidad de
# inicio de año de toda cohorte con baterias). Valor de las baterias que se retiran,
# lineal en la capacidad: V(cap) = V2v + (c_bat - V2v) (cap - B_L) / (b_max - B_L),
# con V2v = valor de segunda vida en el piso (SEGUNDA_VIDA_USD_KWH * b_max). Se
# acredita al reemplazar (inicio del año), al salir con su LHD (inicio del año) y
# al final del horizonte. La bateria original de cada LHD se cobra al entrar el LHD.
# Vale en el modelo completo (monolitico y L-shaped) y en los bloques anuales del
# Nested Benders (2026-12-17): ahi cada bloque tiene las cohortes de SU año, y la
# capacidad de fin de año de cada cohorte y las compras del pool (a_P, bit_P) pasan
# al año siguiente como estado (copias cEh_*, aPh, bitPh; ver _variables_cohortes y
# YearBlockBuilder._add_cohort_states).
def cohortes_activas():
    return os.environ.get("ELMO_COHORTES", "0") in ("1", "true", "True")


# Valor de segunda vida de una bateria en el piso (80 %), USD por kWh nominal:
# centro del rango de mercado de baterias de EV retiradas (25-75 USD/kWh, IDTechEx)
# y dentro del valor para el dueño original de NREL (20-100 USD/kWh). Decision de la
# usuaria 2026-12-16, sin sensibilidad. ELMO_SEGUNDA_VIDA_USD_KWH lo cambia.
SEGUNDA_VIDA_USD_KWH = 50.0


def segunda_vida_usd_kwh():
    v = os.environ.get("ELMO_SEGUNDA_VIDA_USD_KWH", "").strip()
    return float(v) if v else SEGUNDA_VIDA_USD_KWH


def cohortes_lhd(serie):
    """Cohortes de baterias de LHD a partir de la flota activa por año.

    serie: {año: LHD activos}. Cuando la flota sube entra una cohorte nueva con la
    diferencia; cuando baja salen primero las baterias de las cohortes mas antiguas
    (FIFO). Devuelve (L, X, entradas):
      L        {(c, y): baterias de la cohorte c en el año y, ya descontadas las
               salidas del inicio de y} (solo las > 0);
      X        {(c, y): baterias de la cohorte c que salen al inicio de y} (> 0);
      entradas {c: baterias que entran el año c} (> 0)."""
    L, X, entradas = {}, {}, {}
    vivas = []                      # [cohorte, cantidad], de la mas antigua a la mas nueva
    for y in sorted(serie):
        n = int(round(serie[y]))
        total = sum(q for _, q in vivas)
        if n > total:
            vivas.append([y, n - total])
            entradas[y] = n - total
        elif n < total:
            sale = total - n
            for coh in vivas:
                if sale <= 0:
                    break
                q = min(coh[1], sale)
                if q > 0:
                    X[(coh[0], y)] = X.get((coh[0], y), 0) + q
                    coh[1] -= q
                    sale -= q
            vivas = [coh for coh in vivas if coh[1] > 0]
        for c, q in vivas:
            L[(c, y)] = q
    return L, X, entradas


# n_min por dia calculado aparte (cortes_cargas.py --milp_s: cota dual del MILP
# que minimiza las cargas del dia, con todo lo que el dia toma del resto libre
# en rangos validos). ELMO_N_MIN_JSON=<json de cortes_cargas.py>: el corte usa
# max(formula, ese valor). Es valido por construccion (ver cortes_cargas.py).
_N_MIN_EXTERNO = None


def n_min_externo():
    global _N_MIN_EXTERNO
    if _N_MIN_EXTERNO is None:
        ruta = os.environ.get("ELMO_N_MIN_JSON")
        _N_MIN_EXTERNO = {}
        if ruta:
            with open(ruta, encoding="utf-8") as f:
                for c in json.load(f)["cortes"]:
                    _N_MIN_EXTERNO[(int(c["y"]), int(c["d"]))] = int(c["n_min"])
    return _N_MIN_EXTERNO

# Escala interna de las variables de degradacion: valor_en_el_modelo =
# valor_fisico / ESCALA_UNIDADES[nombre]. N_ciclos y N_total van en MILES de
# ciclos y w_deg en MWh (en vez de kWh).
#
# Por que: en unidades fisicas, las envolventes de McCormick de la degradacion
# (mc_w_deg_*, mc_n_total_*) tenian coeficientes de 1 a 1,3e5 y lados derechos
# de hasta 6,3e7 en la misma fila -- el unico bloque mal escalado del modelo
# (la operacion, SoC incluido, queda entre 0,02 y 1e3). Son filas anuales, asi
# que caen al maestro en todas las descomposiciones: en GCG vehicle_station_day
# (año 4 de Mina_modelo) el LP del maestro murio por "unresolved numerical
# troubles". Escaladas quedan con coeficientes <= ~500 y lados derechos <= ~6e4.
#
# Las ecuaciones conservan su forma (N_total = N_ciclos*n_battery_fleet y
# w_deg = N_total*b_bar valen igual en las unidades nuevas); solo cambian el
# factor de energia (scaling_factor_op_cost / escala) y gamma_coef * escala en
# d_y_fade. Las SALIDAS no cambian: el printer multiplica por este factor al
# escribir los JSON y el warm start divide al leerlos (ver
# a_unidades_fisicas / a_unidades_modelo), asi que N_ciclos.json & co. siguen en
# ciclos y kWh, y las soluciones guardadas antes del cambio se cargan igual.
#
# EnergyConsumed (MWh en vez de kWh) por la misma razon, vista desde Dantzig-
# Wolfe: energy_consumed_def suma la energia de TODO el dia de cada LHD, asi
# que la entrada de una columna vehiculo-dia en esa fila del maestro llegaba a
# ~2,9e4 (kWh), junto a entradas de 1 (convexidad, total_swaps). En MWh, ~29.
ESCALA_UNIDADES = {"N_ciclos": 1e3, "N_total": 1e3, "w_deg": 1e3, "EnergyConsumed": 1e3}
# N_total = N_ciclos*n_battery_fleet y w_deg = N_total*b_bar solo conservan su
# forma si las tres comparten escala.
assert ESCALA_UNIDADES["N_ciclos"] == ESCALA_UNIDADES["N_total"] == ESCALA_UNIDADES["w_deg"]

# Tramos de b_bar en el McCormick por tramos de w_deg = N_total*b_bar (ver
# ConstraintRules.build_mccormick_degradation_block).
N_TRAMOS_B_BAR = 8

# Escala de la FILA de produccion diaria (daily_production): se divide por
# este factor a ambos lados, en kilotoneladas. No cambia ninguna variable, solo
# la fila. Motivo, otra vez Dantzig-Wolfe: la fila suma las toneladas de todo el
# dia, asi que la entrada de una columna vehiculo-dia llegaba a ~1,3e5 y el
# lado derecho a ~2,4e4. Su dual no se usa en ningun corte (cuts.py solo lee
# duales de las filas de enlace entre años).
ESCALA_TONELADAS = 1e3


def a_unidades_fisicas(nombre_var, valor):
    """Valor del modelo -> unidad fisica (para escribir resultados)."""
    return valor * ESCALA_UNIDADES.get(nombre_var, 1.0)


def a_unidades_modelo(nombre_var, valor):
    """Unidad fisica -> valor del modelo (para cargar soluciones guardadas)."""
    return valor / ESCALA_UNIDADES.get(nombre_var, 1.0)


class OptRules(object):

    def __init__(self, mine_system,  time_series, autonomous_mode=False,
                 mccormick_degradation=False, years_override=None,
                 exogenous_stations=None, free_charging=False,
                 free_maintenance=False, days_override=None, pause_scheme='det'):
        self.mine_system = mine_system
        self.time_series = time_series
        # Esquema de detenciones (--pause_scheme, portado de carga_ob_multiaño).
        # 'det' (default) = esquema DET (det_stop_all + ventanas DET). 'dch' =
        # esquema DCH legacy, el mismo de la rama OB con --pause_scheme dch:
        # mantenciones forzadas sin operar (maint_stop_all: Z = 1, asi que
        # tampoco hay swap; los cargadores de la estacion siguen cargando
        # baterias), colacion por grupos de LHD (meal_g1/meal_g2_no_travel) y
        # entre turnos del calendario de Shifts. Con 'dch', --free_charging
        # deja el swap libre fuera de mantencion (sin
        # swap_only_meal_or_between_shifts) y --free_maintenance no aplica
        # (solo toca las ventanas DET).
        # 'det_v2' = esquema DET nuevo de Teniente (2026-11-18): igual que 'det' en
        # todo (las reglas solo distinguen 'dch'), salvo las ventanas de
        # _get_pause_definitions_det. 'det' sigue siendo el de la mina modelo.
        if pause_scheme not in ('det', 'dch', 'det_v2'):
            raise ValueError(f"pause_scheme debe ser 'det', 'dch' o 'det_v2', no {pause_scheme!r}")
        self.pause_scheme = pause_scheme
        # Swap liberado (--free_charging): reemplaza la restriccion de ventana
        # de swap (swap_only_meal_or_between_shifts_det, que solo deja hacer
        # swap en meal/road_clearing/between_shifts DET) por
        # no_swap_maintenance_det, que lo prohibe UNICAMENTE durante
        # maintenance DET, donde la maquina esta en servicio.
        #
        # El flag conserva el nombre de la rama carga_ob_multiaño (donde libera
        # la CARGA on-board) para que los comandos y los scripts de comparacion
        # sean intercambiables entre ramas; aca el objeto liberado es Z_swap.
        #
        # El esquema de DETENCIONES no cambia: det_stop_all sigue impidiendo
        # operar durante maintenance y road_clearing. Este flag solo libera
        # CUANDO se puede hacer swap, no CUANDO se puede operar.
        self.free_charging = free_charging
        # Mantenimiento liberado (--free_maintenance): maintenance DET deja de
        # ser una detencion. Por defecto entra en det_stop junto con
        # road_clearing, asi que det_stop_all (Z + sum Z_swap == 1) impide
        # OPERAR, y ademas ninguna regla de swap lo habilita, asi que queda
        # Z = 1 forzado: detenido puro. Con el flag sale de det_stop y de la
        # prohibicion de swap, y pasa a ser un intervalo libre como cualquier
        # otro -- el LHD puede operar, hacer swap o estar detenido.
        #
        # Combinable con --free_charging: juntos no dejan ninguna ventana con
        # el swap prohibido.
        self.free_maintenance = free_maintenance
        # Escenario DET: False (default) = modo normal, la colacion solo
        # permite hacer swap o estar detenido. True = modo autonomo, la
        # colacion ademas permite operar (viajar/extraer). El cambio de turno
        # (between_shifts) siempre restringe a swap o detenido, en ambos
        # modos.
        self.autonomous_mode = autonomous_mode
        # Camino A (McCormick, ver degradacion_descomposicion_mccormick.md
        # sec. 3 en la rama carga_ob_multiaño): si True, los dos bilineales
        # encadenados de la degradacion del pool de swap (n_total_def,
        # n_ciclos_link -- ver ConstraintRules.build_mccormick_degradation_block)
        # se reemplazan por su envolvente convexa en vez de resolverse como
        # restricciones cuadraticas no convexas (Gurobi NonConvex=2). Sin
        # efecto si el escenario no tiene hoja BatteryDegradation.
        self.mccormick_degradation = mccormick_degradation
        # Descomposicion Nested Benders (mismo patron que la rama
        # carga_ob_multiaño): years_override acota model.years a los años de un
        # bloque -- tipicamente uno solo -- SIN tocar time_series.years, que
        # sigue siendo el horizonte completo. Esa distincion importa:
        # year_position() necesita el horizonte entero para que cada bloque
        # descuente con el exponente correcto. None preserva el comportamiento
        # monolitico (model.years = todo el horizonte).
        self.model_years = (list(years_override) if years_override is not None
                            else list(time_series.years))
        # Descomposicion por DIA dentro de un año (ver decomposition/day_blocks.py):
        # acota model.days a un subconjunto -- tipicamente un solo dia
        # representativo -- sin tocar time_series, que sigue teniendo los cuatro.
        # Esa distincion importa por scaling_factor_op_cost: se calcula en el
        # constructor de TimeSeries como 365/len(days_within_year) (91,25 con
        # cuatro dias) y NO se recalcula aca, asi que cada sub-bloque diario
        # conserva el factor del año completo y los cuatro dias SUMAN el costo
        # anual. Si se recalculara por dia daria 365 y cada dia contaria por un
        # año entero.
        #
        # A diferencia de years_override, NO marca is_decomposed_block: los
        # enlaces interanuales no tienen nada que ver con la particion por dia.
        self.model_days = (list(days_override) if days_override is not None
                           else None)
        # OJO: years_override esta pensado para bloques de UN año. Pasarlo --
        # aunque sea con el horizonte completo -- marca is_decomposed_block y por
        # lo tanto omite las cuatro link_*_stock, dejando el stock desacoplado de
        # los Delta (el solver pondria N_bays alto con Delta=0, gratis). Para
        # armar el modelo de siempre hay que NO pasar years_override.
        self.is_decomposed_block = years_override is not None
        # exogenous_stations: dict {(k, y): 0/1} con X fijo desde afuera. En
        # modo descompuesto X deja de ser variable dentro del subproblema del
        # año (la asignacion equipo-nave es estatica, asi que su trayectoria se
        # fija por fuera). None preserva X como Var libre.
        self.exogenous_stations = exogenous_stations
        self.time_series.get_node_assignment(mine_system.get_system_lhds())
        self.time_series.get_elhd_at_node(mine_system.get_system_nodes())
        self.time_series.get_station_assignment(mine_system.get_system_lhds())
        self.time_series.get_elhd_at_station(mine_system.get_system_stations())

    def _first_year(self):
        """Primer anio del horizonte modelado. Vive en la base porque lo usan
        tanto ConstraintRules (cotas de stock inicial) como ObjectiveRules
        (substation/gen/bess_investment_cost, pagos unicos descontados al
        primer anio)."""
        return sorted(self.time_series.years)[0]

    def usa_cohortes(self):
        """Reemplazo por cohortes (ELMO_COHORTES=1), en el modelo completo y en los
        bloques anuales de la descomposicion."""
        return cohortes_activas() and self.mine_system.battery_degradation is not None

    def datos_cohortes(self, model):
        """Cohortes de LHD (cohortes_lhd) de la flota swap activa del HORIZONTE
        COMPLETO y sus años, tambien en un bloque de un solo año (las cohortes y su
        historia son del horizonte). Misma cuenta que OptParameters.n_active_slhd.
        Se calcula una vez por modelo."""
        cache = getattr(model, "_datos_cohortes", None)
        if cache is None:
            na = self.time_series.mapper['NodeAssignment']
            slhd = set(model.slhd_set)
            años = sorted(self.time_series.years)
            serie = {y: len(set(na.loc[na['year'] == y, 'elhd_name']) & slhd) for y in años}
            L, X, entradas = cohortes_lhd(serie)
            cache = {"L": L, "X": X, "entradas": entradas, "years": años}
            model._datos_cohortes = cache
        return cache

    # Accesos de las cohortes que miran a otro año: en el modelo completo son las
    # variables del modelo; en un bloque anual (el año y-1 o el de compra p no esta
    # en model.years), las copias heredadas cEh_*, aPh y bitPh.
    def _coh_prev_year(self, model, y):
        años = self.datos_cohortes(model)["years"]
        return años[años.index(y) - 1]

    def _coh_cE_prev(self, model, fam, c, y):
        """Capacidad de la cohorte c (familia 'L' o 'P') al final de y-1."""
        yp = self._coh_prev_year(model, y)
        if yp in model.years:
            return getattr(model, f"cE_{fam}")[c, yp]
        return getattr(model, f"cEh_{fam}")[c]

    def _coh_a(self, model, p):
        return model.a_P[p] if p in model.years else model.aPh[p]

    def _coh_bit(self, model, p, b):
        return model.bit_P[p, b] if p in model.years else model.bitPh[p, b]

    def _coh_comprado(self, model, p):
        """Baterias del pool compradas el año p: las compras del año si p esta en el
        modelo, si no su expansion binaria heredada (= compras, por coh_bits_def)."""
        if p in model.years:
            return sum(model.Delta_N_batteries[k, p] for k in model.stations_set)
        return sum(2 ** b * model.bitPh[p, b] for b in model.coh_bits)

    def create_pyo_object(self, object_type, model, object_name, sets, rule, domain=pyo.Reals):
        start = time.time()
        if object_type == "Var":
            setattr(model, object_name, pyo.Var(sets, bounds=rule, domain=domain))
        else:
            if object_type == "Constraint":
                setattr(model, object_name, pyo.Constraint(sets, rule=rule))
        end = time.time()
        print(object_name, end - start)

    def _build_intervals_from_clock_windows(self, windows, start_hour=None):
        """Convert a list of (HH:MM, HH:MM) windows into interval indices.

        Uses self.time_series.delta_t (hours) and self.time_series.time_intervals.
        start_hour is the hour (can be fractional, e.g. 8.5) considered as
        interval 1 start. Defaults to self.time_series.base_hour (columna
        'base_hour' de la hoja Shifts del escenario).
        """
        if not hasattr(self.time_series, "time_intervals") or len(self.time_series.time_intervals) == 0:
            return []

        dt_minutes = int(round(self.time_series.delta_t * 60))
        if dt_minutes <= 0:
            return []

        if start_hour is None:
            start_hour = self.time_series.base_hour

        max_t = int(max(self.time_series.time_intervals))
        base_minutes = int(round(start_hour * 60))

        def _parse_hhmm(s):
            hh, mm = s.strip().split(":")
            return int(hh) * 60 + int(mm)

        out = set()
        for start_str, end_str in windows:
            a = _parse_hhmm(start_str)
            b = _parse_hhmm(end_str)
            if a < base_minutes:
                a += 24 * 60
            if b < base_minutes:
                b += 24 * 60
            if b <= a:
                b += 24 * 60

            a_rel = a - base_minutes
            b_rel = b - base_minutes

            for t in range(1, max_t + 1):
                # Punto medio del intervalo (redondeo al mas cercano, en vez
                # del sesgo sistematico hacia arriba del solape) -- mismo
                # criterio que _get_time_intervals_for_pause_type.
                mid = (t - 1) * dt_minutes + dt_minutes / 2
                if a_rel <= mid < b_rel:
                    out.add(t)

        allowed = set(int(v) for v in self.time_series.time_intervals)
        return sorted(v for v in out if v in allowed)

    def _get_peak_intervals(self, windows: list = None, start_hour=None):
        """Return sorted list of interval indices considered peak-hours.

        If windows is None a sensible default is used. start_hour defaults
        to self.time_series.base_hour (hoja Shifts del escenario).
        """
        if windows is None:
            windows = [("18:00", "22:00")]
        return self._build_intervals_from_clock_windows(windows, start_hour=start_hour)

class OptSets(OptRules):
    def _extract_lhd_numeric_suffix(self, lhd_name):
        """Return the trailing integer in an LHD name, or None if absent."""
        match = re.search(r"(\d+)$", str(lhd_name))
        return int(match.group(1)) if match else None

    def _get_pause_definitions(self):
        """Detenciones DCH (legacy): pauses as (start_time, end_time, pause_type) in HH:MM.

        The optimization horizon starts at 09:00.
        Times strictly before 09:00 are interpreted as next day (e.g., 04:00).
        If end_time is earlier than start_time, the pause crosses midnight (e.g., 22:00 -> 00:30).
        """
        pauses = [
            # Mantenciones forzadas
            ("10:04", "12:26", "maintenance"),
            ("16:04", "17:34", "maintenance"),
            ("22:04", "00:26", "maintenance"),
            ("04:04", "05:34", "maintenance"),

            # Colación común para todas las tecnologías: ~60 min (delta_t = 8 min)
            ("14:04", "15:04", "meal"),
            ("02:04", "03:04", "meal"),
        ]

        return pauses

    def _get_pause_definitions_det(self):
        """Detenciones DET (nuevo): pauses as (start_time, end_time, pause_type) in HH:MM.

        Esquema correcto (meal/maintenance/road_clearing), portado desde
        carga_on_board. Reemplaza el esquema viejo (shift_change/"stops")
        que dejaba time_intervals_det_set practicamente vacio por un
        pause_type mal escrito ("stops" en vez de "maintenance").

        Con pause_scheme 'det_v2' devuelve el esquema nuevo de Teniente
        (_PAUSAS_DET_V2); 'det' sigue con el de abajo (mina modelo).
        """
        if self.pause_scheme == 'det_v2':
            return list(_PAUSAS_DET_V2)

        pauses = [
            # --- Shift 1: 00:00 - 08:00 ---
            ("00:30", "00:46", "between_shifts"),
            ("00:46", "01:42", "meal"),
            ("02:54", "03:18", "maintenance"),
            ("04:30", "05:42", "road_clearing"),
            ("06:46", "07:34", "maintenance"),

            # --- Shift 2 (next day): 08:00 - 16:00 ---
            ("08:30", "08:46", "between_shifts"),
            ("08:46", "09:42", "meal"),
            ("10:54", "11:26", "maintenance"),
            ("12:30", "13:42", "road_clearing"),
            ("14:46", "15:34", "maintenance"),

            # -- Shift 3 (next day): 16:00 - 00:00 ---
            ("16:30", "16:46", "between_shifts"),
            ("16:46", "17:42", "meal"),
            ("18:54", "19:26", "maintenance"),
            ("20:30", "21:42", "road_clearing"),
            ("22:46", "23:34", "maintenance"),
        ]

        return pauses

    def _split_contiguous_blocks(self, intervals):
        if not intervals:
            return []

        blocks = [[intervals[0]]]
        for t in intervals[1:]:
            if t == blocks[-1][-1] + 1:
                blocks[-1].append(t)
            else:
                blocks.append([t])
        return blocks

    def _split_meal_blocks(self, meal_intervals):
        meal_g1 = []
        meal_g2 = []

        for block in self._split_contiguous_blocks(meal_intervals):
            mid = len(block) // 2
            meal_g1.extend(block[:mid])
            meal_g2.extend(block[mid:])

        return meal_g1, meal_g2



    def _get_time_intervals_for_pause_type(self, pause_type, pauses=None):
        """
        Return sorted list of time-interval indices for a given pause_type.

        Assumes:
        - t=1 corresponds to [DAY_START, DAY_START + delta_t)
        - self.time_series.delta_t is in hours
        - pause definitions are (start_hhmm, end_hhmm, pause_type)
        """
        base_minutes = int(round(self.time_series.base_hour * 60))

        dt_minutes = int(round(self.time_series.delta_t * 60))
        if dt_minutes <= 0:
            raise ValueError("delta_t must be positive")
        if 1440 % dt_minutes != 0:
            raise ValueError("delta_t must divide 1440 minutes exactly")

        max_t = int(max(self.time_series.time_intervals))

        def _parse_hhmm(s: str) -> int:
            parts = s.strip().split(":")
            h = int(parts[0])
            m = int(parts[1]) if len(parts) > 1 else 0
            return 60 * h + m

        indices = set()

        if pauses is None:
            pauses = self._get_pause_definitions()

        for start_str, end_str, ptype in pauses:
            if ptype != pause_type:
                continue

            start_min = _parse_hhmm(start_str)
            end_min   = _parse_hhmm(end_str)

            # Interpretar horas < base como "día siguiente" dentro del ciclo 24h del horizonte
            if start_min < base_minutes:
                start_min += 24 * 60
            if end_min < base_minutes:
                end_min += 24 * 60

            # Si el fin quedó antes (o igual) que el inicio => cruza medianoche
            if end_min <= start_min:
                end_min += 24 * 60

            # Ventana en minutos desde el inicio del horizonte
            a = start_min - base_minutes
            b = end_min - base_minutes

            # Marcar t cuyo punto medio cae dentro de [a,b) (redondeo al mas
            # cercano, en vez del sesgo sistematico hacia arriba del solape).
            for t in range(1, max_t + 1):
                mid = (t - 1) * dt_minutes + dt_minutes / 2
                if a <= mid < b:
                    indices.add(t)

        return sorted(indices)

    def _build_intervals_from_clock_windows(self, windows, start_hour=None):
        """Convert a list of (HH:MM, HH:MM) windows into interval indices.

        Uses self.time_series.delta_t (hours) and self.time_series.time_intervals.
        start_hour is the hour (can be fractional, e.g. 8.5) considered as
        interval 1 start. Defaults to self.time_series.base_hour (columna
        'base_hour' de la hoja Shifts del escenario).
        """
        if not hasattr(self.time_series, "time_intervals") or len(self.time_series.time_intervals) == 0:
            return []

        dt_minutes = int(round(self.time_series.delta_t * 60))
        if dt_minutes <= 0:
            return []

        if start_hour is None:
            start_hour = self.time_series.base_hour

        max_t = int(max(self.time_series.time_intervals))
        base_minutes = int(round(start_hour * 60))

        def _parse_hhmm(s):
            hh, mm = s.strip().split(":")
            return int(hh) * 60 + int(mm)

        out = set()
        for start_str, end_str in windows:
            a = _parse_hhmm(start_str)
            b = _parse_hhmm(end_str)
            if a < base_minutes:
                a += 24 * 60
            if b < base_minutes:
                b += 24 * 60
            if b <= a:
                b += 24 * 60

            a_rel = a - base_minutes
            b_rel = b - base_minutes

            for t in range(1, max_t + 1):
                # Punto medio del intervalo (redondeo al mas cercano, en vez
                # del sesgo sistematico hacia arriba del solape) -- mismo
                # criterio que _get_time_intervals_for_pause_type.
                mid = (t - 1) * dt_minutes + dt_minutes / 2
                if a_rel <= mid < b_rel:
                    out.add(t)

        allowed = set(int(v) for v in self.time_series.time_intervals)
        return sorted(v for v in out if v in allowed)

    def _get_peak_intervals(self, windows: list = None, start_hour=None):
        """Return sorted list of interval indices considered peak-hours.

        If windows is None a sensible default is used. start_hour defaults
        to self.time_series.base_hour (hoja Shifts del escenario).
        """
        if windows is None:
            # sensible default peak windows (adjust if needed)
            windows = [ ("18:00", "22:00")]
        return self._build_intervals_from_clock_windows(windows, start_hour=start_hour)
      
    
    
 

    def build_sets(self, model):
        model.lhd_set = pyo.Set(initialize=self.mine_system.get_system_lhds())
        model.elhd_set = pyo.Set(initialize=self.mine_system.get_electric_lhds())
        model.slhd_set = pyo.Set(initialize=self.mine_system.get_swap_lhds())
        model.nodes_set = pyo.Set(initialize=self.mine_system.get_system_nodes())
        model.time_intervals_set = pyo.Set(initialize=self.time_series.time_intervals)
        model.days = pyo.Set(initialize=(self.model_days
                                         if self.model_days is not None
                                         else self.time_series.days_within_year))
        # self.model_years == time_series.years salvo en un bloque de la
        # descomposicion, donde es un solo año (ver OptRules.__init__).
        model.years = pyo.Set(initialize=self.model_years)
        model.shifts = pyo.Set(initialize=self.time_series.shifts)
        model.time_intervals_set_zero = pyo.Set(initialize=[0] + list(self.time_series.time_intervals))
        model.time_intervals_between_shifts_set = pyo.Set(initialize=self.time_series.get_intervals_between_shifts())
        model.stations_set = pyo.Set(initialize=self.mine_system.get_system_stations())
         # Nuevos subsets de tiempo para pausas de comida y mantenimiento
        # Subsets de tiempo para pausas
        meal_intervals = self._get_time_intervals_for_pause_type("meal")
        meal_g1_intervals, meal_g2_intervals = self._split_meal_blocks(meal_intervals)

        model.time_intervals_meal_set = pyo.Set(
            initialize=meal_intervals
        )
        model.time_intervals_meal_g1_set = pyo.Set(
            initialize=meal_g1_intervals
        )
        model.time_intervals_meal_g2_set = pyo.Set(
            initialize=meal_g2_intervals
        )
        model.time_intervals_maintenance_set = pyo.Set(
            initialize=self._get_time_intervals_for_pause_type("maintenance")
        )

           # Shift-change and fuel-delay sets for the legacy DCH scheme
        model.time_intervals_shift_change_set = pyo.Set(
            initialize=self._get_time_intervals_for_pause_type("shift_change")
        )
        model.time_intervals_fuel_delay_set = pyo.Set(
            initialize=self._get_time_intervals_for_pause_type("fuel_delay")
        )

        # DET (nuevo) detentions: build sets using the DET pause definitions.
        # Modo normal: la colacion tambien impide operar (solo swap o estar
        # detenido), igual que maintenance/road_clearing.
        # Modo autonomo: la colacion queda fuera de este set, por lo que el
        # LHD puede ademas operar (viajar/extraer) durante esa ventana; solo
        # queda restringido a swap-o-detenido durante between_shifts (ver
        # between_shifts_elhd_swap / time_intervals_between_shifts_det_set).
        det_pauses = self._get_pause_definitions_det()
        det_meal_intervals = self._get_time_intervals_for_pause_type("meal", pauses=det_pauses)
        det_maintenance_intervals = self._get_time_intervals_for_pause_type("maintenance", pauses=det_pauses)
        det_road_clearing_intervals = self._get_time_intervals_for_pause_type("road_clearing", pauses=det_pauses)
        det_between_shifts_intervals = self._get_time_intervals_for_pause_type("between_shifts", pauses=det_pauses)
        if self.free_maintenance:
            # maintenance deja de ser detencion: no bloquea operar.
            det_stop = sorted(set(det_road_clearing_intervals))
        else:
            det_stop = sorted(set(det_maintenance_intervals) | set(det_road_clearing_intervals))

        model.time_intervals_meal_det_set = pyo.Set(
            initialize=sorted(det_meal_intervals)
        )
        model.time_intervals_maintenance_det_set = pyo.Set(
            initialize=sorted(det_maintenance_intervals)
        )
        # Road clearing DET: al igual que colacion, el LHD puede estar
        # detenido o haciendo swap (a diferencia de maintenance, donde debe
        # permanecer detenido).
        model.time_intervals_road_clearing_det_set = pyo.Set(
            initialize=sorted(det_road_clearing_intervals)
        )
        # Cambio de turno (between_shifts) DET: extraido directamente de la
        # lista de pausas DET (antes se inferia de los huecos entre turnos de
        # la hoja Shifts del Excel). En ambos modos (normal/autonomo) el LHD
        # solo puede hacer swap o estar detenido durante esta ventana.
        model.time_intervals_between_shifts_det_set = pyo.Set(
            initialize=sorted(det_between_shifts_intervals)
        )

        if self.autonomous_mode:
            model.time_intervals_det_set = pyo.Set(
                initialize=sorted(set(det_stop))
            )
        else:
            model.time_intervals_det_set = pyo.Set(
                initialize=sorted(set(det_meal_intervals) | set(det_stop))
            )

        # DCH detentions (legacy) kept under a separate set name
        model.time_intervals_dch_det_set = pyo.Set(
            initialize=sorted(
                set(self._get_time_intervals_for_pause_type("shift_change"))
                | set(self._get_time_intervals_for_pause_type("fuel_delay"))
            )
        )



        
        # -----------------------------
        # Grupos de colaci�n para todos los LHD:
        # Grupo 1 = sufijo par, Grupo 2 = sufijo impar.
        # Si alg�n nombre no trae sufijo num�rico, se reparte en fallback para
        # no dejar equipos fuera de ambos grupos.
        # -----------------------------
        all_lhds = sorted(set(self.mine_system.get_system_lhds()))

        group1 = []
        group2 = []
        fallback = []

        for lhd_name in all_lhds:
            suffix = self._extract_lhd_numeric_suffix(lhd_name)
            if suffix is None:
                fallback.append(lhd_name)
            elif suffix % 2 == 0:
                group1.append(lhd_name)
            else:
                group2.append(lhd_name)

        split_fallback = (len(fallback) + 1) // 2
        group1.extend(fallback[:split_fallback])
        group2.extend(fallback[split_fallback:])

        model.meal_group1_set = pyo.Set(initialize=sorted(set(group1)))
        model.meal_group2_set = pyo.Set(initialize=sorted(set(group2)))

        # Orden de precedencia para swaps: menor �ndice de LHD debe swapear antes.
        ordered_slhds = sorted(
            set(self.mine_system.get_swap_lhds()),
            key=lambda x: (
                self._extract_lhd_numeric_suffix(x) is None,
                self._extract_lhd_numeric_suffix(x) if self._extract_lhd_numeric_suffix(x) is not None else float("inf"),
                str(x),
            ),
        )
        model.swap_precedence_pairs = pyo.Set(
            dimen=2,
            initialize=[(ordered_slhds[idx], ordered_slhds[idx + 1]) for idx in range(len(ordered_slhds) - 1)],
        )

        # Generadores renovables (vacío si no hay datos de generación)
        model.gen_set = pyo.Set(initialize=self.mine_system.get_system_generators())
        # Almacenamiento estacionario BESS (vacío si no hay hoja Storage)
        model.storage_set = pyo.Set(initialize=self.mine_system.get_system_storage())


class OptParameters(OptRules):

    def build_parameters(self, model):
        #Par�metros temporales
        model.delta_t = pyo.Param(initialize=self.time_series.delta_t, mutable=True)
        model.base_hour = pyo.Param(initialize=self.time_series.base_hour, mutable=True)
        model.t_ini = pyo.Param(initialize=self.time_series.get_time_intervals()[0], mutable=True)
        model.t_fin = pyo.Param(initialize=self.time_series.get_time_intervals()[-1], mutable=True)
        #Par�metros econ�micos
        model.m_j = pyo.Param(model.nodes_set, model.years, initialize={(j, y): self.time_series.get_extraction_goal(j, y) for j in model.nodes_set for y in model.years}, mutable=True)
        model.costo_electricidad = pyo.Param(model.years, model.days, model.time_intervals_set, initialize={(y, d, t): self.time_series.get_marginal_cost_scaled(self.mine_system.chargers.get_energy_cost(), d, t) for y in model.years for d in model.days for t in model.time_intervals_set}, mutable=True)
        #Par�metros LHD
        # Par�metros de viaje por nodo
        model.d_i    = pyo.Param(model.lhd_set, model.nodes_set, initialize={(i,j): self.time_series.get_n_intervals_trip(j,i)       for i in model.lhd_set for j in model.nodes_set}, mutable=False)
        model.pe_i   = pyo.Param(model.lhd_set, model.nodes_set, initialize={(i,j): self.time_series.get_energy_consumption(j,i)     for i in model.lhd_set for j in model.nodes_set}, mutable=False)
        # Par�metros de bater�a
        model.pmax_b = pyo.Param(model.slhd_set,               initialize={b: self.mine_system.elhd.get_pmax_charge(b)        for b in model.slhd_set}, mutable=False)
        
        model.bmin_b = pyo.Param(
        model.slhd_set,
        initialize={b: float(self.mine_system.elhd.get_soc_min(b)) for b in model.slhd_set},
        mutable=False    )

        model.bmax_b = pyo.Param(
        model.slhd_set,
        initialize={b: float(self.mine_system.elhd.get_e_max(b)) for b in model.slhd_set},
        mutable=False)

        # Eficiencia de carga/descarga de la bateria (hoja LHD)
        model.eta_charge_i = pyo.Param(
        model.slhd_set,
        initialize={i: float(self.mine_system.elhd.get_charge_efficiency(i)) for i in model.slhd_set},
        mutable=False)

        model.eta_discharge_i = pyo.Param(
        model.slhd_set,
        initialize={i: float(self.mine_system.elhd.get_discharge_efficiency(i)) for i in model.slhd_set},
        mutable=False)
        # Capacidad de pala
        model.g_i    = pyo.Param(model.lhd_set,                   initialize={i: self.mine_system.elhd.get_load_capacity(i)       for i in model.lhd_set}, mutable=False)
        model.filling_factor = pyo.Param(model.lhd_set,        initialize={i: self.mine_system.elhd.get_filling_factor(i)      for i in model.lhd_set}, mutable=False)
         
        #Par�metros problema de inversi�n
        _p_charger_val = self.mine_system.chargers.get_charger_power()
        model.p_charger = pyo.Param(initialize=_p_charger_val, mutable=False)
        model.p_peak = pyo.Param(initialize=self.mine_system.chargers.get_p_peak_dist(), mutable=False)
        # Cantidad maxima de baterias cargando en paralelo equivalente a
        # p_peak, redondeada hacia abajo: usar esta cota entera directamente
        # sobre Sv (en vez de Sv*p_charger <= potencia) da una relajacion
        # lineal mas apretada cuando el cociente no es entero. p_max_k/
        # n_max_k (potencia/conteo maximo POR ESTACION) se eliminaron: esa
        # capacidad ahora es una decision de inversion (n_ssee_k mas abajo,
        # decidida UNA sola vez para todo el horizonte, sin cota fisica --
        # mismo patron que G_g/H).
        model.n_peak_max = pyo.Param(
            initialize=math.floor(self.mine_system.chargers.get_p_peak_dist() / _p_charger_val),
            mutable=False,
            within=pyo.NonNegativeIntegers,
        )
        model.c_inv_ssee_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_inv_ssee(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.charger_cost = pyo.Param(initialize=self.mine_system.chargers.get_charger_cost(), mutable=False)
        model.battery_cost = pyo.Param(initialize=self.mine_system.chargers.get_battery_cost(), mutable=False)
        # Cantidad de LHD swap efectivamente activos (con al menos un nodo
        # asignado) en cada año, segun NodeAssignment (fuente ya validada de
        # la rampa de flota -- ver hoja FleetByYear). Usado en n_battery_fleet_def
        # (ConstraintRules) para la flota fisica de baterias a degradar/
        # reemplazar: antes se usaba len(model.slhd_set) (roster completo,
        # constante en todos los años), lo que sobrestimaba las baterias
        # instaladas en los años en que todavia no esta activo todo el roster.
        _na_active = self.time_series.mapper['NodeAssignment']
        _slhd_names = set(model.slhd_set)
        model.n_active_slhd = pyo.Param(
            model.years,
            initialize={
                y: len(set(_na_active.loc[_na_active['year'] == y, 'elhd_name']) & _slhd_names)
                for y in model.years
            },
            within=pyo.NonNegativeIntegers,
            mutable=False,
        )
        model.scaling_factor_op_cost = pyo.Param(initialize=self.time_series.scaling_factor_op_cost, mutable=True)
        model.demand_charge_coef = pyo.Param(initialize=12 * 10, mutable=True)
        #Parametros estaciones de carga
        model.station_cost_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_station_cost(k) for k in model.stations_set}, mutable=False)
        model.c_bays_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_bays(k) for k in model.stations_set}, mutable=False)
        model.c_charger_space_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_charger_space(k) for k in model.stations_set}, mutable=False)
        model.c_battery_space_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_battery_space(k) for k in model.stations_set}, mutable=False)
        model.max_bays_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_max_bays(k) for k in model.stations_set}, mutable=False)
        model.max_batteries_per_bay_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_max_batteries_per_bay(k) for k in model.stations_set}, mutable=False)
        model.max_chargers_per_bay_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_max_chargers_per_bay(k) for k in model.stations_set}, mutable=False)
        model.c_crane_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_crane(k) for k in model.stations_set}, mutable=False)
        #model.t_charge = pyo.Param(model.lhd_set, initialize={i: self.mine_system.elhd.get_charge_time(i) for i in model.lhd_set}, mutable=False)
        # t_charge en intervalos con delta_t en horas:
        # ((model.bmax_b - model.bmax_b*model.bmin_b)/model.p_charger)/model.delta_t
        # Se usa solo el primer �ndice de slhd_set.
        first_slhd = next(iter(model.slhd_set), None)
        # eta_charge reduce la potencia efectiva que llega a la bateria, por lo
        # que se necesitan mas intervalos para completar la carga.
        model.t_charge = pyo.Param(initialize=int(math.floor(((((value(model.bmax_b[first_slhd]) - value(model.bmax_b[first_slhd]) * value(model.bmin_b[first_slhd])) / (value(model.p_charger) * value(model.eta_charge_i[first_slhd]))) / value(model.delta_t)) + 0.5))), mutable=False)

        # Parámetros de generación renovable (solo si existen generadores)
        if len(list(model.gen_set)) > 0:
            gen = self.mine_system.generators
            model.c_inv_g = pyo.Param(
                model.gen_set,
                initialize={g: gen.get_c_inv(g) for g in model.gen_set},
                mutable=False)
            model.c_op_g = pyo.Param(
                model.gen_set,
                initialize={g: gen.get_c_op(g) for g in model.gen_set},
                mutable=False)
            model.p_max_g = pyo.Param(
                model.gen_set,
                initialize={g: gen.get_p_max(g) for g in model.gen_set},
                mutable=False)
            model.g_max_g = pyo.Param(
                model.gen_set,
                initialize={g: gen.get_g_max(g) for g in model.gen_set},
                mutable=False)
            # Vida util para el valor residual (0 = sin valor residual), ver
            # ObjectiveRules._residual_fraction.
            model.vida_util_g = pyo.Param(
                model.gen_set,
                initialize={g: gen.get_vida_util(g) for g in model.gen_set},
                mutable=False)
            model.alpha_g = pyo.Param(
                model.gen_set, model.years, model.days, model.time_intervals_set,
                initialize={(g, y, d, t): self.time_series.get_alpha_g(g, d, t)
                            for g in model.gen_set
                            for y in model.years
                            for d in model.days
                            for t in model.time_intervals_set},
                mutable=False)

        # Parámetros de almacenamiento BESS (solo si existen unidades)
        if len(list(model.storage_set)) > 0:
            storage_names = list(model.storage_set)
            if len(storage_names) > 1:
                # El modelo de inversion multi-anio de BESS (H, sin indice h)
                # asume un unico cluster de almacenamiento candidato, ver
                # docs/restricciones_modelo.tex sec. Sistema de distribucion
                # electrica, generacion y almacenamiento.
                raise ValueError(
                    "El modelo de inversion multi-anio de BESS asume un unico "
                    "cluster de almacenamiento (una sola fila en la hoja "
                    f"Storage); se encontraron {len(storage_names)}: {storage_names}"
                )
            stor = self.mine_system.storage
            model.c_inv_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_c_inv(h) for h in model.storage_set},
                mutable=False)
            model.c_op_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_c_op(h) for h in model.storage_set},
                mutable=False)
            model.p_max_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_p_max(h) for h in model.storage_set},
                mutable=False)
            model.eta_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_eta(h) for h in model.storage_set},
                mutable=False)
            model.a_min_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_a_min(h) for h in model.storage_set},
                mutable=False)
            model.a_max_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_a_max(h) for h in model.storage_set},
                mutable=False)
            # Cota de unidades del cluster instalables en todo el horizonte
            # (H no tiene cota superior natural al ser entera).
            model.h_max = pyo.Param(initialize=stor.get_h_max(storage_names[0]), mutable=False)
            model.vida_util_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_vida_util(h) for h in model.storage_set},
                mutable=False)

        # Degradacion/reemplazo de baterias del pool de swap (global, solo
        # si la hoja BatteryDegradation existe)
        bd = self.mine_system.battery_degradation
        if bd is not None:
            model.gamma_coef = pyo.Param(initialize=bd.get_gamma_coef(), mutable=True)
            model.c_bat_replace = pyo.Param(initialize=bd.get_c_bat_replace(), mutable=True)
            model.min_capacity_fraction = pyo.Param(initialize=bd.get_min_capacity_fraction(), mutable=True)

            # Capacidad de referencia del pool: todas las baterias de swap
            # (slhd_set) deben compartir la misma capacidad nominal, porque
            # b_bar/R se modelan una vez para todo el pool, no por LHD/estacion.
            bmax_values = {round(float(self.mine_system.elhd.get_e_max(b)), 6) for b in model.slhd_set}
            if len(bmax_values) > 1:
                raise ValueError(
                    "Degradacion de bateria (pool global) requiere que todas las "
                    f"baterias de swap compartan la misma capacidad nominal (e_max); "
                    f"valores encontrados: {bmax_values}"
                )
            model.b_max_pool = pyo.Param(initialize=next(iter(bmax_values)), mutable=False)

        # Tasa de descuento: 0.0 (sin descuento, comportamiento actual) si no
        # hay datos de degradacion cargados o si la hoja no trae la columna.
        model.discount_rate = pyo.Param(initialize=(bd.get_discount_rate() if bd is not None else 0.0), mutable=True)

class BoundRules(OptRules):

    def Z(self, model, i, y, d, t):
        return 0, 1

    def Z_charge(self, model, k, i, y, d, t):
        return 0, 1

    def B(self, model, b, y, d, t):
        return (0, model.bmax_b[b])

    def _energia_swap_cotas(self, model):
        """{año: (E_min, E_max)} de EnergyConsumed en kWh (dias representativos,
        sin escalar al año) valida para CUALQUIER solucion factible: las visitas
        al nodo j en (y, d) estan entre las cotas de ConstraintRules.production
        (se toma la mas ancha entre los LHD que pueden ir). E_min usa la visita
        de menor energia (0 si va un LHD que no es de swap: su energia no
        cuenta en EnergyConsumed); E_max, la de mayor energia entre los de swap."""
        swap = set(model.slhd_set)
        cand = {}
        for (i, j, y, d, _t) in model.Y_INDEX:
            cand.setdefault((y, d, j), set()).add(i)
        cotas = {y: [0.0, 0.0] for y in model.years}
        for (y, d, j), lhds in cand.items():
            vis = [ConstraintRules.production_visit_bounds(self, model, y, j, i) for i in lhds]
            lb = max(min(v[0] for v in vis), 0)
            ub = max(v[1] for v in vis)
            e = [value(model.pe_i[i, j]) * value(model.d_i[i, j]) * self.time_series.get_n_trips(j, i)
                 for i in lhds if i in swap]
            cotas[y][0] += lb * (min(e) if len(e) == len(lhds) else 0.0)
            cotas[y][1] += ub * max(e, default=0.0)
        return {y: tuple(c) for y, c in cotas.items()}

    def build_all_variables(self, model):
        # Y(i,j,d,t) solo si j ? Nodes_assigned_at_interval(d,t,i)
        def _init_ZSWAP_INDEX(m):
            for slhd in m.slhd_set:
                station_list = self.time_series.mapper['Stations_per_elhd'].get(slhd, [])   
                for k in station_list:
                    yield (k,slhd)
        model.ZSWAP_INDEX = pyo.Set(dimen=2, initialize=_init_ZSWAP_INDEX)
        def _ZSWAP_DAYS_TIME(m):
            for (k,i) in m.ZSWAP_INDEX:
                for y in m.years:
                    for d in m.days:
                        for t in m.time_intervals_set:
                            yield (k, i, y, d, t)
        model.ZSWAP_DAYS_TIME = pyo.Set(dimen=5, initialize=_ZSWAP_DAYS_TIME)
        def _init_Y_INDEX(m):
            for y in m.years:
                for d in m.days:
                    for t in m.time_intervals_set:
                        for i in m.lhd_set:
                            node_list = self.time_series.mapper['Nodes_assigned_at_interval'][(y, d, t, i)]
                            for j in node_list:
                                yield (i, j, y, d, t)
        # Sets de �ndices (solo contienen tuplas v�lidas)
        model.Y_INDEX = pyo.Set(dimen=5, initialize=_init_Y_INDEX)
        # Peak intervals set (for demand-charge constraints)
        def _init_peak_set(m):
            return tuple(self._get_peak_intervals())
        model.time_intervals_peak_set = pyo.Set(initialize=_init_peak_set)
        # Variable binaria que indica si hay penalidad en la producci�n por swap
        #model.Z_pen = pyo.Var(model.Y_INDEX, domain=pyo.NonNegativeReals)
        #Viaje completo de LHD i al nodo j en (d,t)
        model.Y = pyo.Var(model.Y_INDEX, domain=pyo.Binary)
        # Variable binaria que indica si el LHD esta inactivo o no
        model.Z         = pyo.Var(model.lhd_set, model.years, model.days, model.time_intervals_set, bounds=self.Z, domain=pyo.Binary)
        # Variable binaria que indica si el LHD est� cargando
        #model.Z_charge  = pyo.Var(model.stations_set, model.elhd_set, model.days, model.time_intervals_set,                          bounds=self.Z_charge, domain=pyo.Binary)
        # Variable binaria que indica si el LHD reliza un swap
        model.Z_swap    = pyo.Var(model.ZSWAP_DAYS_TIME, domain=pyo.Binary)
        # Inicio/fin de una asignacion a extraccion (Y agregado sobre nodos),
        # para exigir minimo 2 intervalos consecutivos asignado a extraccion.
        model.StartAssign = pyo.Var(model.slhd_set, model.years, model.days, model.time_intervals_set, domain=pyo.Binary)
        model.EndAssign   = pyo.Var(model.slhd_set, model.years, model.days, model.time_intervals_set, domain=pyo.Binary)
        # Potencia de carga de bater�a b en (d,t)
        #model.P         = pyo.Var(model.stations_set,model.elhd_set, model.days, model.time_intervals_set, domain=pyo.NonNegativeReals)
        # SOC de bater�a b al final de (d,t)
        model.B         = pyo.Var(model.lhd_set, model.years, model.days, model.time_intervals_set_zero, domain=pyo.NonNegativeReals)
        # Inversion multi-anio: X/N_bays/N_chargers/N_batteries pasan a ser el
        # STOCK acumulado por año (usado en el resto de las restricciones
        # operativas), y Delta_* es la decision de inversion propiamente tal
        # del año y (la que entra al costo). Ver restricciones de enlace
        # link_station_stock/link_bays_stock/link_charger_stock/
        # link_battery_stock mas abajo, que acumulan Delta_* año a año desde
        # un stock inicial cero (escenario greenfield). Sin cota manual
        # (1,12): la cota real viene de max_n_bays/max_chargers_per_bay_constr/
        # max_batteries_per_bay_constr (datos de la hoja stations).
        if self.exogenous_stations is None:
            model.X                = pyo.Var(model.stations_set, model.years, domain=pyo.Binary)
            model.Delta_X          = pyo.Var(model.stations_set, model.years, domain=pyo.Binary)
        else:
            # Modo descompuesto: X es exogeno (parametro fijo), sin Delta_X ni
            # link_station_stock asociado -- la apertura de naves se decide
            # fuera del subproblema del año porque la asignacion equipo-nave es
            # estatica. exogenous_stations: dict {(k, y): 0/1}.
            model.X = pyo.Param(
                model.stations_set, model.years,
                initialize=lambda m, k, y: self.exogenous_stations[(k, y)],
                within=pyo.Binary, mutable=False,
            )
        model.N_bays           = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        model.Delta_N_bays     = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        model.N_chargers       = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        model.Delta_N_chargers = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        # Potencia de subestacion, expresada como conteo entero de baterias
        # cargando en paralelo (mismo conteo que usa max_installed_capacity_
        # swap) en vez de kW -- decidida UNA sola vez para todo el horizonte
        # (sin indice de año, sin Delta), mismo patron que G_g/H, sin cota
        # fisica.
        # Modulos de subestacion comprados en la nave k: la capacidad instalada
        # es P_SSEE_STEP * n_ssee_k[k] kW (ver max_installed_capacity_swap).
        model.n_ssee_k = pyo.Var(model.stations_set, domain=pyo.NonNegativeIntegers)
        #Inicio de una carga on-board
        #model.StartCharge = pyo.Var(model.stations_set, model.elhd_set, model.days, model.time_intervals_set, domain=pyo.Binary)
        # Indica si termina una carga en t
        #model.EndCharge = pyo.Var(model.stations_set, model.elhd_set, model.days, model.time_intervals_set, domain=pyo.Binary)
        # Cantidad de bater�as en estaci�n
        model.N_batteries       = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        model.Delta_N_batteries = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        # Tope opcional de baterias y cargadores por estacion (ELMO_TOPE_ESTACION,
        # ver tope_estacion). N_chargers <= N_batteries ya esta en el modelo.
        _tope = tope_estacion()
        if _tope is not None:
            for k in model.stations_set:
                for y in model.years:
                    model.N_batteries[k, y].setub(_tope)
                    model.N_chargers[k, y].setub(_tope)
        # Variable que actualiza el estado de carga de la bater�a del LHD
        model.B_s = pyo.Var(model.slhd_set, model.years, model.days, model.time_intervals_set_zero, domain=pyo.NonNegativeReals)
        # N�mero de bater�as cargadas en el intervalo t en la estaci�n k
        model.S = pyo.Var(model.stations_set, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeIntegers)
        # N�mero de bater�as que comienzan a cargar en a y siguen conectadas en t en la estaci�n k
        #
        # Sv[k,y,d,t,a] solo puede ser distinto de 0 si "a" (inicio de carga)
        # cae dentro de la ventana de duracion de carga que termina en t:
        # a en [max(t0, t-t_charge+1), t] -- la carga que empieza en a ocupa
        # el cargador y consume p_charger en a, a+1, ..., a+t_charge-1
        # (t_charge intervalos; antes la ventana terminaba en t-1 y la carga
        # consumia solo t_charge-1 intervalos: 95 % de la energia necesaria
        # con 0,5C, 79 % con 1C y 63 % con 2C, 2026-10-22). Fuera de esa ventana,
        # charging_duration_rule (mas abajo) lo fija en 0 de todas formas, y
        # Sv no aparece en la funcion objetivo (solo en restricciones <= y en
        # power_balance), asi que esas combinaciones nunca tienen incentivo a
        # ser > 0. Antes se declaraba sobre el producto cartesiano COMPLETO
        # time_intervals_set x time_intervals_set (t_charge suele ser una
        # fraccion pequeña de la cantidad total de intervalos del dia), lo que
        # generaba una cantidad de variables/restricciones triviales ("=0")
        # cuadratica en el numero de intervalos y dominaba el tiempo de
        # construccion del modelo. SV_INDEX solo contiene las combinaciones
        # (k,y,d,t,a) fisicamente posibles.
        # Con ELMO_PIPELINE_CICLICO la ventana es circular (ver ventana_carga).
        def _init_SV_INDEX(m):
            intervals = sorted(int(t) for t in m.time_intervals_set)
            t_charge = int(value(m.t_charge))
            for k in m.stations_set:
                for y in m.years:
                    for d in m.days:
                        for t in intervals:
                            for a in ventana_carga(t, intervals, t_charge):
                                yield (k, y, d, t, a)
        model.SV_INDEX = pyo.Set(dimen=5, initialize=_init_SV_INDEX)
        model.Sv = pyo.Var(model.SV_INDEX, domain=pyo.NonNegativeIntegers)
        # N�mero de bater�as descargadas en el intervalo t en la estaci�n k
        model.X_dch = pyo.Var(model.stations_set, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeIntegers)
        # N�mero de bater�as que comienzan a cargar al inicio del intervalo t en la estaci�n k
        model.X_ini = pyo.Var(model.stations_set, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeIntegers)
        # Demanda de bater�as en el intervalo t en la estaci�n k
        model.W = pyo.Var(model.stations_set, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeIntegers)
        # Variable de potencia pico contratada / demand charge
        model.P_pot = pyo.Var(model.years, domain=pyo.NonNegativeReals)
        # Potencia comprada a la red en (d,t) [kW] — siempre presente
        model.P_red = pyo.Var(model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeReals)
        # Variables de generación renovable (solo si existen generadores)
        if len(list(model.gen_set)) > 0:
            # G_g = capacidad instalada (fraccion de p_max_g), decidida UNA
            # sola vez para todo el horizonte (sin indice de año, sin Delta)
            # -- mismo patron que la rama de horizonte unico battery_swapping.
            # Continua (relajacion del numero de unidades de generacion):
            # permite instalar capacidad fraccionaria de cada tecnologia.
            model.G_g = pyo.Var(model.gen_set, domain=pyo.NonNegativeReals)
            model.P_gen = pyo.Var(model.gen_set, model.years, model.days, model.time_intervals_set,
                                  domain=pyo.NonNegativeReals)
            # Curtailment: potencia renovable vertida en (d,t) [kW] — ec. 3.47
            model.Curt_g = pyo.Var(model.gen_set, model.years, model.days, model.time_intervals_set,
                                   domain=pyo.NonNegativeReals)
        # Variables de almacenamiento BESS (solo si existen unidades)
        if len(list(model.storage_set)) > 0:
            # Un unico cluster de almacenamiento (ver guardia de cardinalidad
            # en build_parameters): H = unidades instaladas del cluster,
            # decidida UNA sola vez para todo el horizonte (sin indice de
            # año, sin Delta) -- mismo patron que G_g. Sin indice h a
            # diferencia de la formulacion de horizonte unico (H_h binaria).
            # Continua (relajacion del numero de unidades del cluster BESS).
            model.H = pyo.Var(domain=pyo.NonNegativeReals)
            model.P_bat = pyo.Var(model.storage_set, model.years, model.days, model.time_intervals_set,
                                  domain=pyo.Reals)
            model.A_h = pyo.Var(model.storage_set, model.years, model.days, model.time_intervals_set_zero,
                                domain=pyo.NonNegativeReals)

        # Degradación de batería del pool de swap (global, fleet-wide), solo
        # si hay datos de degradación cargados. Modelo por ciclos con
        # recursión año a año, análogo a carga_ob_multiaño (ver B[y]/D[y]/
        # b_y_link/n_ciclos_link/d_y_fade en ConstraintRules): B[y] (=b_bar[y])
        # es la capacidad POR BATERÍA al inicio del año, D[y] al final. A
        # diferencia de on-board, la ec. de ciclos tiene un factor extra:
        # además de N_ciclos[y]*B[y] hay que multiplicar por
        # n_battery_fleet[y] (acá SÍ es una variable -- tamaño de la flota
        # física de baterías, pool + una por LHD -- a diferencia de on-board
        # donde n_elhd es una constante), así que es un producto de TRES
        # variables. Se reduce a grado 2 introduciendo una variable auxiliar
        # para UNO de los tres productos parciales y encadenando dos
        # restricciones cuadráticas (ver n_total_def/n_ciclos_link en
        # ConstraintRules), resueltas directo por Gurobi (NonConvex=2) -- ya
        # no hace falta el one-hot de n_battery_fleet que usaba la
        # alternativa lineal anterior para exactificar la división por ese
        # factor.
        #
        # De las 3 combinaciones posibles de variable auxiliar (B_total=B*
        # n_battery_fleet: N_ciclos[y]*B_total[y]=RHS; NB=N_ciclos*B:
        # NB[y]*n_battery_fleet[y]=RHS; N_total=N_ciclos*n_battery_fleet:
        # N_total[y]*B[y]=RHS), la relajación en la raíz (LP en el nodo 0)
        # dio IDÉNTICA en las tres (841,912.4) -- este trilineal es una
        # fracción mínima de un modelo de 150k filas/99k binarias dominado
        # por la programación de swaps, así que el pairing no mueve la cota
        # dual de partida. La diferencia real apareció aguas abajo, en el
        # comportamiento del branch-and-bound: probadas las 3 con el mismo
        # presupuesto de tiempo (200s, escenario 320kW, 5 años x 1 día), la
        # variante N_total=N_ciclos*n_battery_fleet fue la ÚNICA que encontró
        # soluciones factibles (10, mejor incumbente 2.62e6) -- B_total y NB
        # no encontraron ninguna en el mismo tiempo (Solution count 0), con
        # cotas duales similares o levemente peores. Se deja N_total activa
        # por eso (mejor comportamiento práctico de Gurobi con esta
        # instancia, no por una relajación matemáticamente más ajustada).
        if self.mine_system.battery_degradation is not None:
            # Flota de LHD swap ACTIVA por año (no el roster completo, ver
            # model.n_active_slhd en OptParameters) -- usada para las cotas
            # del tamaño físico de la flota de baterías por año.
            n_elhd_by_year = {y: int(value(model.n_active_slhd[y])) for y in model.years}
            n_elhd_min = min(n_elhd_by_year.values())
            n_elhd_max = max(n_elhd_by_year.values())

            # Inversion multi-año, arranque greenfield: N_batteries[k,y] parte
            # en 0 (sin piso de 1 por estación), por lo que N_min=0. La cota
            # superior N_max ya no es el literal 12 por estación (asociado a
            # los bounds fijos que tenía N_batteries antes de esta extensión)
            # sino la cota física real de datos: max_bays_k * max_batteries_per_bay_k,
            # sumada sobre todas las estaciones (ver eq. max_naves/
            # max_baterias_nave en docs/restricciones_modelo.tex).
            N_min = 0
            N_max = sum(
                int(value(model.max_bays_k[k])) * int(value(model.max_batteries_per_bay_k[k]))
                for k in model.stations_set
            )
            if tope_estacion() is not None:
                N_max = min(N_max, tope_estacion() * len(model.stations_set))

            # N_batteries_total[y] = tamaño del pool en estación al año y
            # (suma de N_batteries[k,y] por estación) — NO es el total de
            # baterías físicas: cada LHD swap ACTIVO ese año tiene además su
            # propia batería instalada. La flota física completa a
            # degradar/reemplazar es
            # n_battery_fleet[y] = N_batteries_total[y] + n_active_slhd[y]
            # (flota swap ACTIVA ese año, no el roster completo -- ver
            # n_elhd_by_year arriba).
            model.N_batteries_total = pyo.Var(model.years, domain=pyo.NonNegativeIntegers, bounds=(N_min, N_max))

            NF_max = N_max + n_elhd_max
            model.n_battery_fleet = pyo.Var(
                model.years, domain=pyo.NonNegativeIntegers,
                bounds=lambda m, y: (N_min + n_elhd_by_year[y], N_max + n_elhd_by_year[y]),
            )
            # NF_max_param se sigue usando en z_repl_upper2 (costo de
            # reemplazo, sin relación con la ec. 3 de degradación). Es un
            # big-M global (max sobre años de NF_max), no necesita ser
            # ajustado por año -- solo debe ser una cota válida en todos.
            model.NF_max_param = pyo.Param(initialize=NF_max, mutable=False)

            b_max_val = value(model.b_max_pool)
            min_frac_val = value(model.min_capacity_fraction)
            B_L = min_frac_val * b_max_val
            B_U = b_max_val
            model.B_L = pyo.Param(initialize=B_L, mutable=False)
            model.B_U = pyo.Param(initialize=B_U, mutable=False)

            # Energía máxima cargable en un año por toda la flota (todas las
            # estaciones a su N_batteries máximo físico (max_bays_k *
            # max_batteries_per_bay_k, ya sumado en N_max arriba), todos los
            # días representativos del año, a potencia nominal del cargador).
            # SIN escalar a año completo todavía (mismas unidades que
            # EnergyConsumed[y], ver energy_consumed_def en ConstraintRules) --
            # se escala explícito con scaling_factor_op_cost donde haga falta
            # (ver n_ciclos_max abajo y n_ciclos_link).
            n_slots_per_year = N_max * len(model.days) * len(model.time_intervals_set)
            max_energy_per_year = n_slots_per_year * value(model.p_charger) * value(model.delta_t)

            # Cota (holgada) de N_ciclos[y]: peor caso = máxima energía anual
            # posible / mínima capacidad total instalada posible en CUALQUIER
            # año (N_min + n_elhd_min * B_L). Se usa el mínimo de flota activa
            # entre años (no un año fijo) para que la cota sea válida en
            # todos; se resguarda con max(.,1) por si algún año tuviera 0 LHD
            # swap activos (evita división por cero). Necesaria para que
            # Gurobi arme la relajación McCormick de los bilineales de
            # n_ciclos_link/n_total_def.
            nf_min_for_bound = N_min + max(n_elhd_min, 1)
            n_ciclos_max = (max_energy_per_year * value(model.scaling_factor_op_cost)) / (nf_min_for_bound * B_L)

            model.R        = pyo.Var(model.years, domain=pyo.Binary)
            model.b_bar    = pyo.Var(model.years, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
            model.D        = pyo.Var(model.years, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
            # Version 5 (ELMO_CARGA_CAPACIDAD_REAL): duracion de la carga del dia
            # segun la capacidad del año, ver niveles_carga y charging_tail_*.
            # Indexada por dia para que quede local al subproblema (y, d).
            if carga_capacidad_real():
                niveles = niveles_carga(model, B_L, B_U)
                model.niveles_carga = pyo.Set(initialize=sorted(niveles))
                model.cap_carga = pyo.Param(model.niveles_carga, initialize=niveles, mutable=False)
                model.u_tc = pyo.Var(model.years, model.days, model.niveles_carga, domain=pyo.Binary)

            # Energía CONSUMIDA por los LHD (descarga real, misma expresión
            # que el término "discharge" de battery_soc_swap) en el año y --
            # se usa consumo en vez de energía cargada en estación (Sv)
            # porque esta última puede quedar desfasada del consumo real
            # dentro de un mismo día representativo (una batería swapeada
            # tarde en el día puede no terminar de cargar ese mismo día), lo
            # que subestimaba el desgaste — además así es comparable con
            # on-board, que mide energía en la misma batería que descarga.
            # En MWh (ver ESCALA_UNIDADES); max_energy_per_year sigue en kWh.
            model.EnergyConsumed = pyo.Var(model.years, domain=pyo.NonNegativeReals,
                                           bounds=(0, max_energy_per_year / ESCALA_UNIDADES["EnergyConsumed"]))
            # N_ciclos y N_total en MILES de ciclos (ver ESCALA_UNIDADES).
            s_cic = ESCALA_UNIDADES["N_ciclos"]
            model.N_ciclos = pyo.Var(model.years, domain=pyo.NonNegativeReals, bounds=(0, n_ciclos_max / s_cic))
            # N_total[y] = N_ciclos[y] * n_battery_fleet[y]: ciclos
            # equivalentes TOTALES de la flota de baterías en el año y (no
            # por batería) -- variable auxiliar elegida para la reducción de
            # grado del trilineal, ver nota de comparación empírica arriba.
            model.N_total = pyo.Var(model.years, domain=pyo.NonNegativeReals,
                                    bounds=(0, n_ciclos_max * NF_max / ESCALA_UNIDADES["N_total"]))

            # Cotas POR AÑO (2026-10-22). Las globales de arriba (energia
            # maxima de los cargadores, N_ciclos >= 0) dejaban la relajacion
            # de la ec. 3 tan floja que el modelo contaba ~40% de los ciclos
            # fisicos (ver build_mccormick_degradation_block). La energia del
            # año queda entre las visitas minimas y maximas por nodo de
            # production; de ahi N_total = E/b_bar y N_ciclos = N_total/flota.
            scal = value(model.scaling_factor_op_cost)
            s_ec = ESCALA_UNIDADES["EnergyConsumed"]
            s_nt = ESCALA_UNIDADES["N_total"]
            for y, (e_min, e_max) in self._energia_swap_cotas(model).items():
                nf_l = N_min + n_elhd_by_year[y]
                nf_u = N_max + n_elhd_by_year[y]
                nt_l = e_min / s_ec * scal / B_U
                nt_u = e_max / s_ec * scal / B_L
                model.EnergyConsumed[y].setlb(e_min / s_ec)
                model.EnergyConsumed[y].setub(min(model.EnergyConsumed[y].ub, e_max / s_ec))
                model.N_total[y].setlb(nt_l * s_ec / s_nt)
                model.N_total[y].setub(min(model.N_total[y].ub, nt_u * s_ec / s_nt))
                model.N_ciclos[y].setlb(nt_l * s_ec / s_cic / nf_u)
                if nf_l >= 1:
                    model.N_ciclos[y].setub(min(model.N_ciclos[y].ub, nt_u * s_ec / s_cic / nf_l))

            # Linealización exacta (big-M) de P_bbar_zagg[i,y,d,t] = b_bar[y] *
            # z_agg (z_agg = suma de Z_swap para el LHD i en (y,d,t)) — evita
            # el producto variable×variable b_bar[y]*z_agg dentro de las
            # fórmulas Big-M de battery_soc_swap_update_1/4 (y swap_soc_limit_30).
            # No tiene relación con la ec. 3 de degradación (restricción de
            # SOC aparte) -- se mantiene igual que antes.
            model.P_bbar_zagg = pyo.Var(model.slhd_set, model.years, model.days, model.time_intervals_set,
                                         domain=pyo.NonNegativeReals, bounds=(0, b_max_val))

            years_sorted = sorted(model.years)
            # B[y1] = b_max_pool fijo (ec. 5) y R[y1] = 0 fijo -- la batería
            # ya es nueva en el primer año, así que "reemplazarla" en y1 no
            # tiene efecto sobre la capacidad y solo agregaría costo evitable
            # (mismo patrón que carga_ob_multiaño). Es el primer año GLOBAL del
            # horizonte, self._first_year(), NO years_sorted[0]: en un bloque de
            # la descomposición model.years tiene un solo año, y fijar ahi la
            # condición de borde le daría batería nueva a todos los años.
            first_year = self._first_year()
            if first_year in model.years:
                model.b_bar[first_year].fix(b_max_val)
                model.R[first_year].fix(0)

            later_years = [y for y in years_sorted if y != first_year]
            if later_years:
                # b_y_link (ec. 2) aplica para todo año salvo el primero,
                # usando D[y-1] -- ver ConstraintRules.b_y_link.
                model.later_years_set = pyo.Set(initialize=later_years, within=model.years)

            # Z_repl[y] = R[y] * n_battery_fleet[y] (linealización big-M del
            # producto binario x entero, para el costo de reemplazo de TODA
            # la flota física: pool en estación + una batería por LHD). No
            # tiene relación con la ec. 3 (es el lado del COSTO) -- se
            # mantiene igual que antes.
            model.Z_repl = pyo.Var(model.years, domain=pyo.NonNegativeReals, bounds=(0, NF_max))

            if self.usa_cohortes():
                self._variables_cohortes(model, N_max, B_L, B_U)

    def _variables_cohortes(self, model, N_max, B_L, B_U):
        """Variables del reemplazo por cohortes (ver cohortes_activas). Indices:
        (c, y) cohorte de LHD c viva el año y; (p, y) cohorte del pool comprada el
        año p, para y >= p. Capacidades de inicio (cS) y fin (cE) de año; Rc_* = 1
        si la cohorte se reemplaza al inicio de y (solo y posterior a la entrada);
        om_* = Rc * cE[y-1] (capacidad que se retira al reemplazar). Pool: a_P[p] = 1
        si se compraron baterias el año p, bit_P su expansion binaria (para los
        productos cantidad x capacidad), ZP = Rc_P * cantidad, piR = bit * om_P y
        piT = bit * cE_P del ultimo año (valor residual).

        En un bloque anual de la descomposicion (model.years = {y}) los indices se
        restringen a ese año: las cohortes vivas en y, a_P/bit_P solo de las compras
        de y y piT solo en el bloque del ultimo año (sobre todas las compras). Lo que
        viene de antes entra por copias (cEh_L, cEh_P, aPh, bitPh) que el bloque
        liga al estado heredado. Las expresiones coh_x* (en todo modelo con
        cohortes) dan ese estado al final de cada año sobre indices GLOBALES --
        cohortes que no existen ese año valen 0 --, que es lo que piden los
        enlaces de la descomposicion (YearBlockBuilder._add_cohort_states)."""
        dc = self.datos_cohortes(model)
        años = dc["years"]
        en = set(model.years)
        pares_L = sorted(par for par in dc["L"] if par[1] in en)
        pares_P = [(p, y) for p in años for y in años if y >= p and y in en]
        rep_L = [(c, y) for (c, y) in pares_L if y > c]
        rep_P = [(p, y) for (p, y) in pares_P if y > p]
        n_bits = max(1, int(math.ceil(math.log2(N_max + 1)))) if N_max > 0 else 1
        model.coh_L = pyo.Set(dimen=2, initialize=pares_L, ordered=True)
        model.coh_P = pyo.Set(dimen=2, initialize=pares_P, ordered=True)
        model.coh_L_rep = pyo.Set(dimen=2, initialize=rep_L, ordered=True)
        model.coh_P_rep = pyo.Set(dimen=2, initialize=rep_P, ordered=True)
        model.coh_bits = pyo.Set(initialize=list(range(n_bits)), ordered=True)
        model.coh_Pmax = pyo.Param(initialize=N_max, mutable=False)
        # Indices globales del estado de cohortes, y compras con piT (ultimo año).
        model.coh_glob_L = pyo.Set(initialize=sorted(dc["entradas"]), ordered=True)
        model.coh_glob_P = pyo.Set(initialize=años, ordered=True)
        model.coh_glob_bits = pyo.Set(dimen=2, initialize=[(p, b) for p in años for b in range(n_bits)],
                                      ordered=True)
        model.coh_piT_years = pyo.Set(initialize=(años if años[-1] in en else []), ordered=True)

        model.cS_L = pyo.Var(model.coh_L, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
        model.cE_L = pyo.Var(model.coh_L, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
        model.cS_P = pyo.Var(model.coh_P, domain=pyo.NonNegativeReals, bounds=(0, B_U))
        model.cE_P = pyo.Var(model.coh_P, domain=pyo.NonNegativeReals, bounds=(0, B_U))
        model.Rc_L = pyo.Var(model.coh_L_rep, domain=pyo.Binary)
        model.Rc_P = pyo.Var(model.coh_P_rep, domain=pyo.Binary)
        model.om_L = pyo.Var(model.coh_L_rep, domain=pyo.NonNegativeReals, bounds=(0, B_U))
        model.om_P = pyo.Var(model.coh_P_rep, domain=pyo.NonNegativeReals, bounds=(0, B_U))
        model.a_P = pyo.Var(model.years, domain=pyo.Binary)
        model.bit_P = pyo.Var(model.years, model.coh_bits, domain=pyo.Binary)
        model.ZP = pyo.Var(model.coh_P_rep, domain=pyo.NonNegativeReals, bounds=(0, N_max))
        model.piR = pyo.Var(model.coh_P_rep, model.coh_bits, domain=pyo.NonNegativeReals, bounds=(0, B_U))
        model.piT = pyo.Var(model.coh_piT_years, model.coh_bits, domain=pyo.NonNegativeReals,
                            bounds=(0, B_U))
        # Al entrar la cohorte esta nueva.
        for (c, y) in pares_L:
            if y == c:
                model.cS_L[c, y].fix(B_U)
        for (p, y) in pares_P:
            if y == p:
                model.cS_P[p, y].fix(B_U)

        # Bloque anual que no es el primero: copias del estado heredado (capacidad de
        # fin del año anterior de cada cohorte y compras del pool de años previos).
        # Las liga a sus parametros heredados YearBlockBuilder (link_coh*).
        primero = años[0]
        if self.is_decomposed_block and primero not in en:
            model.cEh_L = pyo.Var(model.coh_glob_L, domain=pyo.NonNegativeReals, bounds=(0, B_U))
            model.cEh_P = pyo.Var(model.coh_glob_P, domain=pyo.NonNegativeReals, bounds=(0, B_U))
            model.aPh = pyo.Var(model.coh_glob_P, domain=pyo.NonNegativeReals, bounds=(0, 1))
            model.bitPh = pyo.Var(model.coh_glob_bits, domain=pyo.NonNegativeReals, bounds=(0, 1))

        # Estado de fin de año sobre indices globales (0 si la cohorte no existe).
        def _xL(m, c, y):
            return m.cE_L[c, y] if (c, y) in m.coh_L else 0.0

        def _xP(m, p, y):
            return m.cE_P[p, y] if (p, y) in m.coh_P else 0.0

        def _xA(m, p, y):
            return self._coh_a(m, p) if p <= y else 0.0

        def _xB(m, p, b, y):
            return self._coh_bit(m, p, b) if p <= y else 0.0
        model.coh_xL = pyo.Expression(model.coh_glob_L, model.years, rule=_xL)
        model.coh_xP = pyo.Expression(model.coh_glob_P, model.years, rule=_xP)
        model.coh_xA = pyo.Expression(model.coh_glob_P, model.years, rule=_xA)
        model.coh_xB = pyo.Expression(model.coh_glob_bits, model.years, rule=_xB)

from src.optimization.functions import OptRules
import pyomo.environ as pyo

class ConstraintRules(OptRules):

    def _pool_capacity(self, model, i, y):
        """Capacidad de referencia de la batería del LHD/pool en el año y:
        b_bar[y] si hay datos de degradación cargados (capacidad que se
        degrada año a año), si no la capacidad fija bmax_b[i] (comportamiento
        original, sin degradación)."""
        if self.mine_system.battery_degradation is not None:
            return model.b_bar[y]
        return model.bmax_b[i]

    # ==========================================================
    # 1) Estado operacional del LHD (swap)
    # ==========================================================

    def state_unique_elhd_swap(self, model, i, y, d, t):
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not nodes:
            return pyo.Constraint.Skip
        return model.Z[i, y, d, t] + sum(model.Y[i, j, y, d, t] for j in nodes) + sum(model.Z_swap[k, i, y, d, t] for k in valid_k_list) == 1

    def between_shifts_elhd_swap(self, model, i, y, d, t):
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        return model.Z[i, y, d, t] + sum(model.Z_swap[k, i, y, d, t] for k in valid_k_list) == 1

    def swap_only_meal_or_between_shifts(self, model, k, i, y, d, t):
        """Solo se permite hacer swap (Z_swap = 1) durante colación o entre turnos."""
        if t in model.time_intervals_meal_set or t in model.time_intervals_between_shifts_set:
            return pyo.Constraint.Skip
        return model.Z_swap[k, i, y, d, t] == 0

    def swap_only_meal_or_between_shifts_det(self, model, k, i, y, d, t):
        """Version DET de swap_only_meal_or_between_shifts.

        Se permite hacer swap (Z_swap = 1) durante colación DET
        (time_intervals_meal_det_set), road_clearing DET
        (time_intervals_road_clearing_det_set) o entre turnos. Durante
        maintenance el LHD debe permanecer detenido sin swap, por lo que
        esas ventanas no se incluyen aquí. Fuera de esas ventanas el swap
        queda prohibido, sin importar si el equipo está detenido o no.

        Se registra solo cuando free_charging=False; con --free_charging la
        reemplaza no_swap_maintenance_det. Con --free_maintenance las ventanas
        de maintenance DET pasan a habilitarse también aquí, porque dejan de
        ser detención (ver OptRules.build_sets).
        """
        if (
            t in model.time_intervals_meal_det_set
            or t in model.time_intervals_road_clearing_det_set
            or t in model.time_intervals_between_shifts_det_set
            or (self.free_maintenance and t in model.time_intervals_maintenance_det_set)
        ):
            return pyo.Constraint.Skip
        return model.Z_swap[k, i, y, d, t] == 0

    def no_swap_maintenance_det(self, model, k, i, y, d, t):
        """Swap liberado (--free_charging): versión permisiva de
        swap_only_meal_or_between_shifts_det.

        Aquella permite hacer swap SOLO en meal/road_clearing/between_shifts
        DET y lo prohíbe en el resto del día; esta invierte el criterio y lo
        prohíbe ÚNICAMENTE durante maintenance DET, donde el LHD está en
        servicio. En esa ventana det_stop_all (Z + sum Z_swap == 1) queda
        entonces con Z_swap = 0 forzado, o sea Z = 1: detenido puro, igual
        que en el régimen restringido.

        Se registra en lugar de swap_only_meal_or_between_shifts_det, nunca
        junto a ella (ver build_all_constraints).
        """
        if t not in model.time_intervals_maintenance_det_set:
            return pyo.Constraint.Skip
        return model.Z_swap[k, i, y, d, t] == 0

    # Análogo a charge_state/min_charge_duration de la rama on-board, pero
    # para el estado agregado "asignado a extracción" (Assign = suma de Y
    # sobre todos los nodos j asignables al LHD i en (y,d,t)).
    def assign_state(self, model, i, y, d, t):
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        assign_sum = sum(model.Y[i, j, y, d, t] for j in nodes)
        t0 = self.time_series.get_time_intervals()[0]
        if t > t0:
            nodes_prev = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t-1, i), [])
            assign_sum_prev = sum(model.Y[i, j, y, d, t-1] for j in nodes_prev)
            return assign_sum - assign_sum_prev == model.StartAssign[i, y, d, t] - model.EndAssign[i, y, d, t]
        else:
            return assign_sum == model.StartAssign[i, y, d, t] - model.EndAssign[i, y, d, t]

    # Si el LHD i arranca una asignación a extracción (a cualquier nodo j) en
    # t, debe mantenerse asignado (a algún nodo, no necesariamente el mismo)
    # en t+1 — mínimo 2 intervalos consecutivos.
    def min_assign_duration(self, model, i, y, d, t):
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        t_fin = self.time_series.get_time_intervals()[-1]
        assign_sum_t = sum(model.Y[i, j, y, d, t] for j in nodes)
        if t == t_fin:
            return assign_sum_t == 0
        nodes_next = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t+1, i), [])
        assign_sum_next = sum(model.Y[i, j, y, d, t+1] for j in nodes_next)
        return assign_sum_t + assign_sum_next >= 2 * model.StartAssign[i, y, d, t]

    # ==========================================================
    # 2) Energ�a y SOC de bater�a (swap)
    # ==========================================================

    # Estado de energ�a considerando swap de bater�as
    def battery_soc_swap(self, model, i, y, d, t):
        t0 = self.time_series.get_time_intervals()[0]
        discharge = sum(model.Y[i, j, y, d, t] * model.pe_i[i, j] * model.d_i[i, j] * self.time_series.get_n_trips(j, i)
            for j in self.time_series.mapper['Nodes_assigned_at_interval'][(y, d, t, i)])
        # El consumo de traccion se retira de la bateria amplificado por
        # 1/eta_discharge (perdidas internas de descarga, hoja LHD).
        discharge_eff = discharge / model.eta_discharge_i[i]
        if t >= t0:
            return model.B[i, y, d, t] == model.B_s[i, y, d, t-1] - discharge_eff

        else:
            return pyo.Constraint.Skip

    # Definici�n de B_s: actualizaci�n del estado de carga con swap (Convex-Hull Formulation)
    # New formulation: tighter Big-M coefficients for improved LP relaxation
    # z_agg = sum of Z_swap over all valid stations k for LHD i at (d,t)
    # U = b_max[i], L = b_min[i] * b_max[i]
    # Constraints:
    #   (1) B_s <= B + (U - L) * z_agg  (tighter upper bound when z=0: B_s <= B)
    #   (2) B_s >= B                    (sharpened lower bound)
    #   (3) B_s <= U                    (unconditional upper limit)
    #   (4) B_s >= L + (U - L) * z_agg  (dynamic lower limit: when z=0: B_s >= L impossible unless B >= L)
    
    def _z_agg_swap(self, model, i, y, d, t):
        """z_agg = suma de Z_swap sobre las estaciones válidas para el LHD i
        en (y,d,t). Efectivamente 0/1 (max_swaps limita la suma a <= 1)."""
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        return sum(model.Z_swap[k, i, y, d, t] for k in valid_k_list)

    # P_bbar_zagg[i,y,d,t] = b_bar[y] * z_agg, linealización big-M exacta
    # (b_bar[y] acotada en [0, b_max_pool], z_agg efectivamente binaria).
    # Solo se registran cuando hay degradación cargada (b_bar existe).
    def p_bbar_zagg_upper1(self, model, i, y, d, t):
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        return model.P_bbar_zagg[i, y, d, t] <= model.b_bar[y]

    def p_bbar_zagg_upper2(self, model, i, y, d, t):
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        z_agg = self._z_agg_swap(model, i, y, d, t)
        return model.P_bbar_zagg[i, y, d, t] <= value(model.b_max_pool) * z_agg

    def p_bbar_zagg_lower(self, model, i, y, d, t):
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        z_agg = self._z_agg_swap(model, i, y, d, t)
        return model.P_bbar_zagg[i, y, d, t] >= model.b_bar[y] - value(model.b_max_pool) * (1 - z_agg)

    def battery_soc_swap_update_1(self, model, i, y, d, t):
        """Convex-hull upper bound: B_s <= B + (U - L) * z_agg.
        Si hay degradación, U=b_bar[y] es variable: (U-L)*z_agg =
        (1-bmin_b[i]) * P_bbar_zagg (linealizado, ver p_bbar_zagg_*)."""
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        if self.mine_system.battery_degradation is not None:
            term = (1 - model.bmin_b[i]) * model.P_bbar_zagg[i, y, d, t]
        else:
            U = model.bmax_b[i]
            L = model.bmin_b[i] * U
            z_agg = self._z_agg_swap(model, i, y, d, t)
            term = (U - L) * z_agg
        return model.B_s[i, y, d, t-1] <= model.B[i, y, d, t-1] + term

    def battery_soc_swap_update_2(self, model, i, y, d, t):
        """Convex-hull lower bound (sharpened): B_s >= B"""
        return model.B_s[i, y, d, t-1] >= model.B[i, y, d, t-1]

    def battery_soc_swap_update_3(self, model, i, y, d, t):
        """Unconditional upper limit: B_s <= U"""
        return model.B_s[i, y, d, t-1] <= self._pool_capacity(model, i, y)

    def battery_soc_swap_update_4(self, model, i, y, d, t):
        """Convex-hull lower limit (dynamic): B_s >= L + (U - L) * z_agg.
        Misma linealización que battery_soc_swap_update_1 cuando hay
        degradación (U=b_bar[y] variable)."""
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        if self.mine_system.battery_degradation is not None:
            L = model.bmin_b[i] * model.b_bar[y]
            term = (1 - model.bmin_b[i]) * model.P_bbar_zagg[i, y, d, t]
            return model.B_s[i, y, d, t-1] >= L + term
        else:
            U = model.bmax_b[i]
            L = model.bmin_b[i] * U
            z_agg = self._z_agg_swap(model, i, y, d, t)
            return model.B_s[i, y, d, t-1] >= L + (U - L) * z_agg

    def swap_soc_limit_30(self, model, i, y, d, t):
        t0 = self.time_series.get_time_intervals()[0]
        if t < t0:
            return pyo.Constraint.Skip

        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip

        # Tight Big-M: if swap_flag=1 => B <= tope*U; if swap_flag=0 => B <= U.
        # This uses M = U-tope*U (stronger than M = U in LP relaxation).
        # Si hay degradación, U=b_bar[y] es variable: U*swap_flag se
        # linealiza vía P_bbar_zagg (ver p_bbar_zagg_*). tope =
        # ELMO_SWAP_SOC_MAX (version 5), 0,30 si no se da.
        tope = swap_soc_max()
        m_tope = 1.0 - (0.30 if tope is None else tope)
        if self.mine_system.battery_degradation is not None:
            return model.B[i, y, d, t-1] <= model.b_bar[y] - m_tope * model.P_bbar_zagg[i, y, d, t]
        else:
            U = model.bmax_b[i]
            swap_flag = self._z_agg_swap(model, i, y, d, t)
            return model.B[i, y, d, t-1] <= U - m_tope * U * swap_flag

    # L�mite inferior de SOC bater�a
    def battery_lower(self, model, i, y, d, t):
        cap = self._pool_capacity(model, i, y)
        return model.B[i, y, d, t] >= model.bmin_b[i] * cap

    # L�mite superior de SOC bater�a
    def battery_upper(self, model, i, y, d, t):
        return model.B[i, y, d, t] <= self._pool_capacity(model, i, y)

    # Condici�n de borde SOC bater�a
    def battery_boundary_swap(self, model, i, y, d):
        tf = self.time_series.get_time_intervals()[-1]
        return model.B_s[i, y, d, 0] == model.B[i, y, d, 0]
    
    def battery_energy_conservation(self, model, i, y, d):
        # Use interval 0 (initial pre-interval) to enforce cycle with final interval
        tf = self.time_series.get_time_intervals()[-1]
        return model.B[i, y, d, 0] == model.B[i, y, d, tf]

    def battery_boundary_break_simmetry_lhds_start(self, model, i_low, i_high, y, d):
        return model.B[i_low, y, d, 0] <= model.B[i_high, y, d, 0]


    # ==========================================================
    # 3) Producci�n y penalizaciones operacionales
    # ==========================================================

    # Produccion

    def daily_production(self, model, y, d):
        """Production balance for the whole day d (sum over all nodes).

        Enforces: sum_{i,j,t} Y[i,j,d,t]*g_i*n_trips(j,i)*filling_factor[i] >= sum_j m_j[j,d]

        Ambos lados en kilotoneladas (ESCALA_TONELADAS).
        """
        total_target = sum(model.m_j[j, y] for j in model.nodes_set)

        term_de = sum(
            model.Y[i2, j2, y2, d2, t2] * model.g_i[i2] * self.time_series.get_n_trips(j2, i2) * model.filling_factor[i2]
            for (i2, j2, y2, d2, t2) in model.Y
            if y2 == y and d2 == d
        )

        return term_de / ESCALA_TONELADAS >= total_target / ESCALA_TONELADAS

    def production(self, model, y, d, j):
        """Production balance for node j on day d.

        Enforces:
            floor(m_j / prod_per_assign) <= sum_{i,t} Y[i,j,d,t] <= ceil(m_j / prod_per_assign)

        where prod_per_assign = g_i * n_trips(j,i) * filling_factor[i].
        All LHDs share the same model so n_trips is identical for all i at node j.
        """
        y_pairs = [(i2, t2) for (i2, j2, y2, d2, t2) in model.Y if j2 == j and y2 == y and d2 == d]
        if not y_pairs:
            return pyo.Constraint.Skip

        lb, ub = self.production_visit_bounds(model, y, j, y_pairs[0][0])
        visits = sum(model.Y[i2, j, y, d, t2] for i2, t2 in y_pairs)

        return pyo.inequality(lb, visits, ub)

    def production_visit_bounds(self, model, y, j, i_rep):
        """(lb, ub) de visitas al nodo j en el año y de la restriccion
        production, con i_rep = el PRIMER LHD de model.Y que puede visitar j ese
        dia (el mismo que toma production). La usa tambien min_charges_n: el
        corte de cargas tiene que acotar con EXACTAMENTE las mismas cotas."""
        prod_per_assign = (value(model.g_i[i_rep])
                           * self.time_series.get_n_trips(j, i_rep)
                           * value(model.filling_factor[i_rep]))
        target = value(model.m_j[j, y])
        lb = math.floor(target / prod_per_assign) - 1
        ub = math.ceil(target / prod_per_assign) + 2
        return lb, ub

    def aux_zpen_1(self, model, i, j, d, t):
        # Z_pen >= Z_swap + Y - 1  ?  fuerza Z_pen=1 cuando Y=1 y S Z_swap=1
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        return sum(model.Z_swap[k, i ,d, t] for k in valid_k_list) + model.Y[i, j ,d, t] - 1 <= model.Z_pen[i, j ,d, t]

    def aux_zpen_2(self, model, i, j, d, t):
        # Z_pen <= S Z_swap  ?  Z_pen=0 cuando no hay swap
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        return model.Z_pen[i, j ,d, t] <= sum(model.Z_swap[k, i ,d, t] for k in valid_k_list)

    def aux_zpen_3(self, model, i, j , d, t):
        # Z_pen <= Y  ?  Z_pen=0 cuando no hay viaje
        return model.Z_pen[i, j ,d, t] <= model.Y[i, j ,d, t]    
 

    # ==========================================================
    # 4) Infraestructura de estaciones y red el�ctrica
    # ==========================================================

    # Naves acotadas por máximo permitido en la estación
    def max_n_bays(self, model, k, y):
        return model.N_bays[k, y] <= model.max_bays_k[k] * model.X[k, y]

    # Swaps simultáneos no pueden superar las naves disponibles. Con
    # ELMO_NAVES_COMPARTIDAS (naves_compartidas, Teniente) las baterias cargando
    # en t tambien ocupan nave: swaps + cargando <= N_bays.
    def bays_limit_swap(self, model, k, y, d, t):
        valid_i = [i for (k2, i) in model.ZSWAP_INDEX if k2 == k]
        if not valid_i:
            return pyo.Constraint.Skip
        swaps = sum(model.Z_swap[k, i, y, d, t] for i in valid_i)
        if naves_compartidas():
            cargando = sum(model.Sv[k, y, d, t, a] for a in self._sv_a_window(model, t))
            return swaps + cargando <= model.N_bays[k, y]
        return swaps <= model.N_bays[k, y]

    # Naves necesitan al menos un cargador cada una
    def bays_le_chargers(self, model, k, y):
        return model.N_bays[k, y] <= model.N_chargers[k, y]

    # Máximo de cargadores por bahía
    def max_chargers_per_bay_constr(self, model, k, y):
        return model.N_chargers[k, y] <= model.max_chargers_per_bay_k[k] * model.N_bays[k, y]

    # Máximo de baterías por bahía
    def max_batteries_per_bay_constr(self, model, k, y):
        return model.N_batteries[k, y] <= model.max_batteries_per_bay_k[k] * model.N_bays[k, y]

    # Cargadores no pueden superar la cantidad de baterías
    def chargers_le_batteries(self, model, k, y):
        return model.N_chargers[k, y] <= model.N_batteries[k, y]

    # ------------------------------------------------------------------ #
    # Inversion multi-anio: restricciones de enlace (linking constraints)
    # entre el stock acumulado y el incremento anual, para estaciones,
    # naves, cargadores, pool de baterias, generacion y almacenamiento. Ver
    # docs/restricciones_modelo.tex sec. "Inversion multi-año e
    # infraestructura acumulada". Escenario greenfield: stock inicial (antes
    # de y1) es cero para las cinco tecnologias, por lo que el caso y==y1
    # colapsa a stock[y1] == delta[y1].
    # ------------------------------------------------------------------ #
    def link_station_stock(self, model, k, y):
        if y == self._first_year():
            return model.X[k, y] == model.Delta_X[k, y]
        return model.X[k, y] == model.X[k, self._prev_year(y)] + model.Delta_X[k, y]

    def apertura_solo_primer_anio(self, model, k, y):
        """Las naves se abren TODAS al inicio del horizonte, o no se abren: no
        se permite diferir la apertura a un anio posterior.

        Es una decision de modelado, no una simplificacion tecnica, y existe
        para que el monolitico y la descomposicion resuelvan EL MISMO problema.
        En modo descompuesto X es exogena y el calendario por defecto
        --infer_exogenous_stations-- abre toda nave con equipo asignado desde
        el anio 1. Si el monolitico pudiera diferir una apertura, estaria
        resolviendo una version menos restringida y cualquier comparacion
        entre ambos mediria en parte esa diferencia de problema en vez de la
        calidad del algoritmo.

        Deja intacto el QUE naves abrir (eso lo sigue decidiendo el modelo);
        elimina solo el CUANDO. OJO: una nave con equipo asignado NO esta
        obligada a abrir -- sus equipos simplemente no cargan y la meta la
        cubren los demas. Medido en carga on board (640kW_2dias, 2 anios,
        tests/test_apertura_primer_anio_ob.py de esa rama): con X libre el
        monolitico deja station_2 cerrada los dos anios (2.393.464) contra
        2.597.067 con las tres abiertas desde el anio 1, que es el calendario
        que infiere la descomposicion. Es decir, en horizontes cortos el
        monolitico y la descomposicion siguen resolviendo problemas distintos
        en el QUE; en horizontes largos coinciden cuando todas las naves
        necesitan capacidad (presolve de capacidad). Portado de
        carga_ob_multiaño (b6764a311).
        """
        if y == self._first_year():
            return pyo.Constraint.Skip
        return model.Delta_X[k, y] == 0

    def link_bays_stock(self, model, k, y):
        if y == self._first_year():
            return model.N_bays[k, y] == model.Delta_N_bays[k, y]
        return model.N_bays[k, y] == model.N_bays[k, self._prev_year(y)] + model.Delta_N_bays[k, y]

    def link_charger_stock(self, model, k, y):
        if y == self._first_year():
            return model.N_chargers[k, y] == model.Delta_N_chargers[k, y]
        return model.N_chargers[k, y] == model.N_chargers[k, self._prev_year(y)] + model.Delta_N_chargers[k, y]

    def link_battery_stock(self, model, k, y):
        if y == self._first_year():
            return model.N_batteries[k, y] == model.Delta_N_batteries[k, y]
        return model.N_batteries[k, y] == model.N_batteries[k, self._prev_year(y)] + model.Delta_N_batteries[k, y]

    def max_storage_units(self, model):
        return model.H <= model.h_max

    # Existencia de la estaci�n
    def station_existence_constraint_swap(self, model, k, i, y, d, t):
        return model.Z_swap[k, i, y, d, t] <= model.X[k, y]

    def _sv_a_window(self, model, t):
        """Ventana valida de 'a' (inicio de carga) para Sv[k,y,d,t,a] en el
        intervalo t -- misma formula que BoundRules.build_all_variables usa
        para construir SV_INDEX: [max(t0, t-t_charge+1), t], o circular con
        ELMO_PIPELINE_CICLICO (ventana_carga). Fuera de esa
        ventana Sv no existe como variable (ver comentario ahi), asi que las
        sumas sobre 'a' deben iterar solo esta ventana en vez de todo
        model.time_intervals_set."""
        intervals = [int(v) for v in self.time_series.get_time_intervals()]
        return ventana_carga(t, intervals, int(value(model.t_charge)))

    def charger_limit_swap(self, model, k, y, d, t):
        # Para cada estaci�n k, d�a d y intervalo t, la suma de bater�as
        # conectadas (para todos los inicios a) en t no puede exceder los cargadores
        a_window = self._sv_a_window(model, t)
        if not a_window:
            # Ventana vacia (t = primer intervalo del dia): ningun Sv existe
            # todavia, la suma es 0 y la restriccion es trivialmente valida
            # (N_chargers >= 0) -- se omite para no comparar dos constantes.
            return pyo.Constraint.Skip
        return sum(model.Sv[k, y, d, t, a] for a in a_window) <= model.N_chargers[k, y]

    #  Sistemas distribuci�n
    def max_installed_capacity_swap(self, model, k, y, d, t):
        """Potencia maxima de la subestacion k: la potencia que consumen las
        baterias cargando en paralelo no puede exceder la potencia instalada,
        que se compra en modulos de P_SSEE_STEP kW.

        Antes esto era una cota en unidades de CONTEO (sum(Sv) <= N_max_k), con
        lo que la capacidad crecia de a p_charger kW. Se paso a kW para que la
        granularidad de inversion sea la misma que en carga on board y los dos
        modelos sean comparables (ver P_SSEE_STEP). Consecuencia esperada y
        correcta: con modulos de 500 kW y cargadores de p_charger kW, parte de
        la potencia instalada queda sin usar -- exactamente el desperdicio que
        impone comprar en modulos, y que el otro modelo tambien tiene."""
        a_window = self._sv_a_window(model, t)
        if not a_window:
            return pyo.Constraint.Skip
        return (sum(model.Sv[k, y, d, t, a] for a in a_window) * model.p_charger
                <= P_SSEE_STEP * model.n_ssee_k[k])

    def peak_power_swap(self, model, y, d, t):
        """Potencia peak de distribucion, expresada como cota entera sobre
        la cantidad total de baterias cargando en paralelo (n_peak_max =
        floor(p_peak/p_charger)) -- ver max_installed_capacity_swap."""
        a_window = self._sv_a_window(model, t)
        if not a_window:
            return pyo.Constraint.Skip
        return sum(
            model.Sv[k, y, d, t, a]
            for k in model.stations_set
            for a in a_window
        ) <= model.n_peak_max

    def power_peak_limit(self, model, y, d, t):
        """Demand-charge constraint: grid power during peak hours <= P_pot.

        Solo aplica entre abril y septiembre (meses de punta segun tarifa)."""
        if not (91 <= d <= 244):
            return pyo.Constraint.Skip
        return model.P_red[y, d, t] <= model.P_pot[y]

    # ==========================================================
    # 5) Inventario de bater�as en estaciones
    # ==========================================================

    # Demanda por swaps (bater�as requeridas)
    def total_swaps(self, model, k, y, d, t):
        valid_i_list = [i for (k2, i) in model.ZSWAP_INDEX if k2 == k]
        if not valid_i_list:
            return pyo.Constraint.Skip
        return model.W[k, y, d, t] == sum(model.Z_swap[k, i, y, d, t] for i in valid_i_list)
    
    def max_swaps(self, model, i, y, d, t):
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if not valid_k_list:
            return pyo.Constraint.Skip
        return sum(model.Z_swap[k, i, y, d, t] for k in valid_k_list) <= 1

    def swap_precedence_by_index(self, model, i_low, i_high, y, d, t):
        """Forces cumulative swaps of lower-index LHDs to be >= higher-index LHDs at each time t."""
        valid_k_low = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i_low]
        valid_k_high = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i_high]
        if not valid_k_low or not valid_k_high:
            return pyo.Constraint.Skip

        cumulative_low = sum(
            model.Z_swap[k, i_low, y, d, tau]
            for k in valid_k_low
            for tau in model.time_intervals_set
            if tau <= t
        )
        cumulative_high = sum(
            model.Z_swap[k, i_high, y, d, tau]
            for k in valid_k_high
            for tau in model.time_intervals_set
            if tau <= t
        )
        return cumulative_low >= cumulative_high
    
    # Inventario de bater�as descargadas
    def inventory_discharged_batteries_rule(self, model, k, y, d, t):
        # X_dch[t] = descargadas al FINAL de t: las que llegan con los swaps de
        # t (W[t]) pueden empezar a cargar en t, no antes. Antes la ecuacion era
        # X_dch[t] = X_dch[t-1] - X_ini[t-1] + W[t], que dejaba empezar a
        # cargar en t-1 una bateria que recien llega en t (2026-10-22).
        # X_dch[t0] es el inventario al INICIO del dia (= el del final, CI_X_dch,
        # y S + X_dch = N_batteries, CB_general): las cargas de t0 salen de el.
        #
        # Con ELMO_PIPELINE_CICLICO, t0 es un intervalo mas: X_dch[t] es el
        # inventario al FINAL de t en todo t, con anterior(t0) = tf (la
        # ecuacion misma es la condicion ciclica; CI_X_dch se omite). W[t0]
        # entra al inventario como cualquier swap (un swap en t0 sigue sin
        # reponer energia al LHD, battery_boundary_swap: solo gasta una bateria).
        if pipeline_ciclico():
            intervals = [int(v) for v in self.time_series.get_time_intervals()]
            tp = intervalo_anterior(t, intervals, True)
            return (model.X_dch[k, y, d, t] == model.X_dch[k, y, d, tp]
                    - model.X_ini[k, y, d, t] + model.W[k, y, d, t])
        t0= self.time_series.get_time_intervals()[0]
        if t == t0:
            return model.X_ini[k, y, d, t0] <= model.X_dch[k, y, d, t0]
        if t == t0 + 1:
            return model.X_dch[k, y, d, t] == (model.X_dch[k, y, d, t0] - model.X_ini[k, y, d, t0]
                                               - model.X_ini[k, y, d, t] + model.W[k, y, d, t])
        return model.X_dch[k, y, d, t] == model.X_dch[k, y, d, t-1] - model.X_ini[k, y, d, t] + model.W[k, y, d, t]

    # Inventario de bater�as cargadas
    def inventory_charged_batteries_rule(self, model, k, y, d, t):
        if hasattr(model, "u_tc"):
            return self._inventario_cargadas_variable(model, k, y, d, t)
        if pipeline_ciclico():
            # S[sig(t)] = S[t] + (carga que termina al cierre de t) - W[sig(t)],
            # con sig(tf) = t0: la carga que termina en t empezo en el inicio
            # mas antiguo de la ventana circular de t (puede ser del final del
            # dia, si t esta al inicio). Incluye t = tf (condicion ciclica;
            # CI_S se omite).
            intervals = [int(v) for v in self.time_series.get_time_intervals()]
            L = int(value(model.t_charge))
            tn = intervals[0] if int(t) == intervals[-1] else int(t) + 1
            a_fin = ventana_carga(t, intervals, L, True)[-1]
            return (model.S[k, y, d, tn] == model.S[k, y, d, t]
                    + model.Sv[k, y, d, t, a_fin] - model.W[k, y, d, tn])
        t0= self.time_series.get_time_intervals()[0]
        tf = self.time_series.get_time_intervals()[-1]
        if t == tf: 
            return pyo.Constraint.Skip
        if t - (model.t_charge - 1) >= t0:
            return model.S[k, y, d, t+1] == model.S[k, y, d, t] + model.Sv[k, y, d, t, t - (model.t_charge - 1)] - model.W[k, y, d, t+1]
        elif t >= 0:
            return model.S[k, y, d, t+1] == model.S[k, y, d, t] - model.W[k, y, d, t+1]
        return pyo.Constraint.Skip

    # 4. Duraci�n de la carga (L�gica interna del cargador)
    def charging_duration_rule(self, model, k, y, d, t, a):
        """(k,y,d,t,a) recorre model.SV_INDEX (ver
        BoundRules.build_all_variables): a <= t siempre (ventana valida), asi
        que solo quedan los dos casos no triviales de la version densa --
        el caso "a fuera de ventana => Sv=0" ya no hace falta porque esas
        combinaciones directamente no existen como variable."""
        if a == t:
            # La carga empieza en t: ya consume y ocupa cargador en t.
            return model.Sv[k, y, d, t, a] == model.X_ini[k, y, d, t]
        if self._cola_carga(model, k, y, d, t, a) is not None:
            return pyo.Constraint.Skip      # cola de la carga: charging_tail_*
        # La carga sigue en proceso, se mantiene el valor anterior (con el
        # pipeline ciclico, el anterior de t0 es tf).
        if pipeline_ciclico():
            intervals = [int(v) for v in self.time_series.get_time_intervals()]
            return model.Sv[k, y, d, t, a] == model.Sv[k, y, d, intervalo_anterior(t, intervals, True), a]
        return model.Sv[k, y, d, t, a] == model.Sv[k, y, d, t - 1, a]

    # --- Version 5 (ELMO_CARGA_CAPACIDAD_REAL): duracion variable de la carga.
    # La carga que empieza en a sigue en el intervalo j = t - a de su ventana
    # (modulo T con el pipeline ciclico) mientras la duracion del dia l cumpla
    # l > j. Los intervalos j < l_min estan siempre (charging_duration_rule); en
    # la cola (j >= l_min), con on_j = sum_{l > j} u_tc[y,d,l]:
    #   Sv[t,a] <= Sv[t-1,a]                       (charging_tail_dec)
    #   Sv[t,a] <= M * on_j                        (charging_tail_on)
    #   Sv[t,a] >= Sv[t-1,a] - M * (1 - on_j)      (charging_tail_keep)
    # con M = max_bays_k * max_chargers_per_bay_k (tope de Sv por charger_limit).
    def _pos_carga(self, t, a):
        if pipeline_ciclico():
            return (int(t) - int(a)) % len(self.time_series.get_time_intervals())
        return int(t) - int(a)

    def _cola_carga(self, model, k, y, d, t, a):
        """(Sv del intervalo anterior, on_j, M) si (t, a) es un intervalo de la
        cola de la carga con duracion variable; None si no."""
        if not hasattr(model, "u_tc") or int(t) == int(a):
            return None
        j = self._pos_carga(t, a)
        if j < min(model.niveles_carga):
            return None
        intervals = [int(v) for v in self.time_series.get_time_intervals()]
        tp = intervalo_anterior(t, intervals, True) if pipeline_ciclico() else int(t) - 1
        on = sum(model.u_tc[y, d, l] for l in model.niveles_carga if l > j)
        M = value(model.max_bays_k[k]) * value(model.max_chargers_per_bay_k[k])
        return model.Sv[k, y, d, tp, a], on, M

    def charging_tail_dec(self, model, k, y, d, t, a):
        c = self._cola_carga(model, k, y, d, t, a)
        return pyo.Constraint.Skip if c is None else model.Sv[k, y, d, t, a] <= c[0]

    def charging_tail_on(self, model, k, y, d, t, a):
        c = self._cola_carga(model, k, y, d, t, a)
        return pyo.Constraint.Skip if c is None else model.Sv[k, y, d, t, a] <= c[2] * c[1]

    def charging_tail_keep(self, model, k, y, d, t, a):
        c = self._cola_carga(model, k, y, d, t, a)
        return pyo.Constraint.Skip if c is None else model.Sv[k, y, d, t, a] >= c[0] - c[2] * (1 - c[1])

    def carga_un_nivel(self, model, y, d):
        return sum(model.u_tc[y, d, l] for l in model.niveles_carga) == 1

    def carga_capacidad(self, model, y, d):
        """La duracion del dia tiene que llenar la bateria del año."""
        return model.b_bar[y] <= sum(model.cap_carga[l] * model.u_tc[y, d, l] for l in model.niveles_carga)

    def _inventario_cargadas_variable(self, model, k, y, d, t):
        """S[sig(t)] = S[t] + (cargas que terminan al cierre de t) - W[sig(t)]:
        con duracion variable, las de cada inicio a de la ventana de t con
        Sv[t,a] > Sv[sig(t),a] (y todas las del ultimo intervalo de la ventana)."""
        intervals = [int(v) for v in self.time_series.get_time_intervals()]
        t, L, l_min = int(t), int(value(model.t_charge)), min(model.niveles_carga)
        ciclico = pipeline_ciclico()
        if t == intervals[-1]:
            if not ciclico:
                return pyo.Constraint.Skip
            tn = intervals[0]
        else:
            tn = t + 1
        fin = 0
        for a in ventana_carga(t, intervals, L, ciclico):
            j = self._pos_carga(t, a)
            if j < l_min - 1:
                continue
            fin += model.Sv[k, y, d, t, a] - (model.Sv[k, y, d, tn, a] if j < L - 1 else 0)
        return model.S[k, y, d, tn] == model.S[k, y, d, t] + fin - model.W[k, y, d, tn]

    # Condiciones de inventario c�clico. Con ELMO_PIPELINE_CICLICO se omiten:
    # las ecuaciones de inventario ya cierran el ciclo tf -> t0.
    def CI_S(self, model, k, y, d, t):
        if pipeline_ciclico():
            return pyo.Constraint.Skip
        t0 = self.time_series.get_time_intervals()[0]
        tf = self.time_series.get_time_intervals()[-1]
        return model.S[k, y, d, t0] == model.S[k, y, d, tf]

    def CI_X_dch(self, model, k, y, d, t):
        if pipeline_ciclico():
            return pyo.Constraint.Skip
        t0 = self.time_series.get_time_intervals()[0]
        tf = self.time_series.get_time_intervals()[-1]
        return model.X_dch[k, y, d, t0] == model.X_dch[k, y, d, tf]

    def CB_general(self, model, k, y, d, t):
        t0 = self.time_series.get_time_intervals()[0]
        if pipeline_ciclico():
            # Conservacion al final de t0: cargadas + descargadas + en carga
            # (las que siguen del dia anterior y las que empiezan en t0). Con
            # el inventario ciclico, vale entonces en todo t.
            en_carga = sum(model.Sv[k, y, d, int(t0), a] for a in self._sv_a_window(model, t0))
            return (model.S[k, y, d, t0] + model.X_dch[k, y, d, t0] + en_carga
                    == model.N_batteries[k, y])
        return model.S[k, y, d, t0] + model.X_dch[k, y, d, t0] == model.N_batteries[k, y]
    

    # ==========================================================
    # 6) Pausas operacionales
    # ==========================================================

    # Pausas: MEAL
    # --------------------------
    def meal_g1_no_travel_group1(self, model, i, y, d, t):
        """En meal_g1 el Grupo 1 no puede viajar."""
        if t not in model.time_intervals_meal_g1_set:
            return pyo.Constraint.Skip
        if i not in model.meal_group1_set:
            return pyo.Constraint.Skip

        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        return sum(model.Y[i, j, y, d, t] for j in nodes) == 0

    def meal_g2_no_travel_group2(self, model, i, y, d, t):
        """En meal_g2 el Grupo 2 no puede viajar."""
        if t not in model.time_intervals_meal_g2_set:
            return pyo.Constraint.Skip
        if i not in model.meal_group2_set:
            return pyo.Constraint.Skip

        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        return sum(model.Y[i, j, y, d, t] for j in nodes) == 0


    # Pausas: MAINTENANCE
    def maint_stop_all(self, model, i, y, d, t):
        """En intervalos de mantenimiento TODOS los LHD deben
        estar estacionados (Z = 1). En mantenimiento los ELHD no pueden estar cargando."""
        if t not in model.time_intervals_maintenance_set:
            return pyo.Constraint.Skip
        return model.Z[i, y, d, t] == 1
    
    def det_stop_all(self, model, i, y, d, t):
        """En intervalos DET (meal + maintenance + road_clearing) todos los LHD deben estar estacionados (Z = 1) o haciendo swap (Z_swap = 1)."""
        valid_k_list = [k for (k, i2) in model.ZSWAP_INDEX if i2 == i]
        if t not in model.time_intervals_det_set:
            return pyo.Constraint.Skip
        return model.Z[i, y, d, t] + sum(model.Z_swap[k, i, y, d, t] for k in valid_k_list) == 1
    
    # Fijar baterias y cargadores
    # No registradas en build_all_constraints (dead code, ya lo era antes de
    # la inversion multi-año). Si se reactivan, N_chargers/N_batteries ahora
    # son N_chargers[k,y]/N_batteries[k,y] — actualizar la indexacion.
    def fix_n_chargers(self, model, k):
        if k == "station_1":
            return model.N_chargers[k] == 2
        elif k == "station_2":
            return model.N_chargers[k] == 2
        else:
            return model.N_chargers[k] == 2
        
    def fix_n_batteries(self, model, k):
        if k == "station_1":
            return model.N_batteries[k] == 2
        elif k == "station_2":
            return model.N_batteries[k] == 2
        else:
            return model.N_batteries[k] == 2
        
    #FORTALECIMIENTO 
    def n_swaps_limit_1(self, model, i, y, d):
        return sum(model.Z_swap[k, i, y, d, t] for (k, i2) in model.ZSWAP_INDEX if i2 == i for t in model.time_intervals_set) <= 5
    
    def n_swaps_limit_2(self, model, i, y, d):
        return sum(model.Z_swap[k, i, y, d, t] for (k, i2) in model.ZSWAP_INDEX if i2 == i for t in model.time_intervals_set) >= 3

    # ==========================================================
    # 7) Balance de potencia y generación renovable / BESS
    # ==========================================================

    def power_balance(self, model, y, d, t):
        """Demanda de carga (estaciones) = red + generación local + BESS."""
        demand = sum(
            model.Sv[k, y, d, t, a] * model.p_charger
            for k in model.stations_set
            for a in self._sv_a_window(model, t)
        )
        gen = (sum(model.P_gen[g, y, d, t] for g in model.gen_set)
               if len(list(model.gen_set)) > 0 else 0)
        bess = (sum(model.P_bat[h, y, d, t] for h in model.storage_set)
                if len(list(model.storage_set)) > 0 else 0)
        return model.P_red[y, d, t] + gen + bess == demand

    def grid_limit(self, model, y, d, t):
        """Potencia de red acotada por capacidad de la subestación."""
        return model.P_red[y, d, t] <= model.p_peak

    def gen_limit(self, model, g, y, d, t):
        """Generación + curtailment = capacidad disponible — ec. 3.47."""
        return (model.P_gen[g, y, d, t] + model.Curt_g[g, y, d, t]
                == model.G_g[g] * model.p_max_g[g] * model.alpha_g[g, y, d, t])

    def gen_max_units(self, model, g):
        """Cantidad máxima de unidades instalables por tecnología."""
        return model.G_g[g] <= model.g_max_g[g]

    def bess_power_upper(self, model, h, y, d, t):
        """P_bat <= p_max_h * H (descarga máxima)."""
        return model.P_bat[h, y, d, t] <= model.p_max_h[h] * model.H

    def bess_power_lower(self, model, h, y, d, t):
        """P_bat >= -p_max_h * H (carga máxima)."""
        return model.P_bat[h, y, d, t] >= -model.p_max_h[h] * model.H

    def bess_soc_balance(self, model, h, y, d, t):
        """A_h,d,t = A_h,d,t-1 - (P_bat_h,d,t / eta_h) * delta_t."""
        t0 = self.time_series.get_time_intervals()[0]
        prev = model.A_h[h, y, d, 0] if t == t0 else model.A_h[h, y, d, t - 1]
        return model.A_h[h, y, d, t] == prev - (model.P_bat[h, y, d, t] / model.eta_h[h]) * model.delta_t

    def bess_soc_init(self, model, h, y, d):
        """Estado de energía inicial = 0 al comienzo de cada día."""
        return model.A_h[h, y, d, 0] == 0

    def bess_soc_upper(self, model, h, y, d, t):
        """A_h <= a_max_h * H."""
        return model.A_h[h, y, d, t] <= model.a_max_h[h] * model.H

    def bess_soc_lower(self, model, h, y, d, t):
        """A_h >= a_min_h * H."""
        return model.A_h[h, y, d, t] >= model.a_min_h[h] * model.H

    def bess_soc_cyclic(self, model, h, y, d):
        """SOC del primer intervalo igual al del último — ec. 3.53."""
        t_ini = self.time_series.get_time_intervals()[0]
        t_fin = self.time_series.get_time_intervals()[-1]
        return model.A_h[h, y, d, t_ini] == model.A_h[h, y, d, t_fin]

    # ==========================================================
    # Degradación de batería del pool de swap
    # ==========================================================

    def _prev_year(self, y):
        years_sorted = sorted(self.time_series.years)
        return years_sorted[years_sorted.index(y) - 1]

    def n_batteries_total_def(self, model, y):
        """N_batteries_total[y] = suma de N_batteries[k,y] por estación
        (stock acumulado, tamaño del pool en estación al año y — NO es la
        flota física completa, ver n_battery_fleet_def)."""
        return model.N_batteries_total[y] == sum(model.N_batteries[k, y] for k in model.stations_set)

    def n_battery_fleet_def(self, model, y):
        """n_battery_fleet[y] = N_batteries_total[y] (pool en estación) + una
        batería instalada en cada LHD swap ACTIVO ese año (n_active_slhd[y],
        ver OptParameters -- no el roster completo, que puede no estar
        totalmente activo aún según NodeAssignment/FleetByYear) = flota
        física total a degradar/reemplazar al año y."""
        return model.n_battery_fleet[y] == model.N_batteries_total[y] + model.n_active_slhd[y]

    def energy_consumed_def(self, model, y):
        """EnergyConsumed[y] = energía consumida (descarga real) por todos
        los LHD de swap en el/los día(s) representativo(s) del año y — misma
        expresión que el término "discharge" de battery_soc_swap. Se usa el
        consumo de los vehículos en vez de la energía cargada en estación
        (Sv) porque esta última puede quedar desfasada del consumo real
        dentro de un mismo día representativo (una batería swapeada tarde en
        el día puede no terminar de cargar ese mismo día), lo que subestimaba
        el desgaste — y así queda comparable con on-board, que mide sobre la
        misma batería que descarga. Expresión lineal (suma de variables por
        constantes). EnergyConsumed va en MWh (ESCALA_UNIDADES), el consumo
        de cada viaje en kWh."""
        return model.EnergyConsumed[y] == sum(
            model.Y[i, j, y, d, t] * model.pe_i[i, j] * model.d_i[i, j] * self.time_series.get_n_trips(j, i)
            for i in model.slhd_set
            for d in model.days
            for t in model.time_intervals_set
            for j in self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        ) / ESCALA_UNIDADES["EnergyConsumed"]

    # ------------------------------------------------------------------ #
    # Degradación de batería del pool de swap -- modelo por ciclos con
    # recursión año a año, análogo a carga_ob_multiaño. Ecuaciones (numeración
    # del modelo entregado):
    #   1) B[y] <= b_max_pool                    -> cota superior de b_bar (B_U)
    #   2) B[y] <= D[y-1] + 0.3*b_max_pool*R[y]   para y != primer año -> b_y_link
    #   3) N_ciclos[y]*B[y]*n_battery_fleet[y] == EnergyConsumed[y]*scaling_factor_op_cost
    #      -- trilineal, reducido a grado 2 vía N_total[y]=N_ciclos[y]*n_battery_fleet[y]
    #      (de las 3 combinaciones posibles, la que mejor se comportó en
    #      Gurobi -- ver nota de comparación empírica en BoundRules):
    #      3a) N_total[y] == N_ciclos[y]*n_battery_fleet[y]   -> n_total_def
    #      3b) N_total[y]*b_bar[y] == EnergyConsumed[y]*scaling_factor_op_cost -> n_ciclos_link
    #   4) D[y] = B[y] - gamma_coef*N_ciclos[y]   -> d_y_fade
    #   5) B[y1] = b_max_pool                     -> fijado en BoundRules (model.b_bar[y1].fix)
    # ------------------------------------------------------------------ #
    def n_total_def(self, model, y):
        """(ec. 3a) N_total[y] = N_ciclos[y] * n_battery_fleet[y]: ciclos
        equivalentes TOTALES de la flota de baterías en el año y -- bilineal
        (continua x entera), resuelto directo como restricción cuadrática no
        convexa (Gurobi NonConvex=2), sin linealizar."""
        return model.N_total[y] == model.N_ciclos[y] * model.n_battery_fleet[y]

    def n_ciclos_link(self, model, y):
        """(ec. 3b) N_total[y] * b_bar[y] == EnergyConsumed[y] *
        scaling_factor_op_cost -- segunda mitad de la reducción de grado del
        trilineal original (N_ciclos[y]*B[y]*n_battery_fleet[y]); junto con
        n_total_def reconstruye exactamente esa ecuación sin aproximar.
        N_total va en miles de ciclos y EnergyConsumed en MWh
        (ESCALA_UNIDADES): la energia se lleva a la escala de N_total."""
        esc = ESCALA_UNIDADES["EnergyConsumed"] / ESCALA_UNIDADES["N_total"]
        return (model.N_total[y] * model.b_bar[y]
                == model.EnergyConsumed[y] * model.scaling_factor_op_cost * esc)

    def build_mccormick_degradation_block(self, model):
        """Camino A (McCormick, ver degradacion_descomposicion_mccormick.md
        sec. 3 en la rama carga_ob_multiaño) aplicado al pool de swap: la
        ec. 3 (N_ciclos[y]*b_bar[y]*n_battery_fleet[y] == EnergyConsumed[y]*
        scaling_factor_op_cost) es un TRILINEAL reducido a DOS bilineales
        encadenados (n_total_def, n_ciclos_link -- ver comentario en
        BoundRules y ConstraintRules.energy_consumed_def). Este bloque
        reemplaza el primero (N_ciclos * n_battery_fleet, entero) por una
        desagregacion EXACTA por el valor de la flota, y el segundo
        (N_total * b_bar, continuo) por su envolvente convexa de McCormick,
        dejando el modelo MILP puro (sin necesitar Gurobi NonConvex=2, ver
        guard en OptModel._configure_solver).

        Las cotas usadas son las YA declaradas en BoundRules para cada
        variable (N_ciclos, n_battery_fleet, N_total, b_bar), ajustadas POR
        AÑO con la energia de production (BoundRules._energia_swap_cotas):
        el residuo de la envolvente de N_total * b_bar depende de ellas."""
        NC_bounds = {y: (float(model.N_ciclos[y].lb), float(model.N_ciclos[y].ub)) for y in model.years}
        NF_bounds = {y: (float(model.n_battery_fleet[y].lb), float(model.n_battery_fleet[y].ub)) for y in model.years}
        NT_bounds = {y: (float(model.N_total[y].lb), float(model.N_total[y].ub)) for y in model.years}
        B_L = value(model.B_L)
        B_U = value(model.B_U)

        # --- Bilineal 1 (ec. 3a) EXACTA: N_total[y] = N_ciclos[y] * n_battery_fleet[y] ---
        # (2026-10-22) Antes iba con su envolvente de McCormick, que permite
        # N_ciclos = N_total/NF_U: con la flota en su valor real n el modelo
        # contaba solo n/NF_U de los ciclos (medido: 5/12 en todos los años
        # del caso 1C, flota 5 en [4, 12]), la bateria casi no se degradaba y
        # se ahorraba los reemplazos. n_battery_fleet es ENTERA con pocos
        # valores por año, asi que el producto se escribe exacto desagregando
        # N_ciclos por el valor de la flota: u_nf[y,v] = 1 si la flota vale v
        # y nc_nf[y,v] = N_ciclos en ese caso (0 en los demas).
        model.nf_val_set = pyo.Set(dimen=2, initialize=[
            (y, v) for y in model.years
            for v in range(int(round(NF_bounds[y][0])), int(round(NF_bounds[y][1])) + 1)])
        model.u_nf = pyo.Var(model.nf_val_set, domain=pyo.Binary)
        model.nc_nf = pyo.Var(model.nf_val_set, domain=pyo.NonNegativeReals,
                              bounds=lambda m, y, v: (0, NC_bounds[y][1]))

        def _vals(m, y):
            return [v for (y2, v) in m.nf_val_set if y2 == y]

        def _nf_unario(m, y):
            return sum(m.u_nf[y, v] for v in _vals(m, y)) == 1

        def _nf_valor(m, y):
            return m.n_battery_fleet[y] == sum(v * m.u_nf[y, v] for v in _vals(m, y))

        def _nc_desag(m, y):
            return m.N_ciclos[y] == sum(m.nc_nf[y, v] for v in _vals(m, y))

        def _nc_activo_ub(m, y, v):
            return m.nc_nf[y, v] <= NC_bounds[y][1] * m.u_nf[y, v]

        def _nc_activo_lb(m, y, v):
            return m.nc_nf[y, v] >= NC_bounds[y][0] * m.u_nf[y, v]

        def _n_total_exacto(m, y):
            return m.N_total[y] == sum(v * m.nc_nf[y, v] for v in _vals(m, y))

        model.nf_unario = pyo.Constraint(model.years, rule=_nf_unario)
        model.nf_valor = pyo.Constraint(model.years, rule=_nf_valor)
        model.nc_desag = pyo.Constraint(model.years, rule=_nc_desag)
        model.nc_activo_ub = pyo.Constraint(model.nf_val_set, rule=_nc_activo_ub)
        model.nc_activo_lb = pyo.Constraint(model.nf_val_set, rule=_nc_activo_lb)
        model.n_total_exacto = pyo.Constraint(model.years, rule=_n_total_exacto)

        # --- Bilineal 2 (ec. 3b): w_deg[y] ~= N_total[y] * b_bar[y] == EnergyConsumed[y]*scaling ---
        # w_deg en MWh = (miles de ciclos) x kWh: sale de N_total ya escalado.
        # (2026-10-22) McCormick POR TRAMOS de b_bar: con la envolvente sobre
        # todo [B_L, B_U] el modelo contaba 93-96% de los ciclos fisicos
        # (medido en los 8 casos de tesis, ya con la flota exacta). Con
        # N_TRAMOS_B_BAR tramos, z_bb[y,s] = 1 elige el tramo de b_bar y la
        # envolvente usa sus extremos [L_s, U_s]; nt_bb/b_bb/w_bb son N_total,
        # b_bar y w_deg en ese tramo (0 en los demas).
        model.w_deg = pyo.Var(model.years, domain=pyo.NonNegativeReals)
        ancho = (B_U - B_L) / N_TRAMOS_B_BAR
        tramo = {s: (B_L + s * ancho, B_L + (s + 1) * ancho) for s in range(N_TRAMOS_B_BAR)}
        model.bb_tramos = pyo.Set(initialize=sorted(tramo))
        model.z_bb = pyo.Var(model.years, model.bb_tramos, domain=pyo.Binary)
        model.b_bb = pyo.Var(model.years, model.bb_tramos, domain=pyo.NonNegativeReals,
                             bounds=lambda m, y, s: (0, tramo[s][1]))
        model.nt_bb = pyo.Var(model.years, model.bb_tramos, domain=pyo.NonNegativeReals,
                              bounds=lambda m, y, s: (0, NT_bounds[y][1]))
        model.w_bb = pyo.Var(model.years, model.bb_tramos, domain=pyo.NonNegativeReals)

        def _bb_unario(m, y):
            return sum(m.z_bb[y, s] for s in m.bb_tramos) == 1

        def _bb_b_bar(m, y):
            return m.b_bar[y] == sum(m.b_bb[y, s] for s in m.bb_tramos)

        def _bb_n_total(m, y):
            return m.N_total[y] == sum(m.nt_bb[y, s] for s in m.bb_tramos)

        def _bb_w_deg(m, y):
            return m.w_deg[y] == sum(m.w_bb[y, s] for s in m.bb_tramos)

        def _bb_b_lb(m, y, s):
            return m.b_bb[y, s] >= tramo[s][0] * m.z_bb[y, s]

        def _bb_b_ub(m, y, s):
            return m.b_bb[y, s] <= tramo[s][1] * m.z_bb[y, s]

        def _bb_nt_lb(m, y, s):
            return m.nt_bb[y, s] >= NT_bounds[y][0] * m.z_bb[y, s]

        def _bb_nt_ub(m, y, s):
            return m.nt_bb[y, s] <= NT_bounds[y][1] * m.z_bb[y, s]

        # Envolvente del tramo s, homogeneizada con z_bb (las 4 desigualdades
        # de McCormick con las constantes multiplicadas por z_bb[y,s]).
        def _mc_w_deg_lb1(m, y, s):
            NT_L, L = NT_bounds[y][0], tramo[s][0]
            return m.w_bb[y, s] >= NT_L * m.b_bb[y, s] + L * m.nt_bb[y, s] - NT_L * L * m.z_bb[y, s]

        def _mc_w_deg_lb2(m, y, s):
            NT_U, U = NT_bounds[y][1], tramo[s][1]
            return m.w_bb[y, s] >= NT_U * m.b_bb[y, s] + U * m.nt_bb[y, s] - NT_U * U * m.z_bb[y, s]

        def _mc_w_deg_ub1(m, y, s):
            NT_U, L = NT_bounds[y][1], tramo[s][0]
            return m.w_bb[y, s] <= NT_U * m.b_bb[y, s] + L * m.nt_bb[y, s] - NT_U * L * m.z_bb[y, s]

        def _mc_w_deg_ub2(m, y, s):
            NT_L, U = NT_bounds[y][0], tramo[s][1]
            return m.w_bb[y, s] <= NT_L * m.b_bb[y, s] + U * m.nt_bb[y, s] - NT_L * U * m.z_bb[y, s]

        def _mc_w_deg_energy(m, y):
            esc = ESCALA_UNIDADES["EnergyConsumed"] / ESCALA_UNIDADES["w_deg"]
            return m.w_deg[y] == m.EnergyConsumed[y] * m.scaling_factor_op_cost * esc

        model.bb_unario = pyo.Constraint(model.years, rule=_bb_unario)
        model.bb_b_bar = pyo.Constraint(model.years, rule=_bb_b_bar)
        model.bb_n_total = pyo.Constraint(model.years, rule=_bb_n_total)
        model.bb_w_deg = pyo.Constraint(model.years, rule=_bb_w_deg)
        model.bb_b_lb = pyo.Constraint(model.years, model.bb_tramos, rule=_bb_b_lb)
        model.bb_b_ub = pyo.Constraint(model.years, model.bb_tramos, rule=_bb_b_ub)
        model.bb_nt_lb = pyo.Constraint(model.years, model.bb_tramos, rule=_bb_nt_lb)
        model.bb_nt_ub = pyo.Constraint(model.years, model.bb_tramos, rule=_bb_nt_ub)
        model.mc_w_deg_lb1    = pyo.Constraint(model.years, model.bb_tramos, rule=_mc_w_deg_lb1)
        model.mc_w_deg_lb2    = pyo.Constraint(model.years, model.bb_tramos, rule=_mc_w_deg_lb2)
        model.mc_w_deg_ub1    = pyo.Constraint(model.years, model.bb_tramos, rule=_mc_w_deg_ub1)
        model.mc_w_deg_ub2    = pyo.Constraint(model.years, model.bb_tramos, rule=_mc_w_deg_ub2)
        model.mc_w_deg_energy = pyo.Constraint(model.years, rule=_mc_w_deg_energy)

    def d_y_fade(self, model, y):
        """(ec. 4) D[y] = B[y] - gamma_coef*N_ciclos[y]: capacidad POR
        BATERÍA al final del año, degradada por los ciclos equivalentes del
        propio año (sin arrastre acumulado explícito -- el arrastre entre
        años lo da D[y-1] vía b_y_link). gamma_coef es por ciclo y N_ciclos
        va en miles de ciclos (ESCALA_UNIDADES)."""
        return model.D[y] == model.b_bar[y] - model.gamma_coef * ESCALA_UNIDADES["N_ciclos"] * model.N_ciclos[y]

    def b_y_link(self, model, y):
        """(ec. 2) B[y] <= D[y-1] + 0.3*b_max_pool*R[y], para todo año salvo
        el primero (B[y1]=b_max_pool fijo, ec. 5). Si se reemplaza la
        batería (R[y]=1) se recupera hasta un 30% de capacidad nominal
        adicional sobre D[y-1]; si no, la capacidad de inicio de año queda
        acotada por la capacidad heredada del año anterior. Con
        ELMO_R_ENDURECIDO el coeficiente es b_max - B_L (ver
        coef_recuperacion_reemplazo)."""
        return model.b_bar[y] <= (
            model.D[self._prev_year(y)]
            + coef_recuperacion_reemplazo(value(model.b_max_pool), value(model.B_L)) * model.R[y]
        )

    # ------------------------------------------------------------------ #
    # Capacidad de inicio de año FISICAMENTE consistente (2026-10-08, igual
    # que en carga_ob_multiaño). b_y_link es solo una cota superior: sin
    # reemplazo dejaba elegir una capacidad MENOR que la que quedo, sin costo
    # dentro del año, y el modelo la "tiraba" donde le era indiferente
    # (medido: RED parte el año 9 con 432,7 kWh habiendo terminado el 8 con
    # 438,1; RED_GEN y RED_GEN_BESS, el año 10 con 424-429 contra ~435). El
    # supuesto "las desigualdades operan como igualdades en el optimo"
    # (degradacion_descomposicion_mccormick.md) no se cumple siempre.
    # Con estas dos, junto con b_y_link y b_bar <= B_U = b_max_pool:
    #     R[y] = 0  ->  b_bar[y] = D[y-1]      (la que quedo)
    #     R[y] = 1  ->  b_bar[y] = b_max_pool  (bateria nueva)
    # En la version 5 b_y_link_lower no se agrega (ver carga_parcial).
    # ------------------------------------------------------------------ #

    def b_y_link_lower(self, model, y):
        """b_bar[y] >= D[y-1] - B_U*R[y]: sin reemplazo la capacidad de
        inicio de año no puede ser menor que la heredada (con b_y_link queda
        la igualdad b_bar[y] = D[y-1]); con reemplazo no restringe."""
        return model.b_bar[y] >= model.D[self._prev_year(y)] - model.B_U * model.R[y]

    def b_y_replace(self, model, y):
        """b_bar[y] >= b_max_pool*R[y]: si se reemplaza, la bateria queda
        nueva (b_bar[y] = b_max_pool, con la cota b_bar <= B_U = b_max_pool)."""
        return model.b_bar[y] >= value(model.b_max_pool) * model.R[y]

    def z_repl_upper1(self, model, y):
        """Z_repl[y] = R[y] * n_battery_fleet[y] (linealización big-M) — al
        reemplazar se reemplaza TODA la flota física (pool + instaladas)."""
        return model.Z_repl[y] <= model.n_battery_fleet[y]

    def z_repl_upper2(self, model, y):
        return model.Z_repl[y] <= model.NF_max_param * model.R[y]

    def z_repl_lower(self, model, y):
        return model.Z_repl[y] >= model.n_battery_fleet[y] - model.NF_max_param * (1 - model.R[y])

    def z_repl_lower2(self, model, y):
        """Cuarta desigualdad de McCormick de Z_repl = R * n_battery_fleet:
        Z_repl >= NF_min * R. Con R binaria y la flota acotada, las cuatro son
        la envolvente convexa EXACTA del producto; sin esta, la relajacion deja
        Z_repl = 0 con R fraccional y b_y_link sube b_bar gratis. Medido en la
        CG del año 6 (2026-10-02): el maestro LP usaba R ~ 0,16 para operar con
        b_bar 472-482 sobre una herencia de 458 (maestro 42,6 mil) y la
        solucion entera pagaba el reemplazo completo (~1 M)."""
        nf_min = model.n_battery_fleet[y].lb or 0.0
        if nf_min <= 0:
            return pyo.Constraint.Skip
        return model.Z_repl[y] >= nf_min * model.R[y]

    # ------------------------------------------------------------------ #
    # Reemplazo por cohortes (ELMO_COHORTES=1, ver cohortes_activas). Todas
    # las cohortes hacen los mismos ciclos del año (uso parejo, N_ciclos
    # comun), asi que la capacidad de cada una baja lo mismo; lo que las
    # distingue es desde cuando: la entrada y su ultimo reemplazo.
    #   cE[y]   = cS[y] - gamma N_ciclos[y]
    #   cS[y]   = cE[y-1] si no se reemplaza, b_max si se reemplaza (Rc = 1)
    #   b_bar[y] <= cS[y] de toda cohorte con baterias (la mas gastada manda)
    #   cE >= B_L (piso del 80 %) en toda cohorte con baterias
    # Productos exactos: Rc binario x capacidad (om), Rc x compras del pool
    # (ZP) y compras del pool (expansion binaria bit_P) x capacidad (piR,
    # piT), todos con McCormick sobre un factor binario.
    # ------------------------------------------------------------------ #
    def pool_comprado(self, model, p):
        """Baterias del pool compradas el año p (cantidad de la cohorte P p)."""
        return sum(model.Delta_N_batteries[k, p] for k in model.stations_set)

    def build_cohort_block(self, model):
        dc = self.datos_cohortes(model)
        Lc = dc["L"]
        gam = model.gamma_coef * ESCALA_UNIDADES["N_ciclos"]
        B_L, B_U = value(model.B_L), value(model.B_U)
        Pmax = value(model.coh_Pmax)
        bits = list(model.coh_bits)
        T = dc["years"][-1]
        # Lo que mira a otro año pasa por los accesos de OptRules: en un bloque
        # anual son las copias del estado heredado.
        cEp = lambda m, fam, c, y: self._coh_cE_prev(m, fam, c, y)
        aP = lambda m, p: self._coh_a(m, p)
        bitP = lambda m, p, b: self._coh_bit(m, p, b)
        compra = lambda m, p: self._coh_comprado(m, p)

        # Desgaste del año.
        model.coh_fade_L = pyo.Constraint(model.coh_L, rule=lambda m, c, y:
                                          m.cE_L[c, y] == m.cS_L[c, y] - gam * m.N_ciclos[y])
        model.coh_fade_P = pyo.Constraint(model.coh_P, rule=lambda m, p, y:
                                          m.cE_P[p, y] == m.cS_P[p, y] - gam * m.N_ciclos[y])

        # Cadena entre años. Cota superior: cS <= cE[y-1] + B_U*Rc - om, con
        # om = Rc*cE[y-1] (exacta con Rc entera: Rc=1 -> b_max, Rc=0 -> cE[y-1]).
        # Liga la capacidad recuperada al costo NETO del reemplazo, que con el valor
        # residual lineal es k*(B_U*Rc - om): sin esto, en la relajacion LP un Rc
        # fraccional tenia om = B_U*Rc (se acreditaba como nueva la bateria retirada)
        # y recuperaba capacidad gratis. Mas fuerte que cS <= cE[y-1] + (B_U-B_L)*Rc.
        model.coh_link_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                          m.cS_L[c, y] <= cEp(m, "L", c, y) + B_U * m.Rc_L[c, y] - m.om_L[c, y])
        model.coh_lower_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                           m.cS_L[c, y] >= cEp(m, "L", c, y) - B_U * m.Rc_L[c, y])
        model.coh_repl_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                          m.cS_L[c, y] >= B_U * m.Rc_L[c, y])
        model.coh_link_P = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                          m.cS_P[p, y] <= cEp(m, "P", p, y) + B_U * m.Rc_P[p, y] - m.om_P[p, y])
        model.coh_lower_P = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                           m.cS_P[p, y] >= cEp(m, "P", p, y) - B_U * m.Rc_P[p, y])
        model.coh_repl_P = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                          m.cS_P[p, y] >= B_U * m.Rc_P[p, y])

        # Pool: cohorte activa si se compro algo, cantidad en binario y piso.
        model.coh_act_ub = pyo.Constraint(model.years, rule=lambda m, p:
                                          self.pool_comprado(m, p) <= Pmax * m.a_P[p])
        model.coh_act_lb = pyo.Constraint(model.years, rule=lambda m, p:
                                          m.a_P[p] <= self.pool_comprado(m, p))
        model.coh_bits_def = pyo.Constraint(model.years, rule=lambda m, p:
                                            self.pool_comprado(m, p) == sum(2 ** b * m.bit_P[p, b] for b in bits))
        model.coh_piso_P = pyo.Constraint(model.coh_P, rule=lambda m, p, y:
                                          m.cE_P[p, y] >= B_L * aP(m, p))

        # Operacion con la cohorte mas gastada (en el primer año b_bar y la cohorte
        # que entra estan fijos en b_max: fila trivial, se omite).
        def _oper_L(m, c, y):
            if m.b_bar[y].fixed and m.cS_L[c, y].fixed:
                return pyo.Constraint.Skip
            return m.b_bar[y] <= m.cS_L[c, y]
        model.coh_oper_L = pyo.Constraint(model.coh_L, rule=_oper_L)
        model.coh_oper_P = pyo.Constraint(model.coh_P, rule=lambda m, p, y:
                                          m.b_bar[y] <= m.cS_P[p, y] + B_U * (1 - aP(m, p)))

        # om = Rc * cE[y-1] (capacidad retirada al reemplazar): envolvente de
        # McCormick con cE[y-1] en [lo, B_U] (la cápsula convexa, Rc es binaria).
        def _om(fam, lo):
            om, R = getattr(model, f"om_{fam}"), getattr(model, f"Rc_{fam}")
            idx = getattr(model, f"coh_{fam}_rep")
            setattr(model, f"coh_om1_{fam}", pyo.Constraint(idx, rule=lambda m, c, y:
                                                             om[c, y] <= cEp(m, fam, c, y) - lo * (1 - R[c, y])))
            setattr(model, f"coh_om2_{fam}", pyo.Constraint(idx, rule=lambda m, c, y:
                                                             om[c, y] <= B_U * R[c, y]))
            setattr(model, f"coh_om3_{fam}", pyo.Constraint(idx, rule=lambda m, c, y:
                                                             om[c, y] >= cEp(m, fam, c, y) - B_U * (1 - R[c, y])))
            setattr(model, f"coh_om4_{fam}", pyo.Constraint(idx, rule=lambda m, c, y:
                                                             om[c, y] >= lo * R[c, y]))
        _om("L", B_L)
        _om("P", 0.0)

        # ZP = Rc_P * compras del pool (baterias del pool reemplazadas).
        model.coh_zp1 = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                       m.ZP[p, y] <= compra(m, p))
        model.coh_zp2 = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                       m.ZP[p, y] <= Pmax * m.Rc_P[p, y])
        model.coh_zp3 = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                       m.ZP[p, y] >= compra(m, p) - Pmax * (1 - m.Rc_P[p, y]))

        # piR = bit * om_P, piT = bit * cE_P[., T] (piT solo en el modelo que
        # tiene el ultimo año).
        model.coh_piR1 = pyo.Constraint(model.coh_P_rep, model.coh_bits, rule=lambda m, p, y, b:
                                        m.piR[p, y, b] <= m.om_P[p, y])
        model.coh_piR2 = pyo.Constraint(model.coh_P_rep, model.coh_bits, rule=lambda m, p, y, b:
                                        m.piR[p, y, b] <= B_U * bitP(m, p, b))
        model.coh_piR3 = pyo.Constraint(model.coh_P_rep, model.coh_bits, rule=lambda m, p, y, b:
                                        m.piR[p, y, b] >= m.om_P[p, y] - B_U * (1 - bitP(m, p, b)))
        # Desigualdad valida (2026-12-17): capacidad retirada del pool <= B_U x
        # baterias reemplazadas. Con enteras, sum 2^b piR = compras*Rc*cE[y-1] <=
        # B_U*compras*Rc = B_U*ZP. En la relajacion LP, con Rc_P fraccional, ZP
        # podia quedar en 0 (zp3 no ata) mientras piR acreditaba hasta
        # compras*B_U*Rc: valor residual sin pagar el reemplazo (~1,4 M por año en
        # la cota de los cortes del Nested Benders). Con esta fila el credito de un
        # reemplazo no supera su costo (V2v ZP + k (B_U - B_L) ZP = c_bat ZP).
        model.coh_piR_zp = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                          sum(2 ** b * m.piR[p, y, b] for b in bits) <= B_U * m.ZP[p, y])
        model.coh_piT1 = pyo.Constraint(model.coh_piT_years, model.coh_bits, rule=lambda m, p, b:
                                        m.piT[p, b] <= m.cE_P[p, T])
        model.coh_piT2 = pyo.Constraint(model.coh_piT_years, model.coh_bits, rule=lambda m, p, b:
                                        m.piT[p, b] <= B_U * bitP(m, p, b))
        model.coh_piT3 = pyo.Constraint(model.coh_piT_years, model.coh_bits, rule=lambda m, p, b:
                                        m.piT[p, b] >= m.cE_P[p, T] - B_U * (1 - bitP(m, p, b)))

        # R[y] agregado (1 si se reemplaza alguna cohorte con baterias ese año;
        # lo leen la DP del L-shaped y los reportes) y Z_repl[y] = baterias
        # reemplazadas.
        rep_L = list(model.coh_L_rep)
        rep_P = list(model.coh_P_rep)
        model.coh_R_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y: m.R[y] >= m.Rc_L[c, y])
        model.coh_R_P = pyo.Constraint(model.coh_P_rep, rule=lambda m, p, y:
                                       m.R[y] >= m.Rc_P[p, y] + aP(m, p) - 1)

        def _R_ub(m, y):
            terms = ([m.Rc_L[c, y2] for (c, y2) in rep_L if y2 == y]
                     + [m.Rc_P[p, y2] for (p, y2) in rep_P if y2 == y])
            if not terms:
                return pyo.Constraint.Skip if m.R[y].fixed else m.R[y] == 0
            return m.R[y] <= sum(terms)
        model.coh_R_ub = pyo.Constraint(model.years, rule=_R_ub)

        def _z(m, y):
            return m.Z_repl[y] == (sum(Lc[(c, y2)] * m.Rc_L[c, y2] for (c, y2) in rep_L if y2 == y)
                                   + sum(m.ZP[p, y2] for (p, y2) in rep_P if y2 == y))
        model.coh_z_repl = pyo.Constraint(model.years, rule=_z)

    def build_all_constraints(self, model):
        # 1) Energ�a / SOC de bater�as del LHD (swap)
        model.battery_soc_swap = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_soc_swap,
        )
        model.battery_soc_swap_update_1 = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_soc_swap_update_1,
        )
        model.battery_soc_swap_update_2 = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_soc_swap_update_2,
        )
        model.battery_soc_swap_update_3 = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_soc_swap_update_3,
        )
        model.battery_soc_swap_update_4 = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_soc_swap_update_4,
        )
        # Desactivada desde 2026-05-07; la version 5 la activa con
        # ELMO_SWAP_SOC_MAX (umbral), ahora con el indice de año.
        if swap_soc_max() is not None:
            model.swap_soc_limit_30 = pyo.Constraint(
                model.slhd_set,
                model.years,
                model.days,
                model.time_intervals_set,
                rule=self.swap_soc_limit_30,
            )
        model.battery_lower = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_lower,
        )
        model.battery_upper = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.battery_upper,
        )
        model.battery_boundary_swap = pyo.Constraint(model.slhd_set, model.years, model.days, rule=self.battery_boundary_swap)
        model.batter_energy_conservation = pyo.Constraint(model.slhd_set, model.years, model.days, rule=self.battery_energy_conservation)

        # 2) Infraestructura de estaciones y capacidad el�ctrica
        model.max_n_bays = pyo.Constraint(model.stations_set, model.years, rule=self.max_n_bays)
        if naves_compartidas():
            print("[modelo] ELMO_NAVES_COMPARTIDAS: bays_limit_swap = swaps + baterias cargando <= N_bays", flush=True)
        model.bays_limit_swap = pyo.Constraint(model.stations_set, model.years, model.days, model.time_intervals_set, rule=self.bays_limit_swap)
        if naves_sin_cargador():
            print("[modelo] ELMO_NAVES_SIN_CARGADOR: sin bays_le_chargers (naves de solo swap)", flush=True)
        else:
            model.bays_le_chargers = pyo.Constraint(model.stations_set, model.years, rule=self.bays_le_chargers)
        model.max_chargers_per_bay_constr = pyo.Constraint(model.stations_set, model.years, rule=self.max_chargers_per_bay_constr)
        model.max_batteries_per_bay_constr = pyo.Constraint(model.stations_set, model.years, rule=self.max_batteries_per_bay_constr)
        model.chargers_le_batteries = pyo.Constraint(model.stations_set, model.years, rule=self.chargers_le_batteries)
        #model.fix_stations = pyo.Constraint(model.stations_set, rule=self.fix_stations)
        #model.fix_n_chargers = pyo.Constraint(model.stations_set, rule=self.fix_n_chargers)
        #model.fix_n_batteries = pyo.Constraint(model.stations_set, rule=self.fix_n_batteries)
        # Las cuatro acumulaciones stock = stock[y-1] + Delta miran el año
        # anterior, que no existe dentro de un bloque de un solo año: ahi las
        # arma YearBlockBuilder con la copia local del estado heredado (ver
        # decomposition/year_block.py). X ademas desaparece cuando es exogeno.
        if not self.is_decomposed_block:
            if self.exogenous_stations is None:
                model.link_station_stock = pyo.Constraint(model.stations_set, model.years, rule=self.link_station_stock)
                # Sin esto el monolitico puede diferir aperturas y la
                # descomposicion no (X exogena), y los dos dejan de resolver
                # el mismo problema.
                model.apertura_solo_primer_anio = pyo.Constraint(
                    model.stations_set, model.years, rule=self.apertura_solo_primer_anio)
            model.link_bays_stock    = pyo.Constraint(model.stations_set, model.years, rule=self.link_bays_stock)
            model.link_charger_stock = pyo.Constraint(model.stations_set, model.years, rule=self.link_charger_stock)
            model.link_battery_stock = pyo.Constraint(model.stations_set, model.years, rule=self.link_battery_stock)
        model.station_existence_constraint_swap = pyo.Constraint(
            model.ZSWAP_DAYS_TIME,
            rule=self.station_existence_constraint_swap,
        )
        model.max_installed_capacity = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.max_installed_capacity_swap,
        )
        model.charger_limit_swap = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.charger_limit_swap,
        )
        model.peak_power_swap = pyo.Constraint(model.years, model.days, model.time_intervals_set, rule=self.peak_power_swap)
        model.power_peak_limit = pyo.Constraint(model.years, model.days, model.time_intervals_peak_set, rule=self.power_peak_limit)

        # 3) Operaci�n de LHD (estado, viajes y swaps)
        model.state_unique_elhd_swap = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.state_unique_elhd_swap,
        )
        # Esquema DET activo: la ventana entre turnos sale de la lista de
        # pausas DET (time_intervals_between_shifts_det_set), no de la hoja
        # Shifts -- con los tres turnos contiguos (0-8/8-16/16-24) de los
        # escenarios DET la hoja no deja ningun hueco y
        # time_intervals_between_shifts_set queda VACIO, asi que esta
        # restriccion no generaba ni una sola fila.
        # Bajo DCH el entre turnos sale del calendario de Shifts (con dos turnos
        # de 12 h la hoja si deja huecos), como en carga_ob_multiaño.
        model.between_shifts_elhd_swap = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            (model.time_intervals_between_shifts_set if self.pause_scheme == 'dch'
             else model.time_intervals_between_shifts_det_set),
            rule=self.between_shifts_elhd_swap,
        )
        # Regimen de swap (DET). Las tres variantes son excluyentes: se
        # registra UNA sola regla, nunca dos (ver no_swap_maintenance_det).
        if self.pause_scheme == 'dch':
            # DCH: swap libre salvo en mantencion (lo impide maint_stop_all);
            # sin --free_charging, solo en colacion o entre turnos.
            if not self.free_charging:
                model.swap_only_meal_or_between_shifts = pyo.Constraint(
                    model.ZSWAP_DAYS_TIME, rule=self.swap_only_meal_or_between_shifts
                )
        elif self.free_charging and self.free_maintenance:
            # Swap liberado + mantenimiento liberado: no queda ninguna ventana
            # con el swap prohibido, asi que no se registra ninguna regla.
            pass
        elif self.free_charging:
            # Swap liberado: la unica ventana sin swap es maintenance DET.
            model.no_swap_maintenance_det = pyo.Constraint(
                model.ZSWAP_DAYS_TIME, rule=self.no_swap_maintenance_det
            )
        else:
            # Swap restringido (default, regimen historico de esta rama):
            # Z_swap solo durante colacion DET, road_clearing DET o entre
            # turnos DET. Durante maintenance DET el equipo queda detenido sin
            # swap (esta regla lo prohibe y det_stop_all lo fuerza a Z = 1).
            model.swap_only_meal_or_between_shifts_det = pyo.Constraint(
                model.ZSWAP_DAYS_TIME, rule=self.swap_only_meal_or_between_shifts_det
            )
        # Version DCH (inactiva con el esquema DET)
        #model.swap_only_meal_or_between_shifts = pyo.Constraint(
        #    model.ZSWAP_DAYS_TIME, rule=self.swap_only_meal_or_between_shifts
        #)
        #model.assign_state = pyo.Constraint(
        #    model.slhd_set,
        #    model.years,
        #    model.days,
        #    model.time_intervals_set,
        #    rule=self.assign_state,
        #)
        #model.min_assign_duration = pyo.Constraint(
        #    model.slhd_set,
        #    model.years,
        #    model.days,
        #    model.time_intervals_set,
        #    rule=self.min_assign_duration,
        #)
        model.total_swaps = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.total_swaps,
        )
        model.max_swaps = pyo.Constraint(
            model.slhd_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.max_swaps,
        )
        #model.n_swaps_limit_1 = pyo.Constraint(
        #    model.slhd_set,
        #    model.days,
        #    rule=self.n_swaps_limit_1,
        #)
        #model.n_swaps_limit_2 = pyo.Constraint(
        #   model.slhd_set,
        #   model.days,
        #   rule=self.n_swaps_limit_2,
        #)

        # 4) Inventario de bater�as en estaciones
        model.inventory_discharged_batteries = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.inventory_discharged_batteries_rule,
        )
        model.inventory_charged_batteries = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.inventory_charged_batteries_rule,
        )
        model.charging_duration = pyo.Constraint(
            model.SV_INDEX,
            rule=self.charging_duration_rule,
        )
        if hasattr(model, "u_tc"):
            model.charging_tail_dec = pyo.Constraint(model.SV_INDEX, rule=self.charging_tail_dec)
            model.charging_tail_on = pyo.Constraint(model.SV_INDEX, rule=self.charging_tail_on)
            model.charging_tail_keep = pyo.Constraint(model.SV_INDEX, rule=self.charging_tail_keep)
            model.carga_un_nivel = pyo.Constraint(model.years, model.days, rule=self.carga_un_nivel)
            model.carga_capacidad = pyo.Constraint(model.years, model.days, rule=self.carga_capacidad)
        model.CI_S = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.CI_S,
        )
        model.CI_X_dch = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.CI_X_dch,
        )
        model.CB_general = pyo.Constraint(
            model.stations_set,
            model.years,
            model.days,
            model.time_intervals_set,
            rule=self.CB_general,
        )

        # 5) Producci�n y penalizaciones
        model.daily_extraction = pyo.Constraint(
            model.years,
            model.days,
            rule=self.daily_production,
        )
        model.production = pyo.Constraint(model.years, model.days, model.nodes_set, rule=self.production)

        # 6) Pausas operacionales DET (esquema activo). DCH queda comentado
        # mas abajo, sin registrar.
        #
        # det_stop_all cubre de una sola vez lo que en DCH repartian tres
        # restricciones: sobre time_intervals_det_set (maintenance DET +
        # road_clearing DET, mas la colacion DET si NO se corre en modo
        # autonomo) obliga a Z = 1 o Z_swap = 1, o sea detenido o haciendo
        # swap. Que durante maintenance el equipo quede ademas SIN swap lo
        # impone swap_only_meal_or_between_shifts_det, que deja Z_swap = 0
        # fuera de colacion/road_clearing/entre-turnos.
        if self.pause_scheme == 'dch':
            # Pausas DCH (--pause_scheme dch): colacion por grupos sin viajar y
            # mantencion con todos los LHD detenidos (Z = 1, sin swap).
            model.meal_g1_no_travel_group1 = pyo.Constraint(model.lhd_set, model.years, model.days, model.time_intervals_set, rule=self.meal_g1_no_travel_group1)
            model.meal_g2_no_travel_group2 = pyo.Constraint(model.lhd_set, model.years, model.days, model.time_intervals_set, rule=self.meal_g2_no_travel_group2)
            model.maintenance_stop_all = pyo.Constraint(model.slhd_set, model.years, model.days, model.time_intervals_set, rule=self.maint_stop_all)
        else:
            model.det_stop_all = pyo.Constraint(model.slhd_set, model.years, model.days, model.time_intervals_set, rule=self.det_stop_all)

        # Pausas DCH (inactivas con el esquema DET)
        #model.meal_g1_no_travel_group1 = pyo.Constraint(model.lhd_set, model.years, model.days, model.time_intervals_set, rule=self.meal_g1_no_travel_group1)
        #model.meal_g2_no_travel_group2 = pyo.Constraint(model.lhd_set, model.years, model.days, model.time_intervals_set, rule=self.meal_g2_no_travel_group2)
        #model.maintenance_stop_all = pyo.Constraint(
        #    model.slhd_set,
        #    model.years,
        #    model.days,
        #    model.time_intervals_set,
        #    rule=self.maint_stop_all,
        #)

        # 7) Balance de potencia y generación / BESS
        model.power_balance = pyo.Constraint(model.years, model.days, model.time_intervals_set, rule=self.power_balance)
        model.grid_limit    = pyo.Constraint(model.years, model.days, model.time_intervals_set, rule=self.grid_limit)

        if len(list(model.gen_set)) > 0:
            model.gen_limit     = pyo.Constraint(model.gen_set, model.years, model.days, model.time_intervals_set, rule=self.gen_limit)
            model.gen_max_units = pyo.Constraint(model.gen_set, rule=self.gen_max_units)

        if len(list(model.storage_set)) > 0:
            model.max_storage_units  = pyo.Constraint(rule=self.max_storage_units)
            model.bess_power_upper = pyo.Constraint(model.storage_set, model.years, model.days, model.time_intervals_set, rule=self.bess_power_upper)
            model.bess_power_lower = pyo.Constraint(model.storage_set, model.years, model.days, model.time_intervals_set, rule=self.bess_power_lower)
            model.bess_soc_balance = pyo.Constraint(model.storage_set, model.years, model.days, model.time_intervals_set, rule=self.bess_soc_balance)
            model.bess_soc_init    = pyo.Constraint(model.storage_set, model.years, model.days, rule=self.bess_soc_init)
            model.bess_soc_upper   = pyo.Constraint(model.storage_set, model.years, model.days, model.time_intervals_set, rule=self.bess_soc_upper)
            model.bess_soc_lower   = pyo.Constraint(model.storage_set, model.years, model.days, model.time_intervals_set, rule=self.bess_soc_lower)
            model.bess_soc_cyclic  = pyo.Constraint(model.storage_set, model.years, model.days, rule=self.bess_soc_cyclic)

        # 8) Rotura simetr�a
        #model.battery_boundary_break_simmetry_lhds_start = pyo.Constraint(
        #    model.swap_precedence_pairs,
        #    model.years,
        #    model.days,
        #    rule=self.battery_boundary_break_simmetry_lhds_start,
        #)

        #model.swap_precedence_by_index = pyo.Constraint(
        #    model.swap_precedence_pairs,
        #    model.years,
        #    model.days,
        #    model.time_intervals_set,
        #    rule=self.swap_precedence_by_index,
        #)

        # 9) Degradación de batería del pool de swap (solo si hay datos cargados)
        if self.mine_system.battery_degradation is not None:
            model.n_batteries_total_def = pyo.Constraint(model.years, rule=self.n_batteries_total_def)
            model.n_battery_fleet_def = pyo.Constraint(model.years, rule=self.n_battery_fleet_def)
            model.energy_consumed_def = pyo.Constraint(model.years, rule=self.energy_consumed_def)

            if self.mccormick_degradation:
                # Camino A: reemplaza n_total_def + n_ciclos_link (bilineales
                # no convexos) por su envolvente convexa de McCormick -- ver
                # build_mccormick_degradation_block.
                self.build_mccormick_degradation_block(model)
            else:
                model.n_total_def   = pyo.Constraint(model.years, rule=self.n_total_def)
                model.n_ciclos_link = pyo.Constraint(model.years, rule=self.n_ciclos_link)
            model.d_y_fade      = pyo.Constraint(model.years, rule=self.d_y_fade)
            if self.usa_cohortes():
                # Cadena por cohorte: reemplaza b_y_link/_lower/_replace (b_bar ya no
                # hereda de D[y-1], queda bajo la cohorte mas gastada) y z_repl_*
                # (Z_repl = baterias reemplazadas, suma sobre cohortes).
                self.build_cohort_block(model)
            elif hasattr(model, 'later_years_set') and not self.is_decomposed_block:
                # b_y_link mira D[y-1], que no existe dentro de un bloque de un
                # solo año: ahi la arma YearBlockBuilder como b_y_link_local,
                # escrita sobre la copia local D_prev del estado heredado.
                model.b_y_link = pyo.Constraint(model.later_years_set, rule=self.b_y_link)
                # Capacidad fisicamente consistente (ver b_y_link_lower); en
                # la version 5 se permite cargar bajo D[y-1] (carga_parcial).
                if not carga_parcial():
                    model.b_y_link_lower = pyo.Constraint(model.later_years_set, rule=self.b_y_link_lower)
                model.b_y_replace = pyo.Constraint(model.later_years_set, rule=self.b_y_replace)

            if not self.usa_cohortes():
                model.z_repl_upper1 = pyo.Constraint(model.years, rule=self.z_repl_upper1)
                model.z_repl_upper2 = pyo.Constraint(model.years, rule=self.z_repl_upper2)
                model.z_repl_lower  = pyo.Constraint(model.years, rule=self.z_repl_lower)
                model.z_repl_lower2 = pyo.Constraint(model.years, rule=self.z_repl_lower2)

            model.p_bbar_zagg_upper1 = pyo.Constraint(
                model.slhd_set, model.years, model.days, model.time_intervals_set, rule=self.p_bbar_zagg_upper1
            )
            model.p_bbar_zagg_upper2 = pyo.Constraint(
                model.slhd_set, model.years, model.days, model.time_intervals_set, rule=self.p_bbar_zagg_upper2
            )
            model.p_bbar_zagg_lower = pyo.Constraint(
                model.slhd_set, model.years, model.days, model.time_intervals_set, rule=self.p_bbar_zagg_lower
            )

        # 10) Corte de redondeo entero sobre las cargas del dia (ver
        #     min_charges_n y el comentario al inicio del modulo).
        if corte_cargas_activo():
            self.n_min_cargas = {}
            for y in model.years:
                for d in model.days:
                    n = self.min_charges_n(model, y, d)
                    ext = n_min_externo().get((int(y), int(d)))
                    if ext is not None:
                        n = max(n or 0, ext)
                    if n is not None and n > 0:
                        self.n_min_cargas[(y, d)] = n
            if self.n_min_cargas:
                model.min_charges_cut = pyo.Constraint(
                    list(self.n_min_cargas), rule=self.min_charges_cut)

    def min_charges_n(self, model, y, d):
        """n_min[y, d] = ceil(E_min / E_swap), o None si no se puede acotar.

        E_swap: energia MAXIMA que repone un swap. La bateria que entra queda
        llena y la que sale no baja de bmin (battery_soc_swap_update_1/_4), asi
        que un swap repone a lo sumo (1 - bmin_b[i]) * capacidad, con capacidad
        <= b_max_pool (b_bar[y], degradada, nunca la supera) o bmax_b[i] sin
        degradacion. Se toma el maximo sobre los LHD de swap: mas capacidad por
        swap -> menos swaps -> cota mas baja, nunca invalida.

        E_min: energia de traccion MINIMA de los LHD de swap para cumplir la
        produccion del dia. Mochila fraccionaria sobre las mismas cotas que el
        modelo (production_visit_bounds y daily_production): cada frente parte
        con su minimo de visitas -- con la energia mas baja y la produccion mas
        alta entre los LHD que pueden visitarlo, lo que solo puede bajar E_min
        --, y lo que falta de la meta del dia se completa con las visitas de
        menor energia por tonelada, hasta el maximo de visitas de cada frente.
        Las visitas de un LHD que no es de swap no consumen energia de swap.

        VALIDEZ. El SOC del LHD es ciclico en el dia (battery_energy_conservation)
        y la descarga solo se repone con swaps; por los inventarios ciclicos de
        baterias (CI_S, CI_X_dch) cada swap con t > t0 se recarga dentro del dia,
        y un swap en t0 no repone energia (battery_boundary_swap). Entonces
            cargas = sum_{t<tf} X_ini  >=  swaps utiles  >=  E / E_swap >= E_min / E_swap
        y por ser enteras, >= el techo. Verificado contra el minimo LP de las
        cargas de cada dia (cortes_cargas.py): coinciden en los 16 dias de 4
        años de Mina_modelo.
        """
        slhd = set(model.slhd_set)
        if not slhd:
            return None
        con_degradacion = self.mine_system.battery_degradation is not None
        e_swap = max(
            (1 - value(model.bmin_b[i]))
            * (value(model.b_max_pool) if con_degradacion else value(model.bmax_b[i]))
            for i in slhd)
        if e_swap <= 0:
            return None

        # Opciones de visita (i, j) del dia: disponibilidad, produccion y energia.
        # i_rep[j] = primer LHD de model.Y en j, igual que en production.
        disp, i_rep = {}, {}
        for (i, j, y2, d2, t) in model.Y:
            if y2 == y and d2 == d:
                disp[(i, j)] = disp.get((i, j), 0) + 1
                i_rep.setdefault(j, i)
        if not disp:
            return None
        prod, ener = {}, {}
        for (i, j) in disp:
            nt = self.time_series.get_n_trips(j, i)
            prod[(i, j)] = value(model.g_i[i]) * nt * value(model.filling_factor[i])
            ener[(i, j)] = (value(model.pe_i[i, j]) * value(model.d_i[i, j]) * nt
                            / value(model.eta_discharge_i[i])) if i in slhd else 0.0

        meta = sum(value(model.m_j[j, y]) for j in model.nodes_set)
        e_min, prod_base, cap_nodo = 0.0, 0.0, {}
        for j in {j for (_, j) in disp}:
            opciones = [(i, jj) for (i, jj) in disp if jj == j]
            lb, ub = self.production_visit_bounds(model, y, j, i_rep[j])
            lo = max(0, lb)
            e_min += lo * min(ener[o] for o in opciones)
            prod_base += lo * max(prod[o] for o in opciones)
            cap_nodo[j] = max(0, min(ub, sum(disp[o] for o in opciones)) - lo)

        falta = meta - prod_base
        for o in sorted((o for o in disp if prod[o] > 0), key=lambda o: ener[o] / prod[o]):
            if falta <= 1e-9:
                break
            j = o[1]
            v = min(disp[o], cap_nodo[j], falta / prod[o])
            if v <= 0:
                continue
            e_min += v * ener[o]
            falta -= v * prod[o]
            cap_nodo[j] -= v
        if falta > 1e-6:
            return None        # la meta no se alcanza ni relajada: sin corte
        return math.ceil(e_min / e_swap - 1e-9)

    def min_charges_cut(self, model, y, d):
        """sum_{k, t<tf} X_ini >= n_min[y, d]. Sin t = tf: X_ini[.., tf] no
        aparece en ninguna otra restriccion (la carga no alcanzaria a terminar
        en el dia), y con ella el corte se cumpliria gratis. Con
        ELMO_PIPELINE_CICLICO cuentan todos los t (intervalos_corte_cargas):
        la carga de tf sigue al inicio del dia, y el inventario ciclico de
        descargadas da sum_t X_ini = sum_t W, asi que el corte sigue valido."""
        return sum(model.X_ini[k, y, d, t] for k in model.stations_set
                   for t in intervalos_corte_cargas(sorted(model.time_intervals_set))) \
            >= self.n_min_cargas[(y, d)]

class ObjectiveRules(OptRules):

    def year_position(self, y: int) -> int:
        """Posicion 1-indexada de y dentro del horizonte modelado (1, 2, 3, ...)."""
        return sorted(self.time_series.years).index(y) + 1

    def _discount_factor(self, model, y):
        """1/(1+r)^pos(y) si hay datos de degradacion/descuento cargados, si no 1
        (preserva el comportamiento original para escenarios sin esa hoja)."""
        if self.mine_system.battery_degradation is None:
            return 1
        return 1 / (1 + model.discount_rate) ** self.year_position(y)

    def _df_inicio(self, model, y):
        """Factor de descuento de un pago al INICIO del año y (= final del
        anterior): 1/(1+r)^(pos(y)-1), el primer año sin descontar. Lo usan las
        compras (inversion, reemplazos, baterias de los LHD) y los creditos por
        baterias retiradas al inicio del año. ELMO_INVERSION_FIN_ANIO=1 vuelve
        al final del año (convencion anterior)."""
        if self.mine_system.battery_degradation is None:
            return 1
        if inversion_fin_de_anio():
            return self._discount_factor(model, y)
        return 1 / (1 + model.discount_rate) ** (self.year_position(y) - 1)

    def lhd_charge_cost_bs(self, model):
        """Costo de electricidad comprada a la red (P_red * costo_electricidad),
        descontado a valor presente por año."""
        cost_el = sum(
            model.P_red[y, d, t] * model.costo_electricidad[y, d, t] * model.delta_t
            * self._discount_factor(model, y)
            for y in model.years
            for d in model.days
            for t in model.time_intervals_set
        )
        return cost_el * model.scaling_factor_op_cost

    def _one_time_discounted_yearly_sum(self, model, yearly_cost_fn):
        """sum_y yearly_cost_fn(y) * discount_factor(y): costo de inversion
        pagado UNA sola vez en el año de compra, descontado a valor presente
        (mismo patron que battery_replace_cost). yearly_cost_fn(y) debe usar
        las variables de INCREMENTO (Delta_*) del año y, no el stock
        acumulado, para no contar de nuevo cada año el costo de un activo ya
        construido. Pagado al inicio del año (_df_inicio)."""
        return sum(yearly_cost_fn(y) * self._df_inicio(model, y) for y in model.years)

    def inversion_cost(self, model):
        # Modo descompuesto: X es exogeno y no hay Delta_X, asi que el costo de
        # apertura no puede entrar por aca (no hay variable que multiplicar).
        # Entra como constante por station_constant_cost, para que el objetivo
        # de los bloques quede en la MISMA base que el del monolitico.
        station_cost_active = self.exogenous_stations is None

        def yearly(y):
            station_term = (
                sum(model.station_cost_k[k] * model.Delta_X[k, y] for k in model.stations_set)
                if station_cost_active else 0
            )
            return station_term + sum(
                model.c_bays_k[k] * model.Delta_N_bays[k, y]
                + model.c_crane_k[k] * model.Delta_N_bays[k, y]
                + (model.charger_cost + model.c_charger_space_k[k]) * model.Delta_N_chargers[k, y]
                + (model.battery_cost + model.c_battery_space_k[k]) * model.Delta_N_batteries[k, y]
                for k in model.stations_set
            )
        return self._one_time_discounted_yearly_sum(model, yearly)

    def station_constant_cost(self, model):
        """Costo de apertura de naves cuando X es EXOGENO (modo descompuesto).

        Con X fijo, station_cost_k * Delta_X es una CONSTANTE: no cambia el
        argmin, asi que la solucion optima es identica se incluya o no. Pero si
        cambia las COTAS, y eso es lo que importa: dejandola afuera, el UB y el
        LB de la descomposicion quedaban en una base distinta de la del
        monolitico y sus gaps no eran comparables. Medido en DET 241kW a 14
        anios: 27,57% descompuesto contra 25,66% sobre el objetivo completo,
        con exactamente la misma solucion -- la diferencia era puro
        denominador.

        La nave esta preasignada (infer_exogenous_stations la abre si tiene
        equipo asignado en StationAssignment), asi que es un costo hundido que
        paga cualquier solucion factible; no reportarlo hacia parecer mas
        barata a la descomposicion de lo que es.

        Mismo guard `first_year in model.years` que substation_investment_cost,
        y por la misma razon: total_cost se evalua una vez por bloque-anio y
        este pago es unico. Que lo que se abre sea X[k, y1] lo garantiza
        apertura_solo_primer_anio en el monolitico y el calendario de
        infer_exogenous_stations en la descomposicion.
        """
        if self.exogenous_stations is None:
            # Monolitico: X es variable y su costo ya entra por inversion_cost.
            return 0
        first_year = self._first_year()
        if first_year not in model.years:
            return 0
        return sum(
            model.station_cost_k[k] * model.X[k, first_year]
            for k in model.stations_set
        ) * self._df_inicio(model, first_year)

    def substation_investment_cost(self, model):
        """Costo de inversión en potencia de subestación: n_ssee_k[k]
        (conteo entero de baterías cargando en paralelo, ver
        max_installed_capacity_swap) se decide una sola vez para todo el
        horizonte (mismo patron que G_g/H), asi que se paga una unica vez,
        descontado al primer año. Se multiplica por p_charger para expresar
        el costo en $/kW aunque la variable de decision sea un conteo
        entero de baterias.

        Guard `first_year in model.years`: en modo descompuesto total_cost se
        evalua una vez por bloque-año, y sin el chequeo este pago unico se
        cobraria en todos los años del horizonte."""
        first_year = self._first_year()
        if first_year not in model.years:
            return 0
        return sum(
            model.c_inv_ssee_k[k] * P_SSEE_STEP * model.n_ssee_k[k]
            for k in model.stations_set
        ) * self._df_inicio(model, first_year)

    def gen_investment_cost(self, model):
        """Costo de inversión en generación: G_g[g] se decide una sola vez
        para todo el horizonte (ver BoundRules), asi que se paga una unica
        vez, descontado al primer año. Mismo guard `first_year in model.years`
        que substation_investment_cost, y por la misma razon.

        Si la hoja Generators trae 'vida_util', se descuenta el valor residual
        lineal al final del horizonte (ver _net_investment_factor); va en el
        mismo termino, asi que el guard y la descomposicion no cambian."""
        if len(list(model.gen_set)) == 0:
            return 0
        first_year = self._first_year()
        if first_year not in model.years:
            return 0
        return sum(model.G_g[g] * model.c_inv_g[g] * model.p_max_g[g]
                   * self._net_investment_factor(model, model.vida_util_g[g])
                   for g in model.gen_set)

    def _residual_fraction(self, vida):
        """Valor residual lineal (valor de desecho contable) al final del
        horizonte, como fraccion del costo de inversion: 1 - N/vida, con N los
        años del horizonte completo (G_g y H se compran el primer año y se usan
        los N años). 0 si vida es 0 (columna 'vida_util' ausente o vacia) o si
        la vida util es exactamente N.

        Una vida util MENOR que N es un error: el activo seguiria operando los
        años que le faltan sin pagar su reposicion. Si se necesitan vidas mas
        cortas que el horizonte (sensibilidades), hay que modelar la reposicion."""
        vida = float(pyo.value(vida))
        if vida <= 0:
            return 0.0
        n = len(self.time_series.years)
        if vida < n:
            raise ValueError(
                f"vida_util = {vida:g} años es menor que el horizonte ({n} años): el "
                "modelo no cobra la reposicion del activo. Use una vida util >= horizonte.")
        return 1.0 - n / vida

    def _net_investment_factor(self, model, vida):
        """Factor que multiplica a la inversion de G_g/H: el pago del primer año
        menos el valor residual cobrado al final del ultimo año, ambos
        descontados. Sin vida util se reduce al pago del primer año de antes."""
        years = sorted(self.time_series.years)
        return (self._df_inicio(model, years[0])
                - self._residual_fraction(vida) * self._discount_factor(model, years[-1]))

    def gen_op_cost(self, model):
        """Costo de O&M anual de generación: recurre cada año del horizonte
        sobre la capacidad fija G_g[g]."""
        if len(list(model.gen_set)) == 0:
            return 0
        return sum(
            model.G_g[g] * model.c_op_g[g] * model.p_max_g[g] * self._discount_factor(model, y)
            for g in model.gen_set for y in model.years
        )

    def bess_investment_cost(self, model):
        """Costo de inversión BESS: H se decide una sola vez para todo el
        horizonte, se paga una unica vez, descontado al primer año. Mismo guard
        `first_year in model.years` que gen_investment_cost. Con 'vida_util'
        en la hoja Storage, neto del valor residual lineal."""
        if len(list(model.storage_set)) == 0:
            return 0
        first_year = self._first_year()
        if first_year not in model.years:
            return 0
        return sum(model.H * model.c_inv_h[h] * self._net_investment_factor(model, model.vida_util_h[h])
                   for h in model.storage_set)

    def bess_op_cost(self, model):
        """Costo de O&M anual BESS: recurre cada año del horizonte sobre la
        capacidad fija H."""
        if len(list(model.storage_set)) == 0:
            return 0
        return sum(
            model.H * model.c_op_h[h] * self._discount_factor(model, y)
            for h in model.storage_set for y in model.years
        )

    def peak_power_cost(self, model):
        return sum(model.P_pot[y] * 12 * 10 * self._discount_factor(model, y) for y in model.years)

    def battery_replace_cost(self, model):
        """Costo de reemplazo de TODAS las baterías físicas del sistema:
        evento puntual del año y, descontado con _discount_factor (mismo
        patron que inversion_cost/gen_investment_cost/bess_investment_cost).
        c_bat_replace es el costo TOTAL de UNA sola
        batería; Z_repl[y] ya linealiza R[y] * n_battery_fleet[y] (n_battery_fleet[y]
        = N_batteries_total[y] + n_active_slhd[y], la flota física completa: pool de
        estación (stock acumulado al año y) + una batería siempre instalada
        en cada LHD swap ACTIVO ese año — ver
        z_repl_upper1/upper2/lower), así que no hace falta sumar nada más acá."""
        if self.mine_system.battery_degradation is None:
            return 0
        return sum(
            model.Z_repl[y] * model.c_bat_replace * self._df_inicio(model, y)
            for y in model.years
        )

    # ---------------------------------------------- cohortes (ELMO_COHORTES) -- #
    def battery_initial_cost(self, model):
        """Baterias originales de los LHD (cohortes L), cobradas al inicio del
        año en que entra cada LHD. Constante (la flota es dato): no cambia
        decisiones, completa la cuenta de baterias para que el valor residual
        acredite lo que se cobro. Solo con cohortes (en un bloque anual, las que
        entran ese año)."""
        if not self.usa_cohortes():
            return 0
        dc = self.datos_cohortes(model)
        return sum(n * model.c_bat_replace * self._df_inicio(model, c)
                   for c, n in dc["entradas"].items() if c in model.years)

    def _valor_bateria(self, model):
        """(V2v, k): valor de una bateria retirada = V2v + k (cap - B_L), lineal
        entre el piso (V2v, segunda vida) y una nueva (c_bat_replace)."""
        b_max = value(model.b_max_pool)
        B_L, B_U = value(model.B_L), value(model.B_U)
        V2v = segunda_vida_usd_kwh() * b_max
        k = (model.c_bat_replace - V2v) / (B_U - B_L)
        return V2v, k

    def battery_residual_credit(self, model, partes=False):
        """Valor de las baterias que se retiran (se RESTA del costo): al
        reemplazar una cohorte (inicio del año, capacidad del final del anterior),
        al salir con su LHD (inicio del año) y al final del horizonte (todas las
        que quedan, final del ultimo año). Con partes=True devuelve
        {'reemplazo', 'salida', 'final'}. Solo con cohortes. En un bloque anual,
        lo del año del bloque (el final, solo en el del ultimo año), con la
        capacidad y las compras de años anteriores tomadas de las copias
        heredadas (accesos _coh_*)."""
        if not self.usa_cohortes():
            return {"reemplazo": 0, "salida": 0, "final": 0} if partes else 0
        dc = self.datos_cohortes(model)
        Lc, X = dc["L"], dc["X"]
        T = dc["years"][-1]
        V2v, k = self._valor_bateria(model)
        B_L = value(model.B_L)
        pot = {b: 2 ** b for b in model.coh_bits}
        comprado = lambda p: self._coh_comprado(model, p)
        reemplazo = (
            sum(self._df_inicio(model, y) * Lc[(c, y)]
                * (V2v * model.Rc_L[c, y] + k * (model.om_L[c, y] - B_L * model.Rc_L[c, y]))
                for (c, y) in model.coh_L_rep)
            + sum(self._df_inicio(model, y)
                  * (V2v * model.ZP[p, y]
                     + k * (sum(pot[b] * model.piR[p, y, b] for b in model.coh_bits) - B_L * model.ZP[p, y]))
                  for (p, y) in model.coh_P_rep))
        salida = sum(self._df_inicio(model, y) * x * (V2v + k * (self._coh_cE_prev(model, "L", c, y) - B_L))
                     for (c, y), x in X.items() if y in model.years)
        dfT = self._discount_factor(model, T)
        final = dfT * (
            sum(Lc[(c, y)] * (V2v + k * (model.cE_L[c, y] - B_L)) for (c, y) in model.coh_L if y == T)
            + sum(V2v * comprado(p)
                  + k * (sum(pot[b] * model.piT[p, b] for b in model.coh_bits) - B_L * comprado(p))
                  for p in model.coh_piT_years))
        if partes:
            return {"reemplazo": reemplazo, "salida": salida, "final": final}
        return reemplazo + salida + final

    def total_cost(self, model):
        return (self.lhd_charge_cost_bs(model)
                + self.inversion_cost(model)
                + self.station_constant_cost(model)
                + self.substation_investment_cost(model)
                + self.gen_investment_cost(model)
                + self.gen_op_cost(model)
                + self.bess_investment_cost(model)
                + self.bess_op_cost(model)
                + self.peak_power_cost(model)
                + self.battery_replace_cost(model)
                + self.battery_initial_cost(model)
                - self.battery_residual_credit(model))

    def max_min_extraction(self, model):
        """Maximiza la cota inferior L de la extracci�n en todos los puntos."""
        return model.L

    def build_objective(self, model):
        model.obj = pyo.Objective(rule=self.total_cost, sense=pyo.minimize)

    #def build_objective(self, model):
    #    model.obj = pyo.Objective(rule=self.lhd_charge_cost_bs, sense=pyo.minimize)

class OutputManager(OptRules):

      def get_var(self, variable, index_names):
        """
        Devuelve un DataFrame con:
        - Una columna 'value'   (los valores num�ricos de la variable)
        - Una columna por cada �ndice (day, interval, lhd, battery, �)
        Esto deja el DF listo para las agrupaciones y filtros de printer.py
        """
        # Extrae valores de Pyomo ? dict {index_tuple: value}
        var_values = pd.DataFrame.from_dict(
            variable.extract_values(),
            orient='index',
            columns=['value']        # ? nombre est�ndar
        )

        # Convierte el dict-index en MultiIndex con nombres claros
        var_values.index = pd.MultiIndex.from_tuples(
            var_values.index,
            names=index_names
        )

        # �Clave!  ? pasa el MultiIndex a columnas
        var_values = var_values.reset_index()   #  ? a�ade day, interval, �

        return var_values






 
