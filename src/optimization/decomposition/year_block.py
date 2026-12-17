import contextlib
import math

import pyomo.environ as pyo
from pyomo.core.base import Suffix
from pyomo.environ import TransformationFactory, value

from src.optimization.functions import (
    OptSets,
    OptParameters,
    BoundRules,
    ConstraintRules,
    ObjectiveRules,
    compute_n_ciclos_bounds,
)


class YearBlockBuilder(object):
    """Construye el subproblema Pyomo de un solo año `y` para la
    descomposicion Nested Benders (ver
    implementacion_descomposicion_carga_ob.md, secciones 2-6).

    Reutiliza las mismas clases OptSets/OptParameters/BoundRules/
    ConstraintRules/ObjectiveRules que arma el modelo monolitico
    (src/optimization/functions.py), instanciadas con years_override=[y].
    Todas las restricciones y costos intra-año (carga, red, BESS,
    produccion, DCH, degradacion intra-año) quedan identicas al monolitico
    porque esas clases ya operan sobre model.years sin mirar y-1.

    Lo unico que este builder agrega por su cuenta es el acople entre años
    (sec. 3 del documento). Dos mecanismos, segun como se decide cada
    estado en el monolitico (ver functions.py):

    - Stock+Delta acumulado año a año (N_chargers, y D con matices -- ver
      mas abajo), via `_add_linear_state`: declara un parametro heredado
      mutable `<estado>_hat` (actualizado entre iteraciones por el driver
      forward/backward) y una copia continua `<estado>_prev` ligada a el
      por igualdad — esa igualdad es la que produce, via su dual, el corte
      de Benders (sec. 2.3: "la copia se declara continua aunque el estado
      original sea entero, para que el dual este bien definido"), mas la
      restriccion de acumulacion local stock=prev+delta.
    - Decision unica para todo el horizonte (G, H, P_max_k -- desde que se
      eliminaron Delta_G_g/Delta_H/Delta_P_max_k del monolitico), via
      `_add_global_once_state`: el bloque del primer año del horizonte
      GLOBAL es el unico que decide el valor (variable libre, sin
      hat/prev); los bloques siguientes fijan la variable real == el
      heredado directo (sin Delta ni acumulacion que mantener aparte).

    Degradacion de bateria (formulacion B_y/D_y, ver
    degradacion_descomposicion_mccormick.md): aca el estado D_y (capacidad
    al FINAL del año) entra en el acople con el mecanismo stock+Delta
    (kind "simple", igual que N_chargers, no "global_once") --
    D_prev == D_hat, aditivo -- porque el unico termino no lineal del
    bloque (N_ciclos_y * b_bar_y == S_y, PRODUCTO DE DOS VARIABLES DEL
    MISMO AÑO, no cruza años) se resuelve aparte con la relajacion de
    McCormick (Camino A del documento, sec. 3) directamente en el modelo
    de este bloque. Eso deja el subproblema anual como MILP puro y
    permite que el mecanismo generico de duales/cortes (cuts.py) trate
    "D" exactamente igual que "N_chargers" -- ya no hace falta el teorema
    de la envolvente que
    requeria el esquema viejo AN_ciclos (donde el heredado entraba como
    COEFICIENTE, no como constante aditiva).
    """

    def __init__(self, mine_system, time_series, year, is_last_year,
                 exogenous_stations, autonomous_mode=False, macroblock=None,
                 free_charging=False, free_maintenance=False, days_override=None,
                 pause_scheme='det'):
        """
        :param year: año de este bloque (debe pertenecer a time_series.years).
        :param is_last_year: True si `year` es el ultimo año del horizonte
            global -- fija alpha=0 (documento sec. 6.1, "alpha_Y=0 fijado en
            el ultimo año, no tiene futuro").
        :param exogenous_stations: dict {k: 0/1} con X[k, year] fijo para
            este año (documento sec. 2.1: X queda fuera del estado en modo
            descompuesto). Requerido -- en modo descompuesto X siempre es
            exogeno.
        :param macroblock: dict {station, lhds, nodes, share, daily_target,
            b_bar, replace} que restringe este bloque a UNA nave de carga
            (ver decomposition/macroblocks.py). Solo se usa en la fase
            FORWARD: el reparto de los recursos compartidos restringe el
            problema del año, asi que la solucion sigue siendo factible
            (cota superior valida) pero su relajacion lineal sobreestima el
            costo y NO sirve para generar cortes. None = bloque sobre la
            mina completa, que es lo que usa siempre la fase backward.
        """
        self.mine_system = mine_system
        self.time_series = time_series
        self.year = year
        self.is_last_year = is_last_year
        self.macroblock = macroblock
        # Configuracion del bloque, guardada para que el MIP start por dias
        # (decomposition/day_blocks.py) arme sub-bloques "hermanos" con
        # exactamente el mismo regimen y X exogena.
        self.exogenous_stations = exogenous_stations
        self.autonomous_mode = autonomous_mode
        self.free_charging = free_charging
        self.free_maintenance = free_maintenance
        self.pause_scheme = pause_scheme
        # days_override=[d]: sub-bloque de UN dia representativo (ver
        # OptRules.model_days y day_blocks.build_day_block).
        self.days_override = days_override
        dias = dict(days_override=days_override) if days_override is not None else {}

        if exogenous_stations is None:
            raise ValueError(
                "YearBlockBuilder requiere exogenous_stations: en modo "
                "descompuesto X no es estado (ver documento sec. 2.1)."
            )
        # Las reglas de functions.py esperan exogenous_stations indexado por
        # (k, y); years_override=[year] asi que solo necesitan la clave del
        # propio año.
        self._exogenous_stations_for_rules = {
            (k, year): v for k, v in exogenous_stations.items()
        }

        self.set_builder = OptSets(
            mine_system, time_series, autonomous_mode=autonomous_mode, years_override=[year],
            macroblock=macroblock, free_maintenance=free_maintenance, pause_scheme=pause_scheme, **dias,
        )
        self.param_rules = OptParameters(
            mine_system, time_series, years_override=[year], macroblock=macroblock, **dias
        )
        self.bound_rules = BoundRules(
            mine_system, time_series, years_override=[year],
            exogenous_stations=self._exogenous_stations_for_rules,
            macroblock=macroblock, **dias,
        )
        self.constraint_rules = ConstraintRules(
            mine_system, time_series, years_override=[year],
            exogenous_stations=self._exogenous_stations_for_rules,
            macroblock=macroblock,
            free_charging=free_charging, free_maintenance=free_maintenance, **dias,
            pause_scheme=pause_scheme,
        )
        self.objective_rules = ObjectiveRules(
            mine_system, time_series, years_override=[year],
            exogenous_stations=self._exogenous_stations_for_rules,
            macroblock=macroblock, **dias,
        )

        # Nombres de los parametros heredados que el driver forward/backward
        # actualiza entre iteraciones -- (nombre_hat, nombre_prev, index_set)
        # con index_set=None para estados escalares (H, CumS).
        self.state_links = []
        # Las holguras del modo elastico se crean una sola vez, a pedido.
        self._elastic_ready = False

        self.model = self._build()

    def _build(self):
        model = pyo.ConcreteModel(name=f"YearBlock_{self.year}")

        self.set_builder.build_sets(model)
        self.param_rules.build_parameters(model)
        self.bound_rules.build_all_variables(model)
        self.constraint_rules.build_all_constraints(model)

        self._add_state_linking(model)
        self._add_cost_to_go(model)

        def _obj(m):
            # f_y (documento sec. 5) + costo-to-go del resto del horizonte.
            # ObjectiveRules.total_cost ya es exactamente f_y porque
            # model.years = {year} en este bloque.
            return self.objective_rules.total_cost(m) + m.alpha
        model.obj = pyo.Objective(rule=_obj, sense=pyo.minimize)

        model.dual = Suffix(direction=Suffix.IMPORT)

        return model

    def _elastic_links(self):
        return [link for link in self.state_links if link["hat"] is not None]

    def _ensure_elastic_components(self):
        """Crea UNA sola vez las holguras y las igualdades elasticas del corte
        de factibilidad. Nacen inertes -- holguras fijadas en 0 y restricciones
        desactivadas --, asi que mientras no se entre en modo elastico el bloque
        resuelve exactamente el mismo MILP de siempre."""
        if self._elastic_ready:
            return
        model = self.model
        slack_terms = []
        for link in self._elastic_links():
            name = link["state"]
            hat = getattr(model, link["hat"])
            # Para "simple" el lado izquierdo es la copia local; para
            # "global_once" es la variable real, que alli se fija directo.
            lhs = getattr(model, link["prev"] if link["prev"] else link["state_var"])

            slack_name = "feas_slack_" + name
            if link["index_set"] is None:
                setattr(model, slack_name,
                        pyo.Var(domain=pyo.NonNegativeReals, initialize=0.0))
                s = getattr(model, slack_name)
                setattr(model, "feas_link_" + name,
                        pyo.Constraint(expr=lhs - s == hat))
                slack_terms.append(s)
            else:
                index_set = link["index_set"]
                setattr(model, slack_name,
                        pyo.Var(index_set, domain=pyo.NonNegativeReals, initialize=0.0))
                s = getattr(model, slack_name)
                setattr(model, "feas_link_" + name,
                        pyo.Constraint(index_set,
                                       rule=lambda m, *idx: lhs[idx] - s[idx] == hat[idx]))
                slack_terms.extend(s[idx] for idx in index_set)
            s.fix(0.0)
            getattr(model, "feas_link_" + name).deactivate()

        if slack_terms:
            model.feas_obj = pyo.Objective(expr=sum(slack_terms), sense=pyo.minimize)
            model.feas_obj.deactivate()
        self._elastic_ready = True

    @contextlib.contextmanager
    def elastic_mode(self):
        """Pone el bloque en modo elastico EN SITU, para generar un corte de
        FACTIBILIDAD cuando el anio resulta infactible con el estado recibido.

        Mide cuanto estado le habria faltado: cada igualdad de fijacion
        z = x_hat se reemplaza por z - s = x_hat con s >= 0, y el objetivo pasa
        a ser sum(s). El resto del modelo queda intacto.

            v(x_hat) = min { sum(s) : z - s = x_hat, (x,u,z) en F }

        v = 0 significa que el anio si es factible con lo que recibio; v > 0 es
        exactamente la cantidad de estado que le falto, y su dual dice en que
        familias. La holgura va SOLO en las igualdades de fijacion: el resto de
        las restricciones son del propio anio y relajarlas no diria nada sobre
        el estado heredado.

        Se relaja la integralidad porque el corte necesita duales. Ojo con la
        consecuencia: si el anio es infactible por integralidad y no por falta
        de estado, este LP da v = 0 y el corte queda vacio -- el llamador tiene
        que detectarlo (ver ForwardPass) en vez de girar en falso.
        """
        self._ensure_elastic_components()
        model = self.model
        if not self._elastic_links():
            raise RuntimeError(
                "El bloque del anio " + str(self.year) + " no hereda ningun "
                "estado, asi que no hay corte de factibilidad que generar."
            )

        relax = TransformationFactory("core.relax_integer_vars")
        relax.apply_to(model)
        conmutados = []
        try:
            for link in self._elastic_links():
                name = link["state"]
                getattr(model, "link_" + name).deactivate()
                getattr(model, "feas_link_" + name).activate()
                getattr(model, "feas_slack_" + name).unfix()
                conmutados.append(name)
            model.obj.deactivate()
            model.feas_obj.activate()
            yield model
        finally:
            # Restaurar SIEMPRE: si el bloque quedara en modo elastico, los
            # forwards siguientes resolverian un problema distinto sin avisar.
            model.feas_obj.deactivate()
            model.obj.activate()
            for name in conmutados:
                getattr(model, "feas_link_" + name).deactivate()
                getattr(model, "link_" + name).activate()
                getattr(model, "feas_slack_" + name).fix(0.0)
            relax.apply_to(model, undo=True)


    @contextlib.contextmanager
    def relaxed_mode(self):
        """Relaja la integralidad de este bloque EN SITU y la restaura al salir.

        No se clona. clone() de Pyomo es un deepcopy del grafo de objetos, y el
        backward relaja una vez por ANIO y por ITERACION, asi que ese costo se
        paga N_anios * N_iteraciones veces.

        Medicion honesta del ahorro: en un A/B sobre el mismo bloque (65k
        variables, instancia 640kW_2dias_1MB) el tramo relajado paso de 7.4 s
        clonando a 4.9 s en sitio -- 1.5x, con el clone costando 2.6 s. Sobre 11
        anios y 20 iteraciones eso son ~10 minutos de puro clonado, mas la
        memoria que deja de duplicarse.

        OJO con una medicion anterior que circulo como justificacion: se observo
        un clone de MAS de 13 minutos sobre un bloque de 160k variables, y de ahi
        salio un supuesto factor 100x. Esa medicion se tomo con el proceso en
        2.8 GB y ~3 GB libres, o sea paginando: el numero era real pero no
        representativo. El ahorro tipico es 1.5x; el 13 minutos es lo que pasa
        cuando ademas falta memoria, que es precisamente el escenario que esto
        evita.

        Ojo: al resolver se sobreescriben los valores de las variables del
        bloque con los del LP. Es seguro porque el forward ya extrajo su
        solucion a diccionarios antes de que corra el backward, y el forward de
        la iteracion siguiente vuelve a resolver el MILP.
        """
        relax = TransformationFactory("core.relax_integer_vars")
        relax.apply_to(self.model)
        try:
            yield self.model
        finally:
            relax.apply_to(self.model, undo=True)

    @contextlib.contextmanager
    def capacity_presolve_mode(self, station=None):
        """Convierte el bloque EN SITU en el problema auxiliar del presolve de
        capacidad (ver NestedBendersSolver._capacity_presolve) y lo restaura
        al salir:

            n*_y(k) = min { n_ssee_k[k] : (x, u) factible para el anio y,
                            con TODO el estado heredado libre }

        Se desacoplan las igualdades de fijacion link_<estado> (N_chargers,
        n_ssee_k, G, H, D): el anio elige libremente con que llega, dentro de
        las cotas fisicas que ya tienen las copias (max_bays_k, B_U, ...). Eso
        hace del auxiliar una RELAJACION del anio en contexto -- en el
        horizonte completo su heredado esta ademas restringido por los anios
        previos --, asi que su minimo es cota inferior valida de la capacidad
        que el anio necesita de verdad, y como n_ssee_k se decide una sola vez
        para todo el horizonte, tambien de la que el anio 1 tiene que comprar.

        La minimizacion es POR NAVE: sum(P[k,i,...]) <= P_max_k[k] separa las
        naves, con los equipos asignados estaticamente, y un minimo de la suma
        no diria cuanto necesita cada una (el anio 1 pondria los modulos en la
        nave mas barata y el corte de factibilidad volveria a saltar).

        Los cortes de model.cuts se dejan activos: son desigualdades validas
        del problema completo (alpha queda libre, asi que los de optimalidad
        no atan), y al momento del presolve la lista esta vacia de todos modos.
        No se relaja la integralidad -- el auxiliar es un MILP y lo que se usa
        es su cota dual, valida aunque se corte por tiempo.

        station=None minimiza la SUMA sum_k n_ssee_k[k]: es el complemento de
        los minimos por nave, porque capta lo que ellos no pueden ver por el
        acople de la meta diaria -- "una u otra nave necesita un modulo mas"
        da minimo 0 en cada una por separado y +1 en la suma (medido en swap,
        160kW_2dias: el unico corte de factibilidad era exactamente
        n_2 + n_3 >= 1).
        """
        model = self.model
        if station is not None and station not in model.stations_set:
            raise ValueError(f"nave {station!r} no pertenece al bloque del anio {self.year}")
        desacoplados = []
        for link in self.state_links:
            if link["hat"] is None:
                continue
            con = getattr(model, "link_" + link["state"])
            if con.active:
                con.deactivate()
                desacoplados.append(con)
        model.obj.deactivate()
        objetivo = (model.n_ssee_k[station] if station is not None
                    else sum(model.n_ssee_k[k] for k in model.stations_set))
        model.presolve_obj = pyo.Objective(expr=objetivo, sense=pyo.minimize)
        try:
            yield model
        finally:
            # Restaurar SIEMPRE, o el forward resolveria el anio con el estado
            # desacoplado y sin su objetivo.
            model.del_component("presolve_obj")
            model.obj.activate()
            for con in desacoplados:
                con.activate()

    @contextlib.contextmanager
    def lagrangean_mode(self, mu):
        """Convierte el bloque EN SITU en su RELAJACION LAGRANGEANA respecto de
        las igualdades de fijacion del estado heredado, y lo restaura al salir.
        Es lo que hace falta para el Strengthened Benders cut (ec. 63 de Lara
        et al. 2018, EJOR 271:1037-1054). Portado de battery_swapping_multiaño.

            Phi^LR(mu) = min { f_y + alpha + mu^T (z - x_hat)
                               : (x, u, z) en X_y }

        Dos diferencias con relaxed_mode, y las dos son el punto:

          - la INTEGRALIDAD SE MANTIENE, asi que la cota vale para el casco
            entero y no para su relajacion lineal;
          - la igualdad z = x_hat se DESACOPLA y su violacion se paga en el
            objetivo con el multiplicador mu, en vez de imponerse.

        Diferencias con _build_strengthened_relaxation (el camino que esta rama
        usaba antes): no clona el bloque -- clone() es un deepcopy del grafo de
        Pyomo y se pagaria una vez por año e iteracion, ver relaxed_mode -- y
        dualiza TODAS las familias, tambien las global_once (n_ssee_k, G, H),
        que alla quedaban fijas en el heredado. Fijarlas no invalida nada, pero
        deja afuera parte de la informacion que el corte puede llevar.

        SIGNO. Convencion de BendersCutManager.read_duals: mu = -pi y el
        lagrangiano es L = f + mu^T (z - x_hat), de modo que Phi(x_hat) =
        g(mu) - mu^T x_hat con g(mu) = min {f + mu^T z}. El termino -mu^T x_hat
        deja Phi^LR en la misma base que Phi^LP; como x_hat vive en los Param
        mutables <estado>_hat, alcanza con escribir (z - hat).

        z es la copia heredada <estado>_prev cuando existe, y la variable real
        cuando el estado es global_once, que es contra quien esta escrita la
        igualdad en ese caso. Los cortes ya acumulados en model.cuts quedan
        activos: acotan alpha y son parte de phi_{t,k} en la ec. (60).
        """
        model = self.model
        desacoplados = []
        termino_dual = 0.0

        for link in self.state_links:
            if link["hat"] is None:
                continue
            con = getattr(model, "link_" + link["state"])
            if con.active:
                con.deactivate()
                desacoplados.append(con)

            mu_fam = mu.get(link["state"])
            if mu_fam is None:
                continue
            z_comp = getattr(model, link["prev"]) if link["prev"] else \
                getattr(model, link["state_var"])
            hat = getattr(model, link["hat"])
            if link["index_set"] is None:
                termino_dual += mu_fam * (z_comp - hat)
            else:
                for idx, mu_v in mu_fam.items():
                    termino_dual += mu_v * (z_comp[idx] - hat[idx])

        model.obj.deactivate()
        model.lagrangean_obj = pyo.Objective(expr=model.obj.expr + termino_dual,
                                             sense=pyo.minimize)
        try:
            yield model
        finally:
            # Restaurar SIEMPRE: si no, el forward resolveria el anio con el
            # estado desacoplado y con un objetivo que no es el suyo.
            model.del_component("lagrangean_obj")
            model.obj.activate()
            for con in desacoplados:
                con.activate()

    # ------------------------------------------------------------------ #
    # Region de confianza (Box-step) para el forward estabilizado
    # ------------------------------------------------------------------ #
    # Portado de battery_swapping_multiaño. Estabilizacion a la Göke, Schmidt &
    # Kendziorski (EJOR 316, 2024, sec. 3.2.3): el forward busca la inversion
    # de cada año dentro de una caja alrededor del CENTRO de estabilidad (la
    # mejor trayectoria conocida), para que la trayectoria no salte de un
    # extremo a otro entre iteraciones. Box-step (norma l-infinito) y no la
    # region cuadratica del paper: aca son solo COTAS de variables -- el MILP
    # no gana filas ni se vuelve MIQCP, y ademas se achica.
    #
    # Se encajan las DECISIONES de inversion que este bloque toma: el stock
    # N_chargers del año, y n_ssee_k/G/H solo en el primer año global (despues
    # los fija la igualdad de enlace). D no: es resultado de la degradacion,
    # no una decision.
    #
    # La caja NUNCA debe llegar al backward ni a un corte de factibilidad: los
    # cortes tienen que valer para cualquier estado. Por eso passes.py la quita
    # apenas termina el solve del forward (clear_trust_region).

    def _trust_region_vardata(self):
        """[(state_name, idx, VarData)] de las decisiones que se encajan."""
        out = []
        for link in self.state_links:
            if link["state"] == "D" or not link.get("caja", True):
                continue
            es_global = link.get("kind") == "global_once"
            if es_global and link["hat"] is not None:
                continue   # años siguientes: la fija link_<estado>, no se decide aca
            var = getattr(self.model, link["state_var"])
            if link["index_set"] is None:
                out.append((link["state"], None, var if es_global else var[self.year]))
            else:
                for idx in link["index_set"]:
                    out.append((link["state"], idx,
                                var[idx] if es_global else var[idx, self.year]))
        return out

    def set_trust_region(self, center, delta_int=1, frac_cont=0.25, min_cont=1.0):
        """Aprieta las cotas de las decisiones de inversion a una caja alrededor
        de `center` (mismo formato que extract_state()):

            enteras:   [c - delta_int, c + delta_int]
            continuas: [c - w, c + w],  w = max(frac_cont*|c|, min_cont)

        intersectada con las cotas originales. Para los stocks, la caja se
        estira hasta el valor heredado si hace falta: el stock no puede bajar
        del año anterior (Delta >= 0), y una caja que no lo contuviera volveria
        infactible el año por culpa de la estabilizacion y no del problema."""
        self.clear_trust_region()
        self._trust_region = dict(center=center, delta_int=delta_int,
                                  frac_cont=frac_cont, min_cont=min_cont)
        self._tr_saved = []
        for state, idx, vd in self._trust_region_vardata():
            if vd.fixed or state not in center:
                continue
            c = center[state] if idx is None else center[state].get(idx)
            if c is None:
                continue
            c = float(c)
            entera = not vd.is_continuous()
            w = delta_int if entera else max(frac_cont * abs(c), min_cont)
            lb0, ub0 = vd.lb, vd.ub
            lo, hi = c - w, c + w
            link = next(l for l in self.state_links if l["state"] == state)
            if link.get("kind") == "simple" and link["hat"] is not None:
                hat = getattr(self.model, link["hat"])
                heredado = value(hat if idx is None else hat[idx])
                hi = max(hi, heredado)
            if lb0 is not None:
                lo = max(lo, lb0)
            if ub0 is not None:
                hi = min(hi, ub0)
            if entera:
                lo, hi = math.ceil(lo - 1e-6), math.floor(hi + 1e-6)
            if lo > hi:
                continue   # sin interseccion con las cotas originales: no se encaja
            self._tr_saved.append((vd, lb0, ub0, lo, hi))
            vd.setlb(lo)
            vd.setub(hi)

    def trust_region_binding(self, tol=1e-6):
        """True si la solucion actual toca algun borde de la caja que sea mas
        apretado que la cota original: la caja esta limitando la decision."""
        for vd, lb0, ub0, lo, hi in getattr(self, "_tr_saved", []):
            x = value(vd, exception=False)
            if x is None:
                continue
            if (lb0 is None or lo > lb0 + tol) and x <= lo + tol:
                return True
            if (ub0 is None or hi < ub0 - tol) and x >= hi - tol:
                return True
        return False

    def clear_trust_region(self):
        for vd, lb0, ub0, _lo, _hi in getattr(self, "_tr_saved", []):
            vd.setlb(lb0)
            vd.setub(ub0)
        self._tr_saved = []
        self._trust_region = None


    def _add_linear_state(self, model, state_name, state_var_name, delta_name, accum_var, index_set,
                           prev_bound=None):
        """Acople generico 'stock = copia_continua_del_año_anterior + incremento
        local', para las familias de estado con acumulacion simple año a
        año (N_chargers) -- ver documento sec. 3, ecuaciones adyacentes
        (y-1 -> y). G/H/P_max_k usan en cambio _add_global_once_state
        (decision unica para todo el horizonte, sin Delta). CumS tiene su
        propia linealizacion (ver _add_degradation_state) porque incluye
        el big-M de reemplazo R_y.

        state_name: nombre logico del estado (usado para <estado>_hat/_prev
        y para la clave del corte). state_var_name: nombre del componente
        Pyomo real que guarda el stock (p.ej. "N_chargers" para el estado
        "N_chargers").

        prev_bound: cota superior fisica de "prev" (mismo Param que ya
        acota el stock acumulado en otra restriccion del modelo, p.ej.
        max_bays_k para N_chargers) -- no cambia nada en el forward/backward
        normal (ahi "prev" siempre queda forzado a "hat" por la igualdad de
        enlace, la cota nunca ata), pero es necesaria para que el corte
        Strengthened Benders (documento sec. 6.2) quede bien planteado: al
        relajar esa igualdad para evaluar el Lagrangeano, "prev" se
        convierte en variable libre, y como el costo de inversion se cobra
        sobre el incremento Delta (no sobre el stock), sin esta cota "prev"
        no tiene nada que lo frene antes de crecer sin limite economico
        real (ver conversacion de diseño: la relajacion sin cota daba un
        corte valido pero inutil, -158900 en vez de un valor cercano al
        de la relajacion LP)."""
        y = self.year
        hat_name = f"{state_name}_hat"
        prev_name = f"{state_name}_prev"

        if index_set is None:
            setattr(model, hat_name, pyo.Param(initialize=0.0, mutable=True))
            bounds = (0, value(prev_bound)) if prev_bound is not None else None
            setattr(model, prev_name, pyo.Var(domain=pyo.NonNegativeReals, bounds=bounds))
            hat = getattr(model, hat_name)
            prev = getattr(model, prev_name)
            setattr(model, f"link_{state_name}", pyo.Constraint(expr=prev == hat))
            setattr(model, f"accum_{state_name}",
                    pyo.Constraint(expr=accum_var[y] == prev + delta_name[y]))
        else:
            setattr(model, hat_name, pyo.Param(index_set, initialize=0.0, mutable=True))
            if prev_bound is not None:
                bounds_rule = lambda m, *idx: (0, value(prev_bound[idx[0]]))
                setattr(model, prev_name, pyo.Var(index_set, domain=pyo.NonNegativeReals, bounds=bounds_rule))
            else:
                setattr(model, prev_name, pyo.Var(index_set, domain=pyo.NonNegativeReals))
            hat = getattr(model, hat_name)
            prev = getattr(model, prev_name)
            setattr(model, f"link_{state_name}",
                    pyo.Constraint(index_set, rule=lambda m, *idx: prev[idx] == hat[idx]))
            setattr(model, f"accum_{state_name}",
                    pyo.Constraint(index_set,
                                   rule=lambda m, *idx: accum_var[idx + (y,)] == prev[idx] + delta_name[idx + (y,)]))

        self.state_links.append({
            "state": state_name, "state_var": state_var_name,
            "hat": hat_name, "prev": prev_name, "index_set": index_set,
            "kind": "simple",
        })

    def _add_global_once_state(self, model, state_name, state_var_name, index_set):
        """Acople para un estado que se decide UNA sola vez para todo el
        horizonte (G_g, H, P_max_k desde que se eliminaron Delta_G_g/
        Delta_H/Delta_P_max_k del monolitico -- ver ObjectiveRules.
        gen_investment_cost/bess_investment_cost/substation_investment_cost
        en functions.py): a diferencia de _add_linear_state no hay Delta ni
        acumulacion stock=prev+delta.

        Bloque del PRIMER año del horizonte GLOBAL (origen): no hace nada
        extra -- state_var (model.G_g/model.H/model.P_max_k, ya creada libre
        por BoundRules) queda como la UNICA variable de decision; solo se
        registra la entrada en state_links sin hat/prev (mismo patron de
        borde que usa "D" en el primer año, ver _add_degradation_state),
        para que extract_state() reporte el valor optimo y el driver lo
        propague a los años siguientes.

        Años siguientes: se fuerza state_var == <estado>_hat directo sobre
        la variable real -- sin una copia "prev" separada (a diferencia de
        N_chargers/D) porque aca no hay ninguna aritmetica de acumulacion
        que mantener aparte del valor heredado: el heredado ES el valor de
        la variable, punto. El dual de esa igualdad es igual de valido
        para el corte de Benders."""
        first_year = self.bound_rules._first_year()
        state_var = getattr(model, state_var_name)

        if self.year == first_year:
            self.state_links.append({
                "state": state_name, "state_var": state_var_name,
                "hat": None, "prev": None, "index_set": index_set,
                "kind": "global_once",
            })
            return

        hat_name = f"{state_name}_hat"
        if index_set is None:
            setattr(model, hat_name, pyo.Param(initialize=0.0, mutable=True))
            hat = getattr(model, hat_name)
            setattr(model, f"link_{state_name}", pyo.Constraint(expr=state_var == hat))
        else:
            setattr(model, hat_name, pyo.Param(index_set, initialize=0.0, mutable=True))
            hat = getattr(model, hat_name)
            setattr(model, f"link_{state_name}",
                    pyo.Constraint(index_set, rule=lambda m, *idx: state_var[idx] == hat[idx]))

        self.state_links.append({
            "state": state_name, "state_var": state_var_name,
            "hat": hat_name, "prev": None, "index_set": index_set,
            "kind": "global_once",
        })

    def _compute_n_ciclos_bounds(self, model):
        """Cotas [N_L, N_U] de N_ciclos_y para ESTE año -- ver
        compute_n_ciclos_bounds en functions.py (funcion compartida con el
        Camino A aplicado al monolitico completo)."""
        return compute_n_ciclos_bounds(model, self.year, self.time_series)

    def _add_degradation_state(self, model):
        """Acople de degradación -- Camino A (McCormick) de
        degradacion_descomposicion_mccormick.md, secs. 2-3.

        Estado de acople: D_y (capacidad al FINAL del año), no AN_ciclos.
        d_y_fade (D_y = b_bar_y - gamma*N_ciclos_y) y s_def (S_y = energia
        de traccion) ya quedaron registradas por ConstraintRules.
        build_all_constraints (funciones intra-año, sin cruce de años,
        validas tal cual para un bloque de un solo año). Lo que este
        metodo agrega:

        1. Acople y-1 -> y (solo si `year` no es el primer año del
           horizonte GLOBAL): copia continua D_prev ligada por igualdad al
           parametro heredado D_hat (mismo patron que N_chargers/G/H,
           kind "simple" -- ver docstring de la clase), y la restriccion
           b_y_link_local: b_bar_y <= D_prev + replace_capacity_fraction *
           b_max * R_y (doc sec. 3.3, ecuacion (2) reescrita con D_prev en
           vez de model.D[y-1] -- ese indice no existe en un bloque de un
           solo año, ver guard is_decomposed_block en
           ConstraintRules.build_all_constraints), mas sus dos cotas
           inferiores (b_y_link_lower_local, b_y_replace_local) que la
           vuelven fisica: b_bar_y = D_prev sin reemplazo, b_max con
           reemplazo.
           Para el primer año, b_bar/R ya quedan fijados por BoundRules
           (b_bar[y1]=b_max, R[y1]=0): no hay heredado que enlazar.

        2. El bilineal n_ciclos_link (n_elhd*b_bar_y*N_ciclos_y = S_y),
           SIEMPRE (incluye el primer año -- D_y=d_y_fade lo necesita para
           poder heredarse al año 2), reemplazado por la envolvente de
           McCormick de la variable auxiliar w_y ~= b_bar_y*N_ciclos_y
           (doc sec. 3.3). Las cotas [N_L,N_U] se recalculan por bloque
           (_compute_n_ciclos_bounds, greedy) y se usan tanto como
           coeficientes de la envolvente como para re-acotar la propia Var
           N_ciclos -- doc sec. 10 / implementacion_descomposicion_carga_
           ob.md sec. 10: "recalcular la cota con el B_y del año, o el
           big-M queda flojo y debilita los cortes".

        Con esto el subproblema anual es MILP puro (doc sec. 3.3, ultimo
        parrafo): el mecanismo generico de duales de cuts.py trata "D"
        igual que "H", sin necesidad de teorema de la envolvente."""
        if self.mine_system.battery_degradation is None:
            return
        y = self.year

        if self.macroblock is not None:
            self._fix_degradation_for_macroblock(model)
            return

        N_L, N_U = self._compute_n_ciclos_bounds(model)
        model.N_ciclos[y].setlb(N_L)
        model.N_ciclos[y].setub(N_U)

        B_L = value(model.B_L)
        B_U = value(model.B_U)

        # w_deg ~= b_bar[y] * N_ciclos[y] -- envolvente convexa de
        # McCormick (doc sec. 3.3), reemplaza el producto bilineal exacto.
        model.w_deg = pyo.Var(domain=pyo.NonNegativeReals)
        model.mccormick_lb1 = pyo.Constraint(expr=(
            model.w_deg >= N_L * model.b_bar[y] + B_L * model.N_ciclos[y] - N_L * B_L
        ))
        model.mccormick_lb2 = pyo.Constraint(expr=(
            model.w_deg >= N_U * model.b_bar[y] + B_U * model.N_ciclos[y] - N_U * B_U
        ))
        model.mccormick_ub1 = pyo.Constraint(expr=(
            model.w_deg <= N_U * model.b_bar[y] + B_L * model.N_ciclos[y] - N_U * B_L
        ))
        model.mccormick_ub2 = pyo.Constraint(expr=(
            model.w_deg <= N_L * model.b_bar[y] + B_U * model.N_ciclos[y] - N_L * B_U
        ))
        # n_elhd * w_deg = S_y -- version lineal (McCormick) de n_ciclos_link.
        model.mccormick_energy = pyo.Constraint(expr=(
            model.n_elhd_bd[y] * model.w_deg == model.S[y]
        ))

        if self.constraint_rules.usa_cohortes():
            # Con cohortes no hay capacidad unica que enlazar: la cadena por
            # cohorte la arma ConstraintRules.build_cohort_block y el estado es
            # la capacidad de fin de año de cada cohorte (_add_cohort_states).
            self._add_cohort_states(model)
            return

        first_year = self.bound_rules._first_year()
        if y == first_year:
            # Condicion de borde (doc sec. 2, "Con condición de borde en
            # y_1"): b_bar[y1]/R[y1] ya fijados por BoundRules, no hay
            # D_hat que enlazar. Igual se registra "D" en state_links (sin
            # hat/prev) para que extract_state() reporte D[y1] -- el año 2
            # lo necesita como D_hat heredado (ver set_heritage).
            self.state_links.append({
                "state": "D", "state_var": "D", "hat": None, "prev": None,
                "index_set": None, "kind": "simple",
            })
            return

        model.D_hat = pyo.Param(initialize=0.0, mutable=True)
        model.D_prev = pyo.Var(domain=pyo.NonNegativeReals, bounds=(0, B_U))
        model.link_D = pyo.Constraint(expr=model.D_prev == model.D_hat)
        model.b_y_link_local = pyo.Constraint(expr=(
            model.b_bar[y] <= model.D_prev + model.replace_capacity_fraction * model.b_max_fleet * model.R[y]
        ))
        # Capacidad fisicamente consistente (ConstraintRules.b_y_link_lower /
        # b_y_replace): sin reemplazo b_bar_y = D_prev, con reemplazo b_max.
        model.b_y_link_lower_local = pyo.Constraint(expr=(
            model.b_bar[y] >= model.D_prev - B_U * model.R[y]
        ))
        model.b_y_replace_local = pyo.Constraint(expr=(
            model.b_bar[y] >= model.b_max_fleet * model.R[y]
        ))

        self.state_links.append({
            "state": "D", "state_var": "D",
            "hat": "D_hat", "prev": "D_prev", "index_set": None,
            "kind": "simple",
        })

    def _add_cohort_states(self, model):
        """Acople de las cohortes entre años (ELMO_COHORTES=1, igual que en
        battery_swapping_multiaño, solo cohortes L porque en OB no hay pool):
        la capacidad de fin del año anterior de cada cohorte entra por la copia
        cEh_L, ligada aca al parametro heredado cohL_hat (link_cohL, mismo
        patron que D_prev / link_D); el estado de fin de año es la expresion
        coh_xL sobre las cohortes GLOBALES (0 si no existe ese año). En el
        primer año solo se registra, para que extract_state() lo reporte. No va
        a la caja de la estabilizacion ("caja": False): como D, es resultado de
        la degradacion, no una decision."""
        link = {"state": "cohL", "state_var": "coh_xL", "hat": None, "prev": None,
                "index_set": model.coh_glob_L, "kind": "simple", "caja": False}
        if self.year != self.bound_rules._first_year():
            model.cohL_hat = pyo.Param(model.coh_glob_L, initialize=0.0, mutable=True)
            model.link_cohL = pyo.Constraint(model.coh_glob_L,
                                             rule=lambda m, c: m.cEh_L[c] == m.cohL_hat[c])
            link.update(hat="cohL_hat", prev="cEh_L")
        self.state_links.append(link)

    def capacidad_heredada_cohortes(self):
        """Capacidad de inicio de año de la cohorte mas gastada si ninguna se
        reemplaza: el minimo de la heredada sobre las cohortes que siguen del año
        anterior. None en el primer año o sin cohortes que sigan."""
        m = self.model
        if getattr(m, "cohL_hat", None) is None:
            return None
        caps = [value(m.cohL_hat[c]) for (c, yy) in m.coh_L if yy == self.year and c < self.year]
        return min(caps) if caps else None

    def _fix_degradation_for_macroblock(self, model):
        """Degradacion dentro de un bloque de macrobloque.

        Es un estado de FLOTA -- b_bar_y, N_ciclos_y, D_y y R_y son escalares
        del año, no cantidades por nave -- asi que NO se reparte entre
        macrobloques: la capacidad con la que opera la flota y la decision de
        reemplazo se coordinan una sola vez para todo el año, fuera del
        reparto (macroblocks.coordinate_b_bar), y llegan aca como datos.

        Con b_bar fijo, las dos ecuaciones que ligan energia y ciclos dejan de
        tener sentido dentro de un macrobloque: evaluadas sobre la energia de
        UNA nave pero con el tamaño de flota completo (n_elhd_bd) darian un
        numero de ciclos que no corresponde ni a la nave ni a la flota. Por
        eso se desactivan, y el estado del año se recompone despues sumando la
        energia S_y de todos los macrobloques
        (macroblocks.aggregate_degradation), que con b_bar ya fijo es una
        cuenta lineal y exacta, sin envolvente de McCormick.

        `s_def` (S_y = energia de traccion) se conserva intacta: es justamente lo
        que se agrega despues. Tampoco se registra "D" en state_links, porque
        este bloque no produce ese estado."""
        y = self.year
        model.b_bar[y].fix(float(self.macroblock["b_bar"]))
        model.R[y].fix(1 if self.macroblock["replace"] else 0)

        for name in ("d_y_fade", "n_ciclos_link", "b_y_link"):
            comp = getattr(model, name, None)
            if comp is None:
                continue
            if comp.is_indexed():
                if y in comp:
                    comp[y].deactivate()
            else:
                comp.deactivate()

    def mccormick_residual(self):
        """Validacion obligatoria (doc sec. 3.4): residuo del bilineal
        EXACTO evaluado en la solucion optima de la relajacion McCormick --
        N_ciclos_y*b_bar_y - S_y/n_elhd. Cero si McCormick resulto exacto
        en el optimo (caso tipico: uno de b_bar_y/N_ciclos_y queda pegado a
        una de sus cotas); un residuo grande indica que conviene refinar
        (piecewise McCormick, doc sec. 3.5) o pasar al Camino B
        (Lagrangeano)."""
        if self.mine_system.battery_degradation is None:
            return None
        if self.macroblock is not None:
            # Sin envolvente que validar: en un bloque de macrobloque b_bar
            # esta fijo y N_ciclos no esta ligado a la energia (ver
            # _fix_degradation_for_macroblock), el residuo no significa nada.
            return None
        y = self.year
        n_ciclos_val = value(self.model.N_ciclos[y], exception=False)
        b_bar_val = value(self.model.b_bar[y], exception=False)
        s_val = value(self.model.S[y], exception=False)
        if n_ciclos_val is None or b_bar_val is None or s_val is None:
            return None  # bloque aun no resuelto
        n_elhd = value(self.model.n_elhd_bd[y])
        return n_ciclos_val * b_bar_val - s_val / n_elhd

    def _add_state_linking(self, model):
        # prev_bound: mismo tope fisico que ya usa la restriccion operativa
        # correspondiente (max_n_chargers) -- necesario para que
        # Strengthened Benders quede bien planteado (ver docstring de
        # _add_linear_state).
        self._add_linear_state(model, "N_chargers", "N_chargers",
                                model.Delta_N_chargers, model.N_chargers, model.stations_set,
                                prev_bound=model.max_bays_k)

        # Potencia de subestacion: decidida UNA sola vez para todo el
        # horizonte (ya no Delta/stock año a año, ver BoundRules en
        # functions.py) -- usa el acople "global_once", igual que G_g/H.
        # El estado que cruza los anios es el CONTEO de modulos, no la potencia:
        # n_ssee_k es entera (P_max_k = P_SSEE_STEP * n_ssee_k, ver
        # ConstraintRules.ssee_discreta) y eso habilita el redondeo entero del
        # corte de factibilidad. Fijar el conteo fija la potencia, asi que es
        # equivalente como estado.
        self._add_global_once_state(model, "n_ssee_k", "n_ssee_k", model.stations_set)

        if len(list(model.gen_set)) > 0:
            # G_g ya no tiene Delta/indice de año (decidida una sola vez
            # para todo el horizonte, ver BoundRules) -- usa el acople
            # "global_once", no el de stock+Delta.
            self._add_global_once_state(model, "G", "G_g", model.gen_set)

        if len(list(model.storage_set)) > 0:
            self._add_global_once_state(model, "H", "H", None)

        self._add_degradation_state(model)

    def _cota_credito_futuro(self, model):
        """Cota superior del credito por valor residual de las baterias en los años
        posteriores a este (solo con cohortes; 0 sin ellas o en el ultimo año).
        El credito de las que salen con su LHD y el del final del horizonte se
        restan sin un costo en el mismo año; un reemplazo paga c_bat y acredita a
        lo mas c_bat (neto >= 0). Asi Phi_{y+1} >= -(salidas posteriores a y +
        final), con cada bateria valorada a lo mas como nueva."""
        if self.is_last_year or not self.constraint_rules.usa_cohortes():
            return 0.0
        ob = self.objective_rules
        dc = ob.datos_cohortes(model)
        cb = value(model.c_bat_replace)
        y, T = self.year, dc["years"][-1]
        salida = sum(x * cb * value(ob._df_inicio(model, t)) for (c, t), x in dc["X"].items() if t > y)
        n_T = sum(n for (c, t), n in dc["L"].items() if t == T)
        return float(salida + cb * value(ob._discount_factor(model, T)) * n_T)

    def _add_cost_to_go(self, model):
        # Sin cohortes todos los terminos de costo (inversion, energia,
        # reemplazo de bateria) son no-negativos (documento/ObjectiveRules.
        # total_cost), por lo que Phi_{y+1} >= 0 siempre: alpha >= 0 es una
        # cota inferior trivial valida que evita que el forward pass sea no
        # acotado antes de que existan cortes (iteracion 1, lista de cortes
        # vacia). Con cohortes el credito por valor residual puede dejar
        # negativo el costo de los años que siguen y la cota trivial pasa a ser
        # -(credito maximo posible), ver _cota_credito_futuro.
        model.alpha = pyo.Var(domain=pyo.Reals, bounds=(-self._cota_credito_futuro(model), None))
        model.cuts = pyo.ConstraintList()
        if self.is_last_year:
            # Documento sec. 6.1: "alpha_Y = 0 fijado en el ultimo año (no
            # tiene futuro)". Sin fijar esto, las cotas quedan mal sin error
            # visible (documento sec. 10).
            model.alpha.fix(0.0)

    def set_fleet_degradation(self, b_bar, replace):
        """Re-fija la capacidad de bateria y el reemplazo de la FLOTA en un
        bloque de macrobloque. El driver la llama en cada iteracion del
        forward, porque ambos valores dependen del estado heredado D_hat de
        esa iteracion (ver macroblocks.coordinate_b_bar) y el bloque Pyomo se
        construye una sola vez."""
        if self.macroblock is None:
            raise ValueError(
                "set_fleet_degradation es solo para bloques de macrobloque: "
                "en un bloque del año completo b_bar y R son variables."
            )
        if self.mine_system.battery_degradation is None:
            return
        y = self.year
        self.macroblock["b_bar"] = float(b_bar)
        self.macroblock["replace"] = 1 if replace else 0
        self.model.b_bar[y].fix(float(b_bar))
        self.model.R[y].fix(1 if replace else 0)

    def clear_cuts(self):
        """Vacia la lista de cortes del bloque. Los bloques de macrobloque
        reciben los cortes del año replicados en cada iteracion del forward
        (ver BendersCutManager.add_year_cuts_to_macroblock), asi que hay que
        limpiarlos antes de volver a agregarlos o se acumularian duplicados
        --y con los estados ajenos congelados en valores ya viejos."""
        self.model.cuts.clear()

    def set_heritage(self, values):
        """Actualiza los parametros heredados <estado>_hat con el estado
        optimo del año anterior (o los stocks iniciales si year==y1). El
        driver forward/backward llama esto antes de cada resolucion.

        :param values: dict {state_name: valor} para estados escalares
            (H, CumS), o {state_name: {idx: valor}} para estados indexados
            (N_chargers, G).
        """
        for link in self.state_links:
            state_name = link["state"]
            if state_name not in values:
                continue
            if link["hat"] is None:
                # Estado que este bloque decide (primer año del horizonte):
                # no tiene parametro heredado que actualizar.
                continue
            hat = getattr(self.model, link["hat"])
            new_value = values[state_name]
            if link["index_set"] is None:
                hat.set_value(float(new_value))
            else:
                for idx, v in new_value.items():
                    # Un bloque de macrobloque solo tiene los indices de SU
                    # nave: el estado recibido trae el de todas, y los ajenos
                    # se ignoran (los decide el bloque del macrobloque que
                    # corresponda).
                    if idx in hat:
                        hat[idx].set_value(float(v))

    def extract_state(self):
        """Extrae x̂_y: el estado optimo de ESTE bloque ya resuelto (para
        alimentar set_heritage() del bloque year+1 en el forward pass, y
        como punto base x̂_{y,k} al construir un corte para el bloque
        anterior -- documento sec. 6.2). Formato identico al que espera
        set_heritage: {state_name: valor} o {state_name: {idx: valor}}.

        Estados "global_once" (G, H) no tienen indice de año en el
        componente Pyomo real (decidida una sola vez para todo el
        horizonte, ver _add_global_once_state) -- se leen directo, sin
        agregar self.year al indice."""
        result = {}
        for link in self.state_links:
            state_var = getattr(self.model, link["state_var"])
            is_global_once = link.get("kind") == "global_once"
            if link["index_set"] is None:
                result[link["state"]] = value(state_var if is_global_once else state_var[self.year])
            else:
                result[link["state"]] = {
                    idx: value(state_var[idx] if is_global_once else state_var[idx, self.year])
                    for idx in link["index_set"]
                }
        return result

    def extract_full_solution(self):
        """Vuelca TODAS las variables de este bloque ya resuelto (no solo
        el estado -- ver extract_state) para reconstruir un reporte
        completo: Printer necesita las variables operativas (carga,
        asignacion, red, etc.), no solo N_chargers/G/H/CumS. Formato:
        {nombre_variable: {indice: valor}} o {nombre_variable: valor} si es
        escalar (sin indice). Los nombres son los mismos que usa el modelo
        monolitico para las variables "reales" (N_chargers, G_g, H, Z, Y,
        P, ...); las variables internas del bloque (alpha, *_hat, *_prev,
        W_s) no tienen equivalente monolitico y el llamador las descarta."""
        result = {}
        for var_comp in self.model.component_objects(pyo.Var, active=True):
            name = var_comp.name
            if var_comp.is_indexed():
                result[name] = {
                    idx: value(var_comp[idx])
                    for idx in var_comp
                    if var_comp[idx].value is not None
                }
            else:
                v = value(var_comp, exception=False)
                if v is not None:
                    result[name] = v
        return result
