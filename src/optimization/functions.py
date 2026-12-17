import pyomo.environ as pyo
import math
import os
import pandas as pd
import numpy as np
import time
import re
from pyomo.environ import quicksum, value

# Tamanio del modulo de subestacion, en kW. La potencia instalada P_max_k[k]
# no es una magnitud libre: se compra en modulos de este tamanio, asi que se
# modela como P_max_k = P_SSEE_STEP * n_ssee_k con n_ssee_k entera (ver
# BoundRules y ConstraintRules.ssee_discreta).
#
# Ademas de ser mas realista, esto le da fuerza al corte de factibilidad de la
# descomposicion: con P_max_k continua el corte solo puede pedir el umbral
# exacto del LP y hace falta iterar muchas veces (medido: 10+ cortes sin
# converger); con la capacidad en multiplos enteros el corte se redondea hacia
# arriba (Chvatal-Gomory, ver BendersCutManager._redondeo_entero) y exige el
# modulo completo de una vez.
P_SSEE_STEP = 500.0

# Binarias OPERACIONALES: una por equipo/año/dia/intervalo. Son la masa del
# modelo -- ~460k de las 460.851 enteras en la instancia de 10 años y 4 dias
# representativos. Las de INVERSION (X, Delta_X, N_chargers,
# Delta_N_chargers, n_ssee_k, R) son unas decenas y quedan fuera de esta lista.
#
# Relajar SOLO estas deja un MILP con decenas de enteras en vez de cientos de
# miles, y como relajar integralidad agranda el factible, su optimo es una
# COTA INFERIOR valida del modelo original. Lo usan dos caminos: el modelo
# agregado de la tecnica de aceleracion (driver._accelerate_cuts) y el flag
# --relax_operational del monolitico (OptModel), que resuelve esa misma
# relajacion de una vez sobre todo el horizonte para medir cuanto del gap se
# explica solo por la integralidad de las inversiones.
OPERATIONAL_BINARY_VARS = (
    "Y", "Z", "Z_charge", "StartCharge", "EndCharge", "StartAssign", "EndAssign",
)


# POTENCIA MINIMA DE CARGA (decision de la usuaria 2026-11-19, por defecto desde
# 2026-12-16): cada intervalo en que un LHD carga toma al menos f * p_charger:
# P >= f * p_charger * Z_charge (min_power), en TODOS los intervalos de la carga
# (sin excepcion para el ultimo). Motivo: la degradacion es un parametro fijo del
# escenario (gamma de 2C en el caso 2C), pero la potencia de carga es continua
# hasta p_charger; OB 2C de DET instalaba un solo modulo de 500 kW y cargaba a
# 465 kW de media (~1,07C) pagando la degradacion de 2C. Swap carga en bloques a
# p_charger. Con f = 0,9 el escenario 2C carga a >= 1,8C. Por defecto f = 0,9;
# ELMO_POT_MIN_CARGA lo cambia (0 la apaga). Por entorno para que lo vean
# setup.py, la descomposicion y sus procesos, mejorar_ub, certificar y
# escribir_parameters. (Reemplaza a ELMO_CARGA_MIN, que hacia lo mismo.)
POT_MIN_CARGA = 0.9


def pot_min_carga():
    v = os.environ.get("ELMO_POT_MIN_CARGA", "").strip()
    try:
        return float(v) if v else POT_MIN_CARGA
    except ValueError:
        return POT_MIN_CARGA


# MOMENTO DEL PAGO DE LA INVERSION (2026-12-16, decision de la usuaria; igual que
# battery_swapping_multiaño). Lo que se compra para operar un año (estaciones,
# cargadores, subestacion, generacion, BESS, reemplazos y baterias de los LHD) se
# paga al INICIO de ese año: 1/(1+r)^(pos-1), el primer año sin descontar. La
# operacion (energia, potencia punta, O&M) sigue al final del año y los valores
# residuales del final del horizonte tambien. ELMO_INVERSION_FIN_ANIO=1 vuelve a
# la convencion anterior.
def inversion_fin_de_anio():
    return os.environ.get("ELMO_INVERSION_FIN_ANIO", "0") in ("1", "true", "True")


# REEMPLAZO POR COHORTES (2026-12-16, igual que battery_swapping_multiaño). Con
# ELMO_COHORTES=1 cada cohorte de LHD (los que entran el mismo año, con su bateria)
# lleva su propia cadena de capacidad y su propio reemplazo; cuando la flota baja
# salen primero los LHD mas antiguos (FIFO). La operacion y los ciclos usan la
# cohorte mas gastada (b_bar[y] <= capacidad de toda cohorte viva). Valor de las
# baterias que se retiran, lineal en la capacidad entre el piso (V2v, segunda vida)
# y una nueva (c_bat_replace): se acredita al reemplazar, al salir con su LHD y al
# final del horizonte. La bateria original de cada LHD se cobra al entrar el LHD.
# Vale en el modelo completo (monolitico y L-shaped) y en los bloques anuales del
# Nested Benders (2026-12-17): ahi cada bloque tiene las cohortes de SU año y la
# capacidad de fin de año de cada cohorte pasa al siguiente como estado (copia
# cEh_L; ver YearBlockBuilder._add_cohort_states). Los macrobloques
# (--macroblock_forward) no las soportan.
def cohortes_activas():
    return os.environ.get("ELMO_COHORTES", "0") in ("1", "true", "True")


# Valor de segunda vida en el piso, USD por kWh nominal (decision de la usuaria
# 2026-12-16: 50, centro del mercado de baterias de EV retiradas, 25-75 USD/kWh).
SEGUNDA_VIDA_USD_KWH = 50.0


def segunda_vida_usd_kwh():
    v = os.environ.get("ELMO_SEGUNDA_VIDA_USD_KWH", "").strip()
    return float(v) if v else SEGUNDA_VIDA_USD_KWH


def cohortes_lhd(serie):
    """Cohortes de baterias de LHD desde la flota activa por año ({año: LHD}).
    Igual que en battery_swapping_multiaño. Devuelve (L, X, entradas):
    L {(c, y): baterias de la cohorte c en y, tras las salidas del inicio de y},
    X {(c, y): las que salen al inicio de y}, entradas {c: las que entran}."""
    L, X, entradas = {}, {}, {}
    vivas = []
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


# ESQUEMA DE DETENCIONES DET NUEVO (Teniente, --pause_scheme det_v2; tabla
# "Nivel de produccion" que entrego la usuaria el 2026-11-18). Por dia: 3 bloques
# de colacion + salida de turno de 64 min, 6 mantenciones (32 y 48 min,
# alternadas), 3 despejes de calle (road_clearing) de 56 min y 840 min operativos.
# "meal + shift_exit" va con los dos tipos (between_shifts y meal): en modo normal
# son lo mismo (carga o detenido) y en el autonomo el cambio de turno no deja
# operar. Las horas son de reloj: con base_hour 8:30 caen 2 min despues de la
# grilla de 8 min, y _get_time_intervals_for_pause_type marca los intervalos por
# su punto medio, asi que cada ventana queda con sus duracion/8 intervalos
# exactos. Identico en battery_swapping_multiaño (functions.py).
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


