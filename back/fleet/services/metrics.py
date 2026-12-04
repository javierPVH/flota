"""Métricas derivadas para los fronts (Fase A1).

Dos consultas de solo lectura que la API expone en JSON:

- `vehicle_summary(vehicle)` → métricas de la ficha (HU-1.2/3.4): coste, km
  consumidos/contratados/restantes, proyección lineal a fin de contrato con
  nivel en tres tramos (`within` / `watch` / `over`) y penalización estimada.
- `fleet_summary(user)` → agregados del dashboard (G1): totales por estado y
  uso, coste mensual, facturado del mes vs el anterior, ITV próximas, el
  mantenimiento anual obligatorio (GAP-8) y alertas abiertas. Acotado por rol
  vía `vehicles_for(user)`.

La proyección usa el mismo criterio lineal que `alerts.check_km_overage`
(km recorridos / días transcurridos × días totales del contrato).
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, F, OuterRef, Subquery, Sum
from django.utils import timezone

from fleet.models import (
    Alert,
    Contract,
    FuelConsumption,
    Incident,
    Invoice,
    KmReading,
    MaintenancePlan,
    Vehicle,
)
from fleet.models.enums import OUT_OF_FLEET, AlertStatus, AlertType, IncidentStatus
from fleet.scoping import vehicles_for
from fleet.selectors import (
    active_link_blocking,
    active_link_covered_by,
    active_substitution_by_substitute,
    active_substitution_map,
    current_driver_map,
    latest_reading_map,
)
from fleet.services.alerts import add_months

# Niveles de proyección (semáforo de tres tramos de las visuales).
LEVEL_WITHIN = "within"  # dentro de lo contratado
LEVEL_WATCH = "watch"  # cerca del límite (>= FLEET_KM_WATCH_PCT)
LEVEL_OVER = "over"  # exceso previsto

# Días por año de contrato (media, considera bisiestos) para el reparto anual.
YEAR_DAYS = 365.25


def _km_level(projected: float, limit: float) -> str:
    """Semáforo de tres tramos comparando una proyección con su límite."""
    if not limit:
        return LEVEL_WITHIN
    if projected > limit:
        return LEVEL_OVER
    if projected / limit * 100 >= settings.FLEET_KM_WATCH_PCT * 100:
        return LEVEL_WATCH
    return LEVEL_WITHIN


def _penalty(overage_km: int, penalty_per_km) -> Decimal | None:
    """Penalización estimada = km de exceso × €/km (o None si no hay tarifa)."""
    if overage_km and penalty_per_km is not None:
        return (Decimal(overage_km) * penalty_per_km).quantize(Decimal("0.01"))
    return None


def _active_contract(vehicle: Vehicle) -> Contract | None:
    """Contrato vigente (sin fecha de fin real), el más reciente."""
    return (
        vehicle.contracts.filter(end_date__isnull=True, is_active=True)
        .order_by("-start_date")
        .first()
    )


def _latest_reading(vehicle: Vehicle) -> KmReading | None:
    return (
        KmReading.objects.filter(vehicle=vehicle, km_reading__isnull=False, is_active=True)
        .exclude(reading_date__isnull=True)
        .order_by("-reading_date", "-id")
        .first()
    )


def _observed_pace(vehicle: Vehicle, contract: Contract | None, latest: KmReading | None):
    """km/día observados desde el inicio del contrato, o None si faltan datos.

    Es la base de TODA proyección (mismo criterio lineal que
    `alerts.check_km_overage`): hace falta contrato vigente con km y fechas,
    una última lectura con fecha y km recorridos por encima del inicial; con
    km ilimitados (N3) no se proyecta.
    """
    if contract is None or vehicle.unlimited_km or latest is None or latest.km_reading is None:
        return None
    if not (contract.contract_km and contract.start_date and contract.planned_end_date):
        return None
    km_driven = max(0, latest.km_reading - (vehicle.km_start or 0))
    if not km_driven:
        return None
    total_days = (contract.planned_end_date - contract.start_date).days
    elapsed_days = (latest.reading_date - contract.start_date).days
    if total_days <= 0 or elapsed_days <= 0:
        return None
    return km_driven / elapsed_days


def _current_contracts(ids: list[int]) -> dict[int, Contract]:
    """Contrato vigente por vehículo (el más reciente), en UNA consulta."""
    contracts: dict[int, Contract] = {}
    for contract in Contract.objects.filter(
        vehicle_id__in=ids, end_date__isnull=True, is_active=True
    ).order_by("vehicle_id", "-start_date"):
        contracts.setdefault(contract.vehicle_id, contract)
    return contracts


def monthly_pace_map(user, ids: list[int]) -> dict[int, dict]:
    """R5-15: matrícula y media mensual de km por vehículo, en TRES consultas.

    Es lo único que `driver-candidates` necesita de la proyección para ordenar
    el desplegable. Componer el summary completo (sustituciones, mantenimiento,
    combustible, incidencias…) de casi toda la flota eran ocho consultas y un
    dict de treinta claves por coche para leer dos. Acotado al ámbito del rol,
    como `vehicle_summaries`; un coche sin datos va con `monthly_avg: None`.
    """
    vehicles = list(
        vehicles_for(user)
        .exclude(state__in=OUT_OF_FLEET)
        .filter(id__in=ids)
        .only("id", "plate", "km_start", "unlimited_km")
    )
    ids = [v.id for v in vehicles]
    contracts = _current_contracts(ids)
    latest = latest_reading_map(ids)
    out: dict[int, dict] = {}
    for v in vehicles:
        pace = _observed_pace(v, contracts.get(v.id), latest.get(v.id))
        out[v.id] = {"plate": v.plate, "monthly_avg": None if pace is None else round(pace * 30)}
    return out


def _maintenance_due_map(ids: list[int]) -> dict[int, date]:
    """GAP-8: próximo mantenimiento por vehículo (el plan que antes venza).

    Misma doctrina que el dashboard y `check_maintenance`: el ciclo efectivo es
    min(ciclo del plan, 12 meses) —la anual es obligatoria, un plan a más de 12
    meses no exime— y solo acredita un plan con ancla de FECHA. Vehículo sin
    plan anclado = sin clave en el mapa.
    """
    due_map: dict[int, date] = {}
    for vehicle_id, every_months, last_done in MaintenancePlan.objects.filter(
        vehicle_id__in=ids, is_active=True
    ).values_list("vehicle_id", "every_months", "last_done_date"):
        if last_done is None:
            continue
        due = add_months(last_done, min(every_months or 12, 12))
        if vehicle_id not in due_map or due < due_map[vehicle_id]:
            due_map[vehicle_id] = due
    return due_map


def decimal_str(value) -> str | None:
    """Decimal -> cadena con 2 decimales (o None), como los `DecimalField`.

    Un Decimal suelto en el dict del summary lo renderiza DRF como NUMERO
    (55.5), mientras el mismo dato por serializer sale como cadena ("55.50").
    Los fronts leen el gasto de combustible del summary Y del listado de
    vehiculos: aqui se fija UNA forma para los dos.
    """
    return None if value is None else f"{value:.2f}"


def fuel_latest_map(ids: list[int]) -> dict[int, dict]:
    """ÚLTIMA anotación del consumo medio por vehículo (valor y fecha), 1 consulta.

    Cada fila de `FuelConsumption` es una anotación con día; lo que interesa
    en el KPI de la ficha, la columna de gestión y la pista del modal de campo
    es la más reciente. El «primero por vehículo» se resuelve en Python sobre
    un orden estable (la doctrina de `selectors.py`: nada por fila).
    """
    # Solo la fila más reciente de cada coche viaja (subconsulta correlada,
    # como `latest_reading_map` desde R3-11): antes se traía el histórico
    # ENTERO de consumo de los coches de la página para quedarse con uno.
    ultima = (
        FuelConsumption.objects.filter(vehicle_id=OuterRef("vehicle_id"), is_active=True)
        .order_by("-reading_date", "-pk")
        .values("pk")[:1]
    )
    rows = (
        FuelConsumption.objects.filter(vehicle_id__in=ids, is_active=True)
        .annotate(ultima_pk=Subquery(ultima))
        .filter(pk=F("ultima_pk"))
        .values_list("vehicle_id", "avg_consumption", "reading_date")
    )
    return {
        vehicle_id: {"avg_consumption": avg_consumption, "reading_date": reading_date}
        for vehicle_id, avg_consumption, reading_date in rows
    }


def monthly_km(latest, baseline) -> int | None:
    """Kilometraje mensual: lo recorrido en el mes de la ÚLTIMA lectura.

    `latest` es la última lectura del coche y `baseline` la última anterior a
    ese mes (`selectors.month_baseline_reading_map`). Sin las dos no hay cifra
    —un coche con una sola lectura no ha «recorrido» nada que se pueda medir—,
    y una resta negativa (una errata en el odómetro) tampoco se enseña.
    """
    if latest is None or baseline is None:
        return None
    if latest.km_reading is None or baseline.km_reading is None:
        return None
    km = latest.km_reading - baseline.km_reading
    return km if km >= 0 else None


def monthly_fuel_estimate(km: int | None, avg_consumption) -> Decimal | None:
    """Consumo mensual ESTIMADO (litros, o kWh en un eléctrico).

    No hay serie de litros repostados (se retiró en la `0060`: medía el
    extracto de la tarjeta), así que es un cálculo y se dice como tal: los km
    del mes por el último consumo medio anotado (por 100 km).
    """
    if km is None or avg_consumption is None:
        return None
    return (Decimal(km) * Decimal(avg_consumption) / Decimal(100)).quantize(Decimal("0.01"))


def vehicle_summary(vehicle: Vehicle, today: date | None = None) -> dict:
    """Métricas de la ficha del vehículo (HU-1.2/3.4). Todo puede ser None si faltan datos."""
    today = today or timezone.localdate()
    return _compose_summary(
        vehicle,
        _active_contract(vehicle),
        _latest_reading(vehicle),
        current_driver_map([vehicle.id]).get(vehicle.id),
        today,
        link=active_link_blocking(vehicle, today),
        covering=active_link_covered_by(vehicle, today),
        maintenance_due=_maintenance_due_map([vehicle.id]).get(vehicle.id),
        open_incidents=Incident.objects.filter(vehicle=vehicle, is_active=True)
        .exclude(status=IncidentStatus.CLOSED)
        .count(),
        fuel_latest=fuel_latest_map([vehicle.id]).get(vehicle.id),
    )


def projection_visible(user) -> bool:
    """¿Se le enseña a `user` la proyección de km (y su alerta de exceso)?

    Es cosa de gestión —supervisor y admin— y de HSE, que lee. El conductor
    registra los km, pero el exceso proyectado se arregla cambiando quién lleva
    el coche, y esa decisión no es suya: a él no se le pinta ni la barra de
    proyección ni la alerta `km_overage` (misma regla en `AlertViewSet`).
    """
    return bool(getattr(user, "is_management", False) or getattr(user, "is_hse", False))


#: Lo que el resumen lleva del contrato y es de GESTIÓN: la cuota, la
#: penalización por km y el enlace a su carpeta de Drive. `/contracts/` ya le
#: contesta 403 al conductor; por el resumen le llegaban igual.
MANAGEMENT_ONLY_CONTRACT_FIELDS = ("month_fee", "penalty_per_km", "drive_url")


def redact_for(user, summary: dict) -> dict:
    """Recorta de un resumen lo que `user` no debe leer (en el sitio).

    La proyección, a quien no la ve (`projection_visible`); y del contrato,
    los costes y su enlace a quien no es gestión — los km contratados y las
    fechas se quedan, que es lo que pinta la app de campo.
    """
    if not projection_visible(user):
        summary["projection"] = None
    # X1: el seguro es de la administración (la clave se queda, a nulo).
    if not getattr(user, "is_admin", False) and "insurance_expiry_date" in summary:
        summary["insurance_expiry_date"] = None
    contract = summary.get("contract")
    if contract and not getattr(user, "is_management", False):
        for campo in MANAGEMENT_ONLY_CONTRACT_FIELDS:
            contract[campo] = None
    return summary


def vehicle_summaries(user, ids: list[int] | None = None) -> list[dict]:
    """Summaries de TODOS los vehículos visibles por `user` (O2 de
    OPTIMIZACION_Y_ERRORES.md): la app de campo hacía un GET por coche.

    Consultas ACOTADAS sea cual sea el tamaño de la flota: 1 de vehículos +
    1 de contratos vigentes + 1 de últimas lecturas + 1 de conductores
    (`current_driver_map` ya es bulk) + 1 de planes de mantenimiento (GAP-8).
    El "primero por vehículo" se resuelve en Python con `setdefault` sobre un
    orden estable.
    """
    today = timezone.localdate()
    scope = vehicles_for(user).exclude(state__in=OUT_OF_FLEET)
    if ids is not None:
        # PR5: recorte opcional (siempre DENTRO del ámbito del rol).
        scope = scope.filter(id__in=ids)
    vehicles = list(scope)
    ids = [v.id for v in vehicles]

    contracts = _current_contracts(ids)

    # R3-11: la última lectura la decide la BD (una fila por vehículo), no un
    # `setdefault` sobre el histórico entero hidratado.
    latest = latest_reading_map(ids)

    drivers = current_driver_map(ids)
    links = active_substitution_map(ids, today)  # N9: principales bloqueados (1 query)
    # Y el reverso, también en una: qué principal cubre cada sustituto.
    covering = active_substitution_by_substitute(ids, today)
    maintenance = _maintenance_due_map(ids)  # GAP-8: próximo mantenimiento (1 query)
    fuel_latest = fuel_latest_map(ids)  # GAP-2: último consumo medio (1 query)
    # Incidencias abiertas por vehiculo (averia, mantenimiento...), en UNA
    # consulta: la tarjeta de campo pinta con esto su marca.
    open_incidents = dict(
        Incident.objects.filter(vehicle_id__in=ids, is_active=True)
        .exclude(status=IncidentStatus.CLOSED)
        .values_list("vehicle_id")
        .annotate(n=Count("id"))
        .order_by()
    )
    summaries = [
        _compose_summary(
            v,
            contracts.get(v.id),
            latest.get(v.id),
            drivers.get(v.id),
            today,
            link=links.get(v.id),
            covering=covering.get(v.id),
            maintenance_due=maintenance.get(v.id),
            open_incidents=open_incidents.get(v.id, 0),
            fuel_latest=fuel_latest.get(v.id),
        )
        for v in vehicles
    ]
    for summary in summaries:
        redact_for(user, summary)
    return summaries


def _compose_summary(
    vehicle: Vehicle,
    contract: Contract | None,
    latest: KmReading | None,
    driver,
    today: date | None = None,
    *,
    link=None,
    covering=None,
    maintenance_due: date | None = None,
    open_incidents: int = 0,
    fuel_latest: dict | None = None,
) -> dict:
    """Compone el summary desde datos ya resueltos (compartido single/bulk)."""
    today = today or timezone.localdate()
    km_current = latest.km_reading if latest else None
    km_driven = None
    if km_current is not None:
        km_driven = max(0, km_current - (vehicle.km_start or 0))

    summary: dict = {
        "vehicle": vehicle.id,
        "plate": vehicle.plate,
        "state": vehicle.state,
        "next_itv_date": vehicle.next_itv_date,
        # GAP-8: el vencimiento más cercano de sus planes anclados (o None).
        "next_maintenance_date": maintenance_due,
        # Incidencias sin cerrar (averia, mantenimiento, neumaticos...): la
        # tarjeta de campo pinta con esto su marca de "algo abierto".
        "open_incidents": open_incidents,
        # GAP-2: la última anotación del consumo medio (ordenador de a bordo,
        # l/100km o kWh/100km) y de qué día es. Alimenta el KPI de la ficha, la
        # columna del listado y la pista del modal de campo.
        "fuel_avg_consumption": decimal_str((fuel_latest or {}).get("avg_consumption")),
        "fuel_avg_date": (fuel_latest or {}).get("reading_date"),
        "insurance_expiry_date": vehicle.insurance_expiry_date,
        "unlimited_km": vehicle.unlimited_km,
        "is_substitute": vehicle.is_substitute,
        # N9: principal bloqueado mientras su sustituto opera por él.
        "blocked_by_link": (
            {
                "substitute_id": link.substitute_vehicle_id,
                "plate": link.substitute_vehicle.plate,
                "reason": link.get_reason_display(),
                "since": link.start_date,
            }
            if link is not None
            else None
        ),
        # N9 al revés: el sustituto dice a QUÉ principal está cubriendo, para que
        # la app de campo pueda emparejarlos aunque el principal no sea suyo.
        "substituting_for": (
            {
                "main_id": covering.main_vehicle_id,
                "plate": covering.main_vehicle.plate,
                "reason": covering.get_reason_display(),
                "since": covering.start_date,
            }
            if covering is not None
            else None
        ),
        "km_current": km_current,
        "km_reading_date": latest.reading_date if latest else None,
        # ¿La última lectura fue generada automáticamente (media mensual)? Sirve
        # para avisar de que ese km puede no corresponder con la realidad.
        "km_estimated": bool(latest.estimated) if latest else False,
        "km_driven": km_driven,
        "driver": {"id": driver.id, "name": driver.get_full_name() or driver.get_username()}
        if driver
        else None,
        "contract": None,
        "projection": None,
    }
    if contract is None:
        return summary

    summary["contract"] = {
        "id": contract.id,
        "month_fee": contract.month_fee,
        "contract_km": contract.contract_km,
        "contract_time": contract.contract_time,
        "penalty_per_km": contract.penalty_per_km,
        "start_date": contract.start_date,
        "planned_end_date": contract.planned_end_date,
        "drive_url": contract.drive_url,
    }

    # N3: con km ilimitados no hay proyección — los fronts pintan "Km ilimitados"
    # (distinguible de "sin contrato" porque `contract` sí viene).
    if vehicle.unlimited_km:
        return summary

    # Proyección lineal (mismo criterio que alerts.check_km_overage). El ritmo
    # observado lo calcula `_observed_pace`, compartido con `monthly_pace_map`.
    pace = _observed_pace(vehicle, contract, latest)
    if pace is None:
        return summary
    total_days = (contract.planned_end_date - contract.start_date).days
    projected = round(pace * total_days)
    remaining = contract.contract_km - km_driven
    monthly_avg = round(pace * 30)
    contracted_rate = (
        round(contract.contract_km / contract.contract_time) if contract.contract_time else None
    )
    pct = projected / contract.contract_km * 100
    level = _km_level(projected, contract.contract_km)
    overage = max(0, projected - contract.contract_km)
    estimated_penalty = _penalty(overage, contract.penalty_per_km)

    # --- Reparto anual proporcional (HU-3.4, enfoque por año) ----------------
    # Los km contratados son el tope del contrato completo; repartidos por año dan
    # el "cupo anual" (km ÷ años). La proyección anual compara el ritmo observado
    # (`pace`) con ese cupo, y la ventana del año en curso (según `today`) alimenta
    # la gráfica año a año de la ficha. Todo se deriva de contrato + última lectura
    # + km_start (sin consultar todas las lecturas: el endpoint masivo debe seguir
    # con nº de consultas acotado).
    if contract.contract_time:
        years = contract.contract_time / 12
    else:
        years = max(total_days / YEAR_DAYS, 1 / 12)
    annual_km = round(contract.contract_km / years)
    year_index = max(
        0, min(int((today - contract.start_date).days // YEAR_DAYS), math.ceil(years) - 1)
    )
    year_start_date = contract.start_date + timedelta(days=round(year_index * YEAR_DAYS))
    year_end_date = contract.start_date + timedelta(days=round((year_index + 1) * YEAR_DAYS))
    year_start_km = (vehicle.km_start or 0) + round(
        pace * (year_start_date - contract.start_date).days
    )
    annual_projected = round(pace * YEAR_DAYS)
    annual_pct = annual_projected / annual_km * 100 if annual_km else 0
    annual_level = _km_level(annual_projected, annual_km)
    annual_overage = max(0, annual_projected - annual_km)
    annual_estimated_penalty = _penalty(annual_overage, contract.penalty_per_km)

    summary["projection"] = {
        "km_remaining": remaining,
        "monthly_avg": monthly_avg,
        "contracted_rate": contracted_rate,
        "projected_end": projected,
        "pct_of_limit": round(pct, 1),
        "level": level,
        "overage_km": overage,
        "estimated_penalty": estimated_penalty,
        # Enfoque anual proporcional
        "contract_years": round(years, 2),
        "annual_km": annual_km,
        "year_index": year_index,
        "year_start_date": year_start_date,
        "year_end_date": year_end_date,
        "year_start_km": year_start_km,
        "annual_projected": annual_projected,
        "annual_pct": round(annual_pct, 1),
        "annual_level": annual_level,
        "annual_overage_km": annual_overage,
        "annual_estimated_penalty": annual_estimated_penalty,
    }
    return summary


def fleet_summary(user, today: date | None = None) -> dict:
    """Agregados del dashboard (G1), acotados al ámbito del usuario (rol)."""
    today = today or timezone.localdate()
    scope = vehicles_for(user)
    active = scope.exclude(state__in=OUT_OF_FLEET)
    ids = list(active.values_list("id", flat=True))

    by_state = dict(
        active.exclude(state="").values_list("state").annotate(n=Count("id")).order_by()
    )
    by_use = dict(
        active.exclude(business_use="")
        .values_list("business_use")
        .annotate(n=Count("id"))
        .order_by()
    )
    assigned = len(current_driver_map(ids))

    monthly_cost = Contract.objects.filter(
        vehicle_id__in=ids,
        end_date__isnull=True,
        month_fee__isnull=False,
        is_active=True,
    ).aggregate(total=Sum("month_fee"))["total"] or Decimal("0")

    month_start = today.replace(day=1)
    prev_month_end = month_start - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)

    def _invoiced(start: date, end: date):
        return Invoice.objects.filter(
            vehicle_id__in=ids,
            date__gte=start,
            date__lte=end,
            amount__isnull=False,
            is_active=True,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")

    itv_next_30d = active.filter(
        next_itv_date__isnull=False,
        next_itv_date__gte=today,
        next_itv_date__lte=today + timedelta(days=30),
    ).count()
    itv_overdue = active.filter(next_itv_date__lt=today).count()

    # N2: mismos agregados para el seguro (KPI del dashboard).
    insurance_next_30d = active.filter(
        insurance_expiry_date__isnull=False,
        insurance_expiry_date__gte=today,
        insurance_expiry_date__lte=today + timedelta(days=30),
    ).count()
    insurance_overdue = active.filter(insurance_expiry_date__lt=today).count()

    open_alerts = dict(
        Alert.objects.filter(vehicle_id__in=ids, status=AlertStatus.OPEN)
        .values_list("type")
        .annotate(n=Count("id"))
        .order_by()
    )

    # GAP-8: mantenimiento OBLIGATORIO una vez al año. La doctrina (min del
    # ciclo y 12 meses, solo planes con ancla de fecha) vive en
    # `_maintenance_due_map`, compartida con los summaries de la app de campo.
    next_due = _maintenance_due_map(ids)
    maintenance_overdue = sum(1 for d in next_due.values() if d < today)
    maintenance_next_30d = sum(
        1 for d in next_due.values() if today <= d <= today + timedelta(days=30)
    )

    # X1: el seguro es de la administración. A la supervisión no le viajan ni
    # sus dos indicadores ni el recuento de sus avisos (que `/alerts/` ya le
    # oculta): las claves se quedan, vacías, para no romper a quien las lee.
    if not user.is_admin:
        insurance_next_30d = insurance_overdue = None
        open_alerts.pop(AlertType.INSURANCE_DUE, None)

    return {
        "total": active.count(),
        "by_state": by_state,
        "by_business_use": by_use,
        "assigned": assigned,
        "unassigned": max(0, len(ids) - assigned),
        "monthly_cost": monthly_cost,
        "invoiced_this_month": _invoiced(month_start, today),
        "invoiced_previous_month": _invoiced(prev_month_start, prev_month_end),
        "itv_next_30d": itv_next_30d,
        "itv_overdue": itv_overdue,
        "insurance_next_30d": insurance_next_30d,
        "insurance_overdue": insurance_overdue,
        "maintenance_next_30d": maintenance_next_30d,
        "maintenance_overdue": maintenance_overdue,
        "maintenance_no_plan": len(ids) - len(next_due),
        "maintenance_ok": len(next_due) - maintenance_overdue - maintenance_next_30d,
        "open_alerts": open_alerts,
    }
