import math
import os
import signal
import sys
import time

import pyomo.environ as pyo
from pyomo.environ import value

from src.optimization.decomposition import passes as passes_module
from src.optimization.decomposition.year_block import YearBlockBuilder
from src.optimization.decomposition.cuts import BendersCutManager
from src.optimization.functions import OPERATIONAL_BINARY_VARS
from src.optimization.decomposition.macroblocks import (
    build_macroblocks,
    compute_power_shares,
    split_daily_targets,
)
from src.optimization.decomposition.passes import ForwardPass, BackwardPass, _solve

# Los workers de construccion de bloques (ver _build_blocks) reciben
# mine_system/time_series/autonomous_mode via Pool(initializer=...): en
# 'fork' (default en Linux) eso es gratis -- initargs se hereda por
# copy-on-write al hacer fork(), sin pasar por pickle -- asi que no importa
# que estos objetos no sean serializables. Lo unico que SI viaja por pickle
# entre procesos son los payloads por tarea (year, is_last_year,
# exogenous_stations: livianos) y el YearBlockBuilder ya construido que
# vuelve al proceso principal. Ese YearBlockBuilder contiene reglas Pyomo
# armadas con lambdas/closures locales (year_block.py, functions.py) que el
# modulo estandar `pickle` no soporta -- de ahi que este modulo dependa de
# `multiprocess` (mismo API que la libreria estandar `multiprocessing`, pero
# serializa con `dill`, que si soporta closures) en vez de
# `concurrent.futures`/`multiprocessing` a secas.
#
# El limite de recursion default de Python (1000) no alcanza para que dill
# recorra el grafo de objetos de un YearBlockBuilder ya construido (Pyomo
# encadena referencias component -> parent_block -> model -> ... a lo largo
# de miles de ConstraintData/VarData) -- confirmado con un caso real: revienta
# con RecursionError en el paso de retorno worker -> proceso principal
# ("Error sending result", ver commit que agrego esto) y 5000 alcanzaba para
# el bloque de prueba. 10000 deja margen para escenarios con bloques mas
# grandes (mas dias representativos/año). Hace falta subirlo en AMBOS lados:
# el worker serializa (dill.dumps) el resultado antes de devolverlo, y el
# proceso principal lo deserializa (dill.loads) al recibirlo.
_RECURSION_LIMIT_FOR_DILL = 10000

# Presupuesto por defecto del solve de la cota por relajacion operacional (s).
# Deliberadamente NO se hereda de --solve_timelimit: ver _operational_bound.
OP_BOUND_TIMELIMIT_DEFAULT = 3600

_worker_state = {}


def _init_year_block_worker(mine_system, time_series, autonomous_mode,
                            free_charging=False, free_maintenance=False,
                            pause_scheme='det'):
    sys.setrecursionlimit(_RECURSION_LIMIT_FOR_DILL)
    _worker_state["mine_system"] = mine_system
    _worker_state["time_series"] = time_series
    _worker_state["autonomous_mode"] = autonomous_mode
    _worker_state["free_charging"] = free_charging
    _worker_state["free_maintenance"] = free_maintenance
    _worker_state["pause_scheme"] = pause_scheme


def _build_year_block_task(payload):
    year, is_last_year, exogenous_stations = payload
    return YearBlockBuilder(
        _worker_state["mine_system"], _worker_state["time_series"], year=year,
        is_last_year=is_last_year, exogenous_stations=exogenous_stations,
        autonomous_mode=_worker_state["autonomous_mode"],
        free_charging=_worker_state["free_charging"],
        free_maintenance=_worker_state["free_maintenance"],
        pause_scheme=_worker_state["pause_scheme"],
    )


def infer_exogenous_stations(mine_system, time_series):
    """X exogeno por defecto para modo descompuesto (documento sec. 2.1): se
    construye toda estacion que tenga al menos un LHD asignado en la hoja
    StationAssignment, en TODOS los años del horizonte. La asignacion
    LHD-estacion es estatica (no varia por año, ver Timeseries.
    sample_station_assignment), asi que no hace falta pedirle al usuario que
    la repita a mano en un JSON aparte -- ya esta implicita en los datos de
    entrada."""
    lhds = mine_system.get_system_lhds()
    stations = mine_system.get_system_stations()
    time_series.get_station_assignment(lhds)
    time_series.get_elhd_at_station(stations)
    elhd_per_station = time_series.mapper.get('elhd_per_station', {})
    built = {k: (1 if len(elhd_per_station.get(k, [])) > 0 else 0) for k in stations}
    return {y: dict(built) for y in time_series.years}