class OptRules(object):

    def __init__(self, mine_system, time_series, autonomous_mode=False,
                 years_override=None, exogenous_stations=None,
                 mccormick_degradation=False, macroblock=None,
                 free_charging=False, free_maintenance=False, days_override=None,
                 pause_scheme='det'):
        self.mine_system = mine_system
        self.time_series = time_series
        # Esquema de detenciones (--pause_scheme). 'det' (default) = esquema DET
        # (det_stop_all + ventanas DET). 'dch' = esquema DCH legacy, el mismo
        # del modelo anual de carga_on_board (run_descomposicion.py
        # --pause_scheme dch): mantenciones forzadas sin operar ni cargar
        # (maint_stop_all + maint_no_charge), colacion por grupos de LHD
        # (meal_g1/meal_g2_no_travel) y entre turnos del calendario de Shifts.
        # Con 'dch', --free_charging equivale a --charge_window libre (sin
        # charge_only_meal_or_shift_change) y --free_maintenance deja CARGAR (no
        # operar) en las mantenciones DCH (maint_stop_or_charge).
        # 'det_v2' = esquema DET nuevo de Teniente (2026-11-18): igual que 'det' en
        # todo (las reglas solo distinguen 'dch'), salvo las ventanas de
        # _get_pause_definitions_det. 'det' sigue siendo el de la mina modelo.
        if pause_scheme not in ('det', 'dch', 'det_v2'):
            raise ValueError(f"pause_scheme debe ser 'det', 'dch' o 'det_v2', no {pause_scheme!r}")
        self.pause_scheme = pause_scheme
        # Descomposicion por DIA dentro de un año (decomposition/day_blocks.py,
        # portado de battery_swapping_multiaño): acota model.days a un
        # subconjunto -- tipicamente un solo dia representativo -- sin tocar
        # time_series, que sigue teniendo todos. Importa por
        # scaling_factor_op_cost: se calcula en Timeseries como
        # 365/len(days_within_year) y NO se recalcula aca, asi que cada
        # sub-bloque diario conserva el factor del año completo y los dias
        # SUMAN el costo anual. A diferencia de years_override, NO marca
        # is_decomposed_block: los enlaces interanuales no tienen que ver con la
        # particion por dia.
        self.model_days = list(days_override) if days_override is not None else None
        # Camino A (McCormick) aplicado al MONOLITICO completo (ver
        # degradacion_descomposicion_mccormick.md sec. 3): si True, el
        # bilineal n_ciclos_link se reemplaza por su envolvente convexa
        # (mismo bloque que ya usa YearBlockBuilder para el descompuesto,
        # ver compute_n_ciclos_bounds mas abajo) en vez de resolverse como
        # restriccion cuadratica no convexa con Gurobi NonConvex=2. Sin
        # efecto si is_decomposed_block=True (year_block.py ya construye
        # su propio bloque McCormick, independiente de este flag) ni si el
        # escenario no tiene hoja BatteryDegradation.
        self.mccormick_degradation = mccormick_degradation
        # Escenario DET autonomo: durante la colacion el LHD puede ademas
        # operar (no solo cargar o estar detenido). Ver OptSets.build_sets.
        self.autonomous_mode = autonomous_mode
        # Carga liberada (--free_charging): reemplaza la restriccion de
        # ventana de carga (charge_only_meal_or_between_shifts_det, que solo
        # deja cargar en meal/road_clearing/between_shifts DET -- 144 de los
        # 480 min del turno) por no_charge_maintenance_det, que prohibe
        # cargar UNICAMENTE durante maintenance DET, donde la maquina esta en
        # servicio. Quedan cargables 408/480 min (85%).
        #
        # El esquema de DETENCIONES no cambia: det_stop_all sigue impidiendo
        # operar durante maintenance y road_clearing, y between_shifts_elhd
        # durante el cambio de turno. Este flag solo libera CUANDO se puede
        # cargar, no CUANDO se puede operar.
        self.free_charging = free_charging
        # Mantenimiento liberado (--free_maintenance): maintenance DET deja de
        # ser una detencion. Hoy entra en det_stop junto con road_clearing, asi
        # que det_stop_all (Z + sum Z_charge == 1) impide OPERAR, y ademas
        # ninguna regla de carga lo habilita, asi que queda Z = 1 forzado:
        # detenido puro, 72 min por turno. Con el flag sale de det_stop y de la
        # prohibicion de carga, y pasa a ser un intervalo libre como cualquier
        # otro -- el LHD puede operar, cargar o estar detenido.
        #
        # Sube los intervalos operables de 97 a 126 por dia y los cargables de
        # 54 a 83 (regimen restringido). Es la relajacion mas fuerte de las
        # tres, porque toca las dos restricciones a la vez.
        self.free_maintenance = free_maintenance
        # Descomposicion Nested Benders (ver
        # implementacion_descomposicion_carga_ob.md): years_override acota
        # model.years a los años de un bloque (p.ej. un solo año), sin tocar
        # time_series.years (que sigue siendo el horizonte completo, usado
        # por year_position para el descuento correcto de cada bloque). None
        # preserva el comportamiento monolitico de hoy (model.years = todo
        # el horizonte).
        self.model_years = list(years_override) if years_override is not None else list(time_series.years)
        self.is_decomposed_block = years_override is not None
        # exogenous_stations: dict {(k, y): 0/1} con X fijo desde afuera (solo
        # en modo descompuesto, donde X deja de ser estado — ver documento
        # sec. 2.1 "Fuera del estado"). None preserva X como Var libre.
        self.exogenous_stations = exogenous_stations
        # Descomposicion por macrobloque DENTRO del año (ver
        # decomposition/macroblocks.py): dict con station/lhds/nodes/share/
        # daily_target que restringe este bloque a UNA nave de carga, sus
        # equipos y sus puntos de extraccion, y le asigna una cuota de los
        # recursos compartidos (potencia de red, aporte de generacion y de
        # almacenamiento, meta de produccion). None = bloque sobre la mina
        # completa, comportamiento identico al de siempre.
        self.macroblock = macroblock
        self.time_series.get_node_assignment(mine_system.get_system_lhds())
        self.time_series.get_elhd_at_node(mine_system.get_system_nodes())
        self.time_series.get_station_assignment(mine_system.get_system_lhds())
        self.time_series.get_elhd_at_station(mine_system.get_system_stations())



    def _macroblock_lhds(self):
        """Equipos de este bloque: los de la mina completa, o solo los del
        macrobloque cuando el bloque esta restringido."""
        lhds = self.mine_system.get_system_lhds()
        if self.macroblock is None:
            return lhds
        keep = set(self.macroblock["lhds"])
        return [i for i in lhds if i in keep]

    def _macroblock_elhds(self):
        elhds = self.mine_system.get_electric_lhds()
        if self.macroblock is None:
            return elhds
        keep = set(self.macroblock["lhds"])
        return [i for i in elhds if i in keep]

    def _macroblock_nodes(self):
        nodes = self.mine_system.get_system_nodes()
        if self.macroblock is None:
            return nodes
        keep = set(self.macroblock["nodes"])
        return [j for j in nodes if j in keep]

    def _macroblock_stations(self):
        stations = self.mine_system.get_system_stations()
        if self.macroblock is None:
            return stations
        return [k for k in stations if k == self.macroblock["station"]]

    def _macroblock_share(self):
        """Cuota de los recursos compartidos que recibe este macrobloque
        (potencia de red p_peak/P_pot, aporte de G_g y de H, y los costos de
        flota que no se separan por nave). 1.0 cuando el bloque cubre la mina
        completa, de modo que todas las expresiones quedan identicas a las de
        siempre si no hay descomposicion por macrobloque."""
        if self.macroblock is None:
            return 1.0
        return float(self.macroblock["share"])

    def year_position(self, y: int) -> int:
        """Posicion 1-indexada de y dentro del horizonte modelado (1, 2, 3, ...),
        para exponente de descuento — desacoplado del valor real de y."""
        return sorted(self.time_series.years).index(y) + 1

    def _first_year(self):
        return sorted(self.time_series.years)[0]

    def usa_cohortes(self):
        """Reemplazo por cohortes (ELMO_COHORTES=1), en el modelo completo y en los
        bloques anuales de la descomposicion; los macrobloques no las soportan
        (driver.py rechaza --macroblock_forward con cohortes)."""
        return (cohortes_activas() and self.mine_system.battery_degradation is not None
                and self.macroblock is None)

    def datos_cohortes(self, model):
        """Cohortes de LHD (cohortes_lhd) de la flota activa del HORIZONTE COMPLETO
        (misma cuenta que n_elhd_bd), tambien en un bloque de un solo año."""
        cache = getattr(model, "_datos_cohortes", None)
        if cache is None:
            años = sorted(self.time_series.years)
            if self.mine_system.fleet_by_year is not None:
                serie = {y: int(self.mine_system.fleet_by_year.get_n_active(y)) for y in años}
            else:
                serie = {y: len(model.elhd_set) for y in años}
            L, X, entradas = cohortes_lhd(serie)
            cache = {"L": L, "X": X, "entradas": entradas, "years": años}
            model._datos_cohortes = cache
        return cache

    def _coh_cE_prev(self, model, c, y):
        """Capacidad de la cohorte c al final de y-1: la variable del modelo si
        y-1 esta en el modelo, si no (bloque anual) la copia heredada cEh_L."""
        años = self.datos_cohortes(model)["years"]
        yp = años[años.index(y) - 1]
        if yp in model.years:
            return model.cE_L[c, yp]
        return model.cEh_L[c]

    def create_pyo_object(self, object_type, model, object_name, sets, rule, domain=pyo.Reals):
        start = time.time()
        if object_type == "Var":
            setattr(model, object_name, pyo.Var(sets, bounds=rule, domain=domain))
        else:
            if object_type == "Constraint":
                setattr(model, object_name, pyo.Constraint(sets, rule=rule))
        end = time.time()
        print(object_name, end - start)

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

        This contains the new, user-provided DET schedule.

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
        # Hora real en que arranca el horizonte (t=1), parametrizada por
        # escenario via Shifts.base_hour (distinta en DET/DCH).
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

            # Interpretar horas < base como "dÃ­a siguiente" dentro del ciclo 24h del horizonte
            if start_min < base_minutes:
                start_min += 24 * 60
            if end_min < base_minutes:
                end_min += 24 * 60

            # Si el fin quedÃ³ antes (o igual) que el inicio => cruza medianoche
            if end_min <= start_min:
                end_min += 24 * 60

            # Ventana en minutos desde el inicio del horizonte
            a = start_min - base_minutes
            b = end_min - base_minutes

            # Marcar el intervalo t si su PUNTO MEDIO cae dentro de [a,b).
            # Redondea al intervalo mas cercano (error maximo dt/2 por borde)
            # en vez de "cualquier solape cuenta" (que redondea siempre hacia
            # arriba en ambos extremos e infla el tiempo bloqueado).
            for t in range(1, max_t + 1):
                mid = (t - 1) * dt_minutes + dt_minutes / 2
                if a <= mid < b:
                    indices.add(t)

        return sorted(indices)

    def build_sets(self, model):
        # Con macroblock != None estos cuatro sets quedan restringidos a una
        # sola nave y a los equipos/nodos que le corresponden -- todo lo demas
        # del modelo (Y_INDEX, ZCHARGE_INDEX, m_j, restricciones) se construye
        # a partir de ellos, asi que no hace falta filtrar nada mas.
        model.lhd_set = pyo.Set(initialize=self._macroblock_lhds())
        model.elhd_set = pyo.Set(initialize=self._macroblock_elhds())
        model.nodes_set = pyo.Set(initialize=self._macroblock_nodes())
        model.time_intervals_set = pyo.Set(initialize=self.time_series.time_intervals)
        model.days = pyo.Set(initialize=(self.model_days
                                         if self.model_days is not None
                                         else self.time_series.days_within_year))
        model.years = pyo.Set(initialize=self.model_years)
        model.shifts = pyo.Set(initialize=self.time_series.shifts)
        model.time_intervals_set_zero = pyo.Set(initialize=[0] + list(self.time_series.time_intervals))
        model.time_intervals_between_shifts_set = pyo.Set(initialize=self.time_series.get_intervals_between_shifts())
        base_minutes = int(round(self.time_series.base_hour * 60))
        _peak_dt_minutes = int(round(self.time_series.delta_t * 60))
        model.time_intervals_peak_set = pyo.Set(
            initialize=[
                t for t in self.time_series.time_intervals
                # Punto medio del intervalo (mismo criterio que
                # _get_time_intervals_for_pause_type), no "inicio en ventana".
                if 18 * 60 <= ((base_minutes + (t - 1) * _peak_dt_minutes + _peak_dt_minutes / 2) % 1440) < 22 * 60
            ]
        )
        model.stations_set = pyo.Set(initialize=self._macroblock_stations())
        # Generadores renovables (vacio si no hay datos de generacion)
        model.gen_set = pyo.Set(initialize=self.mine_system.get_system_generators())
        # Almacenamiento estacionario BESS (vacio si no hay hoja Storage)
        model.storage_set = pyo.Set(initialize=self.mine_system.get_system_storage())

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
        # Modo normal: la colacion tambien impide operar (solo cargar o estar
        # detenido), igual que maintenance/road_clearing.
        # Modo autonomo: la colacion queda fuera de este set, por lo que el
        # LHD puede ademas operar (viajar/extraer) durante esa ventana; solo
        # queda restringido a cargar-o-detenido durante between_shifts (ver
        # between_shifts_elhd / time_intervals_between_shifts_det_set).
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

        if self.autonomous_mode:
            model.time_intervals_det_set = pyo.Set(
                initialize=sorted(set(det_stop))
            )
        else:
            model.time_intervals_det_set = pyo.Set(
                initialize=sorted(set(det_meal_intervals) | set(det_stop))
            )

        # Expose DET-specific subsets so they are serialized into parameters.json
        model.time_intervals_meal_det_set = pyo.Set(
            initialize=sorted(det_meal_intervals)
        )
        model.time_intervals_maintenance_det_set = pyo.Set(
            initialize=sorted(det_maintenance_intervals)
        )
        # Road clearing DET: al igual que colacion, el LHD puede estar detenido
        # o cargando (a diferencia de maintenance, donde debe permanecer detenido).
        model.time_intervals_road_clearing_det_set = pyo.Set(
            initialize=sorted(det_road_clearing_intervals)
        )
        # Cambio de turno (between_shifts) DET: extraido directamente de la
        # lista de pausas DET. En ambos modos (normal/autonomo) el LHD solo
        # puede cargar o estar detenido durante esta ventana.
        model.time_intervals_between_shifts_det_set = pyo.Set(
            initialize=sorted(det_between_shifts_intervals)
        )

        # DCH detentions (legacy) kept under a separate set name
        model.time_intervals_dch_det_set = pyo.Set(
            initialize=sorted(
                set(self._get_time_intervals_for_pause_type("shift_change"))
                | set(self._get_time_intervals_for_pause_type("fuel_delay"))
            )
        )



        
        # -----------------------------
        # Grupos de colaciÃ³n para todos los LHD:
        # Grupo 1 = sufijo par, Grupo 2 = sufijo impar.
        # Si algÃºn nombre no trae sufijo numÃ©rico, se reparte en fallback para
        # no dejar equipos fuera de ambos grupos.
        # -----------------------------
        all_lhds = sorted(set(self._macroblock_lhds()))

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

        # Pares de precedencia por estación para rotura de simetría en SOC inicial.
        # Dentro de cada estación, los ELHDs se ordenan por sufijo numérico ascendente.
        # El de menor índice debe iniciar con menor o igual SOC (carga primero).
        from collections import defaultdict
        elhds_per_station = defaultdict(list)
        for elhd in self._macroblock_elhds():
            for station in self.time_series.mapper['Stations_per_elhd'].get(elhd, []):
                elhds_per_station[station].append(elhd)

        def _sort_key(x):
            s = self._extract_lhd_numeric_suffix(x)
            return (s is None, s if s is not None else float("inf"), str(x))

        charge_pairs = []
        for elhds in elhds_per_station.values():
            ordered = sorted(elhds, key=_sort_key)
            for idx in range(len(ordered) - 1):
                pair = (ordered[idx], ordered[idx + 1])
                if pair not in charge_pairs:
                    charge_pairs.append(pair)

        model.charge_precedence_pairs = pyo.Set(dimen=2, initialize=charge_pairs)


