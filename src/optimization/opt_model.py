import os
import sys
import time
import json
import logging
import threading
import signal
import atexit
from pathlib import Path
from typing import Any, Dict, List

import pyomo.environ as pyo
from pyomo.environ import SolverFactory, value
from pyomo.core.base import Suffix
from pyomo.opt import TerminationCondition
from pyomo.util.infeasible import log_infeasible_constraints

from src.optimization.functions import (
    a_unidades_modelo,
    OptSets,
    OptParameters,
    BoundRules,
    ConstraintRules,
    ObjectiveRules,
    OutputManager,
)


# ---------------------------------------------------------------------------
# Parada manual conservando la solucion
# ---------------------------------------------------------------------------
# EL PROBLEMA. Un Ctrl+C sobre el solve monolitico no llegaba nunca al handler
# de Python, y la corrida moria sin escribir nada: 12,5 h perdidas con el
# incumbente en memoria. Dos causas que se suman:
#
#   1. En PowerShell, Ctrl+C sobre un pipeline con un ejecutable nativo
#      (`python ... | Tee-Object`) termina el pipeline entero: mata el proceso
#      de frente, sin entregarle una senial que Python pueda convertir en
#      KeyboardInterrupt.
#   2. Gurobi instala su propio handler nativo mientras optimiza, asi que
#      incluso sin pipe el SIGINT puede quedarse ahi (mismo fenomeno que
#      documenta decomposition/passes.py para los bloques anuales).
#
# LA SOLUCION. Un callback de Gurobi que llama a Model.terminate(). A
# diferencia de matar el proceso, terminate() hace que optimize() RETORNE
# normalmente con status INTERRUPTED; Pyomo carga igual el incumbente (lo hace
# siempre que SolCount > 0) y el flujo sigue hasta el Printer. El resto de
# solve_model ya estaba preparado para esto: no confia en
# termination_condition, evalua si el objetivo tiene valor.
#
# Dos gatillos, porque el archivo funciona donde el Ctrl+C no:
#   - crear el archivo STOP en la carpeta de salida (SIEMPRE funciona, incluso
#     con la salida piped, y desde otra terminal);
#   - Ctrl+C, via la bandera que deja el handler de SIGINT.

# ---------------------------------------------------------------------------
# Relajacion PARCIAL: solo las variables de operacion
# ---------------------------------------------------------------------------
# Relaja la integralidad de las decisiones operativas (que LHD viaja a que nodo
# en que intervalo, cuando swapea, cuantas baterias hay cargando) y deja
# ENTERAS las de inversion (naves, bahias, cargadores, baterias del pool,
# modulos de subestacion, reemplazo).
#
# Para que sirve: el optimo resultante es una cota inferior del MILP completo,
# mucho mas apretada que la relajacion lineal total --que tambien afloja la
# inversion, justo donde esta el costo--, y aisla cuanto de la dificultad viene
# de la integralidad operativa y cuanto de la de inversion. Medido en este
# escenario a 2 anios: 146.256 enteras operativas contra 23 de inversion, o sea
# que esto quita el 99,98% de la integralidad y conserva todo el costo discreto.
#
# OJO: NO es el problema original. El plan de inversion que salga es factible
# solo contra una operacion fraccionaria (medio LHD viajando a un nodo), asi
# que sirve como cota y como diagnostico, no como dimensionamiento reportable.
VARS_OPERACIONALES = [
    'Y',            # asignacion LHD -> nodo de extraccion
    'Sv',           # baterias cargando en la estacion
    'Z',            # LHD detenido
    'Z_swap',       # LHD haciendo swap
    'StartAssign',  # inicio de asignacion
    'EndAssign',    # fin de asignacion
    'S',            # inventario de baterias en estacion
    'X_dch',        # baterias descargadas
    'X_ini',        # baterias al inicio del intervalo
    'W',            # swaps demandados
]