class NestedBendersSolver(object):
    """Documento sec. 7-8: bucle completo forward/backward. Construye todos
    los bloques anuales una sola vez (documento sec. 9.2, punto 1) y luego
    itera forward+backward hasta que (UB-LB)/UB <= gap_tol o se alcanza
    max_iter, guardando la MEJOR solucion factible encontrada -- la UB no
    es monotona entre iteraciones (documento sec. 7.1)."""

    def __init__(self, mine_system, time_series, exogenous_stations_by_year=None,
                 gap_tol=0.01, max_iter=20, autonomous_mode=False, solver_kwargs=None,
                 strengthen=False, degradation_cut_mode="mccormick", lagrangean_kwargs=None,
                 block_build_jobs=None, macroblock_forward=False,
                 monolithic_lp_bound=True, capacity_presolve="peak",
                 free_charging=False, free_maintenance=False,
                 pause_scheme='det',
                 strengthen_max_iter=1, accelerate=False, accel_pool_size=5,
                 accel_timelimit=None, history_path=None,
                 operational_bound=False, op_bound_timelimit=None,
                 strengthened_timelimit=300, op_bound_gap=None,
                 polish_each_iter=False, skip_last_backward=False,
                 stabilization="none", stab_center="operational",
                 box_delta_int=1, box_frac_cont=0.25, box_min_cont=1.0,
                 box_delta_int_max=None, stab_free_every=0,
                 max_time_sec=None, t_origen=None, incumbente_inicial=None,
                 lb_inicial=None, output_folder=None, day_warm_start="off",
                 day_solver_overrides=None):
        """
        Parametros portados de battery_swapping_multiaño (2026-10), con el mismo
        significado que alla:

        :param strengthened_timelimit: segundos por MILP lagrangeano del corte
            fortalecido (--strengthen). Cortarlo no invalida el corte: se usa la
            cota dual (BackwardPass._lagrangean_bound).
        :param op_bound_gap: MIPGap de la cota operacional (None = el de
            solver_kwargs). Es una cota: con 1 % se pierde hasta 1 % de LB.
        :param polish_each_iter: despues de cada forward pule la solucion sobre
            el monolitico (enteras fijas, LP de las continuas con todo el
            horizonte a la vista) y compara costos PULIDOS. El forward decide
            miope las continuas que atan años (G_g, H, b_bar, D); en swap, con
            generacion, el pulido bajo el UB 7-12 % por iteracion.
        :param skip_last_backward: la ultima iteracion no corre backward (sus
            cortes no los usa ningun forward).
        :param stabilization: "none" (default) o "box": forward estabilizado con
            Box-step (Göke, Schmidt & Kendziorski, EJOR 2024). Cada año se
            resuelve dentro de una caja alrededor del CENTRO (la mejor
            trayectoria conocida); ver YearBlockBuilder.set_trust_region. Solo
            afecta al UB: los cortes y la LB valen para cualquier estado. En swap
            la caja fija +-1 le gano a la variante level-set y a la caja que se
            agranda (que volvio a oscilar).
        :param stab_center: "operational" (la inversion de la cota operacional,
            requiere operational_bound) o "first" (la primera iteracion va sin
            caja y su trayectoria es el centro).
        :param box_delta_int, box_frac_cont, box_min_cont: tamaño de la caja:
            +-box_delta_int en las enteras; en las continuas (G, H)
            +-max(box_frac_cont*|centro|, box_min_cont).
        :param box_delta_int_max: tope al relajar la caja (None = caja FIJA).
            Si es mayor, se relaja +1 tras 3 pasos serios seguidos.
        :param stab_free_every: cada cuantas iteraciones el forward va SIN caja.
        :param max_time_sec: tope de tiempo de pared, contado desde t_origen. No
            se empieza una iteracion que no alcanza a terminar y se omite el
            backward si despues no queda tiempo para otro forward.
        :param t_origen: instante (time.time()) desde el que corre el tope.
        :param incumbente_inicial: incumbente_respaldo.pkl de una corrida
            anterior (UB, centro, cortes y LB) o carpeta con los JSON de un
            reporte (UB y centro; ver _cargar_incumbente_inicial).
        :param lb_inicial: cota inferior de una corrida anterior del MISMO
            problema; entra por max().
        :param output_folder: carpeta del respaldo .pkl, del log de la cota
            operacional y del pulido por iteracion.
        :param day_warm_start: "off" (default), "first", "always" o
            "fallback": MIP start de cada bloque anual del forward por
            descomposicion en DIAS (ver decomposition/day_blocks.py y
            ForwardPass._solve_year). Heuristica: da UB, nunca LB.
        :param day_solver_overrides: dict con timelimit/gap/jobs de los solves
            diarios (los de los bloques anuales no sirven: un dia solo tiene que
            encontrar un punto).

        :param capacity_presolve: "peak" (default), "all" u "off". Presolve de
            capacidad de subestacion (ver _capacity_presolve): antes de
            iterar, calcula por nave la cota inferior n_ssee_k[k] >= max_y
            n*_y(k) resolviendo el problema auxiliar de cada anio elegido con
            todo el estado heredado libre, y la impone en el bloque del anio
            1 y en el LP monolitico. "peak" resuelve solo el anio de mayor
            meta de produccion (el que gobierna la capacidad); "all" resuelve
            todos los anios y toma el maximo (cota mas fuerte, |K|*|Y| MILP en
            vez de |K|). Es una desigualdad valida, no una heuristica: no
            invalida ni el UB ni el LB.
        :param macroblock_forward: default False (comportamiento de siempre).
            Con True, cada año POSTERIOR al primero se resuelve en la fase
            forward como varios MILP de macrobloque --una nave de carga con
            sus equipos y sus puntos de extraccion cada uno-- en vez de un
            solo MILP del año completo, repartiendo entre macrobloques los
            recursos que comparten: la meta de produccion diaria, la potencia
            de red (p_peak/P_pot) y el aporte de la generacion renovable y del
            almacenamiento (ver decomposition/macroblocks.py).

            Solo el forward: el reparto RESTRINGE el problema del año, de modo
            que la trayectoria sigue siendo factible --la cota superior sigue
            siendo valida-- pero su relajacion lineal sobreestima el costo y
            daria cortes invalidos. La fase backward, que es la que produce
            los cortes y la cota inferior, siempre resuelve el año completo.
            El primer año tampoco se reparte: es el que decide las inversiones
            comunes (P_max_k, G_g, H), que no son separables por nave.
        :param exogenous_stations_by_year: dict {year: {k: 0/1}} -- X fijo
            por año y estacion (documento sec. 2.1; ver decision de diseño
            confirmada en el plan de M0). Si se omite (None), se infiere
            automaticamente de la asignacion LHD-estacion de los datos de
            entrada (infer_exogenous_stations): se construye toda estacion
            con al menos un LHD asignado.
        :param strengthen: default False. Genera el corte desde la relajacion
            LAGRANGEANA del MILP del bloque (con integralidad) en vez de los
            duales del LP relajado, via
            BackwardPass._strengthened_subgradient_cut. Aplica a todas las
            familias de estado "simple" con prev (N_chargers/G/H/D).

            Cual de los cortes de Lara et al. (2018) sec. 5.2.2 se obtiene lo
            decide strengthen_max_iter (ver abajo). Con strengthen=False se usa
            el corte de Benders estandar, ec. (59).

            Sirve cuando la relajacion lineal NO es apretada, que es cuando el
            corte de Benders queda flojo. Si el LP ya es apretado, Lara mide
            que Benders solo es el mas rapido (Fig. 8): el fortalecimiento
            cuesta y aporta poco.

            Es ORTOGONAL a degradation_cut_mode: aquel decide como se trata
            la fisica bilineal de la degradacion, este cuanto se aprieta el
            corte sobre el resto del estado. Se pueden usar juntos.

        :param strengthen_max_iter: default 1. Iteraciones del subgradiente en
            _strengthened_subgradient_cut, y por lo tanto QUE corte se genera
            (Lara et al. 2018, sec. 5.2.2):
              1  -> Strengthened Benders cut, ec. (63): UNA relajacion
                    Lagrangeana resuelta en los duales del LP, sin mejorar los
                    multiplicadores. Cuesta una resolucion extra del MILP del
                    bloque por año y por iteracion del backward.
              >1 -> Lagrangean cut, ec. (62), aproximado por subgradiente
                    truncado: mas ajustado y proporcionalmente mas caro.
            Sin efecto si strengthen=False.

            Estuvo PAUSADO entre el merge 2026-08 y 2026-09, mientras se
            re-evaluaba si el diagnostico original (mu=0 por degeneracion
            del LP bajo "recurso completo garantizado") seguia aplicando
            con G/H en estado "global_once". Se reactivo al confirmarse que
            aquel mu=0 era propio de la instancia 960kW_2dias y no del
            modelo -- ver la CORRECCION en el docstring de
            _strengthened_subgradient_cut. El corte disyuntivo R=0/R=1
            sigue pausado, eso no cambio.
        :param degradation_cut_mode: "mccormick" (default) o "lagrangean" --
            camino usado para el corte del año con datos de
            BatteryDegradation (degradacion_descomposicion_mccormick.md):
            "mccormick" relaja el bilineal N_ciclos*b_bar con la envolvente
            convexa (Camino A) y usa el corte de Benders estandar, barato;
            "lagrangean" mantiene la fisica bilineal EXACTA y genera el
            corte via subgradiente Lagrangeano (Camino B, sec. 4), mas caro
            (varios MIQCP no convexos por año e iteracion) pero sin la
            aproximacion de McCormick. Sin efecto ninguno de los dos si el
            escenario no tiene hoja BatteryDegradation.
            Un tercer camino, "disjunctive" (corte big-M sobre la
            disyuncion R_y=0/R_y=1 del reemplazo de bateria, ver
            BackwardPass._disjunctive_replace_cut), quedo implementado
            pero PAUSADO/no seleccionable: depende de como year_block.py
            modela los estados, y falta revisar si la disyuncion sigue
            bien planteada tras la reestructuracion a "global_once".
            Sigue pausado aunque `strengthen` se haya reactivado -- los
            bloqueos eran distintos.
        :param lagrangean_kwargs: dict opcional con max_iter/eps_gap/
            eps_stall para el subgradiente del Camino B (ver
            BackwardPass._lagrangean_subgradient_cut).
        :param block_build_jobs: cuantos procesos usar para construir los
            bloques anuales EN PARALELO antes de arrancar el loop forward/
            backward (ver _build_blocks). None (default) = min(años,
            cpus disponibles). 1 = secuencial (comportamiento original,
            util para debug ya que corre en el proceso principal). Los
            bloques son independientes entre si (cada uno solo depende de
            mine_system/time_series/su propio año), por eso son
            embarrassingly parallel -- construirlos es Pyomo puro-Python
            (miles de llamadas a `rule=` por indice), CPU-bound y de un
            solo hilo cada uno, sin nada que solapar con el forward/
            backward que viene despues.
        """
        self.mine_system = mine_system
        self.time_series = time_series
        self.years = sorted(time_series.years)
        self.gap_tol = gap_tol
        self.max_iter = max_iter
        self.solver_kwargs = solver_kwargs or {}
        self.strengthen = strengthen
        self.exogenous_stations_by_year = (
            exogenous_stations_by_year if exogenous_stations_by_year is not None
            else infer_exogenous_stations(mine_system, time_series)
        )
        self.autonomous_mode = autonomous_mode
        # Regimen de carga/mantenimiento: mismo recorrido que autonomous_mode,
        # hasta YearBlockBuilder (bloques anuales), el LP monolitico de cota y
        # el modelo de reporte. Sin esto los bloques usarian el regimen
        # restringido con mantenimiento muerto aunque el usuario pida otro, y
        # la descomposicion resolveria un problema distinto al monolitico.
        self.free_charging = free_charging
        self.free_maintenance = free_maintenance
        self.pause_scheme = pause_scheme

        from src.optimization.functions import cohortes_activas
        if macroblock_forward and cohortes_activas():
            # Los macrobloques fijan una capacidad unica de flota por año
            # (macroblocks.coordinate_b_bar); con cohortes no hay tal capacidad.
            raise ValueError("--macroblock_forward no soporta el reemplazo por cohortes "
                             "(ELMO_COHORTES=1)")

        self.blocks = self._build_blocks(block_build_jobs)

        self.cut_manager = BendersCutManager()
        self.macroblock_forward = macroblock_forward
        self.macroblock_blocks, self.fleet_params = (
            self._build_macroblock_blocks() if macroblock_forward else ({}, {})
        )
        self.forward_pass = ForwardPass(
            self.blocks, solver_kwargs=self.solver_kwargs,
            macroblock_blocks=self.macroblock_blocks,
            cut_manager=self.cut_manager, fleet_params=self.fleet_params,
            day_warm_start=day_warm_start,
            day_solver_overrides=day_solver_overrides,
        )
        self.backward_pass = BackwardPass(
            self.blocks, cut_manager=self.cut_manager, solver_kwargs=self.solver_kwargs,
            degradation_cut_mode=degradation_cut_mode, lagrangean_kwargs=lagrangean_kwargs,
            strengthen_max_iter=strengthen_max_iter,
            strengthened_timelimit=strengthened_timelimit,
        )

        self.monolithic_lp_bound = monolithic_lp_bound
        self.lb_monolithic_lp = None
        # Tecnica de aceleracion (Lara et al. 2018, sec. 5.3) -- ver
        # _accelerate_cuts.
        self.accelerate = accelerate
        if accel_pool_size < 1:
            raise ValueError(
                f"accel_pool_size debe ser >= 1, recibido: {accel_pool_size!r}"
            )
        self.accel_pool_size = accel_pool_size
        self.accel_timelimit = accel_timelimit
        self.accel_time = None
        # Ruta donde volcar gap_history despues de CADA iteracion. Sin esto la
        # trayectoria de UB/LB solo existe en stdout y se pierde al cerrar la
        # consola -- justo lo que hace falta para comparar dos corridas
        # iteracion a iteracion, y para mirar el avance de una corrida larga
        # sin tener la consola a mano.
        self.history_path = history_path
        # Cota por relajacion operacional -- ver _operational_bound.
        self.operational_bound = operational_bound
        self.op_bound_timelimit = op_bound_timelimit
        self.lb_operational = None
        if capacity_presolve not in ("peak", "all", "off", None):
            raise ValueError(f"capacity_presolve debe ser 'peak', 'all' u 'off' "
                             f"(recibido {capacity_presolve!r})")
        self.capacity_presolve = capacity_presolve if capacity_presolve != "off" else None
        # {k: cota entera} que dejo el presolve; None si no corrio.
        self.capacity_bounds = None
        # Cota agregada sum_k n_ssee_k >= v, solo si supera la suma de las
        # cotas por nave; None si no corrio o es redundante.
        self.capacity_sum_bound = None
        self.capacity_presolve_time = 0.0

        self.ub = float("inf")
        self.lb = float("-inf")
        self.best_ub = float("inf")
        # Costo con que se elige la mejor solucion: igual a best_ub, salvo con
        # polish_each_iter, donde es el costo PULIDO de esa solucion.
        self.best_cost = float("inf")
        # Error que corto la descomposicion (ver el except de solve); None si ninguno.
        self.error = None
        self.best_solution = None
        self.best_full_solution = None
        self.gap_history = []
        self.iterations_run = 0

        # --- Portado de battery_swapping_multiaño (2026-10) ---
        self.op_bound_gap = op_bound_gap
        self.polish_each_iter = polish_each_iter
        self.skip_last_backward = skip_last_backward
        self.max_time_sec = max_time_sec
        self.t_origen = t_origen
        self.incumbente_inicial = incumbente_inicial
        self.lb_inicial = lb_inicial
        self.output_folder = output_folder
        self.parada_por_tiempo = False
        if stabilization not in ("none", "box", None):
            raise ValueError(f"stabilization debe ser 'none' o 'box' "
                             f"(recibido {stabilization!r})")
        if stab_center not in ("operational", "first"):
            raise ValueError(f"stab_center debe ser 'operational' o 'first' "
                             f"(recibido {stab_center!r})")
        self.stabilization = stabilization if stabilization != "none" else None
        self.stab_center_mode = stab_center
        self.stab_center = None          # {año: estado}; None = aun no hay centro
        self.box_delta_int = int(box_delta_int)
        self.box_frac_cont = float(box_frac_cont)
        self.box_min_cont = float(box_min_cont)
        self.box_delta_int_max = (int(box_delta_int_max) if box_delta_int_max is not None
                                  else self.box_delta_int)
        self.stab_serios_seguidos = 0
        self.stab_free_every = int(stab_free_every)
        self.stab_serious_steps = 0
        self.stab_null_steps = 0

    def _build_blocks(self, block_build_jobs):
        """Construye self.blocks (un YearBlockBuilder por año). Secuencial
        si block_build_jobs == 1 o hay un solo año; en paralelo (Pool de
        `multiprocess`) en caso contrario -- ver comentario junto a
        _worker_state/_init_year_block_worker/_build_year_block_task mas
        arriba sobre por que hace falta `multiprocess` (serializa con dill)
        en vez de `multiprocessing`/`concurrent.futures` a secas."""
        tasks = [
            (y, y == self.years[-1], self.exogenous_stations_by_year[y])
            for y in self.years
        ]

        n_jobs = block_build_jobs
        if n_jobs is None:
            n_jobs = min(len(self.years), os.cpu_count() or 1)

        if n_jobs <= 1 or len(self.years) <= 1:
            return [
                YearBlockBuilder(
                    self.mine_system, self.time_series, year=year,
                    is_last_year=is_last_year, exogenous_stations=exogenous_stations,
                    autonomous_mode=self.autonomous_mode,
                    free_charging=self.free_charging,
                    free_maintenance=self.free_maintenance,
                    pause_scheme=self.pause_scheme,
                )
                for year, is_last_year, exogenous_stations in tasks
            ]

        import multiprocess

        # El proceso principal tambien deserializa (dill.loads) cada
        # resultado dentro de pool.map() -- necesita el mismo limite alto
        # que el worker (ver _RECURSION_LIMIT_FOR_DILL mas arriba).
        sys.setrecursionlimit(_RECURSION_LIMIT_FOR_DILL)

        with multiprocess.Pool(
            processes=n_jobs, initializer=_init_year_block_worker,
            initargs=(self.mine_system, self.time_series, self.autonomous_mode,
                      self.free_charging, self.free_maintenance,
                      self.pause_scheme),
        ) as pool:
            return pool.map(_build_year_block_task, tasks)

    def _build_macroblock_blocks(self):
        """Construye {year: {estacion: YearBlockBuilder}} para los años
        POSTERIORES al primero, y los parametros de flota que necesita la
        coordinacion de la degradacion.

        Se construyen secuencialmente: cada bloque de macrobloque es bastante
        mas chico que el del año completo (una nave, sus equipos y sus nodos),
        y son |K| * (|Y|-1) en total.
        """
        macroblocks = build_macroblocks(self.mine_system, self.time_series, self.years)
        shares = compute_power_shares(
            self.mine_system, self.time_series, macroblocks, self.years
        )
        targets = split_daily_targets(
            self.mine_system, self.time_series, macroblocks, self.years
        )

        print(f"[NestedBenders] descomposicion por macrobloque activada: "
              f"{len(macroblocks)} macrobloques "
              f"({', '.join(f'{k} (cuota {v:.1%})' for k, v in sorted(shares.items()))})")

        fleet_params = {}
        b_max_placeholder = 0.0
        if self.mine_system.battery_degradation is not None:
            ref = self.blocks[0].model
            b_max_placeholder = value(ref.b_max_fleet)
            common = {
                "b_max": value(ref.b_max_fleet),
                "rho_rep": value(ref.replace_capacity_fraction),
                "b_upper": value(ref.B_U),
                "gamma_coef": value(ref.gamma_coef),
            }
            for blk in self.blocks[1:]:
                fleet_params[blk.year] = dict(
                    common, n_elhd=value(blk.model.n_elhd_bd[blk.year])
                )

        blocks_by_year = {}
        for blk in self.blocks[1:]:
            y = blk.year
            per_station = {}
            for station, mb in macroblocks.items():
                per_station[station] = YearBlockBuilder(
                    self.mine_system, self.time_series, year=y,
                    is_last_year=(y == self.years[-1]),
                    exogenous_stations=self.exogenous_stations_by_year[y],
                    autonomous_mode=self.autonomous_mode,
                    free_charging=self.free_charging,
                    free_maintenance=self.free_maintenance,
                    pause_scheme=self.pause_scheme,
                    macroblock={
                        "station": station,
                        "lhds": mb["lhds"],
                        "nodes": mb["nodes"],
                        "share": shares[station],
                        # daily_production compara contra la meta repartida de
                        # este macrobloque, no contra la suma de sus nodos.
                        "daily_target": {y: targets[(station, y)]},
                        # b_bar/R los re-fija el forward en cada iteracion
                        # (dependen del estado heredado): esto es solo el
                        # valor con el que se construye el bloque.
                        "b_bar": b_max_placeholder,
                        "replace": 0,
                    },
                )
            blocks_by_year[y] = per_station

        return blocks_by_year, fleet_params

    def _production_target_by_year(self):
        """Meta anual de produccion, sum_j m_j[j, y], leida del bloque de cada
        anio (mismo parametro que usa ConstraintRules.daily_production)."""
        return {
            blk.year: sum(value(blk.model.m_j[j, blk.year]) for j in blk.model.nodes_set)
            for blk in self.blocks
        }

    def _capacity_presolve(self, verbose=True):
        """Presolve de capacidad de subestacion. Devuelve {k: cota entera} y la
        deja impuesta como cota inferior de n_ssee_k[k] en el bloque del anio 1.

        EL PROBLEMA. n_ssee_k se decide una sola vez para todo el horizonte,
        pero el anio 1 la dimensiona mirando solo su propia demanda, que es la
        mas chica del perfil (2% del pico en la instancia de 3 naves). El
        requerimiento de los anios de mayor produccion viaja hacia atras un
        anio por vez -- el anio 3 corta al 2, el 2 queda infactible y corta al
        1 -- y cada corte de factibilidad reinicia el barrido completo desde el
        anio 1. Medido en carga on board a 6 anios: 9 cortes, 2.060 s.

        LA COTA. Cualquier solucion factible del horizonte tiene que servirle a
        todos los anios, asi que

            n_ssee_k[k]  >=  max_y  n*_y(k),
            n*_y(k) = min { n_ssee_k[k] : anio y factible, estado heredado libre }

        El auxiliar es una relajacion del anio en contexto (ver
        YearBlockBuilder.capacity_presolve_mode), asi que n*_y(k) es cota
        inferior de lo que el anio necesita de verdad y la desigualdad es
        valida para el problema completo con X exogena: se puede imponer en el
        anio 1 sin invalidar el UB ni el LB, y sirve tambien para apretar el LP
        monolitico (la inversion en subestacion sube en la relajacion).

        Se usa la cota dual del MILP, ceil(ObjBound): valida aunque el solve se
        corte por tiempo, y como el objetivo es una entera sin coeficientes
        Gurobi termina apenas ObjBound > incumbente - 1.

        FUERZA. Con el heredado libre el anio elige la combinacion que minimiza
        n_ssee_k (mas cargadores, bateria nueva...), asi que la cota puede
        quedar por debajo de lo que el forward termina comprando. Se mide al
        final de solve() comparandola contra el n_ssee_k elegido.

        COTA AGREGADA. Ademas de los minimos por nave se resuelve, por anio,
        min sum_k n_ssee_k[k] con el mismo auxiliar, y se impone
        sum_k n_ssee_k[k] >= max_y de ese minimo. Es el complemento de los
        minimos por nave: las naves se acoplan por la meta diaria total, asi
        que "una u otra nave necesita un modulo mas" da minimo 0 en cada una
        por separado y si aparece en la suma. Medido en swap (160kW_2dias, 2
        anios): el unico corte de factibilidad del forward era exactamente
        n_2 + n_3 >= 1, invisible para las cotas por nave (1,0,0).

        QUE ANIOS. "peak": solo el de mayor meta de produccion, que es el que
        gobierna la capacidad; cuesta |K|+1 MILP de un anio. "all": todos,
        (|K|+1)*|Y| MILP, cota mas fuerte.
        """
        targets = self._production_target_by_year()
        if self.capacity_presolve == "peak":
            peak = max(targets, key=targets.get)
            selected = [blk for blk in self.blocks if blk.year == peak]
        else:
            selected = list(self.blocks)

        if verbose:
            perfil = "  ".join(f"{y}:{t:,.0f}" for y, t in sorted(targets.items()))
            print(f"[NestedBenders] presolve de capacidad ({self.capacity_presolve}): "
                  f"meta por anio {perfil}")
            print(f"[NestedBenders] presolve de capacidad: anios "
                  f"{[blk.year for blk in selected]}, modulos de {self._ssee_step():,.0f} kW")
            sys.stdout.flush()

        stations = list(self.blocks[0].model.stations_set)
        bounds = {k: 0 for k in stations}
        argmax_year = {k: None for k in stations}
        sum_bound, sum_year = 0, None
        for blk in selected:
            t0 = time.time()
            with blk.capacity_presolve_mode(None) as aux:
                result = _solve(aux, label=f"presolve capacidad y={blk.year} suma",
                                load_solutions=False, **self.solver_kwargs)
            dual = result.problem.lower_bound
            if dual is None:
                raise RuntimeError(
                    f"el presolve de capacidad del anio {blk.year} (suma) no devolvio "
                    f"cota dual ({result.solver.termination_condition})"
                )
            v_min = max(0, int(math.ceil(dual - 1e-6)))
            if verbose:
                primal = result.problem.upper_bound
                primal_tag = f"{primal:.3f}" if primal is not None else "sin incumbente"
                print(f"[NestedBenders] presolve capacidad  anio {blk.year}  suma: "
                      f"sum n_ssee_k >= {v_min}  (dual {dual:.4f}, primal {primal_tag}, "
                      f"{time.time() - t0:.0f}s)")
                sys.stdout.flush()
            if v_min > sum_bound:
                sum_bound, sum_year = v_min, blk.year
            for k in stations:
                if not self.exogenous_stations_by_year[blk.year].get(k, 0):
                    continue  # nave cerrada ese anio: n*_y(k) = 0, trivial
                t0 = time.time()
                with blk.capacity_presolve_mode(k) as aux:
                    result = _solve(aux, label=f"presolve capacidad y={blk.year} {k}",
                                    load_solutions=False, **self.solver_kwargs)
                dual = result.problem.lower_bound
                primal = result.problem.upper_bound
                if dual is None:
                    raise RuntimeError(
                        f"el presolve de capacidad del anio {blk.year}, nave {k}, "
                        f"no devolvio cota dual ({result.solver.termination_condition})"
                    )
                n_min = max(0, int(math.ceil(dual - 1e-6)))
                if verbose:
                    primal_tag = f"{primal:.3f}" if primal is not None else "sin incumbente"
                    print(f"[NestedBenders] presolve capacidad  anio {blk.year}  {k}: "
                          f"n_ssee_k >= {n_min}  (dual {dual:.4f}, primal {primal_tag}, "
                          f"{time.time() - t0:.0f}s)")
                    sys.stdout.flush()
                if n_min > bounds[k]:
                    bounds[k] = n_min
                    argmax_year[k] = blk.year

        first = self.blocks[0].model
        for k, n_min in bounds.items():
            var = first.n_ssee_k[k]
            if var.lb is None or n_min > var.lb:
                var.setlb(n_min)
        # La agregada solo si dice algo mas que la suma de las cotas por nave.
        self.capacity_sum_bound = sum_bound if sum_bound > sum(bounds.values()) else None
        if self.capacity_sum_bound is not None:
            first.presolve_capacity_sum = pyo.Constraint(
                expr=sum(first.n_ssee_k[k] for k in stations) >= self.capacity_sum_bound
            )
        if verbose:
            resumen = "  ".join(
                f"{k}: >= {n} ({n * self._ssee_step():,.0f} kW, anio {argmax_year[k]})"
                for k, n in sorted(bounds.items())
            )
            print(f"[NestedBenders] presolve de capacidad: cotas impuestas al anio "
                  f"{self.blocks[0].year}: {resumen}")
            if self.capacity_sum_bound is not None:
                print(f"[NestedBenders] presolve de capacidad: cota agregada "
                      f"sum n_ssee_k >= {self.capacity_sum_bound} (anio {sum_year}; "
                      f"las cotas por nave suman {sum(bounds.values())})")
            else:
                print(f"[NestedBenders] presolve de capacidad: la cota agregada "
                      f"({sum_bound}) no agrega nada sobre las cotas por nave")
        return bounds

    @staticmethod
    def _ssee_step():
        from src.optimization.functions import P_SSEE_STEP
        return P_SSEE_STEP

    def _report_capacity_bound_strength(self):
        """Fuerza del presolve: la cota contra lo que el forward compro."""
        if self.capacity_bounds is None or self.best_solution is None:
            return
        chosen = self.best_solution[self.blocks[0].year].get("n_ssee_k", {})
        partes = []
        for k, n_min in sorted(self.capacity_bounds.items()):
            n_sol = chosen.get(k)
            if n_sol is None:
                continue
            n_sol = int(round(n_sol))
            tag = "ajustada" if n_sol == n_min else f"floja por {n_sol - n_min}"
            partes.append(f"{k}: cota {n_min}, elegido {n_sol} ({tag})")
        print(f"[NestedBenders] presolve de capacidad, fuerza de la cota: "
              f"{'; '.join(partes)}")

    def _monolithic_lp_bound(self):
        """Cota inferior adicional: el valor optimo de la relajacion lineal del
        modelo monolitico COMPLETO, calculado una sola vez antes de iterar.

        Es valida por construccion y es independiente de los cortes, asi que se
        toma el maximo con la que produce el backward. Las dos no estan
        ordenadas: al acumular cortes, alpha_1 converge por abajo a Phi^LP_2,
        que contiene alpha_2 convergiendo a Phi^LP_3, etc., y como el estado
        separa exactamente los anios esa recursion converge PRECISAMENTE a la
        relajacion lineal del monolitico -- o sea que el backward aproxima desde
        abajo, iteracion a iteracion, el numero que esta funcion da directo.
        Cualquier corte valido solo para el casco entero puede superarla.

        Medido en la rama battery_swapping_multianio (instancia de 1 nave, 2
        anios): la cota sale en 9 s y deja el gap de la primera iteracion en
        26.97%, contra 95.32% sin ella; en 10 iteraciones el backward no la
        supero nunca.

        Se construye con mccormick_degradation=True: con el bilineal exacto el
        modelo no es un LP y su relajacion no seria resoluble como tal. La
        envolvente de McCormick es una RELAJACION del bilineal, asi que su
        optimo sigue siendo una cota inferior valida -- y ademas es la misma
        formulacion que usan los bloques anuales, con lo que la cota queda en la
        misma base que el UB del forward.

        exogenous_stations puesto -- y SIN years_override -- conserva las
        restricciones de acumulacion del monolitico.

        CORRECCION 2026-09-24: una version anterior de este docstring decia que
        con exogenous_stations la cota "deja fuera el costo de apertura de
        naves". Es FALSO y llevaba a creer que esta cota y la del monolitico
        estaban en bases distintas. ObjectiveRules.total_cost suma
        station_constant_cost, que con X exogeno aporta
        station_cost_k * X[k, primer_anio] descontado; y en ese caso
        inversion_cost apaga su propio termino de estacion. Con X endogeno es al
        reves. Las dos bases incluyen el costo de apertura, exactamente una vez.

        Lo que SI difiere respecto del monolitico resuelto con `--mode
        monolithic`: aca la degradacion va con McCormick (necesario para que sea
        un LP) y X es exogeno. Al comparar cotas entre los dos, el residuo de
        McCormick es el confundidor que queda.

        Construye el monolitico entero, que es el gasto de memoria que la
        descomposicion evita: en horizontes largos puede no entrar. Cualquier
        fallo se reporta y la corrida sigue sin esta cota.
        """
        import pyomo.environ as pyo
        from pyomo.environ import SolverFactory, TransformationFactory
        from pyomo.opt import TerminationCondition

        model = self._build_monolithic_model()
        TransformationFactory("core.relax_integer_vars").apply_to(model)

        opt = SolverFactory("gurobi", solver_io="python")
        opt.options["OutputFlag"] = 0
        opt.options["TimeLimit"] = self.solver_kwargs.get("timelimit", 900)
        result = opt.solve(model, load_solutions=True)
        if result.solver.termination_condition != TerminationCondition.optimal:
            # Sin optimo probado no hay cota confiable: para un LP cortado por
            # tiempo la cota valida es la dual, que este backend no expone.
            raise RuntimeError(
                f"LP monolitico sin optimo probado "
                f"({result.solver.termination_condition})"
            )
        return pyo.value(model.obj)

    def _build_monolithic_model(self):
        """Monolitico COMPLETO como ConcreteModel, sin resolver y sin relajar.

        Compartido por _monolithic_lp_bound (que le aplica relax_integer_vars y
        lo resuelve como LP para la cota inferior) y por _accelerate_cuts (que
        relaja solo las binarias operacionales y lo resuelve como MILP chico
        para obtener los x_hat de la tecnica de aceleracion). Ver los docstrings
        de ambos para por que mccormick_degradation=True y exogenous_stations."""
        import pyomo.environ as pyo

        from src.optimization.functions import (
            BoundRules, ConstraintRules, ObjectiveRules, OptParameters, OptSets,
        )  # noqa: F401  (OPERATIONAL_BINARY_VARS se importa arriba del modulo)

        exo_flat = {
            (k, y): v
            for y, per_station in self.exogenous_stations_by_year.items()
            for k, v in per_station.items()
        }
        common = dict(exogenous_stations=exo_flat)

        model = pyo.ConcreteModel(name="MonoliticoLP")
        OptSets(self.mine_system, self.time_series,
                autonomous_mode=self.autonomous_mode,
                free_maintenance=self.free_maintenance, pause_scheme=self.pause_scheme, **common).build_sets(model)
        OptParameters(self.mine_system, self.time_series, **common).build_parameters(model)
        BoundRules(self.mine_system, self.time_series, **common).build_all_variables(model)
        ConstraintRules(self.mine_system, self.time_series,
                        mccormick_degradation=True,
                        free_charging=self.free_charging,
                        free_maintenance=self.free_maintenance,
                        pause_scheme=self.pause_scheme,
                        **common).build_all_constraints(model)
        model.obj = pyo.Objective(
            rule=ObjectiveRules(self.mine_system, self.time_series, **common).total_cost,
            sense=pyo.minimize,
        )
        if self.capacity_bounds:
            # Desigualdad valida del problema completo (ver _capacity_presolve):
            # aprieta la relajacion sin cambiar de problema. Es la unica cota
            # del backward que no se estanca en el LP puro (sec. 5.1 del
            # contexto): la inversion en subestacion sube directo en el LB.
            for k, n_min in self.capacity_bounds.items():
                model.n_ssee_k[k].setlb(n_min)
            if self.capacity_sum_bound is not None:
                model.presolve_capacity_sum = pyo.Constraint(
                    expr=sum(model.n_ssee_k[k] for k in model.stations_set)
                    >= self.capacity_sum_bound
                )
        return model

    def _dump_history(self):
        """Vuelca la trayectoria a self.history_path. Se llama despues de cada
        iteracion, asi que el archivo sirve para seguir una corrida en curso.

        Escribe a un temporal y renombra: si alguien lee el archivo justo
        mientras se escribe, ve la version anterior completa y no un JSON
        truncado.

        Nunca levanta: perder el historial no puede tumbar la resolucion."""
        if not self.history_path:
            return
        import json
        import os
        try:
            os.makedirs(os.path.dirname(self.history_path) or ".", exist_ok=True)
            payload = {
                "lb_monolithic_lp": self.lb_monolithic_lp,
                "lb_operational": self.lb_operational,
                "capacity_bounds": self.capacity_bounds,
                "capacity_presolve_time_sec": self.capacity_presolve_time,
                "accel_time_sec": self.accel_time,
                "strengthen": self.strengthen,
                "strengthen_max_iter": getattr(
                    self.backward_pass, "strengthen_max_iter", None),
                "accelerate": self.accelerate,
                "accel_pool_size": self.accel_pool_size,
                "degradation_cut_mode": self.backward_pass.degradation_cut_mode,
                "max_iter": self.max_iter,
                "gap_tol": self.gap_tol,
                "best_ub": None if self.best_ub == float("inf") else self.best_ub,
                "lb": None if self.lb == float("-inf") else self.lb,
                "feasibility_cuts": self.forward_pass.feasibility_cuts_added,
                "gap_history": self.gap_history,
            }
            tmp = self.history_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, default=str)
            os.replace(tmp, self.history_path)
        except Exception as exc:
            print(f"[NestedBenders] no se pudo escribir el historial "
                  f"({type(exc).__name__}: {exc}) -- se sigue.")

    def _operational_bound(self):
        """Cota inferior por RELAJACION OPERACIONAL: optimo del monolitico con
        las binarias operacionales relajadas a continuas (ver
        OPERATIONAL_BINARY_VARS) y las de INVERSION enteras.

        Relajar integralidad solo agranda el factible, asi que el optimo del
        relajado acota por abajo al original. A diferencia de la relajacion
        lineal completa, esta conserva la combinatoria de la inversion -- que
        es donde vive casi toda la cota.

        Medido en P_red_gen_bat, 10 anios, McCormick (2026-09-24):

            cota LP completa   1.593.858,58   gap del incumbente 26,64%
            cota operacional   2.146.169,22   gap del incumbente  1,22%

        o sea +34,65% de cota, en 34,5 minutos, sobre un modelo que como MILP
        completo estuvo 9h20m sin encontrar un solo incumbente. El salto es
        posible porque quedan ~51 enteras (X, Delta_X, N_chargers,
        Delta_N_chargers, n_ssee_k, R) en vez de ~460.851.

        Devuelve la COTA DUAL, no el valor objetivo: el incumbente del modelo
        relajado tiene variables operacionales fraccionarias, no es factible
        para el original y no acota nada. Confundirlos daria una "cota" por
        encima del optimo verdadero.
        """
        import pyomo.environ as pyo
        from pyomo.environ import SolverFactory
        from pyomo.opt import TerminationCondition

        model = self._build_monolithic_model()
        relajadas = 0
        for var_name in OPERATIONAL_BINARY_VARS:
            comp = getattr(model, var_name, None)
            if comp is None:
                continue
            for vd in comp.values():
                if vd.is_integer() or vd.is_binary():
                    vd.domain = pyo.UnitInterval
                    relajadas += 1

        opt = SolverFactory("gurobi", solver_io="python")
        # Con OutputFlag=0 este solve es MUDO hasta una hora y media, y no hay
        # forma de saber si avanza. Se deja el log de Gurobi en un archivo
        # propio para poder seguir el BestBd, que es justamente la cota que se
        # esta calculando (portado de battery_swapping_multiaño).
        if self.output_folder:
            os.makedirs(self.output_folder, exist_ok=True)
            opt.options["OutputFlag"] = 1
            opt.options["LogFile"] = os.path.join(self.output_folder, "op_bound_gurobi.log")
            opt.options["LogToConsole"] = 0
        else:
            opt.options["OutputFlag"] = 0
        # Timelimit PROPIO, no heredado de solver_kwargs["timelimit"]: aquel es
        # el tope por resolucion de UN bloque anual (default 600 s) y no tiene
        # relacion con un solve de escala monolitica. Con 600 s, la medicion de
        # P_red_gen_bat (que tardo 2.068 s) se habria cortado a mitad de camino.
        #
        # Como dimensionarlo en general: cada nodo cuesta un LP del modelo
        # COMPLETO -- el modelo no se achica, solo su integralidad -- y el
        # numero de nodos crece con las enteras de INVERSION, que son pocas
        # (|naves| x |anios| x unas pocas familias). En la unica instancia
        # medida el solve entero tardo ~40x el LP de raiz (2.068 s contra
        # 52 s). Un presupuesto de 40-60x el LP de raiz es un punto de partida
        # razonable; OP_BOUND_TIMELIMIT_DEFAULT cubre ese rango para modelos
        # cuyo LP de raiz este por debajo del minuto y medio.
        #
        # No es critico acertarle: la cota DEGRADA CON GRACIA. Si corta por
        # tiempo, el dual bound de ese momento sigue siendo una cota inferior
        # valida, solo que mas floja. A diferencia de buscar un incumbente,
        # cortar temprano nunca deja las manos vacias.
        opt.options["TimeLimit"] = (
            self.op_bound_timelimit if self.op_bound_timelimit is not None
            else OP_BOUND_TIMELIMIT_DEFAULT
        )
        # El gap es el knob que de verdad controla la CALIDAD de la cota: con
        # MIPGap=g el dual bound queda dentro de g del optimo del relajado. El
        # timelimit es solo la red de seguridad. --op_bound_gap lo fija aparte
        # del gap de los bloques: en swap, con 1e-4 la cota sale casi exacta.
        opt.options["MIPGap"] = (self.op_bound_gap if self.op_bound_gap is not None
                                 else self.solver_kwargs.get("gap", 0.01))
        result = opt.solve(model, load_solutions=False)
        cond = result.solver.termination_condition
        if cond not in (TerminationCondition.optimal, TerminationCondition.maxTimeLimit,
                        TerminationCondition.feasible):
            raise RuntimeError(f"relajacion operacional sin cota utilizable ({cond})")

        # La cota dual: ObjBound de Gurobi. Vale tanto si cerro como si corto
        # por tiempo -- en los dos casos es una cota inferior valida.
        gmodel = getattr(opt, "_solver_model", None)
        cota = getattr(gmodel, "ObjBound", None) if gmodel is not None else None
        if cota is None:
            cota = getattr(result.problem, "lower_bound", None)
        if cota is None:
            raise RuntimeError("no se pudo leer la cota dual de la relajacion operacional")

        # La INVERSION de su incumbente (entera: solo se relajo la operacion)
        # sirve de centro inicial para el forward estabilizado. No es una
        # solucion factible del original -- la operacion es fraccionaria --,
        # pero para centrar la caja alcanza con que la inversion sea razonable.
        trayectoria = None
        try:
            model.solutions.load_from(result)
            trayectoria = self._state_from_model(model, getter=pyo.value)
        except Exception as exc:
            print(f"[NestedBenders] la cota operacional no dejo solucion para "
                  f"centrar la estabilizacion ({type(exc).__name__}: {exc})")
        return float(cota), relajadas, trayectoria

    def _accelerate_cuts(self, verbose=True):
        """Tecnica de aceleracion de Lara et al. (2018), sec. 5.3.

        En la iteracion 1 el bloque del año 1 no tiene ningun corte: su alpha
        esta en la cota trivial, o sea que el año 1 cree que el futuro es
        gratis y elige la inversion mas barata. Esa decision se arrastra por
        todo el forward y recien la iteracion 2 empieza a corregirla -- "Benders
        decomposition and its variants can oscillate wildly during initial
        iterations when the cost-to-go approximation of future stages is poor"
        (sec. 5.3).

        El arreglo es pre-generar cortes ANTES del primer forward, en puntos de
        estado plausibles. Los cortes los produce el backward REAL sobre los
        bloques reales, asi que son validos por construccion: esto no puede
        invalidar ni el UB ni el LB, solo puebla la lista de cortes.

        Los puntos salen de un modelo AGREGADO: el monolitico con las binarias
        operacionales relajadas (ver _ACCEL_OPERATIONAL_VARS) y las de inversion
        enteras. Queda con decenas de enteras en vez de ~460k, asi que se
        resuelve en minutos, y como ve el horizonte completo de una vez sabe el
        compromiso entre invertir temprano y pagar despues -- que es
        exactamente lo que al año 1 le falta. Su error de aproximacion no cuesta
        nada mas que cortes iniciales algo mas flojos.

        Con accel_pool_size > 1 se usa el solution pool de Gurobi para sacar
        varias soluciones distintas del agregado y pre-generar cortes en cada
        una (sec. 5.3: "the larger the number of solutions used, the better the
        representation of the original model, but the longer it takes").

        Devuelve cuantos puntos se usaron. Cualquier fallo se reporta y la
        corrida sigue sin aceleracion.
        """
        import pyomo.environ as pyo
        from pyomo.environ import SolverFactory
        from pyomo.opt import TerminationCondition

        model = self._build_monolithic_model()

        relajadas = 0
        for var_name in OPERATIONAL_BINARY_VARS:
            comp = getattr(model, var_name, None)
            if comp is None:
                continue
            for vd in comp.values():
                if vd.is_integer() or vd.is_binary():
                    vd.domain = pyo.UnitInterval
                    relajadas += 1
        if verbose:
            print(f"[NestedBenders] aceleracion: modelo agregado con "
                  f"{relajadas:,} binarias operacionales relajadas")
            sys.stdout.flush()

        opt = SolverFactory("gurobi", solver_io="python")
        opt.options["OutputFlag"] = 0
        opt.options["TimeLimit"] = (
            self.accel_timelimit
            if self.accel_timelimit is not None
            else self.solver_kwargs.get("timelimit", 900)
        )
        opt.options["MIPGap"] = self.solver_kwargs.get("gap", 0.01)
        if self.accel_pool_size > 1:
            # PoolSearchMode=2: busca las n MEJORES soluciones, no soluciones
            # cualesquiera que aparezcan por el camino.
            opt.options["PoolSearchMode"] = 2
            opt.options["PoolSolutions"] = self.accel_pool_size

        result = opt.solve(model, load_solutions=True)
        cond = result.solver.termination_condition
        if cond not in (TerminationCondition.optimal, TerminationCondition.maxTimeLimit,
                        TerminationCondition.feasible):
            raise RuntimeError(f"modelo agregado sin solucion utilizable ({cond})")

        gmodel = getattr(opt, "_solver_model", None)
        var_map = getattr(opt, "_pyomo_var_to_solver_var_map", None)
        n_pool = 1
        if gmodel is not None and self.accel_pool_size > 1:
            n_pool = max(1, min(int(getattr(gmodel, "SolCount", 1)), self.accel_pool_size))

        puntos = []
        for n in range(n_pool):
            if n == 0:
                # load_solutions=True ya dejo la mejor cargada en Pyomo.
                puntos.append(self._state_from_model(model, getter=pyo.value))
            else:
                gmodel.Params.SolutionNumber = n
                puntos.append(self._state_from_model(
                    model, getter=lambda vd: var_map[vd].Xn))

        for n, x_hat in enumerate(puntos, start=1):
            if verbose:
                print(f"[NestedBenders] aceleracion: pre-Backward en el punto "
                      f"{n}/{len(puntos)} del modelo agregado...")
                sys.stdout.flush()

            # BackwardPass.run NO fija el heritage: en el loop normal se apoya
            # en que el forward de esa iteracion ya lo dejo puesto en cada
            # bloque. Aca no hubo forward, asi que hay que fijarlo a mano, y es
            # obligatorio: el corte de Benders es
            # Phi(x) >= Phi^LP(x_hat) + mu*(x_hat - x), con Phi^LP y mu leidos
            # del bloque relajado EN x_hat. Si el bloque se relajara en otro
            # punto, el corte quedaria anclado en x_hat con coeficientes de un
            # punto distinto -- invalido.
            for i in range(1, len(self.blocks)):
                self.blocks[i].set_heritage(x_hat[self.blocks[i - 1].year])

            # strengthen=False a proposito, aunque el loop principal use
            # --strengthen: el fortalecido toma su target de
            # value(child.model.obj), el MILP del bloque resuelto por el forward
            # de la iteracion, que aca no existe. Con cortes de Benders el
            # pre-Backward solo resuelve LPs (|años| por punto) en vez de MILPs.
            # Es tambien lo que uso el paper en su version acelerada: las dos
            # curvas ganadoras de las Fig. 8 y 9 son "Accelerated Nested
            # Decomposition with Benders cuts".
            lb_pre = self.backward_pass.run(
                x_hat, iteration=0, verbose=verbose,
                current_ub=None, current_lb=None, strengthen=False,
            )
            # LB_k es la relajacion del año 1 con los cortes acumulados. El año
            # 1 no hereda estado, asi que esa cota es valida venga de donde
            # venga el x_hat: se aprovecha.
            if lb_pre is not None:
                self.lb = max(self.lb, lb_pre)

        return len(puntos)

    def _state_from_model(self, model, getter):
        """x_hat_by_year = {año: {estado: valor o {idx: valor}}} leido de un
        modelo MONOLITICO ya resuelto, en el mismo formato que produce
        YearBlockBuilder.extract_state para un bloque.

        `getter` recibe el VarData y devuelve su valor: pyo.value para la
        solucion cargada en Pyomo, o una lectura de .Xn del pool de Gurobi.

        Los estados "global_once" (G, H) no llevan indice de año en el modelo,
        igual que en extract_state."""
        x_hat_by_year = {}
        for blk in self.blocks:
            y = blk.year
            estado = {}
            for link in blk.state_links:
                var = getattr(model, link["state_var"])
                go = link.get("kind") == "global_once"
                if link["index_set"] is None:
                    estado[link["state"]] = getter(var if go else var[y])
                else:
                    estado[link["state"]] = {
                        idx: getter(var[idx] if go else var[idx, y])
                        for idx in link["index_set"]
                    }
            x_hat_by_year[y] = estado
        return x_hat_by_year

    # ------------------------------------------------------------------ #
    # Respaldo y reanudacion (portado de battery_swapping_multiaño)
    # ------------------------------------------------------------------ #
    RESPALDO = "incumbente_respaldo.pkl"

    def _guardar_respaldo(self, k, verbose=True):
        """Guarda el incumbente y los cortes en <output_folder>/
        incumbente_respaldo.pkl cada vez que mejora y al cierre de cada
        iteracion. Un crash nativo (violacion de acceso, corte de luz) se lleva
        todo lo que no este en disco, y el reporte solo se escribe al final.
        --incumbente_inicial acepta este .pkl para retomar."""
        if not self.output_folder:
            return
        import pickle
        try:
            os.makedirs(self.output_folder, exist_ok=True)
            ruta = os.path.join(self.output_folder, self.RESPALDO)
            tmp = ruta + ".tmp"
            with open(tmp, "wb") as f:
                pickle.dump({"iteracion": k, "best_cost": self.best_cost,
                             "best_ub": self.best_ub, "best_solution": self.best_solution,
                             "best_full_solution": self.best_full_solution,
                             # Cortes (optimalidad y factibilidad) con todo lo
                             # necesario para rearmarlos: año padre, Phi, mu y
                             # el ancla x_hat (ver BendersCutManager.history).
                             "cortes": list(self.cut_manager.history),
                             "lb": self.lb}, f,
                            protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, ruta)
            if verbose:
                print(f"[NestedBenders] k={k}: incumbente {self.best_cost:,.2f} y "
                      f"{len(self.cut_manager.history)} cortes respaldados en {ruta}")
        except Exception as exc:
            print(f"[NestedBenders] no se pudo respaldar el incumbente "
                  f"({type(exc).__name__}: {exc})")

    def _cargar_respaldo(self, ruta, verbose=True):
        """Retoma desde un incumbente_respaldo.pkl: incumbente (UB), centro de
        la caja, cortes y LB. Los cortes siguen siendo validos: acotan por abajo
        el costo futuro del mismo modelo (o de uno que solo gano desigualdades
        validas desde entonces, que lo sube). Solo valen si el problema es el
        MISMO: datos, horizonte, dias y regimen."""
        import pickle
        with open(ruta, "rb") as f:
            r = pickle.load(f)
        self.best_full_solution = r["best_full_solution"]
        self.best_solution = r["best_solution"]
        self.best_cost = self.ub = r["best_cost"]
        self.best_ub = r["best_ub"]
        self.stab_center = r["best_solution"]
        if r.get("lb") is not None and r["lb"] > float("-inf"):
            self.lb = max(self.lb, r["lb"])
        por_año = {blk.year: blk for blk in self.blocks}
        n_opt = n_fact = 0
        for c in r.get("cortes", []):
            padre = por_año.get(c["parent_year"])
            if padre is None:
                continue
            if str(c.get("kind", "")).startswith("feasibility"):
                self.cut_manager.add_feasibility_cut(padre, c["v_hat"], c["mu"],
                                                     c["x_hat_base"], c.get("iteration"))
                n_fact += 1
            else:
                self.cut_manager.add_cut(padre, c["phi_lp"], c["mu"], c["x_hat_base"],
                                         c.get("iteration"))
                n_opt += 1
        if verbose:
            print(f"[NestedBenders] incumbente inicial del respaldo {ruta} (iteracion "
                  f"{r['iteracion']}): {r['best_cost']:,.2f} -> UB, centro de la caja; "
                  f"{n_opt} cortes de optimalidad y {n_fact} de factibilidad rearmados")
        return r["best_cost"]

    def _cargar_incumbente_inicial(self, carpeta, verbose=True):
        """Carga la solucion de una corrida anterior (los JSON de su reporte)
        como punto de partida: incumbente (UB) y centro de la caja desde la
        iteracion 1. Los JSON omiten los ceros: las enteras sin valor van a 0 y
        despues se PULE (enteras fijas, LP de las continuas) sobre el
        monolitico, con el mismo regimen que los bloques. El costo pulido es la
        UB de partida."""
        from pyomo.environ import SolverFactory
        from pyomo.core.expr.visitor import identify_variables
        from pyomo.opt import TerminationCondition

        from src.optimization.opt_model import OptModel

        t0 = time.time()
        destino = os.path.join(self.output_folder or ".", "_incumbente_inicial")
        om = OptModel(self.mine_system, self.time_series, destino,
                      init_solution_folder=carpeta, autonomous_mode=self.autonomous_mode,
                      mccormick_degradation=True, free_charging=self.free_charging,
                      free_maintenance=self.free_maintenance,
                      pause_scheme=self.pause_scheme)
        m = om.model
        usadas = set()
        for c in m.component_data_objects(pyo.Constraint, active=True):
            usadas.update(id(v) for v in identify_variables(c.body))
        fijadas = []
        for v in m.component_data_objects(pyo.Var):
            if id(v) in usadas and not v.fixed and not v.is_continuous():
                v.fix(int(round(v.value)) if v.value is not None else 0)
                fijadas.append(v)
        opt = SolverFactory("gurobi", solver_io="python")
        opt.options["OutputFlag"] = 0
        opt.options["TimeLimit"] = 1800
        try:
            res = opt.solve(m, load_solutions=False)
            if res.solver.termination_condition != TerminationCondition.optimal:
                raise RuntimeError(f"el incumbente de {carpeta} no es factible al pulirlo "
                                   f"({res.solver.termination_condition})")
            m.solutions.load_from(res)
        finally:
            for v in fijadas:
                v.unfix()
        costo = float(value(m.obj))

        completa = {}
        for comp in m.component_objects(pyo.Var, active=True):
            if comp.is_indexed():
                completa[comp.name] = {idx: vd.value for idx, vd in comp.items()
                                       if vd.value is not None}
            elif comp.value is not None:
                completa[comp.name] = comp.value
        # El mismo diccionario para todos los años: cada bloque se queda con
        # sus indices.
        self.best_full_solution = {y: completa for y in self.years}
        self.best_cost = self.best_ub = self.ub = costo
        self.stab_center = self._state_from_model(m, getter=pyo.value)
        self.best_solution = self.stab_center
        if verbose:
            print(f"[NestedBenders] incumbente inicial de {carpeta}: {costo:,.2f} "
                  f"({len(fijadas):,} enteras, pulido en {time.time() - t0:.0f}s) -> UB "
                  f"y centro de la caja desde la iteracion 1")
        return costo

    def _polish_iteration(self, fwd, k, verbose=True):
        """--polish_each_iter: arma el monolitico con la solucion del forward de
        la iteracion k, la pule (enteras fijas, LP sobre las continuas con todo
        el horizonte a la vista) y devuelve su costo. El modelo se descarta al
        terminar (el monolitico de 10 años ocupa varios GB). None si algo falla:
        es una mejora opcional del UB, nunca debe cortar la corrida."""
        import gc
        carpeta = os.path.join(self.output_folder or ".", "_pulido_por_iteracion")
        t0 = time.time()
        om = None
        try:
            om = self.build_report_model(
                carpeta, scan_residuals=False, polish_mip_start=True,
                full_solution=fwd["full_solution"], ub_reference=fwd["ub"], verbose=False)
            costo = om.informe.get("costo_pulido", om.informe.get("costo_total"))
            if verbose:
                print(f"[NestedBenders] k={k} pulido de la solucion: "
                      f"{fwd['ub']:,.2f} -> {costo:,.2f} "
                      f"({(fwd['ub'] - costo) / fwd['ub']:.2%} menos, "
                      f"{time.time() - t0:.0f}s)")
            return costo
        except Exception as exc:
            print(f"[NestedBenders] k={k} pulido por iteracion fallo "
                  f"({type(exc).__name__}: {exc}) -- se usa el UB sin pulir")
            return None
        finally:
            om = None
            gc.collect()

    # ------------------------------------------------------------------ #
    # Forward estabilizado (Box-step, portado de battery_swapping_multiaño)
    # ------------------------------------------------------------------ #
    # Adaptacion de Göke, Schmidt & Kendziorski (EJOR 316, 2024), Algoritmos 2
    # y 6, a Nested Benders con inversion ENTERA:
    #   - centro de estabilidad = mejor trayectoria conocida (o, al arrancar, la
    #     inversion de la cota operacional);
    #   - paso SERIO = la iteracion mejora el mejor costo, aunque sea poco: se
    #     re-centra;
    #   - la caja es FIJA por defecto, como el Box-step del paper. Opcionalmente
    #     (box_delta_int_max > box_delta_int) se relaja +1 tras 3 pasos serios
    #     seguidos. NUNCA se agranda tras un paso nulo: en swap (v3 de 10 años)
    #     tres pasos nulos causados por bloques que agotaban el tiempo la
    #     llevaron a +-4 / 100 % y el forward volvio a oscilar;
    #   - la LB no cambia: sale de la cota operacional y del backward, cuyos
    #     cortes valen para cualquier estado.

    def _trust_region_for(self, k, verbose=True):
        """Caja para el forward de la iteracion k, o None si va sin caja."""
        if not self.stabilization:
            return None
        if self.stab_center is None:
            if verbose:
                print(f"[Estabilizacion] k={k}: sin centro todavia -- forward sin caja")
            return None
        if self.stab_free_every and k % self.stab_free_every == 0:
            if verbose:
                print(f"[Estabilizacion] k={k}: forward LIBRE (cada {self.stab_free_every})")
            return None
        if verbose:
            print(f"[Estabilizacion] k={k}: caja +-{self.box_delta_int} en enteras, "
                  f"+-max({self.box_frac_cont:.0%}, {self.box_min_cont:g}) en continuas")
        return {"center": self.stab_center, "delta_int": self.box_delta_int,
                "frac_cont": self.box_frac_cont, "min_cont": self.box_min_cont}

    def _stabilization_step(self, k, fwd, costo_k, verbose=True):
        """Clasifica la iteracion en paso serio/nulo y actualiza centro y caja.
        Devuelve el registro para gap_history (None sin estabilizacion)."""
        if not self.stabilization:
            return None
        con_caja = self.forward_pass.trust_region is not None
        activa = any((fwd.get("box_binding") or {}).values())
        serio = costo_k < self.best_cost
        registro = {"con_caja": con_caja, "caja_activa": activa,
                    "paso": "serio" if serio else "nulo",
                    "delta_int": self.box_delta_int, "frac_cont": self.box_frac_cont}
        if serio:
            self.stab_serious_steps += 1
            self.stab_serios_seguidos += 1
            self.stab_center = fwd["x_hat"]
            accion = "re-centra en esta trayectoria"
            if (self.stab_serios_seguidos >= 3
                    and self.box_delta_int < self.box_delta_int_max):
                self.box_delta_int += 1
                self.box_frac_cont = min(self.box_frac_cont * 1.5, 1.0)
                self.stab_serios_seguidos = 0
                accion += (f"; 3 pasos serios seguidos -> se relaja a +-{self.box_delta_int} / "
                           f"{self.box_frac_cont:.0%}")
        else:
            self.stab_null_steps += 1
            self.stab_serios_seguidos = 0
            accion = "se mantiene centro y caja"
        if verbose:
            print(f"[Estabilizacion] k={k}: paso {'SERIO' if serio else 'nulo'} "
                  f"(costo {costo_k:,.2f} vs mejor "
                  f"{self.best_cost if self.best_cost < float('inf') else float('nan'):,.2f}"
                  f"{', caja activa' if activa else ''}) -- {accion}")
        return registro

    def solve(self, verbose=True):
        """Documento sec. 7-8. Ctrl+C (SIGINT) en cualquier punto -- en
        medio de un solve de Gurobi de cualquier año/pase, o entre
        iteraciones -- corta el loop de forma limpia y devuelve la mejor
        solucion factible encontrada hasta ese momento, en vez de perder
        toda la corrida.

        DOS mecanismos, no uno solo (aprendido de una corrida real que
        rompio con RuntimeError sin guardar nada -- ver memoria del
        proyecto): un SIGINT que llega en medio de un solve activo de
        Gurobi puede ser atrapado por el propio Gurobi a nivel nativo
        (imprime su propio "Interrupt request received" y el solve
        termina con termination_condition="error"/aborted) SIN que la
        excepcion Python de nuestro handler llegue a lanzarse -- ahi el
        unico Python-side signal.signal() de mas abajo NO alcanza. Por
        eso _solve() (passes.py) tambien chequea una bandera compartida
        (passes.request_interrupt/_interrupt_requested) DESPUES de cada
        opt.solve(), sin importar como haya terminado ese solve en
        particular, y ahi SI lanza un KeyboardInterrupt real -- como eso
        ocurre en codigo Python normal (no dentro del manejador de
        señal), propaga sin depender de que Gurobi "coopere". El handler
        de signal.signal() de aca abajo sigue sirviendo para el caso mas
        rapido: interrupcion en medio de codigo Python puro entre dos
        solves (lectura de duales, armado de cortes, etc.).

        Seguro porque self.best_ub/best_solution/best_full_solution solo
        se actualizan al final de un forward_pass.run() COMPLETO (las 5
        resoluciones de año, sin excepciones) -- si la interrupcion llega
        a mitad de un forward o backward pass, esa llamada nunca retorna
        su dict y el estado guardado sigue siendo el de la ULTIMA
        iteracion completa, nunca algo a medio actualizar."""
        def _sigint_handler(signum, frame):
            print("\n[NestedBenders] Ctrl+C detectado -- terminando la "
                  "resolucion en curso y recuperando la mejor solucion "
                  "encontrada hasta ahora...")
            sys.stdout.flush()
            passes_module.request_interrupt()
            raise KeyboardInterrupt()

        old_handler = signal.signal(signal.SIGINT, _sigint_handler)
        passes_module.clear_interrupt()

        k = 0
        gap = float("inf")
        interrupted = False
        solve_start = time.time()
        fin_plazo = None
        if self.max_time_sec is not None:
            fin_plazo = (self.t_origen or solve_start) + self.max_time_sec
            passes_module.set_deadline(fin_plazo)
            if verbose:
                print(f"[NestedBenders] tope de tiempo: {self.max_time_sec / 3600:.2f} h "
                      f"(hasta {time.strftime('%Y-%m-%d %H:%M', time.localtime(fin_plazo))})")
        t_fwd_max = 0.0     # mayor tiempo de forward (+ pulido) visto
        t_bwd_max = 0.0     # mayor tiempo de backward visto

        if self.capacity_presolve:
            t_pre = time.time()
            self.capacity_bounds = self._capacity_presolve(verbose=verbose)
            self.capacity_presolve_time = time.time() - t_pre
            if verbose:
                print(f"[NestedBenders] presolve de capacidad: "
                      f"{self.capacity_presolve_time:.0f}s")

        if self.monolithic_lp_bound:
            if verbose:
                print("[NestedBenders] cota inicial: relajacion lineal del monolitico "
                      "completo...")
                sys.stdout.flush()
            t_lp = time.time()
            try:
                self.lb_monolithic_lp = self._monolithic_lp_bound()
                self.lb = max(self.lb, self.lb_monolithic_lp)
                if verbose:
                    print(f"[NestedBenders] cota del LP monolitico = "
                          f"{self.lb_monolithic_lp:,.2f}  ({time.time() - t_lp:.0f}s)")
            except Exception as exc:
                # No es fatal: es una cota extra. Si el monolitico no entra en
                # memoria o el LP no cierra, se sigue con la del backward.
                print(f"[NestedBenders] sin cota del LP monolitico "
                      f"({type(exc).__name__}: {exc}) -- se sigue sin ella.")

        if self.operational_bound:
            if verbose:
                print("[NestedBenders] cota por relajacion operacional "
                      "(inversion entera)...")
                sys.stdout.flush()
            t_ob = time.time()
            try:
                self.lb_operational, relajadas, tray_op = self._operational_bound()
                self.lb = max(self.lb, self.lb_operational)
                if (self.stabilization and self.stab_center_mode == "operational"
                        and tray_op is not None):
                    self.stab_center = tray_op
                    if verbose:
                        print("[Estabilizacion] centro inicial = inversion de la "
                              "cota operacional")
                if verbose:
                    print(f"[NestedBenders] cota operacional = "
                          f"{self.lb_operational:,.2f}  ({relajadas:,} binarias "
                          f"relajadas, {time.time() - t_ob:.0f}s)")
            except Exception as exc:
                print(f"[NestedBenders] sin cota por relajacion operacional "
                      f"({type(exc).__name__}: {exc}) -- se sigue sin ella.")

        if self.accelerate:
            t_acc = time.time()
            try:
                n_puntos = self._accelerate_cuts(verbose=verbose)
                self.accel_time = time.time() - t_acc
                if verbose:
                    print(f"[NestedBenders] aceleracion: cortes pre-generados en "
                          f"{n_puntos} punto(s)  ({self.accel_time:.0f}s)")
            except Exception as exc:
                # No es fatal: los cortes pre-generados son un acelerador, no
                # una condicion de correctitud. Sin ellos la corrida es la de
                # siempre, solo que arranca con alpha en su cota trivial.
                self.accel_time = time.time() - t_acc
                print(f"[NestedBenders] sin cortes de aceleracion "
                      f"({type(exc).__name__}: {exc}) -- se sigue sin ellos.")

        if (self.stabilization and self.stab_center_mode == "operational"
                and self.stab_center is None):
            print("[Estabilizacion] no hay centro de la cota operacional (falta "
                  "--operational_bound o no dejo solucion): la primera iteracion va "
                  "sin caja y su trayectoria sera el centro.")

        if self.incumbente_inicial:
            if str(self.incumbente_inicial).endswith(".pkl"):
                self._cargar_respaldo(self.incumbente_inicial, verbose=verbose)
            else:
                self._cargar_incumbente_inicial(self.incumbente_inicial, verbose=verbose)

        if self.lb_inicial is not None:
            # Cota de una corrida anterior del MISMO problema (tipicamente la
            # operacional, determinista para una configuracion dada). Entra
            # por max(), igual que las demas.
            self.lb = max(self.lb, self.lb_inicial)
            if verbose:
                print(f"[NestedBenders] cota inicial externa (--lb_inicial) = "
                      f"{self.lb_inicial:,.2f}  -> LB = {self.lb:,.2f}")

        try:
            while gap > self.gap_tol and k < self.max_iter:
                if fin_plazo is not None and k >= 1:
                    restante = fin_plazo - time.time()
                    if restante < t_fwd_max:
                        self.parada_por_tiempo = True
                        if verbose:
                            print(f"[NestedBenders] tope de tiempo: quedan {restante / 60:.0f} min "
                                  f"y un forward tomo hasta {t_fwd_max / 60:.0f} min -- no se "
                                  f"empieza la iteracion {k + 1}.")
                        break
                k += 1
                iter_start = time.time()

                self.forward_pass.trust_region = self._trust_region_for(k, verbose)
                self.forward_pass.incumbente = self.best_full_solution
                fwd = self.forward_pass.run(
                    iteration=k, verbose=verbose,
                    current_ub=(self.ub if self.ub != float("inf") else None),
                    current_lb=(self.lb if self.lb != float("-inf") else None),
                )
                # Costo con el que se compara esta iteracion: el del forward, o
                # --con polish_each_iter-- el de la misma solucion pulida sobre
                # el monolitico. El pulido es factible para el mismo problema,
                # asi que su costo es un UB valido.
                costo_k = fwd["ub"]
                if self.polish_each_iter:
                    pulido = self._polish_iteration(fwd, k, verbose=verbose)
                    if pulido is not None:
                        costo_k = pulido
                self.ub = min(self.ub, costo_k)
                # Antes de actualizar best_cost: el paso es serio si mejora.
                estab = self._stabilization_step(k, fwd, costo_k, verbose)
                if costo_k <= self.best_cost:
                    # UB no monotona (documento sec. 7.1): guardar la mejor
                    # solucion factible encontrada, no la ultima.
                    self.best_cost = costo_k
                    # best_ub queda en el costo SIN pulir de esa solucion: es el
                    # que build_report_model verifica al recomputar el objetivo.
                    self.best_ub = fwd["ub"]
                    self.best_solution = fwd["x_hat"]
                    self.best_full_solution = fwd["full_solution"]
                    self._guardar_respaldo(k, verbose)
                t_fwd_max = max(t_fwd_max, time.time() - iter_start)

                # Con tope de tiempo, la iteracion es la ultima si despues del
                # backward ya no entra otro forward: su backward se omite igual
                # que con skip_last_backward. Sin backward medido aun (k=1) se
                # hace siempre.
                ultima_por_tiempo = (
                    fin_plazo is not None and t_bwd_max > 0
                    and fin_plazo - time.time() < t_bwd_max + t_fwd_max)
                if ultima_por_tiempo:
                    self.parada_por_tiempo = True
                    if verbose:
                        print(f"[NestedBenders] k={k}: tope de tiempo -- despues del backward "
                              f"no alcanzaria otro forward; se omite el backward y se termina.")
                    lb_k = float("-inf")
                elif self.skip_last_backward and k >= self.max_iter:
                    if verbose:
                        print(f"[NestedBenders] k={k}: ultima iteracion, se omite el "
                              f"backward (--skip_last_backward)")
                    lb_k = float("-inf")
                else:
                    t_bwd = time.time()
                    lb_k = self.backward_pass.run(
                        fwd["x_hat"], iteration=k, verbose=verbose,
                        current_ub=self.ub,
                        current_lb=(self.lb if self.lb != float("-inf") else None),
                        strengthen=self.strengthen,
                    )
                    t_bwd_max = max(t_bwd_max, time.time() - t_bwd)
                    if verbose:
                        # Se imprime SIEMPRE, tambien cuando pierde contra otra
                        # cota: si no, no hay forma de ver si los cortes avanzan.
                        manda = "manda" if lb_k >= self.lb else f"no supera LB={self.lb:,.2f}"
                        print(f"[NestedBenders] k={k} cota del backward = {lb_k:,.2f}  ({manda})")
                self.lb = max(self.lb, lb_k)

                gap = (self.ub - self.lb) / abs(self.ub) if self.ub not in (0, float("inf")) else float("inf")
                iter_time = time.time() - iter_start
                self.gap_history.append({
                    "iteration": k, "ub": self.ub, "lb": self.lb, "gap": gap,
                    # lb_backward: la cota que produjo el backward en ESTA
                    # iteracion, ANTES del max con lb_monolithic_lp. Sin esto,
                    # cuando la cota del LP monolitico domina, self.lb queda
                    # constante y no se puede saber si el backward esta
                    # subiendo o esta clavado -- que es justo lo que hay que
                    # medir para decidir si los cortes fortalecidos sirven.
                    "lb_backward": lb_k,
                    "lb_monolithic_lp": self.lb_monolithic_lp,
                    "iter_time_sec": iter_time,
                    "costo_iteracion": costo_k,
                    **({"estabilizacion": estab} if estab else {}),
                })
                self._dump_history()
                if verbose:
                    print(f"[NestedBenders] k={k}  UB={self.ub:.4f}  LB={self.lb:.4f}  "
                          f"gap={gap:.4%}  tiempo_iteracion={iter_time:.1f}s")
                # Respaldo al cierre de CADA iteracion: ademas del incumbente,
                # los cortes que acaba de agregar el backward.
                self._guardar_respaldo(k, verbose)
                if ultima_por_tiempo:
                    break
        except KeyboardInterrupt:
            interrupted = True
            if passes_module.deadline_passed():
                self.parada_por_tiempo = True
            if self.best_full_solution is None:
                print("[NestedBenders] Interrumpido antes de completar la "
                      "primera iteracion -- no hay ninguna solucion factible "
                      "que recuperar todavia.")
            else:
                print(f"[NestedBenders] Interrumpido en la iteracion {k} -- "
                      f"se conserva la mejor solucion encontrada "
                      f"(UB={self.best_ub:.4f}).")
        except Exception as exc:
            # Un error en la iteracion k NO puede tirar las anteriores (portado
            # de battery_swapping_multiaño: alla una corrida murio en la
            # iteracion 4 por un año sin incumbente y se perdio la mejor
            # solucion tras 5,6 h). Se corta, se conserva la mejor y se sigue
            # con el reporte. Sin ninguna iteracion completa no hay nada que
            # conservar: se relanza.
            if self.best_full_solution is None:
                raise
            interrupted = True
            self.error = f"{type(exc).__name__}: {exc}"
            print("=" * 78)
            print(f"[NestedBenders] ERROR en la iteracion {k}: {self.error[:300]}")
            print(f"[NestedBenders] se corta la descomposicion y se conserva la mejor "
                  f"solucion (costo {min(self.best_cost, self.best_ub):,.2f}).")
            print("=" * 78)
        finally:
            signal.signal(signal.SIGINT, old_handler)
            passes_module.clear_interrupt()
            # El reporte (build_report_model) tambien resuelve: no debe cortarlo.
            passes_module.set_deadline(None)

        total_time = time.time() - solve_start
        self.iterations_run = k
        self._dump_history()
        if verbose:
            self._report_capacity_bound_strength()
            print(f"[NestedBenders] tiempo total: {total_time:.1f}s "
                  f"({k} iteracion{'es' if k != 1 else ''}, "
                  f"{self.forward_pass.feasibility_cuts_added} cortes de factibilidad)")
            ganancias = self.backward_pass.strengthen_gain
            if self.strengthen:
                if ganancias:
                    print(f"[NestedBenders] cortes fortalecidos: {len(ganancias)} de "
                          f"{self.backward_pass.strengthen_attempts} superaron Phi^LP "
                          f"(promedio +{sum(ganancias) / len(ganancias):,.2f}, "
                          f"maximo +{max(ganancias):,.2f})")
                else:
                    print("[NestedBenders] cortes fortalecidos: NINGUNO supero Phi^LP. "
                          "O los lagrangeanos se cortan por tiempo antes de levantar "
                          "la cota (subir --strengthened_timelimit), o la brecha de "
                          "dualidad de este modelo no deja ganar nada por esta via.")
            if self.stabilization:
                print(f"[Estabilizacion] {self.stab_serious_steps} pasos serios, "
                      f"{self.stab_null_steps} nulos; caja final +-{self.box_delta_int} "
                      f"/ {self.box_frac_cont:.0%}")
        ub_final = min(self.best_cost, self.best_ub)
        return {
            "lb_monolithic_lp": self.lb_monolithic_lp,
            "lb_operational": self.lb_operational,
            "lb_inicial": self.lb_inicial,
            "capacity_bounds": self.capacity_bounds,
            "capacity_sum_bound": self.capacity_sum_bound,
            "capacity_presolve_time_sec": self.capacity_presolve_time,
            "feasibility_cuts": self.forward_pass.feasibility_cuts_added,
            # UB = costo de la mejor solucion; con polish_each_iter, el PULIDO
            # (menor o igual). best_ub (sin pulir) queda aparte: es contra el
            # que build_report_model verifica el recomputo del objetivo.
            "ub": ub_final,
            "ub_sin_pulir": self.best_ub,
            "lb": self.lb,
            "gap": ((ub_final - self.lb) / abs(ub_final)
                    if ub_final not in (0, float("inf")) else float("inf")),
            "interrupted": interrupted,
            "parada_por_tiempo": self.parada_por_tiempo,
            "error": self.error,
            "stabilization": self.stabilization,
            "stab_serious_steps": self.stab_serious_steps,
            "stab_null_steps": self.stab_null_steps,
            "strengthen_gain": list(self.backward_pass.strengthen_gain),
            "day_warm_start_time_sec": self.forward_pass.day_warm_start_time,
            "best_solution": self.best_solution,
            "best_full_solution": self.best_full_solution,
            "iterations": k,
            "gap_history": self.gap_history,
            "total_time_sec": total_time,
        }

    def build_report_model(self, output_folder, scan_residuals=True,
                           polish_mip_start=True, full_solution=None,
                           ub_reference=None, verbose=True):
        """Puente de reporte (plan de M5): construye -- sin resolver -- un
        OptModel monolitico sobre el MISMO mine_system/time_series, y le
        carga encima la MEJOR solucion factible encontrada (best_full_
        solution), variable por variable, directamente sobre los Var del
        modelo. El resultado se puede pasar tal cual a Printer sin tocar
        printer.py, igual que si hubiera sido resuelto por el monolitico.

        No se reusa el mecanismo de warm-start-por-JSON (_load_solution_
        warmstart_folder): ya tenemos los valores en memoria como dict de
        Python (extract_full_solution), y setearlos directamente evita
        depender del formato de arbol anidado que espera ese loader.

        full_solution/ub_reference (portado de battery_swapping_multiaño): por
        defecto se reporta la MEJOR solucion contra best_ub; polish_each_iter lo
        llama con la solucion de cada iteracion para pulirla. El resultado de la
        verificacion queda en om.informe (costo_total y, si se pule,
        costo_pulido).
        """
        sol = full_solution if full_solution is not None else self.best_full_solution
        ub_ref = ub_reference if ub_reference is not None else self.best_ub
        if sol is None:
            raise RuntimeError("No hay solucion factible todavia -- llamar a solve() primero.")

        from src.optimization.opt_model import OptModel

        # mccormick_degradation=True: los bloques anuales resuelven la
        # degradacion con la envolvente de McCormick, y su solucion satisface
        # ESA relajacion, no el bilineal exacto. Si el modelo de reporte se
        # armara con el bilineal (el default), la solucion cargada lo violaria
        # -- medido: n_ciclos_link[2] violada en 3,317.6, exactamente el
        # "residuo McCormick" que el forward ya reporta como aviso -- y en modo
        # hibrido Gurobi descartaria el MIP start en silencio ("User MIP start
        # did not produce a new incumbent solution"), dejando al hibrido sin su
        # unica razon de ser.
        #
        # OJO con lo que esto implica: la solucion descompuesta NO es factible
        # para el modelo exacto. El reporte es consistente con la formulacion
        # que se uso para obtenerla, que es lo correcto, pero el residuo de
        # McCormick sigue siendo un error de aproximacion real (ver
        # YearBlockBuilder.mccormick_residual y sec. 3.4/3.5 del documento).
        om = OptModel(self.mine_system, self.time_series, output_folder,
                      autonomous_mode=self.autonomous_mode,
                      mccormick_degradation=True,
                      free_charging=self.free_charging,
                      free_maintenance=self.free_maintenance,
                      pause_scheme=self.pause_scheme)
        model = om.model
        om.opt_cost_result = ub_ref
        om.informe = {}

        # No hay un unico gurobi.log: este modelo nunca se resolvio como tal,
        # es un ensamble de N resoluciones (una por bloque/iteracion). Se deja
        # un placeholder para que Printer.save_gurobi_log() no busque un
        # archivo inexistente (evita ademas un print() con emoji que revienta
        # en consolas Windows/cp1252 -- ver setup.py --mode decomposed).
        with open(om.gurobi_log_path, "w", encoding="utf-8") as f:
            f.write(
                "Modo descompuesto (Nested Benders): no hay un unico log de "
                "Gurobi -- cada iteracion resuelve N bloques anuales por "
                "separado. Ver gap_history del NestedBendersSolver para el "
                "detalle de UB/LB/gap por iteracion.\n"
            )

        internas = set()      # sin equivalente en el monolitico: esperado
        sin_cargar = set()    # forma incompatible: NO esperado, hay que mirarlo
        cargadas = 0

        for y, var_values in sol.items():
            for var_name, values in var_values.items():
                if not hasattr(model, var_name):
                    # Variable interna del bloque sin equivalente monolitico
                    # (alpha, *_hat, *_prev, W_s, ...).
                    internas.add(var_name)
                    continue
                var_comp = getattr(model, var_name)
                if isinstance(values, dict):
                    if not var_comp.is_indexed():
                        sin_cargar.add(var_name)
                        continue
                    for idx, v in values.items():
                        if idx not in var_comp:
                            continue
                        vardata = var_comp[idx]
                        if vardata.is_binary() or vardata.is_integer():
                            v = int(round(v))
                        vardata.set_value(v, skip_validation=True)
                        cargadas += 1
                elif var_comp.is_indexed():
                    # El bloque declara como ESCALAR lo que el monolitico indexa
                    # por anio: teniendo un solo anio, el indice sobra alli. Es
                    # el caso de w_deg (la auxiliar de la envolvente de
                    # McCormick). Se mapea al anio de este bloque.
                    #
                    # Antes esto caia en un `continue` mudo y w_deg nunca
                    # llegaba al modelo de reporte: el MIP start quedaba
                    # incompleto y 10 restricciones no se podian ni evaluar.
                    if y in var_comp:
                        vardata = var_comp[y]
                        if vardata.is_binary() or vardata.is_integer():
                            values = int(round(values))
                        vardata.set_value(values, skip_validation=True)
                        cargadas += 1
                    else:
                        sin_cargar.add(var_name)
                else:
                    var_comp.set_value(values, skip_validation=True)
                    cargadas += 1

        if sin_cargar:
            # No es un caso esperado: el nombre existe en el monolitico pero la
            # forma del indice no calza, asi que el valor se perdio.
            print(f"[NestedBenders] AVISO: variables del bloque que NO se pudieron "
                  f"cargar en el modelo de reporte por forma de indice "
                  f"incompatible: {sorted(sin_cargar)}")

        # X/Delta_X: exogenos en modo descompuesto (no forman parte de
        # best_full_solution -- ver documento sec. 2.1). Se reconstruyen
        # aca solo para que el reporte (CSV/plots) muestre X/Delta_X
        # correctos; no afecta el costo ya calculado por el solver.
        prev_x = {k: 0 for k in model.stations_set}
        for y in self.years:
            for k in model.stations_set:
                x_y = self.exogenous_stations_by_year[y][k]
                model.X[k, y].set_value(int(x_y), skip_validation=True)
                model.Delta_X[k, y].set_value(int(x_y - prev_x[k]), skip_validation=True)
                prev_x[k] = x_y

        # Habilita que este modelo sirva ademas de MIP start del monolitico
        # (--mode hybrid): solve_model solo pasa warmstart=True a Gurobi si esta
        # bandera esta puesta, y como aca los valores se cargan directo sobre las
        # variables -- no via _load_solution_warmstart_folder -- nadie la pondria
        # y el arranque se ignoraria en silencio.
        om.has_warm_start = True

        # Verificacion numerica, no opcional: el costo recomputado sobre este
        # modelo MENOS la inversion en estaciones (que en modo descompuesto es
        # constante y queda fuera del objetivo de los bloques) tiene que
        # coincidir con el UB del solver. Si no coincide, los archivos de salida
        # describirian una solucion distinta de la que reporto el algoritmo.
        #
        # No es teorico: esta comprobacion es la que habria cantado, la primera
        # vez que se corrio, que el modelo de reporte se armaba con el bilineal
        # exacto de la degradacion mientras los bloques resolvian la envolvente
        # de McCormick. Sin ella el problema recien aparecio mucho despues, como
        # un MIP start que Gurobi descartaba sin explicar por que.
        #
        # No se aborta -- descartar el reporte despues de horas de computo seria
        # peor -- pero tiene que quedar imposible de pasar por alto.
        try:
            costo_total = value(model.obj)
            inv_estaciones = sum(
                value(model.station_cost_k[k]) * value(model.Delta_X[k, y])
                * value(om.objective_rules._df_inicio(model, y))
                for k in model.stations_set for y in self.years
            )
            # Desde que ObjectiveRules.station_constant_cost suma la apertura
            # de estaciones tambien en modo descompuesto, el UB ya esta en la
            # MISMA base que costo_total: la comparacion es directa, sin restar
            # nada. inv_estaciones se sigue calculando solo para reportarla
            # desglosada (el costo hundido de la estacion preasignada).
            comparable = costo_total
            desvio = abs(comparable - ub_ref)
            tolerancia = max(1e-6 * abs(ub_ref), 1e-4)
            om.informe.update(costo_total=costo_total, desvio=desvio,
                              desvio_ok=desvio <= tolerancia)
            if verbose:
                print(f"[NestedBenders] reporte: costo recomputado = {costo_total:,.2f} "
                      f"contra UB {ub_ref:,.2f} (desvio {desvio:,.6f}); "
                      f"incluye {inv_estaciones:,.2f} de apertura de estaciones")
            if desvio > tolerancia:
                print("=" * 78)
                print("[NestedBenders] ATENCION: el costo recomputado sobre el modelo "
                      "de reporte NO coincide con el UB del solver.")
                print(f"    comparable = {comparable:,.6f}")
                print(f"    UB         = {ub_ref:,.6f}")
                print(f"    desvio     = {desvio:,.6f}  (tolerancia {tolerancia:,.6f})")
                print("    Los archivos de salida describen una solucion distinta de "
                      "la que reporto el algoritmo.")
                print("=" * 78)
        except Exception as exc:
            print(f"[NestedBenders] no se pudo verificar el costo del modelo de "
                  f"reporte ({type(exc).__name__}: {exc}).")

        # PULIDO DEL MIP START. Cada bloque anual se resolvio por separado con
        # MIPGap 1% e IntFeasTol 1e-5: sus enteras traen ruido y sus continuas
        # fueron calculadas con esos valores sin redondear. Al fijar el
        # arranque Gurobi redondea las enteras, y en filas con big-M una
        # diferencia de 7e-7 por un coeficiente de ~100 supera FeasibilityTol
        # (1e-6): asi se descarto el arranque en swap a 6 anios ("violates
        # constraint x937763 by 0.000048569"). Aca se fijan las enteras en sus
        # valores redondeados y se resuelve el LP que queda, dejando las
        # continuas consistentes a tolerancia de LP sin depender de como se
        # resolvio cada bloque. Cuesta un LP del monolitico (~6 min a 6 anios
        # en carga on board) y el costo solo puede bajar o quedar igual;
        # opt_cost_result pasa a ser el costo pulido. En esta rama el arranque
        # ya entraba sin pulir (residuo 1.2e-8), pero a 11 anios un arranque
        # rechazado tira horas de computo, y el LP es barato frente a eso.
        if polish_mip_start:
            self._polish_mip_start(om, verbose=verbose)
            om.informe["costo_pulido"] = om.opt_cost_result

        # Residuo del MIP start por familia de restricciones. Gurobi evalua el
        # arranque contra FeasibilityTol (1e-6) y lo descarta en silencio si
        # alguna fila lo supera -- paso en el hibrido a 6 anios ("violates
        # constraint x1661848 by 0.000057418") sin decir de que familia era.
        # Cada bloque se resuelve por separado con sus propias tolerancias
        # relativas y al ensamblar los anios el residuo se mide contra un
        # umbral absoluto; esto muestra donde se acumula, que es lo que hace
        # falta para sanear el punto antes de entregarlo en vez de aflojar
        # FeasibilityTol para todo el modelo.
        if scan_residuals:
            t_res = time.time()
            om.mip_start_residuals, saltadas, sin_valor = self._mip_start_residuals(model)
            print(f"[NestedBenders] residuo del MIP start por familia "
                  f"(max |violacion|, {time.time() - t_res:.0f}s):")
            for name, (viol, idx, n_over) in om.mip_start_residuals:
                marca = "  <-- supera FeasibilityTol 1e-6" if viol > 1e-6 else ""
                print(f"    {name:<32} {viol:.3e}  en {idx}  "
                      f"({n_over} filas > 1e-6){marca}")
            if saltadas or sin_valor:
                # Una fila sin evaluar es una fila que Gurobi SI evalua: las
                # variables sin valor entran al MIP start como libres y Gurobi
                # las completa, pero si la parte fija ya es incompatible el
                # arranque se descarta igual.
                print(f"[NestedBenders] AVISO: {saltadas} filas no evaluadas por "
                      f"variables sin valor; variables sin valor por familia: "
                      f"{sin_valor}")

        return om

    def _polish_mip_start(self, report, verbose=True):
        """Fija las variables enteras/binarias del modelo de reporte en sus
        valores (ya redondeados) y resuelve el LP resultante con Gurobi, dejando
        las continuas consistentes con ellas. Si el LP resulta infactible --el
        redondeo rompio algo-- se avisa y se conservan los valores originales.
        Ver build_report_model."""
        from pyomo.environ import SolverFactory
        from pyomo.opt import TerminationCondition

        model = report.model
        t0 = time.time()
        fijadas = []
        for var in model.component_objects(pyo.Var, active=True):
            for idx in (var if var.is_indexed() else [None]):
                v = var[idx] if idx is not None else var
                if v.fixed or v.value is None:
                    continue
                if v.is_binary() or v.is_integer():
                    v.fix(int(round(v.value)))
                    fijadas.append(v)
        antes = value(model.obj, exception=False)
        opt = SolverFactory("gurobi", solver_io="python")
        opt.options["OutputFlag"] = 0
        # Tope PROPIO, minimo 30 min (portado de battery_swapping_multiaño): el
        # LP del monolitico de 10 años tarda del orden del minuto, y el tope
        # por bloque (--solve_timelimit) puede bajarse a 120 s. Con ese tope el
        # pulido se cortaba y el reporte quedaba sin pulir.
        opt.options["TimeLimit"] = max(self.solver_kwargs.get("timelimit", 900), 1800)
        try:
            result = opt.solve(model, load_solutions=False)
            cond = result.solver.termination_condition
            if cond == TerminationCondition.optimal:
                model.solutions.load_from(result)
                despues = value(model.obj)
                report.opt_cost_result = despues
                if verbose:
                    print(f"[NestedBenders] MIP start pulido (LP con enteras fijas, "
                          f"{len(fijadas):,} fijadas, {time.time() - t0:.0f}s): costo "
                          f"{antes:,.2f} -> {despues:,.2f}")
            else:
                print(f"[NestedBenders] AVISO: el pulido del MIP start no llego al "
                      f"optimo ({cond}); se conservan los valores sin pulir. Si es "
                      f"infactible, el redondeo de las enteras rompio la solucion.")
        finally:
            for v in fijadas:
                v.unfix()

    @staticmethod
    def _mip_start_residuals(model, top=10):
        """([(familia, (max violacion, indice, filas que superan 1e-6))],
        filas no evaluadas, {familia: variables sin valor}): las `top`
        familias con mayor violacion de los valores cargados en `model`.
        Recorre todas las restricciones activas evaluando el cuerpo con los
        valores actuales; en un monolitico de 6 anios son ~2 M filas, del
        orden de un minuto."""
        worst = {}
        saltadas = 0
        sin_valor = {}
        for var in model.component_objects(pyo.Var, active=True):
            n = sum(1 for idx in var if var[idx].value is None) if var.is_indexed() \
                else (1 if var.value is None else 0)
            if n:
                sin_valor[var.name] = n
        for con in model.component_objects(pyo.Constraint, active=True):
            name = con.name
            for idx in con:
                c = con[idx]
                body = value(c.body, exception=False)
                if body is None:
                    saltadas += 1
                    continue
                viol = 0.0
                if c.has_lb():
                    viol = max(viol, value(c.lower) - body)
                if c.has_ub():
                    viol = max(viol, body - value(c.upper))
                if viol <= 0.0:
                    continue
                prev = worst.get(name, (0.0, None, 0))
                worst[name] = (max(prev[0], viol),
                               idx if viol > prev[0] else prev[1],
                               prev[2] + (1 if viol > 1e-6 else 0))
        return sorted(worst.items(), key=lambda kv: -kv[1][0])[:top], saltadas, sin_valor