class OptParameters(OptRules):

    def build_parameters(self, model):
        #ParÃ¡metros temporales
        model.delta_t = pyo.Param(initialize=self.time_series.delta_t, mutable=True)
        model.t_ini = pyo.Param(initialize=self.time_series.get_time_intervals()[0], mutable=True)
        model.t_fin = pyo.Param(initialize=self.time_series.get_time_intervals()[-1], mutable=True)
        #ParÃ¡metros econÃ³micos
        model.m_j = pyo.Param(model.nodes_set, model.years, initialize={(j, y): self.time_series.get_extraction_goal(j, y) for j in model.nodes_set for y in model.years}, mutable=True)
        model.costo_marginal = pyo.Param(model.elhd_set, model.years, model.days, model.time_intervals_set, initialize={(b, y, d, t): self.time_series.get_marginal_cost_scaled(self.mine_system.elhd.get_energy_cost(b), d, t) for b in model.elhd_set for y in model.years for d in model.days for t in model.time_intervals_set}, mutable=True)
        #ParÃ¡metros LHD
        # ParÃ¡metros de viaje por nodo
        model.d_i    = pyo.Param(model.lhd_set, model.nodes_set, initialize={(i,j): self.time_series.get_n_intervals_trip(j,i)       for i in model.lhd_set for j in model.nodes_set}, mutable=False)
        model.pe_i   = pyo.Param(model.lhd_set, model.nodes_set, initialize={(i,j): self.time_series.get_energy_consumption(j,i)     for i in model.lhd_set for j in model.nodes_set}, mutable=False)
        # ParÃ¡metros de baterÃ­a
        model.pmax_b = pyo.Param(model.elhd_set,               initialize={b: self.mine_system.elhd.get_pmax_charge(b)        for b in model.elhd_set}, mutable=False)
        
        model.bmin_b = pyo.Param(
        model.elhd_set,
        initialize={b: float(self.mine_system.elhd.get_soc_min(b)) for b in model.elhd_set},
        mutable=False    )

        model.bmax_b = pyo.Param(
        model.elhd_set,
        initialize={b: float(self.mine_system.elhd.get_e_max(b)) for b in model.elhd_set},
        mutable=False)

        # Eficiencia de carga/descarga de la baterÃ­a on-board (hoja LHD)
        model.eta_charge_i = pyo.Param(
        model.elhd_set,
        initialize={i: float(self.mine_system.elhd.get_charge_efficiency(i)) for i in model.elhd_set},
        mutable=False)

        model.eta_discharge_i = pyo.Param(
        model.elhd_set,
        initialize={i: float(self.mine_system.elhd.get_discharge_efficiency(i)) for i in model.elhd_set},
        mutable=False)
        # Capacidad de pala
        model.g_i    = pyo.Param(model.lhd_set,                   initialize={i: self.mine_system.elhd.get_load_capacity(i)       for i in model.lhd_set}, mutable=False)
        model.filling_factor = pyo.Param(model.lhd_set,        initialize={i: self.mine_system.elhd.get_filling_factor(i)      for i in model.lhd_set}, mutable=False)
         
        #ParÃ¡metros problema de inversiÃ³n
        model.p_charger = pyo.Param(initialize=self.mine_system.chargers.get_charger_power(), mutable=False)
        model.p_peak = pyo.Param(initialize=self.mine_system.chargers.get_p_peak_dist(), mutable=False)
        model.charger_cost = pyo.Param(initialize=self.mine_system.chargers.get_charger_cost(), mutable=False)
        model.scaling_factor_op_cost = pyo.Param(initialize=self.time_series.scaling_factor_op_cost, mutable=True)
        #Parametros estaciones de carga
        model.station_cost_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_station_cost(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.c_inv_ssee_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_inv_ssee(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.c_bays_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_bays(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.c_charger_space_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_c_charger_space(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.max_bays_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_max_bays(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.max_chargers_per_bay_k = pyo.Param(model.stations_set, initialize={k: self.mine_system.stations.get_max_chargers_per_bay(k) for k in model.stations_set}, mutable=False, within=pyo.Reals)
        model.max_chargers_k = pyo.Param(model.stations_set, initialize={k: value(model.max_bays_k[k]) * value(model.max_chargers_per_bay_k[k]) for k in model.stations_set}, mutable=False, within=pyo.Reals)

        # Costo de energia de la red por (y,d,t): usa el primer ELHD como referencia del contrato
        ref_elhd = list(model.elhd_set)[0]
        model.costo_red = pyo.Param(
            model.years, model.days, model.time_intervals_set,
            initialize={(y, d, t): self.time_series.get_marginal_cost_scaled(
                            self.mine_system.elhd.get_energy_cost(ref_elhd), d, t)
                        for y in model.years for d in model.days for t in model.time_intervals_set},
            mutable=True)

        # Parametros de generacion renovable (solo si existen generadores)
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

        # Parametros de almacenamiento BESS (solo si existen unidades de almacenamiento)
        if len(list(model.storage_set)) > 0:
            storage_names = list(model.storage_set)
            if len(storage_names) > 1:
                # El modelo de inversion multi-anio de BESS (H, sin indice h)
                # asume un unico cluster de almacenamiento candidato, ver
                # docs/restricciones_modelo.tex sec. Infraestructura de
                # generacion y almacenamiento.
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
            # (H no tiene cota superior natural al ser entera, a diferencia de
            # X que es binaria): ver eq. max_storage_units.
            model.h_max = pyo.Param(initialize=stor.get_h_max(storage_names[0]), mutable=False)
            model.vida_util_h = pyo.Param(
                model.storage_set,
                initialize={h: stor.get_vida_util(h) for h in model.storage_set},
                mutable=False)

        # Degradación de batería on-board (fleet-wide, solo si la hoja existe)
        bd = self.mine_system.battery_degradation
        if bd is not None:
            model.gamma_coef = pyo.Param(initialize=bd.get_gamma_coef(), mutable=True)
            model.c_bat_replace = pyo.Param(initialize=bd.get_c_bat_replace(), mutable=True)
            model.min_capacity_fraction = pyo.Param(initialize=bd.get_min_capacity_fraction(), mutable=True)

            # Fleet-wide: todos los ELHD deben compartir la misma capacidad nominal,
            # porque b_bar/R se modelan una vez para toda la flota, no por LHD.
            bmax_values = {round(float(self.mine_system.elhd.get_e_max(b)), 6) for b in model.elhd_set}
            if len(bmax_values) > 1:
                raise ValueError(
                    "Degradación de batería (fleet-wide) requiere que todos los ELHD "
                    f"compartan la misma capacidad nominal (e_max); valores encontrados: {bmax_values}"
                )
            model.b_max_fleet = pyo.Param(initialize=next(iter(bmax_values)), mutable=False)

        # Tasa de descuento: 0.0 (sin descuento, comportamiento actual) si no hay
        # datos de degradación cargados o si la hoja no trae la columna.
        model.discount_rate = pyo.Param(initialize=(bd.get_discount_rate() if bd is not None else 0.0), mutable=True)


def compute_n_ciclos_bounds(model, year, time_series):
    """Cotas [N_L, N_U] de N_ciclos_y PARA UN AÑO DADO, validas tanto para
    un bloque descompuesto (model.years = {year}) como para el monolitico
    completo (model.years = todo el horizonte) -- ninguno de los sets que
    usa (ZCHARGE_INDEX, Y_INDEX, days, time_intervals_set) necesita
    filtrado adicional: ZCHARGE_INDEX no esta indexado por año (solo
    (estacion, elhd)) y Y_INDEX/nodes_set se filtran explicitamente por
    `year` mas abajo. N_L es la cobertura minima fraccionaria del target
    de produccion (cota valida para CUALQUIER solucion factible); N_U es
    la cobertura entera greedy con margen de seguridad. Usada tanto por
    year_block.py (Camino A descompuesto) como por ConstraintRules
    (Camino A aplicado al monolitico completo, ver
    build_mccormick_degradation_block) -- recalcular por año, no reusar
    una cota global, o el big-M/envolvente de McCormick queda flojo (ver
    degradacion_descomposicion_mccormick.md sec. 10)."""
    y = year
    B_L = value(model.B_L)
    B_U = value(model.B_U)
    n_elhd = value(model.n_elhd_bd[year])
    N_U_SAFETY_MARGIN = 1.20

    def _greedy_min_cost_fractional(nodes_sorted, total_target):
        remaining = total_target
        energy = 0.0
        for ratio, ppa, ub_j, e_j in nodes_sorted:
            if remaining <= 0:
                break
            tomar = min(ub_j * ppa, remaining)
            energy += tomar * ratio
            remaining -= tomar
        return energy

    def _greedy_min_cost_integer(nodes_sorted, total_target):
        remaining = total_target
        energy = 0.0
        for ratio, ppa, ub_j, e_j in nodes_sorted:
            if remaining <= 0:
                break
            visits = min(ub_j, math.ceil(remaining / ppa))
            energy += visits * e_j
            remaining -= visits * ppa
        return energy

    node_lhd_pairs = {}
    for (i2, j2, y2, d2, t2) in model.Y_INDEX:
        node_lhd_pairs.setdefault((y2, d2, j2), []).append(i2)

    e_day_low = 0.0
    e_day_high = 0.0
    for d in model.days:
        nodes_info = []
        total_target_day = 0.0
        for j in model.nodes_set:
            i_list = node_lhd_pairs.get((y, d, j))
            if not i_list:
                continue
            elec_i_list = [i for i in i_list if i in model.elhd_set]
            if not elec_i_list:
                continue
            i_j = elec_i_list[0]

            prod_per_assign = (value(model.g_i[i_j]) * time_series.get_n_trips(j, i_j)
                                * value(model.filling_factor[i_j]))
            target = value(model.m_j[j, y])
            ub_j = math.ceil(target / prod_per_assign) + 1

            # Energia de traccion, la misma base de s_def (sin eta_discharge:
            # con ella N_L quedaria sobre el minimo y cortaria soluciones).
            e_j = (value(model.pe_i[i_j, j]) * value(model.d_i[i_j, j])
                   * time_series.get_n_trips(j, i_j))

            nodes_info.append((e_j / prod_per_assign, prod_per_assign, ub_j, e_j))
            total_target_day += target

        nodes_sorted = sorted(nodes_info, key=lambda info: info[0])
        e_day_low += _greedy_min_cost_fractional(nodes_sorted, total_target_day)
        e_day_high += _greedy_min_cost_integer(nodes_sorted, total_target_day)

    e_year_low = e_day_low * value(model.scaling_factor_op_cost)
    e_year_high = e_day_high * value(model.scaling_factor_op_cost) * N_U_SAFETY_MARGIN

    n_slots_per_year = len(model.ZCHARGE_INDEX) * len(model.days) * len(model.time_intervals_set)
    max_energy_per_year = (n_slots_per_year * value(model.p_charger) * value(model.delta_t)
                            * value(model.scaling_factor_op_cost))

    N_L = max(math.floor(e_year_low / (n_elhd * B_U)), 0)
    N_U_prod = math.ceil(e_year_high / (n_elhd * B_L))
    N_U_charger = math.ceil(max_energy_per_year / (n_elhd * B_L))
    N_U = max(min(N_U_charger, N_U_prod), N_L)

    return N_L, N_U


class BoundRules(OptRules):

    def Z(self, model, i, y, d, t):
        return 0, 1

    def Z_charge(self, model, k, i, y, d, t):
        return 0, 1

    def P_pot(self, model, y):
        return (0, None)

    def B(self, model, b, y, d, t):
        return (0, model.bmax_b[b])
    
    def build_all_variables(self, model):
          # Ãndice esparso para carga: solo (station, elhd) vÃ¡lidas segÃºn StationAssignment
        def _init_ZCHARGE_INDEX(m):
            for elhd in m.elhd_set:
                station_list = self.time_series.mapper['Stations_per_elhd'].get(elhd, [])
                for k in station_list:
                    yield (k, elhd)
        model.ZCHARGE_INDEX = pyo.Set(dimen=2, initialize=_init_ZCHARGE_INDEX)   
        def _ZCHARGE_DAYS_TIME(m):
            for (k, i) in m.ZCHARGE_INDEX:
                for y in m.years:
                    for d in m.days:
                        for t in m.time_intervals_set:
                            yield (k, i, y, d, t)
        model.ZCHARGE_DAYS_TIME_INDEX = pyo.Set(dimen=5, initialize=_ZCHARGE_DAYS_TIME)

        def _init_Y_INDEX(m):
            for y in m.years:
                for d in m.days:
                    for t in m.time_intervals_set:
                        for i in m.lhd_set:
                            node_list = self.time_series.mapper['Nodes_assigned_at_interval'][(y, d, t, i)]
                            for j in node_list:
                                yield (i, j, y, d, t)
        model.Y_INDEX = pyo.Set(dimen=5, initialize=_init_Y_INDEX)

        model.Y         = pyo.Var(model.Y_INDEX, domain=pyo.Binary)
        model.Z         = pyo.Var(model.lhd_set, model.years, model.days, model.time_intervals_set,
                                  bounds=self.Z, domain=pyo.Binary)
        model.Z_charge  = pyo.Var(model.ZCHARGE_INDEX, model.years, model.days, model.time_intervals_set,
                                  bounds=self.Z_charge, domain=pyo.Binary)
        model.P         = pyo.Var(model.ZCHARGE_INDEX, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeReals)
        model.P_pot     = pyo.Var(model.years, domain=pyo.NonNegativeReals)
        model.B         = pyo.Var(model.elhd_set, model.years, model.days, model.time_intervals_set_zero, domain=pyo.NonNegativeReals)
        # Inversion multi-anio: X/N_chargers pasan a ser el STOCK acumulado por
        # año (usado en el resto de las restricciones operativas), y Delta_X/
        # Delta_N_chargers son la decision de inversion propiamente tal del año
        # y (la que entra al costo). Ver restricciones de enlace link_station_stock
        # / link_charger_stock mas abajo, que acumulan Delta_* año a año desde
        # un stock inicial cero (escenario greenfield).
        if self.exogenous_stations is None:
            model.X          = pyo.Var(model.stations_set, model.years, domain=pyo.Binary)
            model.Delta_X    = pyo.Var(model.stations_set, model.years, domain=pyo.Binary)
        else:
            # Modo descompuesto: X es exogeno (parametro fijo), sin ΔX ni
            # link_station_stock asociado — ver documento sec. 2.1 "Fuera del
            # estado". exogenous_stations: dict {(k, y): 0/1}.
            model.X = pyo.Param(
                model.stations_set, model.years,
                initialize=lambda m, k, y: self.exogenous_stations[(k, y)],
                within=pyo.Binary, mutable=False,
            )
        model.N_chargers        = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        model.Delta_N_chargers  = pyo.Var(model.stations_set, model.years, domain=pyo.NonNegativeIntegers)
        # Potencia de subestacion (kW): decidida UNA sola vez para todo el
        # horizonte (sin indice de año, sin Delta) -- mismo patron que G_g/H.
        # Sin cota fisica (igual que antes): el costo es lo unico que limita
        # cuanto se construye.
        model.P_max_k        = pyo.Var(model.stations_set, domain=pyo.NonNegativeReals)
        # Conteo de modulos de subestacion: P_max_k = P_SSEE_STEP * n_ssee_k
        # (ver ssee_discreta). P_max_k queda como variable DERIVADA, asi que la
        # restriccion de capacidad y el costo de inversion la siguen usando sin
        # cambios.
        model.n_ssee_k       = pyo.Var(model.stations_set, domain=pyo.NonNegativeIntegers)
        model.StartCharge = pyo.Var(model.stations_set, model.elhd_set, model.years, model.days, model.time_intervals_set, domain=pyo.Binary)
        model.EndCharge   = pyo.Var(model.stations_set, model.elhd_set, model.years, model.days, model.time_intervals_set, domain=pyo.Binary)

        model.StartAssign = pyo.Var(model.elhd_set, model.years, model.days, model.time_intervals_set, domain=pyo.Binary)
        model.EndAssign   = pyo.Var(model.elhd_set, model.years, model.days, model.time_intervals_set, domain=pyo.Binary)

        if len(list(model.gen_set)) > 0:
            # G_g = capacidad instalada (fraccion de p_max_g), decidida UNA
            # sola vez para todo el horizonte (sin indice de año, sin Delta) —
            # mismo patron que la rama de horizonte unico battery_swapping.
            model.G_g    = pyo.Var(model.gen_set, domain=pyo.NonNegativeReals)
            model.P_gen  = pyo.Var(model.gen_set, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeReals)
            model.Curt_g = pyo.Var(model.gen_set, model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeReals)

        model.P_red = pyo.Var(model.years, model.days, model.time_intervals_set, domain=pyo.NonNegativeReals)

        if len(list(model.storage_set)) > 0:
            # Un unico cluster de almacenamiento (ver guardia de cardinalidad en
            # build_parameters): H = unidades instaladas del cluster, decidida
            # UNA sola vez para todo el horizonte (sin indice de año, sin
            # Delta) -- mismo patron que G_g. Sin indice h a diferencia de la
            # formulacion de horizonte unico (H_h binaria) — el indice h se
            # mantiene solo en las restricciones operativas (P_bat, A_h) por
            # si en el futuro se admite mas de un cluster candidato.
            model.H     = pyo.Var(domain=pyo.NonNegativeReals)
            model.P_bat = pyo.Var(model.storage_set, model.years, model.days, model.time_intervals_set, domain=pyo.Reals)
            model.A_h   = pyo.Var(model.storage_set, model.years, model.days, model.time_intervals_set_zero, domain=pyo.NonNegativeReals)

        # Degradación de batería on-board (fleet-wide, solo si hay datos cargados)
        # Modelo por ciclos con recursión año a año (sin acumulador explícito
        # tipo CumEFC/CumS): B[y] = capacidad operable al INICIO del año y,
        # D[y] = capacidad al FINAL del año y. El arrastre entre años lo da
        # D[y-1] directamente (ver b_y_link en ConstraintRules), no un
        # contador de ciclos acumulados. La ecuación de ciclos
        # (N_ciclos[y] * B[y] == S[y]/n_elhd) es bilineal (producto de dos
        # variables continuas) y se deja SIN linealizar: se resuelve como
        # restricción cuadrática no convexa directamente en Gurobi
        # (requiere opt.options['NonConvex'] = 2, ver opt_model.py), a
        # diferencia de las alternativas descartadas (expansión binaria
        # exacta / aproximación lineal por energía acumulada).
        if self.mine_system.battery_degradation is not None:
            b_max_val = value(model.b_max_fleet)
            min_frac_val = value(model.min_capacity_fraction)
            n_elhd = len(model.elhd_set)

            # Cotas de B[y]/D[y]: capacidad nominal como techo, piso mínimo
            # operable (min_capacity_fraction) como el resto del modelo ya
            # usaba para b_bar.
            B_L = min_frac_val * b_max_val
            B_U = b_max_val

            model.B_L = pyo.Param(initialize=B_L, mutable=False)
            model.B_U = pyo.Param(initialize=B_U, mutable=False)
            # n_elhd_bd por año: si existe la hoja 'FleetByYear' (flota
            # activa variable, ej. ramp-up), se usa esa; si no, se
            # mantiene el fleet nominal completo para todos los años
            # (comportamiento previo a esta hoja). Year-indexado porque un
            # fleet activo mas chico implica MAS ciclos equivalentes por
            # unidad para la misma energia S[y] -- ver n_ciclos_link.
            if self.mine_system.fleet_by_year is not None:
                n_elhd_by_year = {y: self.mine_system.fleet_by_year.get_n_active(y) for y in model.years}
            else:
                n_elhd_by_year = {y: n_elhd for y in model.years}
            model.n_elhd_bd = pyo.Param(model.years, initialize=n_elhd_by_year, mutable=False)
            # Fracción de capacidad nominal que se recupera al reemplazar la
            # batería (0.3 = 30%, constante del modelo, no un dato cargado).
            model.replace_capacity_fraction = pyo.Param(initialize=0.3, mutable=True)

            # Energía máxima cargable en un año por toda la flota (todas las
            # combinaciones estación-LHD-día-intervalo a potencia nominal del
            # cargador), ya escalada a año completo. Se usa solo para acotar
            # N_ciclos[y] por arriba (cota holgada, necesaria para que Gurobi
            # pueda construir la relajación McCormick del término bilineal
            # N_ciclos[y]*B[y] en n_ciclos_link) -- no requiere el cálculo
            # greedy ajustado que usaban las alternativas linealizadas,
            # porque aquí no se traduce en ningún bit/expansión binaria.
            # Year-indexada por la misma razón que n_elhd_bd: con fleet
            # activo variable, un año con menos LHD admite MAS ciclos por
            # unidad dentro de la misma energia maxima cargable -- una cota
            # global unica (con el fleet nominal completo) quedaria
            # demasiado ajustada para los años de fleet chico (mismo tipo
            # de bug que N_U_SAFETY_MARGIN, ver compute_n_ciclos_bounds).
            n_slots_per_year = len(model.ZCHARGE_INDEX) * len(model.days) * len(model.time_intervals_set)
            max_energy_per_year = (n_slots_per_year * value(model.p_charger) * value(model.delta_t)
                                    * value(model.scaling_factor_op_cost))
            n_ciclos_max_by_year = {y: max_energy_per_year / (n_elhd_by_year[y] * B_L) for y in model.years}

            model.R        = pyo.Var(model.years, domain=pyo.Binary)
            model.b_bar    = pyo.Var(model.years, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
            model.D        = pyo.Var(model.years, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
            model.S        = pyo.Var(model.years, domain=pyo.NonNegativeReals)
            model.N_ciclos = pyo.Var(model.years, domain=pyo.NonNegativeReals,
                                      bounds=lambda m, y: (0, n_ciclos_max_by_year[y]))

            if self.mccormick_degradation and not self.is_decomposed_block:
                # Camino A aplicado al monolitico completo: recalcular
                # [N_L, N_U] por año (greedy, compute_n_ciclos_bounds) en
                # vez de dejar la cota global n_ciclos_max de arriba --
                # necesario para que la envolvente de McCormick de
                # ConstraintRules.build_mccormick_degradation_block quede
                # ajustada (documento sec. 10: "recalcular con el B_y del
                # año, o el big-M queda flojo"). El descompuesto ya hace
                # esto por su cuenta (year_block.py), de ahi el guard
                # not is_decomposed_block.
                for y in model.years:
                    N_L, N_U = compute_n_ciclos_bounds(model, y, self.time_series)
                    model.N_ciclos[y].setlb(N_L)
                    model.N_ciclos[y].setub(N_U)

            # B[y1] = b_max fijo (ec. 5: la batería parte nueva) y R[y1] = 0
            # fijo (reemplazar en y1 no tiene efecto sobre la capacidad y solo
            # agregaría costo evitable). Se fijan las variables directamente
            # en vez de registrar una restricción de un solo índice. Usa el
            # primer año del horizonte GLOBAL (self._first_year()), no
            # min(model.years), por consistencia con el resto del archivo
            # (ver link_station_stock) de cara a una futura descomposición.
            first_year = self._first_year()
            if first_year in model.years:
                model.b_bar[first_year].fix(b_max_val)
                model.R[first_year].fix(0)

            years_sorted = sorted(model.years)
            later_years = [y for y in years_sorted if y != first_year]
            if later_years:
                # b_y_link (ec. 2) aplica para todo año salvo el primero,
                # usando D[y-1] -- ver ConstraintRules.b_y_link.
                model.later_years_set = pyo.Set(initialize=later_years, within=model.years)

            if self.usa_cohortes():
                # Cohortes (ver cohortes_activas): (c, y) cohorte c viva el año y;
                # cS/cE capacidad de inicio/fin de año; Rc_L = 1 si se reemplaza
                # al inicio de y (y posterior a la entrada); om_L = Rc_L * cE[y-1].
                # En un bloque anual, solo las cohortes vivas en su año; la
                # capacidad de fin del año anterior entra por la copia cEh_L
                # (indices globales coh_glob_L) que liga YearBlockBuilder, y la
                # expresion coh_xL da el estado de fin de año (0 si la cohorte
                # no existe ese año) para los enlaces de la descomposicion.
                dc = self.datos_cohortes(model)
                en = set(model.years)
                pares = sorted(par for par in dc["L"] if par[1] in en)
                rep = [(c, y) for (c, y) in pares if y > c]
                model.coh_L = pyo.Set(dimen=2, initialize=pares, ordered=True)
                model.coh_L_rep = pyo.Set(dimen=2, initialize=rep, ordered=True)
                model.coh_glob_L = pyo.Set(initialize=sorted(dc["entradas"]), ordered=True)
                model.cS_L = pyo.Var(model.coh_L, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
                model.cE_L = pyo.Var(model.coh_L, domain=pyo.NonNegativeReals, bounds=(B_L, B_U))
                model.Rc_L = pyo.Var(model.coh_L_rep, domain=pyo.Binary)
                model.om_L = pyo.Var(model.coh_L_rep, domain=pyo.NonNegativeReals, bounds=(0, B_U))
                for (c, y) in pares:
                    if y == c:
                        model.cS_L[c, y].fix(B_U)
                if self.is_decomposed_block and dc["years"][0] not in en:
                    model.cEh_L = pyo.Var(model.coh_glob_L, domain=pyo.NonNegativeReals, bounds=(0, B_U))
                model.coh_xL = pyo.Expression(
                    model.coh_glob_L, model.years,
                    rule=lambda m, c, y: m.cE_L[c, y] if (c, y) in m.coh_L else 0.0)

        model.M = pyo.Var(model.Y_INDEX, domain=pyo.NonNegativeReals)

        #AsignaciÃ³n estaciÃ³n por macrobloque
        #model.U = pyo.Var(model.stations_set, model.elhd_set, domain=pyo.Binary)

        #Límite inferior producción por punto
        #model.L = pyo.Var(domain=pyo.NonNegativeReals)

from src.optimization.functions import OptRules
import pyomo.environ as pyo

class ConstraintRules(OptRules):

    # (C1) Estado único de cada LHD
    def state_unique_elhd(self, model, i, y, d, t):
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        z_charge_sum = sum(model.Z_charge[k,i,y,d,t] for (k, i2) in model.ZCHARGE_INDEX if i2 == i)
        return model.Z[i,y,d,t] + z_charge_sum + sum(model.Y[i,j,y,d,t] for j in nodes) == 1

    # (C5) Estado entre turnos
    def between_shifts_elhd(self, model, i, y, d, t):
        z_charge_sum = sum(model.Z_charge[k,i,y,d,t] for (k, i2) in model.ZCHARGE_INDEX if i2 == i)
        return model.Z[i,y,d,t] + z_charge_sum == 1

    def battery_soc(self, model, i, y, d, t):
        t0 = self.time_series.get_time_intervals()[0]
        charge = sum(model.P[k,i,y,d,t] * model.delta_t for (k, i2) in model.ZCHARGE_INDEX if i2 == i)
        discharge = sum(
            model.Y[i,j,y,d,t] * model.pe_i[i,j] * model.d_i[i,j] * self.time_series.get_n_trips(j, i)
            for j in self.time_series.mapper['Nodes_assigned_at_interval'][(y, d, t, i)]
        )
        # Energia efectivamente almacenada/retirada de la baterÃ­a, afectada por
        # las eficiencias de carga y descarga de la hoja LHD (charge_efficiency,
        # discharge_efficiency): la carga entra atenuada por eta_charge y el
        # consumo de tracciÃ³n se retira de la baterÃ­a amplificado por 1/eta_discharge.
        charge_eff = charge * model.eta_charge_i[i]
        discharge_eff = discharge / model.eta_discharge_i[i]

        if t == t0:
            return model.B[i,y,d,t] == model.B[i,y,d,0] + charge_eff - discharge_eff
        else:
            return model.B[i,y,d,t] == model.B[i,y,d,t-1] + charge_eff - discharge_eff

    def battery_lower(self, model, i, y, d, t):
        cap = model.b_bar[y] if self.mine_system.battery_degradation is not None else model.bmax_b[i]
        return model.B[i,y,d,t] >= model.bmin_b[i] * cap

    def battery_upper(self, model, i, y, d, t):
        cap = model.b_bar[y] if self.mine_system.battery_degradation is not None else model.bmax_b[i]
        return model.B[i,y,d,t] <= cap

    def battery_boundary(self, model, i, y, d):
        tf = self.time_series.get_time_intervals()[-1]
        return model.B[i,y,d,0] == model.B[i,y,d,tf]

    def battery_soc_break_symmetry(self, model, i_low, i_high, y, d):
        return model.B[i_high,y,d,0] <= model.B[i_low,y,d,0]

    def daily_production(self, model, y, d):
        # Con descomposicion por macrobloque, la meta del dia NO es la suma de
        # los m_j de los nodos propios: eso obligaria a cada macrobloque a
        # cubrir su parte por si solo y eliminaria la compensacion entre
        # macrobloques que el modelo completo si permite. Se usa la meta
        # repartida por macroblocks.split_daily_targets (water-filling sobre
        # el rango alcanzable de cada macrobloque), cuya suma sobre
        # macrobloques es la meta global del dia.
        if self.macroblock is not None and "daily_target" in self.macroblock:
            total_target = self.macroblock["daily_target"][y]
        else:
            total_target = sum(model.m_j[j, y] for j in model.nodes_set)
        term_de = sum(
            model.Y[i2,j2,y2,d2,t2] * model.g_i[i2] * self.time_series.get_n_trips(j2, i2) * model.filling_factor[i2]
            for (i2, j2, y2, d2, t2) in model.Y
            if y2 == y and d2 == d
        )
        expr = term_de >= total_target
        if expr is True or expr is False:
            # Con la meta repartida (un numero, no una expresion de Params) la
            # comparacion puede degenerar en un bool de Python cuando el
            # macrobloque no tiene ninguna asignacion posible ese dia: Pyomo
            # rechaza un bool como restriccion, hay que devolver el centinela.
            return pyo.Constraint.Feasible if expr else pyo.Constraint.Infeasible
        return expr

    def production(self, model, y, d, j):
        import math
        from pyomo.environ import value as pyo_value
        y_pairs = [(i2, t2) for (i2, j2, y2, d2, t2) in model.Y if j2 == j and y2 == y and d2 == d]
        if not y_pairs:
            return pyo.Constraint.Skip
        i_rep = y_pairs[0][0]
        prod_per_assign = (pyo_value(model.g_i[i_rep])
                           * self.time_series.get_n_trips(j, i_rep)
                           * pyo_value(model.filling_factor[i_rep]))
        target = pyo_value(model.m_j[j, y])
        lb = math.floor(target / prod_per_assign) - 1
        ub = math.ceil(target / prod_per_assign) + 2
        visits = sum(model.Y[i2, j, y, d, t2] for i2, t2 in y_pairs)
        return pyo.inequality(lb, visits, ub)

    def interval_extraction_M(self, model, i, j, y, d, t):
        return model.M[i,j,y,d,t] == (
            model.Y[i,j,y,d,t] * model.g_i[i] * self.time_series.get_n_trips(j, i) * model.filling_factor[i]
        )

    def max_n_chargers(self, model, k, y):
        return model.N_chargers[k,y] <= model.max_bays_k[k] * model.X[k,y]

    def station_existence_constraint(self, model, k, i, y, d, t):
        return model.Z_charge[k,i,y,d,t] <= model.X[k,y]

    def charger_limit(self, model, k, y, d, t):
        return sum(model.Z_charge[k,i,y,d,t] for (k2, i) in model.ZCHARGE_INDEX if k2 == k) <= model.N_chargers[k,y]

    # ------------------------------------------------------------------ #
    # Inversion multi-anio: restricciones de enlace (linking constraints)
    # entre el stock acumulado y el incremento anual, para estaciones,
    # cargadores, generacion y almacenamiento. Ver
    # docs/restricciones_modelo.tex sec. "Inversion multi-año e
    # infraestructura acumulada". Escenario greenfield: stock inicial (antes
    # de y1) es cero para las cuatro tecnologias, por lo que el caso y==y1
    # colapsa a stock[y1] == delta[y1].
    # ------------------------------------------------------------------ #
    def link_station_stock(self, model, k, y):
        if y == self._first_year():
            return model.X[k,y] == model.Delta_X[k,y]
        return model.X[k,y] == model.X[k, self._prev_year(y)] + model.Delta_X[k,y]

    def apertura_solo_primer_anio(self, model, k, y):
        """Las naves se abren TODAS al inicio del horizonte, o no se abren: no
        se permite diferir la apertura a un anio posterior.

        Es una decision de modelado, no una simplificacion tecnica, y existe
        para que el monolitico y la descomposicion resuelvan EL MISMO problema.
        En modo descompuesto X es exogena (ver documento sec. 2.1) y el
        calendario por defecto --infer_exogenous_stations-- abre toda nave con
        equipo asignado desde el anio 1. Si el monolitico pudiera diferir una
        apertura, estaria resolviendo una version menos restringida y cualquier
        comparacion entre ambos mediria en parte esa diferencia de problema en
        vez de la calidad del algoritmo.

        Deja intacto el QUE naves abrir (eso lo sigue decidiendo el modelo);
        elimina solo el CUANDO. OJO: una nave con equipo asignado NO esta
        obligada a abrir -- sus equipos simplemente no cargan y la meta la
        cubren los demas. Medido en 640kW_2dias a 2 anios
        (tests/test_apertura_primer_anio_ob.py): con X libre el monolitico deja
        station_2 cerrada los dos anios (2.393.464) contra 2.597.067 con las
        tres abiertas desde el anio 1, que es el calendario que infiere la
        descomposicion. Es decir, en horizontes cortos el monolitico y la
        descomposicion siguen resolviendo problemas distintos en el QUE; a 6
        anios coinciden porque desde el anio 3 las tres naves necesitan
        capacidad (presolve de capacidad). Sin esta restriccion, ademas, el
        monolitico abre station_2 recien en el anio 2 (2.390.855; diferencia
        dentro del MIPGap del 1%).
        """
        if y == self._first_year():
            return pyo.Constraint.Skip
        return model.Delta_X[k, y] == 0

    def link_charger_stock(self, model, k, y):
        if y == self._first_year():
            return model.N_chargers[k,y] == model.Delta_N_chargers[k,y]
        return model.N_chargers[k,y] == model.N_chargers[k, self._prev_year(y)] + model.Delta_N_chargers[k,y]

    def max_storage_units(self, model):
        return model.H <= model.h_max

    def charge_state(self, model, k, i, y, d, t):
        t0 = self.time_series.get_time_intervals()[0]
        if t > t0:
            return model.Z_charge[k,i,y,d,t] - model.Z_charge[k,i,y,d,t-1] == model.StartCharge[k,i,y,d,t] - model.EndCharge[k,i,y,d,t]
        else:
            return model.Z_charge[k,i,y,d,t] == model.StartCharge[k,i,y,d,t] - model.EndCharge[k,i,y,d,t]

    def min_charge_duration(self, model, k, i, y, d, t):
        t_fin = self.time_series.get_time_intervals()[-1]
        if t == t_fin:
            return model.Z_charge[k,i,y,d,t] == 0
        return model.Z_charge[k,i,y,d,t] + model.Z_charge[k,i,y,d,t+1] >= 2 * model.StartCharge[k,i,y,d,t]

    # AnÃ¡logo a charge_state, pero para el estado agregado "asignado a extracciÃ³n"
    # (Assign = suma de Y sobre todos los nodos j asignables al LHD i en (y,d,t)).
    def assign_state(self, model, i, y, d, t):
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        assign_sum = sum(model.Y[i,j,y,d,t] for j in nodes)
        t0 = self.time_series.get_time_intervals()[0]
        if t > t0:
            nodes_prev = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t-1, i), [])
            assign_sum_prev = sum(model.Y[i,j,y,d,t-1] for j in nodes_prev)
            return assign_sum - assign_sum_prev == model.StartAssign[i,y,d,t] - model.EndAssign[i,y,d,t]
        else:
            return assign_sum == model.StartAssign[i,y,d,t] - model.EndAssign[i,y,d,t]

    # AnÃ¡logo a min_charge_duration: si el LHD i arranca una asignaciÃ³n a
    # extracciÃ³n (a cualquier nodo j) en t, debe mantenerse asignado (a algÃºn
    # nodo, no necesariamente el mismo) en t+1.
    def min_assign_duration(self, model, i, y, d, t):
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        t_fin = self.time_series.get_time_intervals()[-1]
        assign_sum_t = sum(model.Y[i,j,y,d,t] for j in nodes)
        if t == t_fin:
            return assign_sum_t == 0
        nodes_next = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t+1, i), [])
        assign_sum_next = sum(model.Y[i,j,y,d,t+1] for j in nodes_next)
        return assign_sum_t + assign_sum_next >= 2 * model.StartAssign[i,y,d,t]

    def max_power(self, model, k, i, y, d, t):
        return model.P[k,i,y,d,t] <= model.Z_charge[k,i,y,d,t] * model.p_charger

    def min_power(self, model, k, i, y, d, t):
        """Carga forzada cerca de la tasa nominal: conectado => P >= f * p_charger,
        con f = pot_min_carga() (0,9 por defecto, en TODOS los intervalos de carga).
        Sin esto, OB 2C con 1 modulo de subestacion cargaba a ~0,9C con la
        degradacion de 2C; BS carga siempre al nominal (bloque fijo)."""
        return model.P[k,i,y,d,t] >= pot_min_carga() * model.p_charger * model.Z_charge[k,i,y,d,t]

    def ssee_discreta(self, model, k):
        """La potencia de subestacion se compra en modulos de P_SSEE_STEP kW."""
        return model.P_max_k[k] == P_SSEE_STEP * model.n_ssee_k[k]

    def max_installed_capacity(self, model, k, y, d, t):
        station_elhds = [i for (k2, i) in model.ZCHARGE_INDEX if k2 == k]
        if not station_elhds:
            return pyo.Constraint.Skip
        return sum(model.P[k,i,y,d,t] for i in station_elhds) <= model.P_max_k[k]

    def power_cost_peak_limit(self, model, y, d, t):
        if not (91 <= d <= 244):
            return pyo.Constraint.Skip
        if t not in model.time_intervals_peak_set:
            return pyo.Constraint.Skip
        return model.P_red[y,d,t] <= model.P_pot[y]

    def power_balance(self, model, y, d, t):
        demand = sum(model.P[k,i,y,d,t] for (k, i) in model.ZCHARGE_INDEX)
        gen  = (sum(model.P_gen[g,y,d,t] for g in model.gen_set)  if len(list(model.gen_set))   > 0 else 0)
        bess = (sum(model.P_bat[h,y,d,t] for h in model.storage_set) if len(list(model.storage_set)) > 0 else 0)
        return model.P_red[y,d,t] + gen + bess == demand

    def grid_limit(self, model, y, d, t):
        # Cuota de la potencia de red: como las cuotas suman 1, la suma de los
        # P_red de todos los macrobloques respeta el p_peak global original.
        return model.P_red[y,d,t] <= self._macroblock_share() * model.p_peak

    def gen_limit(self, model, g, y, d, t):
        # G_g es una decision unica de toda la mina: lo que se reparte entre
        # macrobloques es su APORTE de potencia en cada intervalo, con la
        # misma cuota (lo no usado por el macrobloque se curtailea aqui).
        return (model.P_gen[g,y,d,t] + model.Curt_g[g,y,d,t]
                == self._macroblock_share() * model.G_g[g] * model.p_max_g[g]
                * model.alpha_g[g,y,d,t])

    def gen_max_units(self, model, g):
        return model.G_g[g] <= model.g_max_g[g]

    def initial_condition_station(self, model):
        # No registrada en build_all_constraints (dead code, ya lo era antes
        # de la inversion multi-año). Si se reactiva, X ahora es X[k,y] —
        # actualizar la indexacion antes de usarla.
        return sum(model.X[k] for k in model.stations_set) == 1

    def _opera_en_colacion(self, y):
        """Años en que la colacion DCH no detiene la operacion (columna
        opcional opera_en_colacion de FleetByYear). Pensado para un año cuya
        meta no cabe con la colacion DCH; hoy ningun caso la activa (DCH la
        deja en 0: 1C y 2C son factibles sin operar en colacion)."""
        fleet = self.mine_system.fleet_by_year
        return fleet is not None and fleet.opera_en_colacion(y)

    def meal_g1_no_travel_group1(self, model, i, y, d, t):
        if t not in model.time_intervals_meal_g1_set or self._opera_en_colacion(y):
            return pyo.Constraint.Skip
        if i not in model.meal_group1_set:
            return pyo.Constraint.Skip
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        return sum(model.Y[i,j,y,d,t] for j in nodes) == 0

    def meal_g2_no_travel_group2(self, model, i, y, d, t):
        if t not in model.time_intervals_meal_g2_set or self._opera_en_colacion(y):
            return pyo.Constraint.Skip
        if i not in model.meal_group2_set:
            return pyo.Constraint.Skip
        nodes = self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        if not nodes:
            return pyo.Constraint.Skip
        return sum(model.Y[i,j,y,d,t] for j in nodes) == 0

    def bess_power_upper(self, model, h, y, d, t):
        # Misma cuota que la generacion: el BESS es unico para la mina y cada
        # macrobloque opera una fraccion de su potencia y de su energia. Como
        # las restricciones son lineales y homogeneas en H, la suma de las
        # trayectorias por macrobloque es factible para el BESS completo.
        return model.P_bat[h,y,d,t] <= self._macroblock_share() * model.p_max_h[h] * model.H

    def bess_power_lower(self, model, h, y, d, t):
        return model.P_bat[h,y,d,t] >= -self._macroblock_share() * model.p_max_h[h] * model.H

    def bess_soc_balance(self, model, h, y, d, t):
        t0 = self.time_series.get_time_intervals()[0]
        prev = model.A_h[h,y,d,0] if t == t0 else model.A_h[h,y,d,t-1]
        return model.A_h[h,y,d,t] == prev - (model.P_bat[h,y,d,t] / model.eta_h[h]) * model.delta_t

    def bess_soc_init(self, model, h, y, d):
        return model.A_h[h,y,d,0] == 0

    def bess_soc_upper(self, model, h, y, d, t):
        return model.A_h[h,y,d,t] <= self._macroblock_share() * model.a_max_h[h] * model.H

    def bess_soc_lower(self, model, h, y, d, t):
        return model.A_h[h,y,d,t] >= self._macroblock_share() * model.a_min_h[h] * model.H

    def bess_soc_cyclic(self, model, h, y, d):
        t_ini = self.time_series.get_time_intervals()[0]
        t_fin = self.time_series.get_time_intervals()[-1]
        return model.A_h[h,y,d,t_ini] == model.A_h[h,y,d,t_fin]

    def maint_stop_all(self, model, i, y, d, t):
        if t not in model.time_intervals_maintenance_set:
            return pyo.Constraint.Skip
        return model.Z[i,y,d,t] == 1

    def maint_no_charge(self, model, k, i, y, d, t):
        if t not in model.time_intervals_maintenance_set:
            return pyo.Constraint.Skip
        return model.Z_charge[k,i,y,d,t] == 0

    def maint_stop_or_charge(self, model, i, y, d, t):
        """dch con --free_maintenance: en mantencion el LHD no opera, pero puede
        cargar (detenido o cargando), en vez de maint_stop_all + maint_no_charge."""
        if t not in model.time_intervals_maintenance_set:
            return pyo.Constraint.Skip
        return model.Z[i,y,d,t] + sum(model.Z_charge[k,i,y,d,t] for (k, i2) in model.ZCHARGE_INDEX if i2 == i) == 1

    def charge_only_meal_or_shift_change(self, model, k, i, y, d, t):
        if t in model.time_intervals_meal_set or t in model.time_intervals_between_shifts_set:
            return pyo.Constraint.Skip
        if self.free_maintenance and t in model.time_intervals_maintenance_set:
            return pyo.Constraint.Skip
        return model.Z_charge[k,i,y,d,t] == 0

    def det_stop_all(self, model, i, y, d, t):
        if t not in model.time_intervals_det_set:
            return pyo.Constraint.Skip
        return model.Z[i,y,d,t] + sum(model.Z_charge[k,i,y,d,t] for (k, i2) in model.ZCHARGE_INDEX if i2 == i) == 1

    def charge_only_meal_or_between_shifts_det(self, model, k, i, y, d, t):
        """Version DET de charge_only_meal_or_shift_change.

        Se permite cargar (Z_charge = 1) durante colacion DET
        (time_intervals_meal_det_set), road_clearing DET
        (time_intervals_road_clearing_det_set) o entre turnos DET
        (time_intervals_between_shifts_det_set). Durante maintenance el LHD
        debe permanecer detenido sin cargar, por lo que esa ventana no se
        incluye aqui. Fuera de esas ventanas la carga queda prohibida.

        Registrada en build_all_constraints junto con det_stop_all: el
        esquema activo en esta rama es DET, no DCH (el bloque DCH quedo
        comentado ahi). Se registra solo cuando free_charging=False; con
        --free_charging la reemplaza no_charge_maintenance_det.
        """
        if (
            t in model.time_intervals_meal_det_set
            or t in model.time_intervals_road_clearing_det_set
            or t in model.time_intervals_between_shifts_det_set
            or (self.free_maintenance and t in model.time_intervals_maintenance_det_set)
        ):
            return pyo.Constraint.Skip
        return model.Z_charge[k,i,y,d,t] == 0

    def no_charge_maintenance_det(self, model, k, i, y, d, t):
        """Carga liberada (--free_charging): version permisiva de
        charge_only_meal_or_between_shifts_det.

        Aquella permite cargar SOLO en meal/road_clearing/between_shifts DET
        y prohibe el resto del dia; esta invierte el criterio y prohibe
        cargar UNICAMENTE durante maintenance DET, donde el LHD esta en
        servicio. En esa ventana det_stop_all (Z + sum Z_charge == 1) queda
        entonces con Z_charge = 0 forzado, o sea Z = 1: detenido puro, igual
        que en el regimen restringido.

        Se registra en lugar de charge_only_meal_or_between_shifts_det, nunca
        junto a ella (ver build_all_constraints)."""
        if t not in model.time_intervals_maintenance_det_set:
            return pyo.Constraint.Skip
        return model.Z_charge[k,i,y,d,t] == 0

    def fixed_n_chargers(self, model, k):
        # No registrada en build_all_constraints (dead code, ya lo era antes
        # de la inversion multi-año). Si se reactiva, N_chargers ahora es
        # N_chargers[k,y] — actualizar la indexacion antes de usarla.
        if k == "station_1":
            return model.N_chargers[k] == 4
        elif k == "station_2":
            return model.N_chargers[k] == 2
        elif k == "station_3":
            return model.N_chargers[k] == 2

    def _prev_year(self, y):
        years_sorted = sorted(self.time_series.years)
        return years_sorted[years_sorted.index(y) - 1]

    # ------------------------------------------------------------------ #
    # Degradación de batería on-board (fleet-wide). Modelo por ciclos con
    # recursión año a año: B[y] = capacidad al INICIO del año, D[y] =
    # capacidad al FINAL del año (ver BoundRules.build_all_variables para
    # las variables/cotas). Ecuaciones (numeración del modelo entregado):
    #   1) B[y] <= b_max            -> cota superior de la Var b_bar (B_U)
    #   2) B[y] <= D[y-1] + 0.3*b_max*R[y]   para y != primer año -> b_y_link
    #   3) N_ciclos[y] * B[y] == S[y]/n_elhd                      -> n_ciclos_link
    #   4) D[y] = B[y] - gamma_coef * N_ciclos[y]                 -> d_y_fade
    #   5) B[y1] = b_max             -> fijado en BoundRules (model.b_bar[y1].fix)
    # ------------------------------------------------------------------ #
    def s_def(self, model, y):
        """S[y] = energía de TRACCIÓN de la flota en el año y (kWh), escalada a
        año completo: la misma base que EnergyConsumed de battery_swapping_multiaño
        (consumo de los viajes, sin dividir por eta_discharge), para que las dos
        ramas cuenten los mismos ciclos con la misma operación.

        Antes era la energía que entrega el cargador (sum P * delta_t). Con el
        SOC cíclico del día (battery_boundary) esa energía es exactamente
        tracción / (eta_charge * eta_discharge): con 0,95 / 0,95, OB contaba
        10,8 % más ciclos que swap (medido en mina modelo y DCH, 2026-11-11)."""
        energy_repr_day = sum(
            model.Y[i, j, y, d, t] * model.pe_i[i, j] * model.d_i[i, j] * self.time_series.get_n_trips(j, i)
            for i in model.elhd_set
            for d in model.days
            for t in model.time_intervals_set
            for j in self.time_series.mapper['Nodes_assigned_at_interval'].get((y, d, t, i), [])
        )
        return model.S[y] == energy_repr_day * model.scaling_factor_op_cost

    def n_ciclos_link(self, model, y):
        """(ec. 3) N_ciclos[y] * B[y] == S[y] / n_elhd -- bilineal (producto
        de dos variables continuas), resuelto directo como restricción
        cuadrática no convexa (Gurobi NonConvex=2), sin linealizar."""
        return model.N_ciclos[y] * model.b_bar[y] == model.S[y] / model.n_elhd_bd[y]

    def build_mccormick_degradation_block(self, model):
        """Camino A (McCormick, degradacion_descomposicion_mccormick.md
        sec. 3.3) aplicado al MONOLITICO completo: reemplaza la ec. 3
        (n_ciclos_link, bilineal no convexa) por su envolvente convexa,
        para TODOS los años del horizonte en una sola pasada -- mismo
        principio que year_block.py::_add_degradation_state usa por
        bloque, generalizado con Vars/Constraints indexadas por
        model.years en vez de un componente escalar por año. Con esto el
        modelo completo queda MILP puro: opt_model.py._configure_solver
        ya no necesita activar NonConvex=2 (ver guard
        self.mccormick_degradation ahi)."""
        B_L = value(model.B_L)
        B_U = value(model.B_U)
        bounds_by_year = {
            y: compute_n_ciclos_bounds(model, y, self.time_series) for y in model.years
        }

        # w_deg[y] ~= b_bar[y] * N_ciclos[y] -- variable auxiliar de la
        # envolvente de McCormick (las cotas [N_L,N_U] de N_ciclos ya
        # quedaron tightened por año en BoundRules.build_all_variables).
        model.w_deg = pyo.Var(model.years, domain=pyo.NonNegativeReals)

        def _mccormick_lb1(m, y):
            N_L, _ = bounds_by_year[y]
            return m.w_deg[y] >= N_L * m.b_bar[y] + B_L * m.N_ciclos[y] - N_L * B_L

        def _mccormick_lb2(m, y):
            _, N_U = bounds_by_year[y]
            return m.w_deg[y] >= N_U * m.b_bar[y] + B_U * m.N_ciclos[y] - N_U * B_U

        def _mccormick_ub1(m, y):
            _, N_U = bounds_by_year[y]
            N_L, _ = bounds_by_year[y]
            return m.w_deg[y] <= N_U * m.b_bar[y] + B_L * m.N_ciclos[y] - N_U * B_L

        def _mccormick_ub2(m, y):
            N_L, N_U = bounds_by_year[y]
            return m.w_deg[y] <= N_L * m.b_bar[y] + B_U * m.N_ciclos[y] - N_L * B_U

        def _mccormick_energy(m, y):
            # Version lineal (McCormick) de n_ciclos_link.
            return m.n_elhd_bd[y] * m.w_deg[y] == m.S[y]

        model.mccormick_lb1    = pyo.Constraint(model.years, rule=_mccormick_lb1)
        model.mccormick_lb2    = pyo.Constraint(model.years, rule=_mccormick_lb2)
        model.mccormick_ub1    = pyo.Constraint(model.years, rule=_mccormick_ub1)
        model.mccormick_ub2    = pyo.Constraint(model.years, rule=_mccormick_ub2)
        model.mccormick_energy = pyo.Constraint(model.years, rule=_mccormick_energy)

    def d_y_fade(self, model, y):
        """(ec. 4) D[y] = B[y] - gamma_coef * N_ciclos[y]: capacidad al
        final del año, degradada por los ciclos equivalentes del propio año
        (sin arrastre acumulado explícito -- el arrastre entre años lo da
        D[y-1] vía b_y_link)."""
        return model.D[y] == model.b_bar[y] - model.gamma_coef * model.N_ciclos[y]

    def b_y_link(self, model, y):
        """(ec. 2) B[y] <= D[y-1] + 0.3*b_max*R[y], para todo año salvo el
        primero (B[y1]=b_max fijo, ec. 5). Si se reemplaza la batería
        (R[y]=1) se recupera hasta un 30% de capacidad nominal adicional
        sobre D[y-1]; si no, la capacidad de inicio de año queda acotada por
        la capacidad heredada del año anterior."""
        return model.b_bar[y] <= (
            model.D[self._prev_year(y)]
            + model.replace_capacity_fraction * model.b_max_fleet * model.R[y]
        )

    # ------------------------------------------------------------------ #
    # Capacidad de inicio de año FISICAMENTE consistente (2026-10-08).
    # b_y_link es solo una cota superior: sin reemplazo dejaba elegir una
    # capacidad MENOR que la que quedo, sin costo dentro del año (b_bar solo
    # entra en la ventana del SOC y en la cuenta de ciclos), y el modelo la
    # "tiraba" donde le era indiferente: en el ultimo año, y en el forward de
    # k=1 de la descomposicion, que bajaba la bateria ~90 kWh/año hasta el
    # piso (la degradacion real es ~4-5 kWh/año) y forzaba reemplazos. El
    # supuesto "las desigualdades operan como igualdades en el optimo"
    # (degradacion_descomposicion_mccormick.md) no se cumple siempre.
    # Con estas dos, junto con b_y_link y b_bar <= B_U = b_max:
    #     R[y] = 0  ->  b_bar[y] = D[y-1]   (la que quedo)
    #     R[y] = 1  ->  b_bar[y] = b_max    (bateria nueva)
    # ------------------------------------------------------------------ #

    def b_y_link_lower(self, model, y):
        """b_bar[y] >= D[y-1] - B_U*R[y]: sin reemplazo la capacidad de
        inicio de año no puede ser menor que la heredada (con b_y_link queda
        la igualdad b_bar[y] = D[y-1]); con reemplazo no restringe."""
        return model.b_bar[y] >= model.D[self._prev_year(y)] - model.B_U * model.R[y]

    def b_y_replace(self, model, y):
        """b_bar[y] >= b_max*R[y]: si se reemplaza, la bateria queda nueva
        (b_bar[y] = b_max, con la cota b_bar <= B_U = b_max)."""
        return model.b_bar[y] >= model.b_max_fleet * model.R[y]

    def build_cohort_block(self, model):
        """Reemplazo por cohortes (ELMO_COHORTES=1; mismo diseño que swap, solo
        cohortes L porque en OB no hay pool). Reemplaza a b_y_link/_lower/_replace:
        cada cohorte tiene su cadena de capacidad y su reemplazo binario, la
        operacion y los ciclos usan la mas gastada (b_bar <= cS de toda cohorte
        viva) y R[y] queda como indicador agregado (algun reemplazo ese año)."""
        gam = model.gamma_coef
        B_L, B_U = value(model.B_L), value(model.B_U)
        # La capacidad de fin del año anterior: en un bloque anual, la copia
        # heredada (_coh_cE_prev).
        cEp = lambda m, c, y: self._coh_cE_prev(m, c, y)
        rep_L = list(model.coh_L_rep)

        model.coh_fade_L = pyo.Constraint(model.coh_L, rule=lambda m, c, y:
                                          m.cE_L[c, y] == m.cS_L[c, y] - gam * m.N_ciclos[y])
        # cS <= cE[y-1] + B_U*Rc - om (exacta con Rc entera): liga la capacidad
        # recuperada al costo NETO del reemplazo, k*(B_U*Rc - om) con el valor
        # residual lineal; sin esto la relajacion LP recuperaba capacidad gratis.
        model.coh_link_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                          m.cS_L[c, y] <= cEp(m, c, y) + B_U * m.Rc_L[c, y] - m.om_L[c, y])
        model.coh_lower_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                           m.cS_L[c, y] >= cEp(m, c, y) - B_U * m.Rc_L[c, y])
        model.coh_repl_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                          m.cS_L[c, y] >= B_U * m.Rc_L[c, y])

        def _oper_L(m, c, y):
            if m.b_bar[y].fixed and m.cS_L[c, y].fixed:
                return pyo.Constraint.Skip
            return m.b_bar[y] <= m.cS_L[c, y]
        model.coh_oper_L = pyo.Constraint(model.coh_L, rule=_oper_L)

        # om = Rc * cE[y-1] (capacidad retirada al reemplazar), exacta con Rc binaria.
        model.coh_om1_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                         m.om_L[c, y] <= cEp(m, c, y) - B_L * (1 - m.Rc_L[c, y]))
        model.coh_om2_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                         m.om_L[c, y] <= B_U * m.Rc_L[c, y])
        model.coh_om3_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                         m.om_L[c, y] >= cEp(m, c, y) - B_U * (1 - m.Rc_L[c, y]))
        model.coh_om4_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y:
                                         m.om_L[c, y] >= B_L * m.Rc_L[c, y])

        model.coh_R_L = pyo.Constraint(model.coh_L_rep, rule=lambda m, c, y: m.R[y] >= m.Rc_L[c, y])

        def _R_ub(m, y):
            terms = [m.Rc_L[c, y2] for (c, y2) in rep_L if y2 == y]
            if not terms:
                return pyo.Constraint.Skip if m.R[y].fixed else m.R[y] == 0
            return m.R[y] <= sum(terms)
        model.coh_R_ub = pyo.Constraint(model.years, rule=_R_ub)

    def build_all_constraints(self, model):
        model.state_unique_elhd         = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.state_unique_elhd)
        # Entre turnos: bajo DET el set especifico DET (alineado con
        # det_stop_all / charge_only_meal_or_between_shifts_det); bajo DCH el
        # set del calendario de Shifts, como carga_on_board con --pause_scheme dch.
        between_shifts_set = (model.time_intervals_between_shifts_set if self.pause_scheme == 'dch'
                              else model.time_intervals_between_shifts_det_set)
        model.between_shifts_elhd       = pyo.Constraint(model.elhd_set, model.years, model.days, between_shifts_set, rule=self.between_shifts_elhd)

        model.battery_soc               = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.battery_soc)
        model.battery_lower             = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.battery_lower)
        model.battery_upper             = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.battery_upper)
        model.battery_boundary          = pyo.Constraint(model.elhd_set, model.years, model.days, rule=self.battery_boundary)
        model.battery_soc_break_symmetry = pyo.Constraint(model.charge_precedence_pairs, model.years, model.days, rule=self.battery_soc_break_symmetry)

        model.max_n_chargers            = pyo.Constraint(model.stations_set, model.years, rule=self.max_n_chargers)
        model.station_existence_constraint = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.station_existence_constraint)
        model.charger_limit             = pyo.Constraint(model.stations_set, model.years, model.days, model.time_intervals_set, rule=self.charger_limit)
        if self.exogenous_stations is None:
            model.link_station_stock     = pyo.Constraint(model.stations_set, model.years, rule=self.link_station_stock)
            # Sin esto el monolitico puede diferir aperturas y la descomposicion
            # no (X exogena), y los dos dejan de resolver el mismo problema.
            model.apertura_solo_primer_anio = pyo.Constraint(
                model.stations_set, model.years, rule=self.apertura_solo_primer_anio)
        if not self.is_decomposed_block:
            # Descomposicion: la acumulacion entre años del stock de
            # cargadores la arma YearBlockBuilder via el parametro heredado
            # N_chargers_hat + la copia continua N_chargers_prev (ver
            # implementacion_descomposicion_carga_ob.md sec. 3) — no existe
            # model.N_chargers[k, y-1] dentro de un bloque de un solo año.
            model.link_charger_stock     = pyo.Constraint(model.stations_set, model.years, rule=self.link_charger_stock)
        model.charge_state              = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.charge_state)
        model.min_charge_duration       = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.min_charge_duration)
        # Desactivadas: min_assign_duration (min. 2 intervalos consecutivos por
        # asignacion Y, analogo a min_charge_duration) choca con el esquema DET
        # (15 detenciones/dia vs 6 en DCH, huecos libres mas fragmentados) --
        # confirmado via IIS de Gurobi que infactibiliza LH518B_7/año4/día196
        # (state_unique_elhd + det_stop_all + production). No existen activas
        # en carga_on_board (el baseline factible de referencia); quedan
        # definidas pero sin registrar, igual que alli.
        #model.assign_state              = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.assign_state)
        #model.min_assign_duration       = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.min_assign_duration)
        model.max_power                 = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.max_power)
        if pot_min_carga() > 0:
            model.min_power             = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.min_power)
        model.ssee_discreta             = pyo.Constraint(model.stations_set, rule=self.ssee_discreta)
        model.max_installed_capacity    = pyo.Constraint(model.stations_set, model.years, model.days, model.time_intervals_set, rule=self.max_installed_capacity)
        model.power_balance             = pyo.Constraint(model.years, model.days, model.time_intervals_set, rule=self.power_balance)
        model.grid_limit                = pyo.Constraint(model.years, model.days, model.time_intervals_set, rule=self.grid_limit)
        model.power_cost_peak_limit     = pyo.Constraint(model.years, model.days, model.time_intervals_set, rule=self.power_cost_peak_limit)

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

        if self.mine_system.battery_degradation is not None:
            model.s_def         = pyo.Constraint(model.years, rule=self.s_def)
            model.d_y_fade      = pyo.Constraint(model.years, rule=self.d_y_fade)
            if not self.is_decomposed_block:
                # Modo descompuesto: n_ciclos_link (bilineal, mismo año) se
                # reemplaza por la relajacion de McCormick en YearBlockBuilder
                # (ver degradacion_descomposicion_mccormick.md sec. 3.3), y
                # b_y_link (que referencia model.D[y-1], inexistente en un
                # bloque de un solo año) se reemplaza por la restriccion
                # local b_y_link_local sobre el parametro heredado D_hat
                # (ver year_block.py::_add_degradation_state).
                if self.mccormick_degradation:
                    # Camino A aplicado al monolitico completo (ver
                    # build_mccormick_degradation_block): reemplaza
                    # n_ciclos_link por su envolvente convexa, para TODOS
                    # los años. b_y_link no cambia -- sigue referenciando
                    # model.D[y-1], que SI existe en el monolitico (todos
                    # los años estan en model.years).
                    self.build_mccormick_degradation_block(model)
                else:
                    model.n_ciclos_link = pyo.Constraint(model.years, rule=self.n_ciclos_link)
                if self.usa_cohortes():
                    self.build_cohort_block(model)
                elif hasattr(model, 'later_years_set'):
                    model.b_y_link = pyo.Constraint(model.later_years_set, rule=self.b_y_link)
                    # Capacidad fisicamente consistente (ver b_y_link_lower).
                    model.b_y_link_lower = pyo.Constraint(model.later_years_set, rule=self.b_y_link_lower)
                    model.b_y_replace = pyo.Constraint(model.later_years_set, rule=self.b_y_replace)
            elif self.usa_cohortes():
                # Bloque anual con cohortes: la cadena por cohorte es del propio
                # año (la capacidad heredada entra por la copia cEh_L), asi que
                # se arma aca; YearBlockBuilder ya no agrega b_y_link_local.
                self.build_cohort_block(model)

        model.daily_production      = pyo.Constraint(model.years, model.days, rule=self.daily_production)
        model.production            = pyo.Constraint(model.years, model.days, model.nodes_set, rule=self.production)
        model.interval_extraction_M = pyo.Constraint(model.Y_INDEX, rule=lambda m, i, j, y, d, t: self.interval_extraction_M(m, i, j, y, d, t))


        if self.pause_scheme == 'dch':
            # Esquema DCH (legacy, --pause_scheme dch): el mismo que
            # carga_on_board registra con pause_scheme == 'dch'. --free_charging
            # hace de --charge_window libre: maint_stop_all/maint_no_charge
            # siguen prohibiendo operar y cargar en mantencion.
            # --free_maintenance con dch (distinto de DET, donde ademas deja
            # operar): en mantencion el LHD sigue sin operar pero PUEDE CARGAR
            # (maint_stop_or_charge), como el rack de swap, que sigue cargando
            # en mantencion.
            model.meal_g1_no_travel_group1 = pyo.Constraint(model.lhd_set, model.years, model.days, model.time_intervals_set, rule=self.meal_g1_no_travel_group1)
            model.meal_g2_no_travel_group2 = pyo.Constraint(model.lhd_set, model.years, model.days, model.time_intervals_set, rule=self.meal_g2_no_travel_group2)
            if self.free_maintenance:
                model.maintenance_stop_all = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.maint_stop_or_charge)
            else:
                model.maintenance_stop_all = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.maint_stop_all)
                model.maint_no_charge      = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.maint_no_charge)
            if not self.free_charging:
                model.charge_only_meal_or_shift_change = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.charge_only_meal_or_shift_change)
            return

        # Esquema DET (redefinido, con base_hour y modo autonomo): activo
        # para carga_ob_multiaño (ver det_stop_all /
        # charge_only_meal_or_between_shifts_det).
        model.det_stop_all = pyo.Constraint(model.elhd_set, model.years, model.days, model.time_intervals_set, rule=self.det_stop_all)
        if self.free_charging and self.free_maintenance:
            # Carga liberada + mantenimiento liberado: no queda ninguna ventana
            # con la carga prohibida, asi que no se registra ninguna regla.
            pass
        elif self.free_charging:
            # Carga liberada: unica ventana sin carga es maintenance DET.
            model.no_charge_maintenance_det = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.no_charge_maintenance_det)
        else:
            # Carga restringida (default, regimen historico de esta rama).
            model.charge_only_meal_or_between_shifts_det = pyo.Constraint(model.ZCHARGE_DAYS_TIME_INDEX, rule=self.charge_only_meal_or_between_shifts_det)

      