def relax_operational_vars(model, verbose=True):
    """Pasa a continuas las enteras de VARS_OPERACIONALES, conservando sus
    cotas (una binaria queda en [0, 1], una entera no negativa en [0, ub]).

    No se usa TransformationFactory('core.relax_integer_vars') porque relaja
    TODAS las enteras del modelo, incluidas las de inversion, que es justo lo
    que aca se quiere conservar.
    """
    relajadas, familias = 0, []
    for nombre in VARS_OPERACIONALES:
        comp = getattr(model, nombre, None)
        if comp is None:
            continue
        n_fam = 0
        for vd in comp.values():
            if vd.is_continuous():
                continue
            lb, ub = vd.bounds          # binaria -> (0, 1); entera -> sus cotas
            vd.domain = pyo.Reals
            vd.setlb(lb)
            vd.setub(ub)
            n_fam += 1
        if n_fam:
            familias.append(f'{nombre}({n_fam:,})')
            relajadas += n_fam
    if verbose:
        enteras_restantes = sum(
            1 for v in model.component_objects(pyo.Var, active=True)
            for vd in v.values() if not vd.is_continuous()
        )
        print(f"[RelajacionParcial] {relajadas:,} variables operativas pasadas a "
              f"continuas: {' '.join(familias)}")
        print(f"[RelajacionParcial] quedan {enteras_restantes:,} enteras "
              f"(las de inversion). El optimo es una COTA INFERIOR del MILP "
              f"completo, no un plan reportable.")
    return relajadas


STOP_FILENAME = "STOP"

_stop_requested = False


def request_stop():
    """Pide cortar el solve en curso conservando la mejor solucion."""
    global _stop_requested
    _stop_requested = True


def clear_stop():
    global _stop_requested
    _stop_requested = False


def stop_file_path(output_folder):
    return os.path.join(output_folder, STOP_FILENAME)


def make_gurobi_stop_callback(stop_path, poll_seconds=5.0):
    """Callback (model, where) que corta el solve cuando se pide la parada.

    Gurobi llama al callback miles de veces por segundo, asi que el chequeo
    del archivo va throttleado: un os.path.exists cada `poll_seconds` es
    despreciable frente al costo de un nodo.
    """
    estado = {"proximo_chequeo": 0.0, "terminado": False}

    def _callback(model, where):
        if estado["terminado"]:
            return
        ahora = time.time()
        if ahora < estado["proximo_chequeo"]:
            return
        estado["proximo_chequeo"] = ahora + poll_seconds
        if _stop_requested:
            motivo = "Ctrl+C"
        elif os.path.exists(stop_path):
            motivo = f"archivo {stop_path}"
        else:
            return
        estado["terminado"] = True
        print(f"\n[STOP] Parada manual solicitada ({motivo}). Cortando el solve "
              f"y conservando la mejor solucion encontrada...", flush=True)
        model.terminate()

    return _callback


