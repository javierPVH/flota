"""Selectores de lectura reutilizables (consultas optimizadas).

Helpers para evitar N+1 al pintar listados/informes: resuelven en una sola
consulta datos que, fila a fila, dispararían una query por vehículo.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from django.db.models import Case, DateField, F, OuterRef, Q, Subquery, Value, When, Window
from django.db.models.functions import RowNumber, TruncMonth
from django.utils import timezone

from .models import Assignment, Contract, KmReading, VehicleLink
from .models.enums import AssignmentStatus


def active_link_q(today: date | None = None) -> Q:
    """Vínculo de sustitución VIGENTE.

    Sin fecha de fin, o con un cierre PROGRAMADO que todavía no ha llegado: el
    sustituto sigue cubriendo hasta ese día, así que el principal continúa
    bloqueado. Un cierre con fecha de hoy o anterior ya no cubre.
    """
    reference = today or timezone.localdate()
    # N7: un vínculo DESACTIVADO no cubre nada (ni bloquea al principal).
    return (Q(end_date__isnull=True) | Q(end_date__gt=reference)) & Q(is_active=True)


def current_assignment_q(today: date | None = None, prefix: str = "") -> Q:
    """Asignación ACEPTADA VIGENTE — el criterio único de «en curso» (R3-02).

    Sin fecha de fin, o con un fin PROGRAMADO que aún no ha llegado (una
    necesidad temporal concedida con fechas — `grant`/`accept` con `end_date`
    copian la fecha prevista). Es el mismo patrón de vigencia que
    `active_link_q`: un fin con fecha de hoy o anterior ya no cuenta (fin ==
    inicio de la siguiente es el relevo válido del dominio).

    `prefix` permite aplicarlo a través de una relación
    (`current_assignment_q(prefix="assignments__")` en `vehicles_for`).

    **En un coche MULTIUSUARIO ninguna asignación es vigente**, por definición:
    lo usa un número indeterminado de personas, así que no hay «quién lo
    lleva». Su histórico admite tantos conductores como haga falta —y
    solapados—, pero son un registro de quién lo usó y no una puerta: eso es
    justo lo que esta línea impide. Va AQUÍ y no en cada consulta porque este
    es el criterio único (R3-02): de aquí cuelgan `vehicles_for` (y con ella el
    ámbito de escritura de km y combustible), `current_driver_map`, `users_for`
    y `readable_documents`, y escribirlo en cada una habría dejado a la mitad
    dando acceso. Quien responde del coche es su supervisor, que entra por otra
    rama (`Q(supervisor=user)`) y no por una asignación.
    """
    reference = today or timezone.localdate()
    return (
        Q(**{f"{prefix}end_date__isnull": True}) | Q(**{f"{prefix}end_date__gt": reference})
    ) & Q(
        **{
            f"{prefix}status": AssignmentStatus.ACCEPTED,
            # N7: una asignación desactivada no da conductor vigente.
            f"{prefix}is_active": True,
            f"{prefix}vehicle__is_multiuser": False,
        }
    )


def current_usage_q(today: date | None = None, prefix: str = "") -> Q:
    """Reparto de uso VIGENTE — el criterio único, como el de la asignación.

    Un reparto empieza (`start_date`, que puede no tenerla: entonces es «desde
    siempre») y termina (`end_date`, con la misma vigencia que todo lo demás:
    un fin de hoy o anterior ya no cuenta). Vivía escrito a mano dentro de
    `VehicleUsageViewSet.mine`, y al pasar a dar ÁMBITO tiene que ser uno solo:
    dos definiciones de «vigente» acaban diciendo que un coche se ve en una
    pantalla y no en la otra.

    `prefix` lo aplica a través de la relación (`current_usage_q(
    prefix="usages__")` en `vehicles_for`), igual que su hermana.

    **En un coche MULTIUSUARIO ningún reparto es vigente**, por la misma razón
    que ninguna asignación lo es: de un coche de pool responde su supervisor,
    que es quien registra sus km y su combustible, y su histórico de
    conductores no es una puerta. Si el reparto lo fuera, sería la puerta de
    atrás que deshace esa regla.
    """
    reference = today or timezone.localdate()
    return (
        (Q(**{f"{prefix}start_date__isnull": True}) | Q(**{f"{prefix}start_date__lte": reference}))
        & (Q(**{f"{prefix}end_date__isnull": True}) | Q(**{f"{prefix}end_date__gt": reference}))
        # N7: un reparto desactivado no reparte nada.
        & Q(**{f"{prefix}is_active": True, f"{prefix}vehicle__is_multiuser": False})
    )


def current_driver_map(vehicle_ids: Iterable[int]) -> dict[int, object]:
    """`{vehicle_id: driver}` del conductor con asignación aceptada vigente.

    Una sola query para todos los vehículos (hay como mucho una asignación
    aceptada vigente por vehículo — constraint `unique_active_assignment` para
    las de fin abierto; los flujos `accept`/`grant`/`set_driver` cierran la
    vigente antes de crear otra, también con fin programado).
    """
    assignments = Assignment.objects.filter(
        current_assignment_q(), vehicle_id__in=list(vehicle_ids)
    ).select_related("driver")
    return {a.vehicle_id: a.driver for a in assignments}


def latest_reading_map(vehicle_ids: Iterable[int]) -> dict[int, KmReading]:
    """`{vehicle_id: última lectura VÁLIDA}` sin materializar el histórico (R3-11).

    El patrón anterior («traer TODAS las lecturas ordenadas y quedarse con la
    primera por vehículo» con `setdefault`) acotaba las *queries* pero no las
    FILAS: con 500 vehículos × 3 años ≈ 18.000 filas hidratadas por llamada — y
    esto alimenta la pantalla de inicio de la app de campo, no un job nocturno.
    Aquí decide la base de datos con `ROW_NUMBER() OVER (PARTITION BY ...)`:
    viaja una fila por vehículo. Portable (SQLite en dev, Postgres en real).

    «Válida» = `km_reading` no nulo, con fecha y activa; desempate por `id`
    (el mismo criterio que el no-retroceso del odómetro).
    """
    return {
        reading.vehicle_id: reading
        for reading in KmReading.objects.filter(
            vehicle_id__in=list(vehicle_ids), km_reading__isnull=False, is_active=True
        )
        .exclude(reading_date__isnull=True)
        .annotate(
            _pos=Window(
                RowNumber(),
                partition_by=[F("vehicle_id")],
                order_by=[F("reading_date").desc(), F("id").desc()],
            )
        )
        .filter(_pos=1)
    }


def current_contract_map(vehicle_ids: Iterable[int]) -> dict[int, Contract]:
    """`{vehicle_id: contrato VIGENTE}` en una sola consulta.

    «Vigente» es el mismo criterio que usa `alerts.check_km_overage`: sin fecha
    de fin real y activo; si hubiera varios, manda el de `start_date` más
    reciente (desempate por `id`). Lo pinta el listado de vehículos —las fechas
    de inicio y fin prevista son el bloque de servicio que mira HSE— y el
    informe, así que se resuelve como el conductor o la última lectura: una
    fila por vehículo y no una query por fila.
    """
    return {
        contract.vehicle_id: contract
        for contract in Contract.objects.filter(
            vehicle_id__in=list(vehicle_ids), end_date__isnull=True, is_active=True
        )
        .annotate(
            _pos=Window(
                RowNumber(),
                partition_by=[F("vehicle_id")],
                order_by=[F("start_date").desc(nulls_last=True), F("id").desc()],
            )
        )
        .filter(_pos=1)
    }


def service_contract_map(vehicle_ids: Iterable[int]) -> dict[int, Contract]:
    """`{vehicle_id: contrato de SERVICIO}`: el vigente o, sin él, el último cerrado.

    Es lo que mira HSE —inicio, fin previsto y **fin real**—: con solo el
    vigente (`current_contract_map`) el fin real no podía salir nunca, porque
    tenerlo es justo lo que hace que un contrato deje de ser vigente. Manda el
    vigente; si no hay, el de `start_date` más reciente. Una consulta.
    """
    return {
        contract.vehicle_id: contract
        for contract in Contract.objects.filter(vehicle_id__in=list(vehicle_ids), is_active=True)
        .annotate(
            _cerrado=Case(When(end_date__isnull=True, then=Value(0)), default=Value(1)),
        )
        .annotate(
            _pos=Window(
                RowNumber(),
                partition_by=[F("vehicle_id")],
                order_by=[
                    F("_cerrado").asc(),
                    F("start_date").desc(nulls_last=True),
                    F("id").desc(),
                ],
            )
        )
        .filter(_pos=1)
    }


def month_baseline_reading_map(vehicle_ids: Iterable[int]) -> dict[int, KmReading]:
    """`{vehicle_id: última lectura ANTERIOR al mes de su última lectura}`.

    Es el punto de partida del **kilometraje mensual**: lo recorrido en el mes
    de la última lectura es esa lectura menos esta. Mismo criterio de «válida»
    que `latest_reading_map` y, como allí, una fila por vehículo: el tope (el
    día 1 del mes de la última) es distinto en cada coche, así que lo resuelve
    una subconsulta correlada y no un corte común. Sin lectura anterior a ese
    mes, el coche no tiene clave.
    """
    validas = KmReading.objects.filter(km_reading__isnull=False, is_active=True).exclude(
        reading_date__isnull=True
    )
    ultima = (
        validas.filter(vehicle_id=OuterRef("vehicle_id"))
        .order_by("-reading_date", "-id")
        .values("reading_date")[:1]
    )
    return {
        reading.vehicle_id: reading
        for reading in validas.filter(vehicle_id__in=list(vehicle_ids))
        .annotate(_tope=TruncMonth(Subquery(ultima, output_field=DateField())))
        .filter(reading_date__lt=F("_tope"))
        .annotate(
            _pos=Window(
                RowNumber(),
                partition_by=[F("vehicle_id")],
                order_by=[F("reading_date").desc(), F("id").desc()],
            )
        )
        .filter(_pos=1)
    }


def active_substitution_map(
    vehicle_ids: Iterable[int], today: date | None = None
) -> dict[int, VehicleLink]:
    """N9: `{main_vehicle_id: vínculo activo}` en una sola consulta.

    Un principal con vínculo activo está BLOQUEADO: no admite asignaciones ni
    lecturas de km mientras el sustituto opere por él.
    """
    links = VehicleLink.objects.filter(
        active_link_q(today), main_vehicle_id__in=list(vehicle_ids)
    ).select_related("substitute_vehicle")
    return {link.main_vehicle_id: link for link in links}


def active_substitution_by_substitute(
    vehicle_ids: Iterable[int], today: date | None = None
) -> dict[int, VehicleLink]:
    """N9 al revés: `{substitute_vehicle_id: vínculo activo}`, en una consulta.

    El mapa de `active_substitution_map` va del principal al vínculo, y sirve
    para bloquearlo. Este es el reverso: lo necesita quien conduce el sustituto
    para saber POR QUÉ coche está operando — sin él, la ficha del sustituto no
    puede nombrar a su principal si ese principal cae fuera de su ámbito.
    """
    links = VehicleLink.objects.filter(
        active_link_q(today), substitute_vehicle_id__in=list(vehicle_ids)
    ).select_related("main_vehicle")
    return {link.substitute_vehicle_id: link for link in links}


def active_link_covered_by(vehicle, today: date | None = None) -> VehicleLink | None:
    """Vínculo activo en el que `vehicle` es el SUSTITUTO (o None)."""
    return (
        VehicleLink.objects.filter(active_link_q(today), substitute_vehicle=vehicle)
        .select_related("main_vehicle")
        .first()
    )


def active_link_blocking(vehicle, today: date | None = None) -> VehicleLink | None:
    """Vínculo activo que bloquea a `vehicle` como principal (o None)."""
    return (
        VehicleLink.objects.filter(active_link_q(today), main_vehicle=vehicle)
        .select_related("substitute_vehicle")
        .first()
    )