class ObjectiveRules(OptRules):

    def _discount_factor(self, model, y):
        """1/(1+r)^pos(y) si hay datos de degradación/descuento cargados, si no 1
        (preserva el comportamiento original para escenarios sin esa hoja)."""
        if self.mine_system.battery_degradation is None:
            return 1
        return 1 / (1 + model.discount_rate) ** self.year_position(y)

    def _df_inicio(self, model, y):
        """Factor de descuento de un pago al INICIO del año y (= final del
        anterior): 1/(1+r)^(pos(y)-1), el primer año sin descontar. Lo usan las
        compras (inversion, reemplazos, baterias de los LHD) y los creditos por
        baterias retiradas al inicio del año. ELMO_INVERSION_FIN_ANIO=1 vuelve
        al final del año (convencion anterior). Igual que en swap."""
        if self.mine_system.battery_degradation is None:
            return 1
        if inversion_fin_de_anio():
            return self._discount_factor(model, y)
        return 1 / (1 + model.discount_rate) ** (self.year_position(y) - 1)

    def lhd_charge_cost(self, model):
        cost_el = sum(
            model.P_red[y, d, t] * model.costo_red[y, d, t] * self._discount_factor(model, y)
            for y in model.years
            for d in model.days
            for t in model.time_intervals_set
        ) * model.delta_t
        return cost_el * model.scaling_factor_op_cost

    def _one_time_discounted_yearly_sum(self, model, yearly_cost_fn):
        """sum_y yearly_cost_fn(y) * discount_factor(y): costo de inversion
        pagado UNA sola vez en el año de compra, descontado a valor presente
        (mismo patron que battery_replace_cost). yearly_cost_fn(y) debe usar
        las variables de INCREMENTO (Delta_*) del año y, no el stock
        acumulado, para no contar de nuevo cada año el costo de un activo ya
        construido."""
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
                (model.c_bays_k[k] + model.charger_cost + model.c_charger_space_k[k]) * model.Delta_N_chargers[k,y]
                for k in model.stations_set
            )
        return self._one_time_discounted_yearly_sum(model, yearly)

    def station_constant_cost(self, model):
        """Costo de apertura de estaciones cuando X es EXOGENO (descompuesto).

        Con X fijo, station_cost_k * Delta_X es una CONSTANTE: no cambia el
        argmin, asi que la solucion optima es identica se incluya o no. Pero si
        cambia las COTAS: dejandola afuera, el UB y el LB de la descomposicion
        quedan en una base distinta de la del monolitico y sus gaps dejan de
        ser comparables -- parte de la diferencia seria puro denominador, no
        calidad del algoritmo.

        La estacion esta preasignada (infer_exogenous_stations la abre si tiene
        equipo asignado en StationAssignment), asi que es un costo hundido que
        paga cualquier solucion factible; omitirlo hacia parecer mas barata a
        la descomposicion de lo que es.

        Mismo guard `first_year in model.years` que substation_investment_cost,
        y por la misma razon: total_cost se evalua una vez por bloque-anio y
        este pago es unico.

        Portado de battery_swapping_multiaño, para que las dos ramas midan el
        gap sobre la misma base -- que es justo el punto de compararlas.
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
        """Costo de inversión en potencia de subestación: P_max_k[k] se
        decide una sola vez para todo el horizonte (mismo patron que G_g/H,
        ver BoundRules), asi que se paga una unica vez, descontado al primer
        año. Mismo guard `first_year in model.years` que gen_investment_cost/
        bess_investment_cost, y por la misma razon (evitar sobre-contar en
        modo descompuesto, donde ObjectiveRules.total_cost se evalua una vez
        por bloque-año)."""
        first_year = self._first_year()
        if first_year not in model.years:
            return 0
        return sum(model.c_inv_ssee_k[k] * model.P_max_k[k] for k in model.stations_set) \
            * self._df_inicio(model, first_year)

    def gen_investment_cost(self, model):
        """Costo de inversión en generación: G_g[g] se decide una sola vez
        para todo el horizonte (ver BoundRules), asi que se paga una unica
        vez, descontado al primer año.

        Guard `first_year in model.years`: en modo descompuesto, ObjectiveRules.
        total_cost se evalua UNA VEZ POR BLOQUE-AÑO (ver YearBlockBuilder._build),
        cada uno con su propia copia de G_g[g] (libre en el bloque origen, fijada
        por igualdad en los demas -- ver _add_global_once_state en year_block.py).
        Sin este guard, CADA bloque cobraria el costo de inversion completo (no
        solo el bloque origen), sobre-contando por un factor de n_years en el
        UB/LB de la descomposicion. En el monolitico (model.years = horizonte
        completo) el guard nunca se activa, sin cambio de comportamiento.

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
        # Costo de flota (no se separa por nave): se cobra en proporcion a la
        # cuota, de modo que la suma sobre macrobloques reproduce exactamente
        # el costo del año completo y no lo cuenta una vez por macrobloque.
        return self._macroblock_share() * sum(
            model.G_g[g] * model.c_op_g[g] * model.p_max_g[g] * self._discount_factor(model, y)
            for g in model.gen_set for y in model.years
        )

    def bess_investment_cost(self, model):
        """Costo de inversión BESS: H se decide una sola vez para todo el
        horizonte, se paga una unica vez, descontado al primer año. Mismo
        guard `first_year in model.years` que gen_investment_cost, y por
        la misma razon (evitar sobre-contar en modo descompuesto). Con
        'vida_util' en la hoja Storage, neto del valor residual lineal."""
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
        return self._macroblock_share() * sum(
            model.H * model.c_op_h[h] * self._discount_factor(model, y)
            for h in model.storage_set for y in model.years
        )

    def power_cost(self, model):
        return sum(model.P_pot[y] * 12 * 10 * self._discount_factor(model, y) for y in model.years)

    def battery_replace_cost(self, model):
        """Costo de reemplazo de batería: evento puntual del año y, descontado
        con _discount_factor (mismo patron que inversion_cost/gen_investment_
        cost/bess_investment_cost). c_bat_replace es el costo TOTAL de UNA sola
        batería, por lo que se escala por la
        cantidad de LHD eléctricos ACTIVOS ese año (n_elhd_bd[y], una batería
        por LHD) para obtener el costo de reemplazar la flota -- no el fleet
        nominal completo, para no cobrar el reemplazo de baterías de LHD
        que ese año no están operando (ver FleetByYear)."""
        if self.mine_system.battery_degradation is None:
            return 0
        if self.usa_cohortes():
            # Con cohortes se reemplaza cada cohorte por separado (Rc_L), cada
            # una con sus L[c, y] baterias.
            Lc = self.datos_cohortes(model)["L"]
            return sum(Lc[(c, y)] * model.Rc_L[c, y] * model.c_bat_replace * self._df_inicio(model, y)
                       for (c, y) in model.coh_L_rep)
        # Reemplazo de bateria: decision de FLOTA (un R_y para todos los
        # macrobloques, coordinado fuera del reparto), asi que se prorratea
        # con la cuota igual que los demas costos de flota.
        return self._macroblock_share() * sum(
            model.n_elhd_bd[y] * model.R[y] * model.c_bat_replace * self._df_inicio(model, y)
            for y in model.years
        )

    # ---------------------------------------------- cohortes (ELMO_COHORTES) -- #
    def battery_initial_cost(self, model):
        """Baterias originales de los LHD (cohortes L), cobradas al inicio del
        año en que entra cada LHD. Constante (la flota es dato): no cambia
        decisiones, completa la cuenta de baterias para que el valor residual
        acredite lo que se cobro. Solo con cohortes."""
        if not self.usa_cohortes():
            return 0
        dc = self.datos_cohortes(model)
        return sum(n * model.c_bat_replace * self._df_inicio(model, c)
                   for c, n in dc["entradas"].items() if c in model.years)

    def _valor_bateria(self, model):
        """(V2v, k): valor de una bateria retirada = V2v + k (cap - B_L), lineal
        entre el piso (V2v, segunda vida) y una nueva (c_bat_replace)."""
        b_max = value(model.b_max_fleet)
        B_L, B_U = value(model.B_L), value(model.B_U)
        V2v = segunda_vida_usd_kwh() * b_max
        k = (model.c_bat_replace - V2v) / (B_U - B_L)
        return V2v, k

    def battery_residual_credit(self, model, partes=False):
        """Valor de las baterias que se retiran (se RESTA del costo): al
        reemplazar una cohorte (inicio del año, capacidad del final del anterior),
        al salir con su LHD (inicio del año) y al final del horizonte (todas las
        que quedan, final del ultimo año). Con partes=True devuelve
        {'reemplazo', 'salida', 'final'}. Solo con cohortes."""
        if not self.usa_cohortes():
            return {"reemplazo": 0, "salida": 0, "final": 0} if partes else 0
        dc = self.datos_cohortes(model)
        Lc, X = dc["L"], dc["X"]
        T = dc["years"][-1]
        V2v, k = self._valor_bateria(model)
        B_L = value(model.B_L)
        reemplazo = sum(self._df_inicio(model, y) * Lc[(c, y)]
                        * (V2v * model.Rc_L[c, y] + k * (model.om_L[c, y] - B_L * model.Rc_L[c, y]))
                        for (c, y) in model.coh_L_rep)
        salida = sum(self._df_inicio(model, y) * x * (V2v + k * (self._coh_cE_prev(model, c, y) - B_L))
                     for (c, y), x in X.items() if y in model.years)
        final = self._discount_factor(model, T) * sum(
            Lc[(c, y)] * (V2v + k * (model.cE_L[c, y] - B_L)) for (c, y) in model.coh_L if y == T)
        if partes:
            return {"reemplazo": reemplazo, "salida": salida, "final": final}
        return reemplazo + salida + final

    def total_cost(self, model):
        return (self.lhd_charge_cost(model)
                + self.inversion_cost(model)
                + self.station_constant_cost(model)
                + self.substation_investment_cost(model)
                + self.gen_investment_cost(model)
                + self.gen_op_cost(model)
                + self.bess_investment_cost(model)
                + self.bess_op_cost(model)
                + self.power_cost(model)
                + self.battery_replace_cost(model)
                + self.battery_initial_cost(model)
                - self.battery_residual_credit(model))
    
    def op_cost_total(self, model):
        # Coste operativo total (sin inversiÃ³n)
        return self.lhd_charge_cost(model)/model.scaling_factor_op_cost
    
    def max_mineral(self, model):
        """Maximiza L: la extracción mínima garantizada en todos los puntos-días."""
        return model.L
    
    def build_objective(self, model):
        model.obj = pyo.Objective(rule=self.total_cost, sense=pyo.minimize)
        #model.obj = pyo.Objective(rule=self.op_cost_total, sense=pyo.minimize)

class OutputManager(OptRules):

      def get_var(self, variable, index_names):
        """
        Devuelve un DataFrame con:
        - Una columna 'value'   (los valores numÃ©ricos de la variable)
        - Una columna por cada Ã­ndice (day, interval, lhd, battery, â€¦)
        Esto deja el DF listo para las agrupaciones y filtros de printer.py
        """
        # Extrae valores de Pyomo â†’ dict {index_tuple: value}
        var_values = pd.DataFrame.from_dict(
            variable.extract_values(),
            orient='index',
            columns=['value']        # â† nombre estÃ¡ndar
        )

        # Convierte el dictâ€index en MultiIndex con nombres claros
        var_values.index = pd.MultiIndex.from_tuples(
            var_values.index,
            names=index_names
        )

        # Â¡Clave!  â–º pasa el MultiIndex a columnas
        var_values = var_values.reset_index()   #  â† aÃ±ade day, interval, â€¦

        return var_values