class OptModel(object):

    def __init__(self, mine_system, time_series, output_folder, warm_start_folder=None, y_init_path=None, init_solution_folder=None, relax_integrality=False, autonomous_mode=False, mccormick_degradation=False, mip_focus=3, free_charging=False, free_maintenance=False, pause_scheme='det'):
        self.output_folder   = output_folder
        os.makedirs(self.output_folder, exist_ok=True)
        self.gurobi_log_path = os.path.join(self.output_folder, "gurobi.log")
        self.infeasible_log_path = os.path.join(self.output_folder, "infeasible_log.txt")
        self.warm_start_folder = warm_start_folder
        self.y_init_path = y_init_path
        self.init_solution_folder = init_solution_folder if init_solution_folder is not None else warm_start_folder
        self.relax_integrality = relax_integrality
        self.has_warm_start = False
        # Camino A (McCormick) del bloque de degradacion del pool de swap
        # (ver ConstraintRules.build_mccormick_degradation_block en
        # functions.py). Si False (default), n_total_def/n_ciclos_link se
        # resuelven como bilineales exactos -> requiere Gurobi NonConvex=2
        # (ver guard en _configure_solver).
        self.mccormick_degradation = mccormick_degradation
        # Gurobi MIPFocus del solve monolitico: 3 (cota) es el historico. En
        # --mode hybrid el modelo llega con un incumbente bueno y lo que se
        # quiere es mejorarlo, para lo que 1 (incumbentes) puede convenir.
        self.mip_focus = mip_focus
        # Regimenes de swap/mantenimiento (--free_charging / --free_maintenance,
        # ver OptRules.__init__ en functions.py). free_maintenance tiene que
        # llegar tambien a OptSets: define si maintenance DET entra en det_stop.
        self.free_charging = free_charging
        self.free_maintenance = free_maintenance
        # Esquema de detenciones (--pause_scheme): ver OptRules.__init__.
        self.pause_scheme = pause_scheme
        # Gurobi BestObjStop: corta en cuanto el incumbente baja de este valor.
        # Lo usa el modo hibrido para no seguir buscando despues de alcanzar el
        # gap objetivo contra una cota EXTERNA (la de relajacion operacional),
        # que Gurobi no conoce y no puede deducir. Sin esto, el monolitico mide
        # el gap contra su propia cota --mucho peor-- y sigue trabajando horas
        # sobre un problema que ya esta cerrado.
        self.best_obj_stop = None
        # Cota dual final del ultimo solve (ver solve_model). None si el solver
        # no la reporta.
        self.best_bound = None
        # Gurobi ImproveStartTime (segundos). None = no se fija.
        self.improve_start_time = None
        regimen = dict(free_charging=free_charging, free_maintenance=free_maintenance,
                       pause_scheme=pause_scheme)
        self.set_builder      = OptSets(mine_system, time_series, autonomous_mode=autonomous_mode, **regimen)
        self.param_rules      = OptParameters(mine_system, time_series)
        self.bound_rules      = BoundRules(mine_system, time_series)
        self.constraint_rules = ConstraintRules(mine_system, time_series, mccormick_degradation=mccormick_degradation, **regimen)
        self.objective_rules  = ObjectiveRules(mine_system, time_series)
        self.output_manager   = OutputManager(mine_system, time_series)
        self.model            = self.build_model()
        self.var_index_order: Dict[str, List[str]] = {
            "Z":        ["i", "y", "d", "t"],
            "Z_swap":   ["k", "i", "y", "d", "t"],
            "Y":        ["i", "j", "y", "d", "t"],
            "B":        ["i", "y", "d", "t"],
            "B_s":      ["i", "y", "d", "t"],
            "P_pot":    ["y"],
            "N_chargers": ["k", "y"],
            "Delta_N_chargers": ["k", "y"],
            "N_bays":   ["k", "y"],
            "Delta_N_bays": ["k", "y"],
            "N_batteries": ["k", "y"],
            "Delta_N_batteries": ["k", "y"],
            "X":        ["k", "y"],
            "Delta_X":  ["k", "y"],
            "n_ssee_k":  ["k"],
            "G_g":      ["g"],
            "P_gen":    ["g", "y", "d", "t"],
            "Curt_g":   ["g", "y", "d", "t"],
            "P_bat":    ["h", "y", "d", "t"],
            "A_h":      ["h", "y", "d", "t"],
            "R":        ["y"],
            "b_bar":    ["y"],
            "CumS":     ["y"],
            "S":        ["k", "y", "d", "t"],
            "Sv":       ["k", "y", "d", "t", "a"],
            "X_dch":    ["k", "y", "d", "t"],
            "X_ini":    ["k", "y", "d", "t"],
            "W":        ["k", "y", "d", "t"],
            "M":        ["i", "j", "y", "d"],
            "P_red":    ["y", "d", "t"],
            "N_batteries_total": ["y"],
            "n_battery_fleet": ["y"],
            "Z_repl":   ["y"],
            "D":        ["y"],
            "EnergyConsumed": ["y"],
            "N_ciclos": ["y"],
            "N_total":  ["y"],
            "w_deg":    ["y"],
            "P_bbar_zagg": ["i", "y", "d", "t"],
            # Flota unaria y McCormick por tramos de b_bar (ec. 3 de degradacion)
            "u_nf":     ["y", "v"],
            "nc_nf":    ["y", "v"],
            "z_bb":     ["y", "s"],
            "b_bb":     ["y", "s"],
            "nt_bb":    ["y", "s"],
            "w_bb":     ["y", "s"],
            # Reemplazo por cohortes (ELMO_COHORTES)
            "cS_L":     ["c", "y"],
            "cE_L":     ["c", "y"],
            "Rc_L":     ["c", "y"],
            "om_L":     ["c", "y"],
            "cS_P":     ["p", "y"],
            "cE_P":     ["p", "y"],
            "Rc_P":     ["p", "y"],
            "om_P":     ["p", "y"],
            "ZP":       ["p", "y"],
            "a_P":      ["p"],
            "bit_P":    ["p", "b"],
            "piR":      ["p", "y", "b"],
            "piT":      ["p", "b"],
            # Nivel de duracion de la carga (ELMO_CARGA_CAPACIDAD_REAL)
            "u_tc":     ["y", "d", "l"],
        }
        if self.init_solution_folder:
            self._load_solution_warmstart_folder(self.init_solution_folder)
        if self.y_init_path:
            self._load_y_warmstart(self.y_init_path)
        
        # No guardar archivos del modelo formulado
        # self.save_formulated_model()



    def build_model(self):
        model = pyo.ConcreteModel()

        # 1) Definición de sets
        self.set_builder.build_sets(model)

        # 2) Definición de parámetros
        self.param_rules.build_parameters(model)

        # 3) Definición de variables
        self.bound_rules.build_all_variables(model)

        # 4) Restricciones
        self.constraint_rules.build_all_constraints(model)

        # 5) Objetivo
        self.objective_rules.build_objective(model)

        return model

    @staticmethod
    def _flatten_nested_solution_tree(tree):
        records = []

        def walk(node, tokens):
            if not isinstance(node, dict):
                return

            for axis_name, axis_values in node.items():
                if not isinstance(axis_values, dict):
                    final_tokens = tokens + [str(axis_name)]
                    if final_tokens:
                        records.append((final_tokens, axis_values))
                    continue

                for axis_value, child in axis_values.items():
                    if isinstance(child, dict):
                        walk(child, tokens + [str(axis_value)])
                    else:
                        final_tokens = tokens + [str(axis_value)]
                        records.append((final_tokens, child))

        walk(tree, [])
        return records

    @staticmethod
    def _cast_token_like(example_value, token):
        if example_value is None:
            return token

        try:
            if isinstance(example_value, str):
                return str(token)
            if isinstance(example_value, (int,)):
                return int(float(token))
            if isinstance(example_value, (float,)):
                return float(token)
        except Exception:
            pass
        return token

    def _load_solution_warmstart_folder(self, init_solution_folder):
        if not init_solution_folder:
            return

        folder = Path(os.path.normpath(init_solution_folder))
        if not folder.exists():
            print(f"WARN Warm start folder no existe: {folder}")
            return

        total_loaded = 0
        total_skipped = 0

        for var_comp in self.model.component_objects(pyo.Var, active=True):
            var_name = str(var_comp.name)
            json_path = os.path.join(str(folder), f"{var_name}.json")
            if not os.path.exists(json_path):
                continue

            try:
                with open(json_path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception as exc:
                print(f"WARN No se pudo leer warm start de {os.path.basename(json_path)}: {exc}")
                continue

            count = 0
            skipped = 0
            if var_comp.is_indexed():
                index_lookup = {}
                for idx in var_comp:
                    idx_tuple = idx if isinstance(idx, tuple) else (idx,)
                    normalized = tuple(str(v) for v in idx_tuple)
                    index_lookup[normalized] = idx

                axis_order = self.var_index_order.get(var_name)
                records = self._flatten_nested_solution_tree(payload)
                for tokens, raw_value in records:
                    if not axis_order:
                        skipped += 1
                        continue

                    if len(tokens) < len(axis_order):
                        skipped += 1
                        continue

                    normalized_tokens = tuple(tokens[:len(axis_order)])
                    if normalized_tokens not in index_lookup:
                        skipped += 1
                        continue
                    try:
                        vardata = var_comp[index_lookup[normalized_tokens]]
                        # Los JSON estan en unidades fisicas (ver printer).
                        value_to_set = a_unidades_modelo(var_name, float(raw_value))
                        if vardata.is_binary() or vardata.is_integer():
                            value_to_set = int(round(value_to_set))
                        vardata.set_value(value_to_set, skip_validation=True)
                        count += 1
                    except Exception:
                        skipped += 1
                        continue
            else:
                try:
                    value_to_set = a_unidades_modelo(var_name, float(payload))
                    vardata = var_comp
                    if vardata.is_binary() or vardata.is_integer():
                        value_to_set = int(round(value_to_set))
                    vardata.set_value(value_to_set, skip_validation=True)
                    count = 1
                except Exception:
                    count = 0
                    skipped = 1

            print(f"OK Warm start {var_name}: {count} cargados, {skipped} omitidos")
            total_loaded += count
            total_skipped += skipped

        self.has_warm_start = total_loaded > 0
        print(f"OK Warm start completo desde '{folder}': {total_loaded} valores cargados, {total_skipped} omitidos")
        self._completar_cohortes(folder)

    def _completar_cohortes(self, folder):
        """Modelo con cohortes (ELMO_COHORTES=1) cargando una solucion: las
        variables del pool por cohorte (a_P, bit_P) salen de las compras
        (Delta_N_batteries). Si la solucion es del modelo de capacidad UNICA (sin
        Rc_L.json: Nested Benders, corridas anteriores), su reemplazo R[y] en
        bloque se lleva a todas las cohortes (Rc = R[y]): con la misma operacion
        es factible, porque las cohortes que entraron despues estan mas nuevas
        que la capacidad unica. El costo cambia (valor residual, baterias de los
        LHD): self.cohortes_desde_bloque avisa que no se compare con el de la
        solucion original."""
        m = self.model
        self.cohortes_desde_bloque = False
        if not hasattr(m, "Rc_L"):
            return
        val = lambda v: 0.0 if v.value is None else float(v.value)
        pool = {p: int(round(sum(val(m.Delta_N_batteries[k, p]) for k in m.stations_set))) for p in m.years}
        for p, n in pool.items():
            m.a_P[p].set_value(1 if n >= 1 else 0, skip_validation=True)
            for b in m.coh_bits:
                m.bit_P[p, b].set_value((n >> b) & 1, skip_validation=True)
        if os.path.exists(os.path.join(str(folder), "Rc_L.json")):
            return
        self.cohortes_desde_bloque = True
        R = {y: int(round(val(m.R[y]))) for y in m.years}
        for (c, y) in m.coh_L_rep:
            m.Rc_L[c, y].set_value(R[y], skip_validation=True)
        for (p, y) in m.coh_P_rep:
            m.Rc_P[p, y].set_value(R[y], skip_validation=True)
        print(f"OK Cohortes desde una solucion de capacidad unica: reemplazo de todas las cohortes en "
              f"{[y for y, r in R.items() if r] or 'ningun año'}; pool comprado {pool}")

    def _load_y_warmstart(self, y_init_path):
        if not y_init_path:
            return

        if not os.path.exists(y_init_path):
            print(f"WARN Warm start Y no encontrado: {y_init_path}")
            return

        try:
            with open(y_init_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"WARN No se pudo leer warm start Y: {e}")
            return

        d_root = data.get("d", {}) if isinstance(data, dict) else {}
        if not isinstance(d_root, dict):
            print("WARN Warm start Y con formato no soportado (falta raíz 'd').")
            return

        loaded = 0
        skipped = 0

        for lhd, lhd_block in d_root.items():
            if not isinstance(lhd_block, dict):
                continue
            t_nodes = lhd_block.get("t", {})
            if not isinstance(t_nodes, dict):
                continue

            for node, node_block in t_nodes.items():
                if not isinstance(node_block, dict):
                    continue
                day_map = node_block.get("i", {})
                if not isinstance(day_map, dict):
                    continue

                for day_key, day_block in day_map.items():
                    if not isinstance(day_block, dict):
                        continue
                    interval_map = day_block.get("j", {})
                    if not isinstance(interval_map, dict):
                        continue

                    try:
                        day = int(float(day_key))
                    except Exception:
                        skipped += 1
                        continue

                    for interval_key, val in interval_map.items():
                        try:
                            t = int(float(interval_key))
                            v = float(val)
                        except Exception:
                            skipped += 1
                            continue

                        if v < 0.5:
                            continue

                        idx = (lhd, str(node), day, t)
                        if idx in self.model.Y:
                            self.model.Y[idx].value = 1.0
                            loaded += 1
                        else:
                            skipped += 1

        print(f"OK Warm start Y cargado desde '{y_init_path}': {loaded} valores, {skipped} omitidos")

    def _build_infeasible_logger(self, log_file):
        logger_name = f"infeasible_logger_{id(self)}"
        logger = logging.getLogger(logger_name)
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.FileHandler(log_file, mode="w", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        return logger, handler

    def _configure_solver(self, solvername, gap, timelimit, log_file):
        if solvername == 'glpk':
            solverpath_folder = 'C:\\glpk\\w64'
            if solverpath_folder not in sys.path:
                sys.path.append(solverpath_folder)
            opt = SolverFactory('glpk', tee=True)
            opt.options['mipgap'] = gap
            return opt

        if solvername == 'gurobi':
            self.model.branch_priority = Suffix(direction=Suffix.EXPORT, datatype=Suffix.INT)
            opt = SolverFactory('gurobi', solver_io="python")
            opt.options['OutputFlag'] = 1
            opt.options['LogToConsole'] = 1
            opt.options['MIPGap'] = gap
            opt.options['LogFile'] = log_file
            # Threads NO se fija: estaba en 32 y esta maquina tiene 4 nucleos
            # fisicos / 8 logicos ("Thread count was 32 (of 8 available
            # processors)" en el log): 32 hilos compitiendo por 8 solo agrega
            # cambios de contexto. Sin fijarlo, Gurobi usa los que hay.
            opt.options['Heuristics'] = 0.5
            opt.options['MIPFocus'] = self.mip_focus
            opt.options['Presolve'] = 2
            opt.options['FlowCoverCuts'] = 2
            opt.options['TimeLimit'] = timelimit
            if self.best_obj_stop is not None:
                opt.options['BestObjStop'] = self.best_obj_stop
            if self.improve_start_time is not None:
                # Pasado este tiempo Gurobi cambia a una estrategia de MEJORAR el
                # incumbente (mas heuristicas, menos trabajo sobre la cota). Lo
                # usa la fase monolitica del hibrido: la cota ya viene de afuera
                # (fila obj >= LB), y medido en Mina_modelo a 10 años el solve
                # paso >40 min en el ciclo de cortes de la raiz, en un solo hilo,
                # sin mover ni la cota ni el incumbente.
                opt.options['ImproveStartTime'] = self.improve_start_time
            if self.constraint_rules.mine_system.battery_degradation is not None and not self.mccormick_degradation:
                # n_total_def/n_ciclos_link quedan como bilineales exactos
                # (N_ciclos*n_battery_fleet, N_total*b_bar) -- Gurobi los
                # rechaza sin este flag. Con mccormick_degradation=True esas
                # restricciones no existen (ver
                # ConstraintRules.build_mccormick_degradation_block) y el
                # modelo es MILP puro, sin necesitar NonConvex=2.
                opt.options['NonConvex'] = 2
            return opt

        raise ValueError(f"Solver no soportado: {solvername}")

    def _find_fallback_solver(self):
        for candidate in ['highs', 'cbc', 'glpk']:
            try:
                candidate_opt = SolverFactory(candidate)
                if candidate_opt is not None and candidate_opt.available(exception_flag=False):
                    return candidate
            except Exception:
                continue
        return None

    def limited_infeasible_log(self, model, timeout=60, log_file="infeasible_log.txt"):
        def target():
            print(f"🔍 Checking for infeasible constraints (max {timeout}s)...")
            logger = None
            handler = None
            try:
                logger, handler = self._build_infeasible_logger(log_file)
                log_infeasible_constraints(model, log_expression=True, logger=logger)
            except Exception as e:
                print("WARN Error while logging infeasibilities:", e)
            finally:
                if handler is not None:
                    handler.close()
                if logger is not None:
                    logger.handlers.clear()

        thread = threading.Thread(target=target)
        thread.start()
        thread.join(timeout)

        if thread.is_alive():
            print(f"⏳ Timeout reached ({timeout}s). Stopping infeasible log early.")
            print(f"📄 Partial results (if any) written to {log_file}")
        else:
            print(f"✅ Infeasible log finished. Full results written to {log_file}")

            # Mostrar un resumen en consola (primeras 10 líneas)
            try:
                with open(log_file, "r") as f:
                    lines = f.readlines()
                    print("\n🔝 First 10 infeasible constraints:")
                    for line in lines[:10]:
                        print(line.strip())
                    if len(lines) > 10:
                        print("... (see full log in infeasible_log.txt)")
            except Exception as e:
                print("WARN Could not read log file for summary:", e)

    def solve_model(self, gap, solvername, timelimit=172800, relax_integrality=False,
                    relax_operational=False):
        log_file = self.gurobi_log_path
        if os.path.exists(log_file):
            os.remove(log_file)

        result = None
        model_to_solve = self.model
        if relax_operational:
            # Relajacion PARCIAL, en sitio y antes de cualquier clone: solo las
            # familias operativas. Ver relax_operational_vars.
            relax_operational_vars(self.model)
        if relax_integrality:
            self.original_model = self.model
            model_to_solve = self.model.clone()
            pyo.TransformationFactory('core.relax_integer_vars').apply_to(model_to_solve)
            self.relaxed_model = model_to_solve
            self.model = model_to_solve

        opt = self._configure_solver(solvername, gap, timelimit, log_file)

        # Parada manual (ver make_gurobi_stop_callback). Se borra un STOP que
        # haya quedado de una corrida anterior: si no, la nueva se cortaria a
        # los pocos segundos de arrancar.
        stop_path = stop_file_path(self.output_folder)
        if os.path.exists(stop_path):
            os.remove(stop_path)
            print(f"WARN habia un {STOP_FILENAME} de una corrida anterior: se borro.")
        clear_stop()
        if solvername == 'gurobi':
            # gurobi_direct pasa este atributo tal cual a Model.optimize().
            opt._callback = make_gurobi_stop_callback(stop_path)

        print("Solving opt model...")
        print("   Para cortar a mano CONSERVANDO la solucion, cree este archivo:")
        print(f"     {stop_path}")
        print("   Ctrl+C tambien sirve, pero NO cuando la salida esta piped a Tee-Object.")
        start_time = time.time()

        # --- Manejador de Ctrl+C ---
        # El primero pide parada ORDENADA: deja la bandera que lee el callback,
        # Gurobi corta solo y el flujo sigue hasta el Printer. El segundo fuerza
        # la salida por excepcion, por si el callback no llega a correr (fuera
        # de un solve, durante la construccion del modelo, etc.).
        def pedir_parada(signum, frame):
            if _stop_requested:
                print("\nSegundo Ctrl+C: saliendo por excepcion (puede perderse la solucion).")
                sys.stdout.flush()
                raise KeyboardInterrupt()
            print("\nCtrl+C: parada ordenada pedida, se conserva la mejor solucion. "
                  "(otro Ctrl+C fuerza la salida)")
            sys.stdout.flush()
            request_stop()

        # Registrar el manejador
        old_sigint_handler = signal.signal(signal.SIGINT, pedir_parada)
        
        # --- Bloque de seguridad para interrupción manual ---
        try:
            solve_kwargs = {"tee": True, "load_solutions": True}
            if solvername == 'gurobi' and self.has_warm_start:
                solve_kwargs["warmstart"] = True
            result = opt.solve(model_to_solve, **solve_kwargs)
            self.solution_status = result.solver.termination_condition
            # Cota dual final de Gurobi (BestBd). En --mode hybrid, con la fila
            # obj >= LB puesta, arranca en la cota externa y puede SUPERARLA a
            # medida que Gurobi corta y ramifica; esa es la cota que vale al
            # final, y sin guardarla solo quedaba en gurobi.log.
            lb = getattr(result.problem, "lower_bound", None)
            if lb is not None and lb == lb and lb not in (float("inf"), float("-inf")):
                self.best_bound = float(lb)

        except KeyboardInterrupt:
            # Esto se activa si presionas "Stop" o Ctrl+C
            print("\nIntentando recuperar la mejor solución hasta ahora...")
            self.solution_status = TerminationCondition.maxTimeLimit
            # Forzar escritura del log file
            if os.path.exists(log_file):
                try:
                    with open(log_file, 'a') as f:
                        f.write(f"\n--- Ejecución interrumpida por usuario ---\n")
                    print(f"✅ Log guardado exitosamente en {log_file}")
                except Exception as e:
                    print(f"WARN Error al escribir log: {e}")
        except Exception as e:
            error_text = str(e)
            is_gurobi_license_error = (
                solvername == 'gurobi' and 'license expired' in error_text.lower()
            )

            if is_gurobi_license_error:
                print("WARN La licencia de Gurobi está expirada. Intentando solver alternativo...")
                fallback_solver = self._find_fallback_solver()
                if fallback_solver is None:
                    print("❌ No se encontró solver alternativo disponible (highs/cbc/glpk).")
                    print("   Renueva licencia de Gurobi o instala otro solver MIP.")
                    self.solution_status = TerminationCondition.error
                else:
                    print(f"🔁 Reintentando con solver fallback: {fallback_solver}")
                    try:
                        opt = self._configure_solver(fallback_solver, gap, timelimit, log_file)
                        result = opt.solve(model_to_solve, tee=True, load_solutions=True)
                        self.solution_status = result.solver.termination_condition
                        print(f"✅ Solver fallback ejecutado con estado: {self.solution_status}")
                    except Exception as fallback_error:
                        print(f"❌ Falló también el solver fallback ({fallback_solver}): {fallback_error}")
                        self.solution_status = TerminationCondition.error
            else:
                print(f"WARN Ocurrió un error inesperado: {e}")
                self.solution_status = TerminationCondition.error
        finally:
            # Restaurar el manejador anterior
            signal.signal(signal.SIGINT, old_sigint_handler)

        self.time_total      = time.time() - start_time
        

        condiciones_aceptables = [
            TerminationCondition.optimal,
            TerminationCondition.maxTimeLimit,
            TerminationCondition.feasible,
        ]

        # No confiamos solo en termination_condition para decidir si hay una
        # solución usable: un Ctrl+C interrumpe a Gurobi con status 'aborted'
        # (no está en condiciones_aceptables), pero igual puede traer una
        # solución factible cargada — Pyomo la carga igual (load_solutions=True)
        # y solo emite un warning ("Loading a SolverResults object with an
        # 'aborted' status, but containing a solution"). Evaluamos el
        # objetivo directamente: si tiene valor, hay solución usable sin
        # importar qué termination_condition exacto haya reportado el solver
        # — esto evita el chequeo de infactibilidad (lento e innecesario en
        # un modelo grande) cuando en realidad sí hay una solución factible.
        has_solution = False
        if hasattr(self.model, 'obj'):
            try:
                has_solution = value(self.model.obj) is not None
            except Exception:
                has_solution = False

        if has_solution:
            self.opt_cost_result = value(self.model.obj)
            print(f"✅ Solution time [sec]: {self.time_total:.2f}")
            print(f"📊 Status: {self.solution_status}")
            print("💰 Operation Cost:", self.opt_cost_result)
            if self.solution_status not in condiciones_aceptables:
                print(f"ℹ️ Nota: termination_condition '{self.solution_status}' no está en la lista de "
                      "condiciones esperadas, pero se cargó una solución factible igual (probable "
                      "interrupción manual con incumbente disponible).")

            # --- CÁLCULO DE PRODUCCIÓN TOTAL ---
            #total_prod_val = 0
            #for j in self.model.nodes_set:
            #    prod_expression = self.objective_rules.production_total(self.model, j)
            #    total_prod_val += value(prod_expression)

            #self.total_production = total_prod_val
            #print(f"⛏️  Total production: {self.total_production:,.2f} Ton")
            # -----------------------------------
        else:
            print(f"WARN Termination condition: {self.solution_status}")
            print("WARN No se encontró ninguna solución factible cargada en el modelo.")
            self.limited_infeasible_log(self.model, timeout=60, log_file=self.infeasible_log_path)

        try:
            if 'result' in locals() and hasattr(result.solver, 'relative_gap'):
                self.mip_gap = result.solver.relative_gap
            else:
                self.mip_gap = None
        except:
            self.mip_gap = None
            
        return 0
