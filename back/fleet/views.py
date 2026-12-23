from datetime import date, timedelta
from decimal import Decimal

from auditlog.models import LogEntry
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date as _django_parse_date
from django.utils.dateparse import parse_datetime as _django_parse_datetime
from django.utils.text import slugify
from django_filters import rest_framework as filters
from django_filters.widgets import BooleanWidget
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from accounts.models import Role, UserRole
from accounts.permissions import (
    AdminWriteManagementOrDriverRead,
    AdminWriteManagementRead,
    HseReadOnly,
    IsAdmin,
    IsDriver,
    IsManagement,
    IsManagementOrDriverCreate,
    IsManagementOrDriverReadOnly,
    ManagementOrDriverReadWrite,
    ManagementReadWrite,
    ManagementWriteDriverRead,
)
from core.parsers import ObjectJSONParser as JSONParser
from core.throttling import PublicWriteThrottle

from .idempotency import IdempotentCreateMixin, run_idempotent
from .models import (
    Alert,
    Assignment,
    Brand,
    BusinessUnit,
    Company,
    Contract,
    Country,
    Document,
    DocumentDeletionRequest,
    DocumentSupplyRequest,
    DocumentTypeAccess,
    DriverChangeRequest,
    EmailLog,
    EmailOutbox,
    EmailSettings,
    EmailSignature,
    EmailTemplate,
    EmailTemplateKey,
    Event,
    FuelConsumption,
    FuelType,
    Incident,
    IncidentChangeRequest,
    Invoice,
    InvoiceAllocation,
    KmReading,
    MaintenancePlan,
    MaintenanceProgram,
    NotificationSchedule,
    Pep,
    ProfileChangeRequest,
    Project,
    ReadingChangeRequest,
    RecipientRole,
    Renting,
    ReportExport,
    Site,
    SupervisorPeriod,
    Vehicle,
    VehicleLink,
    VehicleModel,
    VehicleRequest,
    VehicleUsage,
    Workshop,
    driver_assignment_clash,
    driver_clash_message,
)
from .models.enums import (
    ACCESS_REQUEST_KINDS,
    EXCEPTION_REQUEST_KINDS,
    ONE_PER_DOCUMENT_KINDS,
    OUT_OF_FLEET,
    AlertLevel,
    AlertStatus,
    AlertType,
    AssignmentStatus,
    DocumentDeletionStatus,
    DocumentRequestKind,
    DocumentStatus,
    DocumentSupplyStatus,
    DocumentType,
    DriverChangeStatus,
    EventType,
    IncidentChangeStatus,
    IncidentStatus,
    IncidentType,
    ProfileChangeStatus,
    ReadingChangeKind,
    ReadingChangeStatus,
    VehicleRequestStatus,
)
from .scoping import (
    default_responsible,
    delete_denied,
    download_denied,
    download_needs_grant,
    has_access_grant,
    readable_documents,
    users_for,
    vehicles_for,
    view_denied,
    view_needs_grant,
)
from .selectors import current_assignment_q
from .serializers import (
    AlertSerializer,
    AssignmentSerializer,
    BrandSerializer,
    BusinessUnitSerializer,
    CompanySerializer,
    ContractSerializer,
    CountrySerializer,
    DocumentDeletionRequestSerializer,
    DocumentSerializer,
    DocumentSupplyRequestSerializer,
    DocumentTypeAccessSerializer,
    DriverChangeRequestSerializer,
    EmailLogSerializer,
    EmailSettingsSerializer,
    EmailSignatureSerializer,
    EmailTemplateSerializer,
    EventSerializer,
    FuelConsumptionSerializer,
    FuelTypeSerializer,
    IncidentChangeRequestSerializer,
    IncidentResolutionSerializer,
    IncidentSerializer,
    InvoiceAllocateSerializer,
    InvoiceAllocationSerializer,
    InvoiceSerializer,
    KmReadingSerializer,
    LogEntrySerializer,
    MaintenancePlanSerializer,
    MaintenanceProgramSerializer,
    NotificationScheduleSerializer,
    PepSerializer,
    ProfileChangeRequestSerializer,
    ProjectSerializer,
    ReadingChangeRequestSerializer,
    RentingSerializer,
    ReportExportSerializer,
    SiteSerializer,
    SupervisorPeriodSerializer,
    UsageSplitSerializer,
    VehicleLinkSerializer,
    VehicleModelSerializer,
    VehicleRequestMineSerializer,
    VehicleRequestSerializer,
    VehicleSerializer,
    VehicleUsageSerializer,
    WorkshopSerializer,
    sanitize_email_html,
)
from .services import (
    accidents,
    alerts,
    audit_revert,
    document_requests,
    document_supply,
    driver_requests,
    events,
    importer,
    incident_requests,
    incidents,
    insurance,
    itv,
    mailer,
    maintenance,
    metrics,
    notifications,
    profile_requests,
    reading_requests,
    reports,
    returns,
    substitution,
    supervisors,
    vehicle_requests,
)
from .services.archiver import (
    INLINE_MIME_TYPES,
    ExternalDeleteError,
    archive_document,
    extension_of,
    fetch_document,
    purge_document,
    verify_documents,
)


def parse_date(value):
    """`parse_date` de Django, con la fecha IMPOSIBLE como 400.

    El de Django devuelve ``None`` si el texto no tiene forma de fecha, pero
    LANZA `ValueError` si la tiene y no existe («2026-02-30»). Las acciones
    de este módulo leen fechas del cuerpo a mano, y esa excepción era un 500
    al alcance de cualquiera —también del conductor, en consumo y `done/`—.
    """
    try:
        return _django_parse_date(value)
    except ValueError as exc:
        raise ValidationError({"detail": "Fecha no válida."}) from exc


#: Largo máximo de la nota de un recordatorio de campo (`vehicles/{id}/remind/`).
REMIND_MESSAGE_MAX = 2000

#: Cuánto puede adelantarse a la última lectura conocida el km que el CAMPO da
#: al marcar un mantenimiento hecho (`maintenance-plans/{id}/done/`).
DONE_KM_FIELD_MARGIN = 50_000


def _assert_not_insurance(user, template_key: str) -> None:
    """X1: la plantilla del seguro es de la administración.

    Sus avisos ya se le ocultaban a la supervisión, pero podía previsualizar
    la plantilla —que rinde el vencimiento del seguro del coche— o mandársela
    al conductor."""
    if template_key == EmailTemplateKey.INSURANCE_DUE and not getattr(user, "is_admin", False):
        raise ValidationError({"template_key": "Esa plantilla es de administración."})


def _lock_row(obj):
    """La misma fila, releída BAJO CANDADO (dentro de una transacción).

    Las bandejas leían el estado de una petición y decidían después, sin
    candado: dos administradores a la vez podían dejar, por ejemplo, un
    documento borrado con su petición «rechazada». Con la fila bloqueada, la
    segunda decisión espera a la primera y se encuentra la petición ya
    decidida — que es el 400 de siempre.
    """
    return type(obj).objects.select_for_update().get(pk=obj.pk)


def _is_pure_hse(user) -> bool:
    """HSE sin gestión ni conducción: el que solo lee cómo se usa la flota."""
    return bool(
        getattr(user, "is_authenticated", False)
        and user.is_hse
        and not user.is_management
        and not user.is_driver
    )


def parse_datetime(value):
    """Lo mismo para `parse_datetime` (el `expected_updated_at` del bloqueo
    optimista)."""
    try:
        return _django_parse_datetime(value)
    except ValueError as exc:
        raise ValidationError({"detail": "Fecha y hora no válidas."}) from exc


class Conflict(APIException):
    """409: el registro cambió desde que se cargó (bloqueo optimista)."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "El registro ha cambiado desde que lo cargaste. Recarga y reintenta."
    default_code = "conflict"


def _json_safe(value):
    """Valor serializable para el diff de preview (FKs → pk)."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if hasattr(value, "pk"):
        return value.pk
    return str(value)


# --- Scoping por rol ------------------------------------------------------


class ScopedByVehicleMixin:
    """Acota el queryset (y la escritura) a la flota visible por el usuario.

    `vehicle_lookup` es el path al vehículo desde el modelo del viewset:
    `""` para el propio `Vehicle`, `"vehicle"` para los que cuelgan de él.

    El ámbito depende de si la petición LEE o ACTÚA (`acting`): HSE añade toda
    la flota a la lectura y nada a la escritura, y las acciones POST resuelven
    su objeto con `get_object` sobre este mismo queryset — sin la distinción,
    un supervisor con HSE resolvería alertas de coches que no supervisa.
    """

    vehicle_lookup = "vehicle"
    #: Solo los cuatro endpoints de la pantalla de HSE (vehículos, km, consumo
    #: y su informe) piden a `vehicles_for` el ámbito ampliado del rol: en el
    #: resto, HSE no añade nada a la lectura (ver `scoping.vehicles_for`).
    hse_reads = False

    def acting(self) -> bool:
        """True si la petición escribe (cualquier método no seguro, acciones POST
        incluidas): el ámbito es entonces el de actuación, sin lo de HSE."""
        return self.request.method not in SAFE_METHODS

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        return self.scope_queryset(qs, user)

    def scope_queryset(self, qs, user):
        """Filtro de ámbito del NO-admin. Sobrescríbelo si el recurso puede
        colgar de algo más que de un vehículo (p. ej. documentos personales)."""
        vehicle_ids = vehicles_for(user, write=self.acting(), hse=self.hse_reads).values_list(
            "id", flat=True
        )
        lookup = "id__in" if self.vehicle_lookup == "" else f"{self.vehicle_lookup}__in"
        return qs.filter(**{lookup: vehicle_ids})

    def _assert_in_scope(self, serializer) -> None:
        """SEC1/M1: el no-admin solo escribe sobre vehículos de su ámbito.

        Sin esto, un PATCH {"vehicle": <ajeno>} movía el recurso (lectura,
        incidencia, documento…) fuera del ámbito del autor.

        M1: se resuelve el vehículo por `vehicle_lookup`, no por la clave
        literal `vehicle`. Con `main_vehicle` (vínculos) o `invoice__vehicle`
        (imputaciones) el `get("vehicle")` devolvía siempre None y la
        comprobación se saltaba **en silencio**: hoy esos dos son de escritura
        solo-admin, así que no era explotable, pero era una trampa para el
        siguiente recurso que colgara de un vehículo por otro campo.
        """
        user = self.request.user
        if user.is_admin or not self.vehicle_lookup:
            return
        target = self._target_vehicle(serializer)
        if target is None:
            return
        if not vehicles_for(user, write=True).filter(pk=target.pk).exists():
            raise PermissionDenied("El vehículo está fuera de tu ámbito.")

    def _target_vehicle(self, serializer):
        """El vehículo sobre el que escribe la petición, o ``None``."""
        if not self.vehicle_lookup:
            return None
        # Primer salto del path (`vehicle`, `main_vehicle`, `invoice`…).
        first = self.vehicle_lookup.split("__")[0]
        target = serializer.validated_data.get(first)
        # Si el path tiene más saltos, se recorre hasta el vehículo.
        for step in self.vehicle_lookup.split("__")[1:]:
            if target is None:
                return None
            target = getattr(target, step, None)
        return target

    def _assert_in_fleet(self, serializer) -> None:
        """Sobre un coche que ya salió de la flota no se da de alta nada desde
        el campo: quien lo supervisaba (o lo tenía repartido) seguía creando
        lecturas, consumo, incidencias y documentos sobre un coche devuelto.
        La administración sí, que es quien corrige su histórico."""
        if self.request.user.is_admin:
            return
        target = self._target_vehicle(serializer)
        if isinstance(target, Vehicle) and target.state in OUT_OF_FLEET:
            raise ValidationError({"vehicle": "Ese vehículo ya no está en la flota."})

    def perform_create(self, serializer):
        self._assert_in_scope(serializer)
        self._assert_in_fleet(serializer)
        serializer.save(**self.extra_create_kwargs())

    def perform_update(self, serializer):
        self._assert_in_scope(serializer)
        serializer.save()

    def extra_create_kwargs(self) -> dict:
        """Kwargs extra al crear (p. ej. fijar el autor). Sobrescríbelo si hace falta."""
        return {}


# --- N7: nada se borra ----------------------------------------------------


class DeactivateOnDestroyMixin:
    """N7: `DELETE` desactiva (actor + momento + motivo) en vez de borrar.

    Los listados excluyen inactivos por defecto; la gestión puede verlos con
    `?include_inactive=1`. El borrado real (purge) solo existe en el espacio
    de erratas y exige superusuario.
    """

    def get_queryset(self):
        qs = super().get_queryset()
        params = self.request.query_params
        if params.get("include_inactive") in ("1", "true", "True") and (
            self.request.user.is_authenticated and self.request.user.is_management
        ):
            return qs
        return qs.filter(is_active=True)

    def perform_destroy(self, instance):
        # El motivo llega por query (`?reason=`, los DELETE sin cuerpo del front)
        # o por cuerpo JSON.
        reason = str(self.request.query_params.get("reason", "") or "")
        if not reason and isinstance(self.request.data, dict):
            reason = str(self.request.data.get("reason", "") or "")
        instance.deactivate(by=self.request.user, reason=reason)


# --- Vehículos ------------------------------------------------------------


class VehicleFilter(filters.FilterSet):
    """Filtros del listado de flota (HU-1.1)."""

    assigned = filters.BooleanFilter(
        method="filter_assigned", label="¿Asignado?", widget=BooleanWidget()
    )

    class Meta:
        model = Vehicle
        fields = ["state", "business_use", "is_substitute", "supervisor", "type", "property"]

    def filter_queryset(self, queryset):
        # Al HSE puro la ficha no le dice quién lleva ni quién supervisa el
        # coche; con estos dos filtros lo deducía igual, coche a coche.
        if _is_pure_hse(getattr(self.request, "user", None)):
            for name in ("supervisor", "assigned"):
                self.form.cleaned_data.pop(name, None)
        return super().filter_queryset(queryset)

    def filter_assigned(self, queryset, name, value):
        # Vehículos con asignación ACEPTADA vigente (BG12: contar cualquier
        # asignación incluía PROPUESTAS — un coche salía "asignado" y sin
        # conductor en la misma fila; mismo criterio que current_driver_map,
        # fin programado incluido — R3-02).
        active = Assignment.objects.filter(current_assignment_q()).values("vehicle_id")
        return queryset.filter(id__in=active) if value else queryset.exclude(id__in=active)


class VehicleViewSet(ScopedByVehicleMixin, viewsets.ModelViewSet):
    """CRUD de vehículos.

    - Admin: CRUD sobre toda la flota.
    - Supervisor: lectura de **su grupo** (`supervisor=user`) — HU-2.8.
    - Conductor: lectura de sus vehículos asignados.
    - HSE: lectura de toda la flota (`HseReadOnly`; las acciones POST llevan
      su propio permiso y le quedan cerradas, incluida `history`). Al HSE puro
      el serializer le recorta el conductor, el supervisor y la cita de ITV
      (`HSE_HIDDEN_VEHICLE_FIELDS`): su vista es cómo se usa el coche.

    Escritura solo admin (no alta/baja para el supervisor). Los vehículos en
    `baja` no salen por defecto; se ven con `?state=retired` (el valor real
    del enum) o con `?include_baja=1`.
    """

    serializer_class = VehicleSerializer
    permission_classes = [AdminWriteManagementOrDriverRead | HseReadOnly]
    hse_reads = True
    vehicle_lookup = ""
    queryset = Vehicle.objects.all()
    filterset_class = VehicleFilter
    _vehicle_search = ["plate", "brand", "model"]
    _driver_search = [
        "assignments__driver__first_name",
        "assignments__driver__last_name",
        "assignments__driver__username",
    ]

    @property
    def search_fields(self):
        """Por matrícula, marca y modelo; y por conductor salvo el HSE puro,
        que buscando un nombre (histórico incluido) sabía qué coche llevó."""
        request = getattr(self, "request", None)
        if request is not None and _is_pure_hse(request.user):
            return self._vehicle_search
        return self._vehicle_search + self._driver_search

    # C7: `next_itv_date` e `insurance_expiry_date` FALTABAN, y el panel las
    # pedía para sus modales de vencimientos: `OrderingFilter` descarta en
    # silencio lo que no está en la lista y cae al orden por defecto, así que la
    # gestión veía "los más próximos a vencer" ordenados por matrícula.
    ordering_fields = [
        "plate",
        "state",
        "year",
        "created_at",
        "next_itv_date",
        "insurance_expiry_date",
    ]
    ordering = ["plate"]

    def get_queryset(self):
        qs = (
            super()
            .get_queryset()
            # GAP-4: `site` viaja como nombre (site_display) → sin el join
            # sería una consulta por fila del listado.
            # Igual la sociedad, el país y el proyecto, que también viajan
            # por nombre (`*_display`).
            .select_related(
                "supervisor",
                "business_unit",
                "project",
                "cost_center",
                "site",
                "company",
                "country",
            )
        )
        # BG: ocultar las bajas es cosa del LISTADO. En una petición de detalle
        # —`retrieve` o cualquier acción sobre un vehículo concreto (`summary`,
        # `history`, `set-driver`…)— el id es explícito y el vehículo debe
        # resolverse aunque esté de baja; si se filtra aquí, abrir la ficha de un
        # coche dado de baja devolvía 404 «No Vehicle matches the given query».
        if self.action == "list":
            params = self.request.query_params
            include_baja = params.get("include_baja") in ("1", "true", "True")
            pedido = params.get("state")
            if pedido not in OUT_OF_FLEET and not include_baja:
                qs = qs.exclude(state__in=OUT_OF_FLEET)
        return qs

    def perform_create(self, serializer):
        # Alta + evento de negocio en una transacción (HU-1.3).
        with transaction.atomic():
            super().perform_create(serializer)
            events.emit_vehicle_created(serializer.instance)

    def perform_update(self, serializer):
        instance = serializer.instance
        # Bloqueo optimista (opt-in): si el cliente envía `expected_updated_at`
        # y no coincide con el actual, la ficha cambió entre medias → 409.
        expected = self.request.data.get("expected_updated_at")
        expected_parsed = parse_datetime(str(expected)) if expected else None
        old_state = instance.state
        old_site = instance.site
        old_supervisor = instance.supervisor
        old_insurance = instance.insurance_expiry_date
        with transaction.atomic():
            # R5-05: la comparación va DENTRO de la transacción y sobre la fila
            # bloqueada: dos PATCH simultáneos con el mismo `expected_updated_at`
            # ya no pasan los dos el corte.
            locked = Vehicle.objects.select_for_update().get(pk=instance.pk)
            if expected and (expected_parsed is None or expected_parsed != locked.updated_at):
                raise Conflict()
            super().perform_update(serializer)
            updated = serializer.instance
            # GAP-4: cambiar la sede emite su evento con la ubicación anterior
            # y la nueva (el subtipo existía; ahora por fin lo alimenta algo).
            if updated.site != old_site:
                events.emit_location_change(updated, old_site, updated.site)
            # Histórico de supervisores: el relevo (incluido quitarlo) deja su
            # evento venga del modal (set-driver) o del PATCH de la ficha.
            if (old_supervisor.pk if old_supervisor else None) != updated.supervisor_id:
                events.emit_supervisor_change(updated, old_supervisor, updated.supervisor)
                # El histórico con fechas sigue al vigente: cierra el periodo
                # anterior hoy y abre el del nuevo.
                supervisors.apply_supervisor_change(updated, updated.supervisor)
            # N2: adelantar el vencimiento del seguro desde la ficha cierra las
            # alertas de seguro que quedaron atrás (antes seguían abiertas para
            # siempre). Sin evento: la renovación como acto va por
            # `renew-insurance`; esto es corrección de dato.
            new_insurance = updated.insurance_expiry_date
            if new_insurance and new_insurance != old_insurance:
                insurance.close_alerts_before(updated, new_insurance, actor=self.request.user)
            if updated.state != old_state:
                # Cambio de estado → evento (HU-1.5/1.6), con motivo opcional.
                # B4: `change_date` es la fecha CON EFECTO del cambio (la baja
                # puede ser de un día anterior); sin ella, el cliente la metía
                # dentro del motivo como texto castellano.
                when = parse_date(str(self.request.data.get("change_date", "") or ""))
                events.emit_vehicle_state_change(
                    updated,
                    old_state,
                    updated.state,
                    reason=str(self.request.data.get("change_reason", "")),
                    when=when,
                )
                # Editar el estado a una salida de la flota —devuelto o baja—
                # arrastra lo mismo que el flujo guiado: quita el conductor (con
                # su histórico), y cierra sustituciones, alertas y contrato. Sin
                # esto el coche salía del listado pero seguía «ocupando» al
                # conductor y lo bloqueaba para otro coche.
                if updated.state in OUT_OF_FLEET:
                    returns.close_vehicle_relations(updated, when or timezone.localdate())

    def perform_destroy(self, instance):
        """N7: un vehículo NO se borra — se da de BAJA.

        `baja` es el estado terminal de la flota: sale de los listados (se ve
        con `?include_baja=1`) y aparece en el espacio de erratas, donde la
        administración puede reactivarlo y solo un superusuario purgarlo de
        verdad. Borrar la fila se llevaría en cascada sus facturas, documentos,
        lecturas de km, contratos, incidencias y TODO su histórico de eventos.
        """
        if instance.state in OUT_OF_FLEET:
            return  # Idempotente: ya había salido de la flota, nada que hacer.
        # El motivo llega por query (`?reason=`, los DELETE sin cuerpo del
        # front) o por cuerpo JSON, igual que en `DeactivateOnDestroyMixin`.
        reason = str(self.request.query_params.get("reason", "") or "")
        if not reason and isinstance(self.request.data, dict):
            reason = str(self.request.data.get("reason", "") or "")
        # La baja quita el conductor (con su histórico), cierra sustituciones,
        # alertas y contrato, y emite el evento de estado — en una transacción.
        with transaction.atomic():
            returns.retire_vehicle(instance, reason=reason)

    # --- Importación masiva (IMPORTACION_MASIVA.md) -------------------------
    # detect-columns → preview-import → bulk-create (tandas del cliente).

    @action(
        detail=False,
        methods=["post"],
        url_path="detect-columns",
        permission_classes=[IsAdmin],
        parser_classes=[MultiPartParser, FormParser],
    )
    def detect_columns(self, request):
        """POST multipart {file} → cabeceras + auto-mapeo por alias."""
        parsed = importer.read_uploaded_file(request.FILES.get("file"))
        return Response(
            {
                "columns": parsed["headers"],
                "auto_mapping": importer.detect_mapping(
                    parsed["headers"], importer.VEHICLE_ALIASES
                ),
                "total_rows": parsed["total_rows"],
                "omitted_count": parsed["omitted_count"],
                "sheet_names": parsed["sheet_names"],
            }
        )

    @action(
        detail=False,
        methods=["post"],
        url_path="preview-import",
        permission_classes=[IsAdmin],
        parser_classes=[MultiPartParser, FormParser],
    )
    def preview_import(self, request):
        """POST multipart {file, mapping, defaults} → valida SIN escribir.

        Devuelve `records` (solo filas válidas, con `_row`) listos para
        reenviarse por tandas a `bulk-create`, y los avisos por cubos.
        """
        parsed = importer.read_uploaded_file(request.FILES.get("file"))
        normalizer = importer.VehicleRowNormalizer()
        mapping = importer.parse_client_mapping(
            request.data.get("mapping"), set(importer.VEHICLE_ALIASES)
        )
        defaults = importer.parse_client_defaults(request.data.get("defaults"))
        result = importer.build_preview(parsed, mapping, defaults, normalizer)
        result["km_changes"] = self._import_km_changes(result["records"])
        return Response(result)

    @staticmethod
    def _import_km_changes(records):
        """Filas que ACTUALIZAN un vehículo y cambian su Km inicial.

        Cambiar `km_start` mueve los km recorridos, las alertas y el exceso de
        km (se calculan contra él) pero no toca las lecturas: el front avisa de
        esto antes de importar y deja elegir qué hacer con ellas.
        """
        from django.db.models.functions import Upper

        from .selectors import latest_reading_map

        candidates = [r for r in records if r.get("_exists") and r.get("km_start") is not None]
        if not candidates:
            return []
        plates = {str(r["plate"]).upper() for r in candidates}
        vehicles = {
            v.plate.upper(): v
            for v in Vehicle.objects.annotate(_plate_up=Upper("plate")).filter(_plate_up__in=plates)
        }
        last = latest_reading_map([v.id for v in vehicles.values()])
        changes = []
        for r in candidates:
            vehicle = vehicles.get(str(r["plate"]).upper())
            if vehicle is None or vehicle.km_start == r["km_start"]:
                continue
            reading = last.get(vehicle.id)
            changes.append(
                {
                    "row": r["_row"],
                    "plate": vehicle.plate,
                    "old_km_start": vehicle.km_start,
                    "new_km_start": r["km_start"],
                    "last_reading_km": reading.km_reading if reading else None,
                    "last_reading_date": (
                        reading.reading_date.isoformat()
                        if reading and reading.reading_date
                        else None
                    ),
                }
            )
        return changes

    @action(
        detail=False,
        methods=["post"],
        url_path="bulk-create",
        permission_classes=[IsAdmin],
    )
    def bulk_create(self, request):
        """POST {rows} (≤1000) → crea con savepoint por fila + evento de alta.

        Si la matrícula YA existe no se rechaza: se compara lo que llega con la
        ficha y se actualiza solo lo que difiere (con los mismos efectos que
        editarla: eventos de sede/supervisor/estado…). La respuesta trae el
        informe por vehículo (`updates`: campos cambiados e iguales).
        """
        # Qué hacer con las lecturas de km cuando una actualización cambia el
        # Km inicial: `keep` (solo la ficha), `edit_last` (además, la última
        # lectura pasa a valer ese km) o `add_new` (además, una lectura nueva).
        # `only_edit_last` / `only_add_new`: lo mismo SIN cambiar el Km inicial.
        km_mode = request.data.get("km_mode") or "keep"
        if km_mode not in ("keep", "edit_last", "add_new", "only_edit_last", "only_add_new"):
            raise ValidationError({"km_mode": "Valor no válido."})
        result = importer.run_bulk_create(
            request.data.get("rows"),
            self._import_create_serializer,
            on_created=self._import_on_created,
            find_existing=self._import_find_existing,
            update_row=lambda instance, data: self._import_update_row(instance, data, km_mode),
        )
        return Response(result)

    # La cita de ITV del fichero no va por el serializer (ahí es de solo
    # lectura: la mantiene el job o el gesto de programar). Se aparta en el
    # alta y se programa después con `itv.schedule_itv`, que es lo que hace
    # el botón «Programar ITV»: candado manual y cierre de los avisos de la
    # cita anterior. Va en el mismo savepoint de la fila: si no cuadra, la
    # fila entera falla.
    # El CP preferente de la ITV va por el mismo camino: con cita, dentro de
    # `schedule_itv`; sin ella, suelto en la ficha.
    #
    # Lo apartado viaja de `_import_create_serializer` a `_import_on_created`
    # en un atributo de ESTA petición y de ESTA fila (`run_bulk_create` llama
    # a los dos seguidos por fila): un diccionario de clase se compartiría
    # entre peticiones y, si la fila fallara antes de crearse, dejaría la cita
    # esperando a la siguiente importación de esa matrícula.
    _import_row_itv: tuple[date | None, str] | None = None

    @staticmethod
    def _import_itv(data) -> tuple[date | None, str]:
        value = data.pop(importer.ITV_FIELD, None)
        try:
            iso = importer.coerce_date(value)
        except ValueError as exc:
            raise ValidationError({importer.ITV_FIELD: str(exc)}) from exc
        try:
            postal_code = importer.coerce_postal_code(data.pop(importer.ITV_CP_FIELD, None))
        except ValueError as exc:
            raise ValidationError({importer.ITV_CP_FIELD: str(exc)}) from exc
        return (date.fromisoformat(iso) if iso else None, postal_code or "")

    def _import_apply_itv(self, instance, due, postal_code, changed=None, unchanged=None):
        """Escribe la cita y/o el CP; con las listas del informe, anota qué cambió."""
        # La misma guarda que el botón: a un coche fuera de la flota no se le
        # cita ITV (una fila que lo da de baja y lo cita a la vez es un error).
        if due is not None and instance.state in OUT_OF_FLEET:
            raise ValidationError(
                {importer.ITV_FIELD: "El vehículo ya no está en la flota: no se cita ITV."}
            )
        previous_due = instance.next_itv_date
        previous_cp = instance.itv_postal_code
        if due is not None and due != previous_due:
            itv.schedule_itv(instance, due, actor=self.request.user, postal_code=postal_code)
        elif postal_code and postal_code != previous_cp:
            instance.itv_postal_code = postal_code
            instance.save(update_fields=["itv_postal_code", "updated_at"])
        if changed is None:
            return
        if due is not None:
            if due == previous_due:
                unchanged.append(importer.ITV_FIELD)
            else:
                changed.append(
                    {
                        "field": importer.ITV_FIELD,
                        "old": previous_due.isoformat() if previous_due else "",
                        "new": due.isoformat(),
                    }
                )
        if postal_code:
            if postal_code == previous_cp:
                unchanged.append(importer.ITV_CP_FIELD)
            else:
                changed.append(
                    {"field": importer.ITV_CP_FIELD, "old": previous_cp, "new": postal_code}
                )

    def _import_create_serializer(self, data):
        # Se vacía ANTES de leer la fila: si esta falla, la siguiente no hereda nada.
        self._import_row_itv = None
        due, postal_code = self._import_itv(data)
        if due is not None or postal_code:
            self._import_row_itv = (due, postal_code)
        return self.get_serializer(data=data)

    def _import_on_created(self, instance):
        events.emit_vehicle_created(instance)
        pending, self._import_row_itv = self._import_row_itv, None
        if pending is not None:
            self._import_apply_itv(instance, *pending)

    @staticmethod
    def _import_find_existing(data):
        plate = data.get("plate")
        return Vehicle.objects.filter(plate__iexact=plate).first() if plate else None

    def _import_update_row(self, instance, data, km_mode="keep"):
        # Modos `only_*`: el km del fichero NO toca el Km inicial de la ficha,
        # solo alimenta una lectura (como en el aviso, solo si difiere del que
        # tiene la ficha). El resto de campos se actualiza igual.
        only_reading = km_mode in ("only_edit_last", "only_add_new")
        km_value = None
        if only_reading and "km_start" in data:
            data = dict(data)
            value = data.pop("km_start")
            if value != instance.km_start:
                km_value = value
        data = dict(data)
        due, postal_code = self._import_itv(data)
        payload, changed, unchanged, ignored = importer.diff_vehicle_update(instance, data)
        km_action = None
        if payload:
            serializer = self.get_serializer(instance, data=payload, partial=True)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            if "km_start" in payload:
                km_action, _ = self._import_apply_km_mode(instance, payload["km_start"], km_mode)
        if km_value is not None:
            action, previous = self._import_apply_km_mode(
                instance, km_value, "edit_last" if km_mode == "only_edit_last" else "add_new"
            )
            km_action = f"only_{action}"
            changed.append(
                {
                    "field": "km_reading",
                    "old": "" if previous is None else str(previous),
                    "new": str(km_value),
                }
            )
        # La cita de ITV y su CP: solo lo que difiere de la ficha, y por el
        # mismo gesto que «Programar ITV» (ver `_import_apply_itv`).
        self._import_apply_itv(instance, due, postal_code, changed, unchanged)
        return {
            "plate": instance.plate,
            "changed": changed,
            "unchanged": unchanged,
            "ignored": ignored,
            "km_action": km_action,
        }

    def _import_apply_km_mode(self, vehicle, km, km_mode):
        """Lecturas de km tras cambiar el Km inicial. Pasa por el serializer de
        lecturas, así que valen sus reglas (el odómetro no retrocede…): si no
        cuadra, la fila entera falla y no se cambia nada. Devuelve la acción
        hecha y los km de la lectura que había (None si no se tocó ninguna)."""
        if km_mode == "keep":
            return "keep", None
        context = self.get_serializer_context()
        last = (
            KmReading.objects.filter(vehicle=vehicle, is_active=True, km_reading__isnull=False)
            .order_by("-reading_date", "-id")
            .first()
        )
        if km_mode == "edit_last" and last is not None:
            serializer = KmReadingSerializer(
                last, data={"km_reading": km}, partial=True, context=context
            )
            serializer.is_valid(raise_exception=True)
            previous = last.km_reading
            serializer.save()
            return "edit_last", previous
        # `add_new` — y `edit_last` sin ninguna lectura previa que modificar.
        serializer = KmReadingSerializer(
            data={
                "vehicle": vehicle.pk,
                "reading_date": timezone.localdate().isoformat(),
                "km_reading": km,
            },
            context=context,
        )
        serializer.is_valid(raise_exception=True)
        reading = serializer.save()
        events.emit_km_reading(reading)
        return "add_new", None

    @action(detail=True, methods=["post"], url_path="return", permission_classes=[IsAdmin])
    def return_vehicle(self, request, pk=None):
        """POST /api/vehicles/{id}/return/ — devolución guiada (GAP-7).

        Una sola operación transaccional: lectura final + `km_end`, cierre del
        contrato vigente, fin de las asignaciones en curso, baja con su evento
        y cálculo del exceso de km con su penalización estimada. Cuerpo:
        `{km_end?, end_date?, reason?}`.
        """
        vehicle = self.get_object()
        data = request.data if isinstance(request.data, dict) else {}
        km_end = data.get("km_end")
        if km_end in ("", None):
            km_end = None
        else:
            try:
                km_end = int(km_end)
            except (TypeError, ValueError) as exc:
                raise ValidationError({"km_end": "Debe ser un número entero de km."}) from exc
            if km_end < 0:
                raise ValidationError({"km_end": "Los km no pueden ser negativos."})
        end_date = parse_date(str(data.get("end_date", "") or "")) or None
        with transaction.atomic():
            summary = returns.return_vehicle(
                vehicle,
                km_end=km_end,
                end_date=end_date,
                reason=str(data.get("reason", "") or ""),
            )
        return Response(summary)

    @action(
        detail=True,
        methods=["post"],
        url_path="release-substitute",
        # Devuelve el coche a Activo y cierra un vínculo: las dos cosas son de
        # la administración (el `PATCH` de estado y `vehicle-links` ya lo
        # eran). Abierto a la supervisión, reactivaba cualquier coche parado
        # de su grupo —también uno pendiente de devolución— sin incidencia
        # que resolver, por la puerta de al lado.
        permission_classes=[IsAdmin],
    )
    def release_substitute(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/release-substitute/ — vuelta al servicio.

        Suelta el coche de sustitución que le cubre y devuelve este a `Activo`,
        que es una sola decisión: se toma al cerrar la petición que lo paró, y
        entra desde los seis modales de «Resolver». Cuerpo: `{date?}` (por
        defecto hoy). Si queda otra petición abierta que lo bloquea, el
        sustituto se libera igual pero el estado NO cambia: la respuesta dice
        cuál lo impide (`blocked_by`).
        """
        vehicle = self.get_object()
        data = request.data if isinstance(request.data, dict) else {}
        day = parse_date(str(data.get("date", "") or "")) or None
        # La vuelta al servicio es un hecho: no se fecha en el futuro (el
        # vínculo seguiría vigente y el evento quedaría con fecha de mañana).
        if day is not None and day > timezone.localdate():
            raise ValidationError({"date": "La fecha no puede ser futura."})
        result = substitution.release_substitute(vehicle, actor=request.user, when=day)
        result["blocked_by"] = substitution.blocked_payload(result.get("blocked_by"))
        return Response(result)

    @action(detail=True, methods=["post"], url_path="renew-insurance", permission_classes=[IsAdmin])
    def renew_insurance(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/renew-insurance/ — renovación del seguro (N2).

        `{expiry_date*, notes?}`. Solo admin: el seguro es asunto de
        administración (como sus alertas). Aplica el vencimiento nuevo, emite
        `insurance_renewal` y cierra las alertas de seguro CON actor. Idempotente:
        la misma fecha no cambia nada (`changed: false`); una anterior es 400 (la
        corrección de una fecha va por la ficha). La póliza, si la hay, se sube
        aparte como `Document` de seguro y no duplica el evento. Responde el
        vehículo + `previous_expiry_date`, `changed`, `event`, `alerts_resolved`.
        """
        vehicle = self.get_object()
        if vehicle.state in OUT_OF_FLEET:
            raise ValidationError({"vehicle": "El vehículo ya no está en la flota."})
        expiry = parse_date(str(request.data.get("expiry_date") or ""))
        if expiry is None:
            raise ValidationError({"expiry_date": "Indica la nueva fecha de vencimiento."})
        current = vehicle.insurance_expiry_date
        if current is not None and expiry < current:
            raise ValidationError(
                {
                    "expiry_date": (
                        "La renovación no puede adelantar el vencimiento; "
                        "corrige la fecha desde la ficha."
                    )
                }
            )
        notes = str(request.data.get("notes", "") or "").strip()
        with transaction.atomic():
            result = insurance.apply_new_expiry(
                vehicle, expiry, actor=request.user, notes=notes, source="renewal"
            )
        data = self.get_serializer(vehicle).data
        data["previous_expiry_date"] = result["previous"]
        data["changed"] = result["changed"]
        data["event"] = result["event"].pk if result["event"] else None
        data["alerts_resolved"] = result["alerts_resolved"]
        return Response(data)

    @action(
        detail=True,
        methods=["post"],
        url_path="schedule-itv",
        permission_classes=[IsManagement],
    )
    def schedule_itv(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/schedule-itv/ — programa la próxima ITV.

        La programa la GESTIÓN: admin y **supervisor**, este acotado a su grupo
        por el ámbito del mixin (`vehicles_for(write=True)`), porque es quien
        responde de esos coches y la PWA le ofrece el gesto en la tarjeta y en
        la ficha. Quitarla (`unschedule-itv`) sigue siendo de admin: citar de
        más se corrige volviendo a citar, y dejar un coche SIN cita no.

        `{date*, postal_code?}`. La cita es UNA por vehículo (`next_itv_date`):
        si ya hay fecha esto la CORRIGE, no añade otra. Queda marcada como
        manual para que el job `refresh_next_itv` no la borre —el histórico de
        `EventItv` no la conoce— y registrar la ITV real vuelve a dejar el
        mando al histórico. El CP preferente (5 cifras) es la ubicación desde
        la que un tercero busca la estación más cercana.

        Responde el vehículo + `previous_next_itv_date`, `changed` y
        `alerts_resolved` (los avisos de la cita anterior se cierran con actor).
        """
        vehicle = self.get_object()
        if vehicle.state in OUT_OF_FLEET:
            raise ValidationError({"vehicle": "El vehículo ya no está en la flota."})
        due = parse_date(str(request.data.get("date") or ""))
        if due is None:
            raise ValidationError({"date": "Indica la fecha de la ITV."})
        postal_code = str(request.data.get("postal_code", "") or "").strip()
        if postal_code and (not postal_code.isdigit() or len(postal_code) != 5):
            raise ValidationError({"postal_code": "Indica un código postal de 5 cifras."})
        result = itv.schedule_itv(vehicle, due, actor=request.user, postal_code=postal_code)
        data = self.get_serializer(vehicle).data
        data["previous_next_itv_date"] = result["previous"]
        data["changed"] = result["changed"]
        data["alerts_resolved"] = result["alerts_resolved"]
        return Response(data)

    @action(detail=True, methods=["post"], url_path="unschedule-itv", permission_classes=[IsAdmin])
    def unschedule_itv(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/unschedule-itv/ — elimina la cita de ITV.

        La cita no es un registro sino un dato de la ficha: quitarla es un
        cambio más y queda en la auditoría del vehículo (el histórico de la
        ficha lo enseña como «Próxima ITV: fecha → —»). Se conserva el candado
        manual para que el job no la reponga desde el histórico de inspecciones
        (`services.itv.unschedule_itv`). Responde el vehículo +
        `previous_next_itv_date` y `alerts_resolved`.
        """
        vehicle = self.get_object()
        if vehicle.next_itv_date is None:
            raise ValidationError({"vehicle": "El vehículo no tiene ninguna cita de ITV."})
        result = itv.unschedule_itv(vehicle, actor=request.user)
        data = self.get_serializer(vehicle).data
        data["previous_next_itv_date"] = result["previous"]
        data["alerts_resolved"] = result["alerts_resolved"]
        return Response(data)

    @action(detail=True, methods=["get"], permission_classes=[IsManagement])
    def history(self, request, pk=None):
        """GET /api/vehicles/{id}/history/ — auditoría EXHAUSTIVA del vehículo.

        Además de los cambios en la propia ficha (Vehicle), agrega la auditoría
        de los modelos relacionados (contrato, lecturas de km, conductor/reparto,
        vínculos de sustitución, facturas, incidencias y documentos) para que el
        histórico refleje cualquier modificación que afecte al vehículo, no solo
        las de su tabla. Cada entrada incluye el modelo de origen (`model`).
        """
        vehicle = self.get_object()
        # La auditoría de un documento lleva su tipo, sus notas, su enlace de
        # Drive y su responsable: quien no es admin lee solo la de los que
        # PUEDE leer (`readable_documents`), o el histórico le enseñaba los
        # protegidos y los de un tipo cerrado a la supervisión.
        documentos = Document.objects.filter(vehicle=vehicle)
        if not request.user.is_admin:
            documentos = readable_documents(request.user, documentos)
        # Cambios en la propia ficha + en todo lo colgado del vehículo.
        related_querysets = (
            Contract.objects.filter(vehicle=vehicle),
            KmReading.objects.filter(vehicle=vehicle),
            FuelConsumption.objects.filter(vehicle=vehicle),
            Assignment.objects.filter(vehicle=vehicle),
            VehicleUsage.objects.filter(vehicle=vehicle),
            Invoice.objects.filter(vehicle=vehicle),
            Incident.objects.filter(vehicle=vehicle),
            documentos,
            VehicleLink.objects.filter(
                models.Q(main_vehicle=vehicle) | models.Q(substitute_vehicle=vehicle)
            ),
            # Con los retirados (N7): la retirada es justo lo que hay que leer.
            MaintenancePlan.objects.filter(vehicle=vehicle),
        )
        # M4: UNA consulta con `(content_type, object_id IN subconsulta)` por
        # modelo. Antes se traían a memoria los ids de LogEntry de los nueve
        # modelos (`get_for_objects` hace `count()` + `values_list` cada vez: 24
        # consultas) para acabar filtrando por un `pk__in` de miles de enteros,
        # y la paginación llegaba cuando ya se había materializado el conjunto.
        # `object_id` es el entero que usa auditlog cuando la pk es int (ver
        # `LogEntryManager.get_for_object`), así que la subconsulta encaja.
        criteria = models.Q(
            content_type=ContentType.objects.get_for_model(Vehicle), object_id=vehicle.pk
        )
        for related in related_querysets:
            criteria |= models.Q(
                content_type=ContentType.objects.get_for_model(related.model),
                object_id__in=models.Subquery(related.values("pk")),
            )
        entries = (
            LogEntry.objects.filter(criteria)
            .select_related("actor", "content_type")
            .order_by("-timestamp")
        )
        page = self.paginate_queryset(entries)
        if page is not None:
            return self.get_paginated_response(LogEntrySerializer(page, many=True).data)
        return Response(LogEntrySerializer(entries, many=True).data)

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def preview(self, request, pk=None):
        """POST /api/vehicles/{id}/preview/ — diff de los cambios propuestos."""
        vehicle = self.get_object()
        serializer = self.get_serializer(vehicle, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        changes = {}
        for field, new_value in serializer.validated_data.items():
            old_value = getattr(vehicle, field, None)
            if old_value != new_value:
                changes[field] = [_json_safe(old_value), _json_safe(new_value)]
        return Response({"changes": changes})

    @action(detail=True, methods=["post"], url_path="revert-change", permission_classes=[IsAdmin])
    def revert_change(self, request, pk=None):
        """POST /api/vehicles/{id}/revert-change/ {entry} — deshace un paquete
        de cambios del histórico escribiendo los valores ANTERIORES como una
        modificación nueva (el histórico no se toca; la entrada que nace lleva
        `reverts`). Solo la ficha, su contrato y sus anotaciones de km y de
        consumo (`services.audit_revert`); la
        ficha pasa por el mismo `perform_update` que un PATCH, así que un
        estado o un supervisor deshechos dejan su evento como cualquier cambio.
        """
        vehicle = self.get_object()
        try:
            entry = audit_revert.entry_for_vehicle(vehicle, request.data.get("entry"))
        except LogEntry.DoesNotExist:
            raise Http404 from None
        payload = audit_revert.revert_payload(entry)
        audit_revert.guard(entry, payload, vehicle)
        with transaction.atomic():
            target = audit_revert.target_of(entry, vehicle)
            if isinstance(target, Vehicle):
                serializer = self.get_serializer(target, data=payload, partial=True)
                serializer.is_valid(raise_exception=True)
                audit_revert.ensure_changes_something(target, serializer.validated_data)
                self.perform_update(serializer)
            else:
                # El contrato y las anotaciones (lectura de km, consumo): cada
                # uno por SU serializer, con sus reglas.
                serializer = audit_revert.serializer_for(target)(
                    target, data=payload, partial=True, context=self.get_serializer_context()
                )
                serializer.is_valid(raise_exception=True)
                audit_revert.ensure_changes_something(target, serializer.validated_data)
                serializer.save()
            new_entry = audit_revert.mark_reversal(serializer.instance, entry)
        vehicle.refresh_from_db()
        return Response(
            {
                "entry": LogEntrySerializer(new_entry).data,
                "vehicle": self.get_serializer(vehicle).data,
            }
        )

    # Permiso propio: sin él heredaría el de la clase, que incluye a HSE, y
    # este resumen lleva COSTE y CONDUCTOR — ninguno de los dos es de HSE.
    @action(detail=True, methods=["get"], permission_classes=[IsManagementOrDriverReadOnly])
    def summary(self, request, pk=None):
        """GET /api/vehicles/{id}/summary/ — métricas de la ficha (HU-1.2/3.4).

        Coste, km, proyección lineal a fin de contrato con nivel
        `within`/`watch`/`over` y penalización estimada. Mismo scoping de
        lectura que la ficha (conductor: sus vehículos; supervisor: su grupo).
        La proyección solo viaja a gestión (`metrics.projection_visible`).
        """
        data = metrics.vehicle_summary(self.get_object())
        return Response(metrics.redact_for(request.user, data))

    @action(
        detail=True, methods=["post"], url_path="convert-to-fleet", permission_classes=[IsAdmin]
    )
    def convert_to_fleet(self, request, pk=None):
        """N9: sustituto → flota (vía explícita; la inversa está prohibida).

        Solo si NO tiene un vínculo de sustitución activo: primero se cierra
        el vínculo, después se convierte.
        """
        from .selectors import active_link_blocking, active_link_q

        vehicle = self.get_object()
        if not vehicle.is_substitute:
            raise ValidationError({"is_substitute": "El vehículo ya es de flota."})
        busy = VehicleLink.objects.filter(active_link_q(), substitute_vehicle=vehicle).first()
        if busy is not None:
            raise ValidationError(
                {
                    "is_substitute": (
                        "Está cubriendo a "
                        f"{busy.main_vehicle.plate}: cierra ese vínculo antes de convertirlo."
                    )
                }
            )
        # Defensa extra: tampoco debe estar bloqueado como principal (no debería
        # poder tener sustituto siendo sustituto, pero por si hay datos legados).
        if active_link_blocking(vehicle) is not None:
            raise ValidationError({"is_substitute": "Tiene un vínculo activo como principal."})
        vehicle.is_substitute = False
        vehicle.save(update_fields=["is_substitute", "updated_at"])
        return Response(self.get_serializer(vehicle).data)

    @action(detail=True, methods=["post"], url_path="set-driver", permission_classes=[IsAdmin])
    def set_driver(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/set-driver/ — cambia el conductor, atómico.

        A6: el front lo hacía en tres pasos (PATCH del supervisor → crear
        propuesta → aceptarla) con un `deleteAssignment` de compensación si algo
        fallaba. Eso dejaba propuestas huérfanas cuando la compensación también
        fallaba (y una propuesta huérfana daba ámbito al conductor, C1), podía
        guardar el supervisor sin el conductor, y **borraba físicamente** una
        asignación desde la ficha, cuando el borrado definitivo vive solo en
        Ajustes (R0).

        Cuerpo: `{driver, start_date?, supervisor?, is_multiuser?,
        expected_updated_at?}`.
        - `driver: null` LIBERA el vehículo (cierra la asignación vigente).
        - `supervisor` solo se toca si viene en el cuerpo (`null` = ninguno).
        - `is_multiuser` cambia la marca de coche de pool desde aquí (es lo
          que decide si hay conductor): marcarlo exige que el coche quede SIN
          conductor —con `driver: null` en el mismo cuerpo se retira en el
          acto, a la vista— y CON supervisor; quitarle la marca admite
          ponerle conductor en la misma llamada.
        - Mismo cierre que `assignments/{id}/accept/`: fin de la vigente = inicio
          de la nueva, evento `driver_change` con old→new, todo o nada.
        """
        vehicle = self.get_object()
        if vehicle.state in OUT_OF_FLEET:
            raise ValidationError({"vehicle": "El vehículo ya no está en la flota."})

        # N9: un principal bloqueado por sustitución no admite asignaciones.
        from .selectors import active_link_blocking

        link = active_link_blocking(vehicle)
        if link is not None:
            raise ValidationError(
                {
                    "vehicle": (
                        "Vehículo bloqueado por sustitución — opera sobre "
                        f"{link.substitute_vehicle.plate}."
                    )
                }
            )

        # Bloqueo optimista opt-in, igual que el PATCH de la ficha. Se compara
        # dentro de la transacción, sobre la fila bloqueada (R5-05).
        expected = request.data.get("expected_updated_at")
        expected_parsed = parse_datetime(str(expected)) if expected else None

        driver = None
        if not {"driver", "supervisor", "is_multiuser"} & set(request.data.keys()):
            raise ValidationError({"detail": "Indica `driver`, `supervisor` y/o `is_multiuser`."})
        driver_id = request.data.get("driver")
        # La marca de multiusuario, si viene: lo que el coche VA a ser.
        marca = None
        if "is_multiuser" in request.data:
            valor = request.data.get("is_multiuser")
            marca = valor if isinstance(valor, bool) else str(valor).lower() in ("1", "true", "on")
        sera_multiusuario = vehicle.is_multiuser if marca is None else marca
        # Un MULTIUSUARIO no tiene conductor —es lo que significa— y no se
        # queda sin supervisor, que es quien responde de él y el único que
        # registra sus km. Las dos cosas se comprueban aquí porque esta acción
        # es la OTRA puerta por la que se tocan (la primera es el PATCH de la
        # ficha, que lo valida en el serializer), sobre lo que el coche va a
        # ser tras la llamada.
        if sera_multiusuario:
            if driver_id not in (None, "", "null"):
                raise ValidationError(
                    {
                        "driver": (
                            "Un vehículo multiusuario no tiene conductor asociado: lo "
                            "usa un número indeterminado de personas y de él responde "
                            "su supervisor. Los conductores van en el histórico."
                        )
                    }
                )
            supervisor_final = (
                (request.data.get("supervisor") or None)
                if "supervisor" in request.data
                else vehicle.supervisor_id
            )
            if not supervisor_final:
                raise ValidationError(
                    {
                        "supervisor": (
                            "Un vehículo multiusuario necesita supervisor: es quien "
                            "responde de él y el único que registra sus kilómetros y su "
                            "combustible."
                        )
                    }
                )
        if driver_id not in (None, "", "null"):
            driver = get_user_model().objects.filter(pk=driver_id, is_active=True).first()
            if driver is None:
                raise ValidationError({"driver": "Conductor no válido."})
            if not driver.is_driver:
                raise ValidationError({"driver": "El usuario asignado no tiene rol de conductor."})

        start = parse_date(str(request.data.get("start_date") or "")) or timezone.localdate()
        if marca is True and driver is None:
            # Pasar a multiusuario retira al conductor HOY: un `start_date`
            # futuro dejaría la asignación vigente (fin programado) y el
            # mismo cuerpo que la cierra la encontraría abierta.
            start = timezone.localdate()

        with transaction.atomic():
            # Sin `select_related("supervisor")` a propósito: `supervisor` es
            # nulo cuando no hay nadie, así que iría en LEFT OUTER JOIN, y
            # Postgres no admite `FOR UPDATE` sobre el lado nulo de un join
            # externo («FOR UPDATE cannot be applied to the nullable side of an
            # outer join» → 500 en producción en CADA cambio de conductor).
            # SQLite ignora el candado, por eso los tests no lo veían. El
            # supervisor se lee aparte solo cuando se va a tocar.
            vehicle = Vehicle.objects.select_for_update().get(pk=vehicle.pk)
            if expected and (expected_parsed is None or expected_parsed != vehicle.updated_at):
                raise Conflict()
            if "supervisor" in request.data:
                supervisor_id = request.data.get("supervisor") or None
                if supervisor_id is not None:
                    candidate = get_user_model().objects.filter(pk=supervisor_id).first()
                    if candidate is None:
                        raise ValidationError({"supervisor": "Supervisor no válido."})
                    # R5-03: el responsable tiene que poder ver el coche.
                    supervisors.validate_supervisor(candidate)
                old_supervisor = vehicle.supervisor
                if (old_supervisor.pk if old_supervisor else None) != supervisor_id:
                    vehicle.supervisor_id = supervisor_id
                    vehicle.save(update_fields=["supervisor", "updated_at"])
                    # Histórico de supervisores: el relevo (incluido quitarlo)
                    # deja su evento, igual que el cambio de conductor…
                    events.emit_supervisor_change(vehicle, old_supervisor, vehicle.supervisor)
                    # …y mueve los periodos con fechas.
                    supervisors.apply_supervisor_change(vehicle, vehicle.supervisor)

            # Dejar de ser multiusuario va ANTES del conductor: así se le puede
            # poner uno en la misma llamada.
            if marca is False and vehicle.is_multiuser:
                vehicle.is_multiuser = False
                vehicle.save(update_fields=["is_multiuser", "updated_at"])

            # R3-02: la vigente a cerrar puede tener fin PROGRAMADO (grant con
            # fechas); el criterio es el mismo que da el ámbito.
            current = (
                Assignment.objects.select_for_update()
                .filter(current_assignment_q(), vehicle=vehicle)
                .select_related("driver")
                .first()
            )
            old_driver = current.driver if current else None
            if "driver" in request.data and (driver is None or old_driver != driver):
                if current is not None:
                    current.status = AssignmentStatus.FINISHED
                    current.end_date = start
                    current.save(update_fields=["status", "end_date", "updated_at"])
                if driver is not None:
                    # Un coche por conductor a la vez (+ sustituto aparte): si
                    # ya lleva otro, la gestión debe cerrarlo (o devolverlo)
                    # antes — no se le quita en silencio.
                    clash = driver_assignment_clash(
                        driver.pk,
                        is_substitute=vehicle.is_substitute,
                        start_date=start,
                        exclude_vehicle_id=vehicle.pk,
                    )
                    if clash:
                        raise ValidationError({"driver": driver_clash_message(clash)})
                    Assignment.objects.create(
                        vehicle=vehicle,
                        driver=driver,
                        start_date=start,
                        status=AssignmentStatus.ACCEPTED,
                    )
                if old_driver != driver:
                    events.emit_driver_change(vehicle, old_driver=old_driver, new_driver=driver)
                if driver is not None:
                    alerts.resolve_no_driver_alerts(vehicle, by=request.user)

            # Pasar a multiusuario va DESPUÉS: con `driver: null` en el cuerpo
            # la asignación vigente ya se ha cerrado arriba; si no venía y el
            # coche sigue llevando a alguien, se dice quién, como el PATCH.
            if marca is True and not vehicle.is_multiuser:
                vigente = (
                    Assignment.objects.filter(current_assignment_q(), vehicle=vehicle)
                    .select_related("driver")
                    .first()
                )
                if vigente is not None:
                    raise ValidationError(
                        {
                            "is_multiuser": (
                                f"El vehículo lo lleva {vigente.driver}: retíralo primero. "
                                "Un multiusuario no tiene conductor asociado."
                            )
                        }
                    )
                vehicle.is_multiuser = True
                vehicle.save(update_fields=["is_multiuser", "updated_at"])

        vehicle.refresh_from_db()
        return Response(self.get_serializer(vehicle).data)

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def notify(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/notify/ — envía un comunicado por email al
        conductor vigente y/o al supervisor del vehículo.

        Best-effort (como el mailer de alertas): un fallo de SMTP no lanza 500;
        cada intento queda trazado en `EmailLog`. Devuelve qué se envió y qué se
        omitió (sin email / correo deshabilitado / fallo)."""
        import html

        from django.core.mail import get_connection

        from .selectors import current_driver_map
        from .services import mailer

        vehicle = self.get_object()
        message = (request.data.get("message") or "").strip()
        # `body`: cuerpo retocado en el modal antes de enviar. Se sanea igual
        # que el de una plantilla (nh3) porque acaba en el correo tal cual.
        body_override = (request.data.get("body") or "").strip()
        if body_override:
            body_override = sanitize_email_html(body_override)
        # `template_key`: si se informa, asunto/cuerpo salen de la plantilla de
        # correo (10b) y el mensaje libre es opcional (variable {{mensaje}}). Sin
        # plantilla, el texto libre es el cuerpo y es obligatorio.
        template_key = (request.data.get("template_key") or "").strip()
        if not template_key and not message and not body_override:
            raise ValidationError({"message": "El comunicado no puede estar vacío."})
        _assert_not_insurance(request.user, template_key)
        # `lang`: es | en | both. Con `both` van las dos versiones en un mismo
        # correo. Solo afecta a la plantilla; el texto libre va tal cual.
        lang = (request.data.get("lang") or "es").strip()
        if lang not in mailer.NOTICE_LANGS:
            raise ValidationError({"lang": "Idioma no válido."})
        # `alert`: el aviso abierto de ESTE coche del que habla el correo (el
        # botón rápido de la ficha). La traza queda ligada a él, y así la
        # actividad de correo del coche dice que ese aviso ya se mandó.
        alerta = None
        # Si `{{mensaje}}` lo pone la frase del aviso y no quien envía: esa
        # frase no es una nota escrita a mano y no va a `{{nota}}` (la de km
        # repetiría lo que su plantilla ya dice con sus variables).
        frase_del_aviso = False
        if request.data.get("alert"):
            try:
                alerta = Alert.objects.get(
                    pk=int(request.data["alert"]), vehicle=vehicle, status=AlertStatus.OPEN
                )
            except (Alert.DoesNotExist, TypeError, ValueError) as exc:
                raise ValidationError(
                    {"alert": "Ese aviso no está abierto en este vehículo."}
                ) from exc
            # X1: el aviso del seguro no existe para quien no es admin.
            if alerta.type == AlertType.INSURANCE_DUE and not request.user.is_admin:
                raise ValidationError({"alert": "Ese aviso no está abierto en este vehículo."})
            # El botón rápido del aviso manda su plantilla sin texto: el
            # `{{mensaje}}` es entonces la frase del propio aviso, como en su
            # correo automático. Sin esto, el comunicado de «sin conductor»
            # salía con el párrafo del mensaje vacío.
            if template_key and not message and not body_override:
                message = alerta.message
                frase_del_aviso = True
        to_driver = bool(request.data.get("to_driver"))
        to_supervisor = bool(request.data.get("to_supervisor"))
        to_admin = bool(request.data.get("to_admin"))
        # `to_renting`: email de la compañía de renting del contrato vigente
        # (destinatario típico del aviso de seguro, N10a).
        to_renting = bool(request.data.get("to_renting"))
        # AUTH-11: quien no es administrador escribe al conductor y al
        # supervisor de SU coche, con el texto escapado o la plantilla tal
        # cual. Asunto y cuerpo HTML libres hacia todos los administradores o
        # hacia la renting desde el remitente corporativo es phishing interno.
        if not request.user.is_admin:
            if to_admin or to_renting:
                raise ValidationError(
                    {"detail": "Solo administración puede escribir a administración o a la renting"}
                )
            if body_override or (request.data.get("subject") or "").strip():
                raise ValidationError(
                    {"detail": "Solo administración puede cambiar el asunto o el cuerpo."}
                )
        extra_email = (request.data.get("email") or "").strip()
        if extra_email:
            # R5-10: un destinatario LIBRE desde el SMTP corporativo es un vector
            # de suplantación; solo administración, y siempre con formato válido.
            from django.core.exceptions import ValidationError as DjangoValidationError
            from django.core.validators import validate_email

            if not request.user.is_admin:
                raise ValidationError(
                    {"email": "Solo administración puede añadir un destinatario libre."}
                )
            try:
                validate_email(extra_email)
            except DjangoValidationError as exc:
                raise ValidationError({"email": "Dirección de correo no válida."}) from exc
        if not (to_driver or to_supervisor or to_admin or to_renting or extra_email):
            raise ValidationError({"detail": "Elige al menos un destinatario."})

        targets = []  # (rol, email)
        if to_driver:
            driver = current_driver_map([vehicle.id]).get(vehicle.id)
            targets.append(("driver", driver.email if driver else ""))
        if to_supervisor:
            sup = vehicle.supervisor
            targets.append(("supervisor", sup.email if sup else ""))
        if to_admin:
            # Todos los administradores activos (incluye superusuarios).
            from django.db.models import Q

            from accounts.models import Role

            admin_emails = list(
                get_user_model()
                .objects.filter(is_active=True)
                .filter(Q(roles__role=Role.ADMIN) | Q(is_superuser=True))
                .exclude(email="")
                .values_list("email", flat=True)
                .distinct()
            )
            if admin_emails:
                targets.extend(("admin", e) for e in admin_emails)
            else:
                targets.append(("admin", ""))
        if to_renting:
            # La misma renting que nombra `{{empresa}}` (`mailer.renting_for`).
            renting = mailer.renting_for(vehicle)
            targets.append(("renting", renting.email if renting else ""))
        if extra_email:
            targets.append(("otro", extra_email))

        if template_key:
            # Asunto/cuerpo desde la plantilla (o texto por defecto si no existe).
            notice = mailer.render_vehicle_notice(
                vehicle,
                template_key,
                message,
                lang,
                body_override,
                note="" if frase_del_aviso else None,
            )
            if notice.missing:
                # La frase saldría con el hueco («vence el .»): se dice qué le
                # falta al coche en vez de mandar el correo roto.
                raise ValidationError(
                    {"detail": mailer.missing_reason(template_key, notice.missing)}
                )
            subject, body_html, log_key = notice.subject, notice.body_html, notice.used_key
            greets = notice.greets
            override = (request.data.get("subject") or "").strip()
            if override:
                subject = override
            subject = subject[:200]
        else:
            log_key = "comunicado"
            greets = False
            subject = (
                request.data.get("subject") or f"[Flota] {vehicle.plate} · Comunicado"
            ).strip()[:200]
            safe = html.escape(message).replace("\n", "<br>")
            body_html = (
                f"<p>Comunicado sobre el vehículo <strong>{html.escape(vehicle.plate)}</strong> "
                f"(estado: {html.escape(vehicle.get_state_display())}):</p>"
                f"<p>{safe}</p>"
            )

        enabled = mailer.email_enabled()
        sent, skipped, seen = [], [], set()
        # Una TANDA por comunicado: en la traza, sus filas se leen juntas.
        tanda = mailer.new_batch()
        papel_de = {"otro": "other"}
        # A quién nombra el saludo de la plantilla: quien reciba el correo sin
        # ser esa persona lo lleva dicho arriba (`mailer.copy_note`).
        nombrado = current_driver_map([vehicle.id]).get(vehicle.id) or vehicle.supervisor
        comun = body_html
        # R3-13: una conexión SMTP para todo el comunicado (un envío a 5
        # destinatarios abría y cerraba 5 conexiones: handshake + TLS + auth
        # por correo). El error por destinatario se sigue tratando por fila.
        connection = get_connection()
        try:
            for role, email in targets:
                body_html = mailer.body_for_recipient(
                    comun,
                    email=email,
                    role=papel_de.get(role, role),
                    addressee=nombrado,
                    plate=vehicle.plate,
                    greets=greets,
                    lang=lang,
                )
                traza = {
                    "template_key": log_key,
                    "recipient_role": papel_de.get(role, role),
                    "batch": tanda,
                    "subject": subject,
                    "body_html": body_html,
                    "vehicle": vehicle,
                    "alert": alerta,
                    "manual": True,
                }
                if not email:
                    skipped.append({"role": role, "reason": "sin_email"})
                    EmailLog.objects.create(
                        **traza,
                        recipient="",
                        status=EmailLog.Status.SKIPPED,
                        error=f"{role} sin email",
                    )
                    continue
                if email in seen:
                    continue
                seen.add(email)
                if not enabled:
                    skipped.append({"role": role, "email": email, "reason": "correo_deshabilitado"})
                    EmailLog.objects.create(
                        **traza,
                        recipient=email,
                        status=EmailLog.Status.SKIPPED,
                        error="Correo saliente no configurado (EMAIL_HOST).",
                    )
                    continue
                try:
                    # Por la misma puerta que el resto (`build_message`): con la
                    # caja corporativa que ensena la vista previa del modal. Este
                    # era el unico envio que montaba el mensaje a mano, y salia
                    # el cuerpo pelado.
                    mailer.build_message(subject, body_html, [email], connection=connection).send(
                        fail_silently=False
                    )
                    sent.append({"role": role, "email": email})
                    EmailLog.objects.create(**traza, recipient=email, status=EmailLog.Status.SENT)
                except Exception as exc:  # noqa: BLE001 — best-effort por diseño
                    skipped.append({"role": role, "email": email, "reason": "fallo_envio"})
                    EmailLog.objects.create(
                        **traza,
                        recipient=email,
                        status=EmailLog.Status.FAILED,
                        error=mailer.describe_error(exc),
                    )
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 — cerrar la conexión es best-effort
                pass
        return Response({"sent": sent, "skipped": skipped})

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[IsManagement],
        url_path="email-activity",
    )
    def email_activity(self, request, pk=None):
        """GET /api/v1/vehicles/{id}/email-activity/ — lo que el modal de
        correo evalúa al abrirse: qué se ha mandado ya de este coche (`sent`,
        las últimas filas de la traza, con `manual` para distinguir la
        automatización de lo enviado a mano), qué está en cola por salir
        (`pending`) y qué **avisos abiertos** admiten un correo (`alerts`,
        cada uno con cuándo se le mandó el último y si tiene algo en cola).
        Se alcanza por el coche de la fila o por el de su alerta, que es lo
        que tienen las filas anteriores a la columna.
        """
        vehicle = self.get_object()
        del_coche = models.Q(vehicle=vehicle) | models.Q(alert__vehicle=vehicle)
        if not request.user.is_admin:
            # X1: el seguro es de administración, como en la bandeja: ni sus
            # avisos ni sus correos (a la renting) se enseñan a la supervisión.
            del_coche &= ~models.Q(template_key=EmailTemplateKey.INSURANCE_DUE)
            # Y solo lo que fue al conductor o a la supervisión: los
            # comunicados que la administración mandó a administradores, a la
            # renting o a un correo libre (destinatario y asunto) no son suyos.
            del_coche &= models.Q(
                recipient_role__in=(RecipientRole.DRIVER, RecipientRole.SUPERVISOR)
            )
        etiqueta = dict(EmailTemplateKey.choices)
        papeles = dict(RecipientRole.choices)

        def fila(log, *, pendiente: bool) -> dict:
            return {
                "id": log.pk,
                "created_at": log.created_at,
                "template_key": log.template_key,
                "template_display": etiqueta.get(log.template_key, ""),
                "recipient": log.recipient,
                "recipient_role": log.recipient_role,
                "recipient_role_display": papeles.get(log.recipient_role, ""),
                "subject": log.subject,
                "alert": log.alert_id,
                "alert_type": log.alert.type if log.alert_id else "",
                "status": log.status,
                "status_display": log.get_status_display(),
                "manual": False if pendiente else log.manual,
                "attempts": log.attempts if pendiente else None,
            }

        enviados = (
            EmailLog.objects.filter(del_coche).select_related("alert").order_by("-created_at")[:20]
        )
        en_cola = (
            EmailOutbox.objects.filter(
                del_coche, status__in=(EmailOutbox.Status.PENDING, EmailOutbox.Status.SENDING)
            )
            .select_related("alert")
            .order_by("created_at")
        )
        abiertas = Alert.objects.filter(vehicle=vehicle, status=AlertStatus.OPEN).order_by(
            "due_date", "-created_at"
        )
        if not request.user.is_admin:
            abiertas = abiertas.exclude(type=AlertType.INSURANCE_DUE)
        # Cuándo se mandó el último de cada aviso y cuántos: una consulta.
        enviados_por_aviso = {
            r["alert_id"]: r
            for r in EmailLog.objects.filter(alert__in=abiertas, status=EmailLog.Status.SENT)
            .values("alert_id")
            .annotate(last=models.Max("created_at"), n=models.Count("id"))
        }
        con_cola = set(
            EmailOutbox.objects.filter(
                alert__in=abiertas,
                status__in=(EmailOutbox.Status.PENDING, EmailOutbox.Status.SENDING),
            ).values_list("alert_id", flat=True)
        )
        return Response(
            {
                "sent": [fila(log, pendiente=False) for log in enviados],
                "pending": [fila(entry, pendiente=True) for entry in en_cola],
                "alerts": [
                    {
                        "id": alerta.pk,
                        "type": alerta.type,
                        "type_display": alerta.get_type_display(),
                        "level": alerta.level,
                        "level_display": alerta.get_level_display(),
                        "message": alerta.message,
                        "due_date": alerta.due_date,
                        "last_sent_at": enviados_por_aviso.get(alerta.pk, {}).get("last"),
                        "sent_count": enviados_por_aviso.get(alerta.pk, {}).get("n", 0),
                        "pending": alerta.pk in con_cola,
                    }
                    for alerta in abiertas
                ],
            }
        )

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def remind(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/remind/ — recordatorio al conductor por
        los km sin registrar, la ITV o el mantenimiento (app de campo, M6).

        Dos canales, cada uno opt-in: `send_email` (inmediato y best-effort,
        con plantilla si existe y traza en `EmailLog`) y `create_alert` (alerta
        en la app con su push, idempotente por día vía `dedup_key`). El correo
        automático del motor de alertas NO se encola aquí (`queue_email=False`):
        el email es la casilla del modal, encolar además lo duplicaría.

        `body_mode` dice con qué sale el correo: `template` (la plantilla de
        gestión de ese tipo —la personalizada o, sin ella, la genérica— con el
        mensaje dentro, lo de siempre) o `plain` (el mensaje ES el correo,
        escrito por quien supervisa, dentro de la caja corporativa como todos;
        ahí el mensaje es obligatorio). La alerta lleva el mensaje igual.
        """
        import html

        from .selectors import current_driver_map
        from .services import alert_messages, mailer
        from .services import alerts as alerts_service
        from .services.metrics import _maintenance_due_map

        vehicle = self.get_object()
        kind = (request.data.get("kind") or "").strip()
        if kind not in {AlertType.KM_READING_PENDING, AlertType.ITV_DUE, AlertType.MAINTENANCE_DUE}:
            raise ValidationError({"kind": "Tipo de recordatorio no válido."})
        send_email = bool(request.data.get("send_email"))
        create_alert = bool(request.data.get("create_alert"))
        if not send_email and not create_alert:
            raise ValidationError({"detail": "Elige al menos un canal (correo o alerta)."})
        message = str(request.data.get("message") or "").strip()
        # La nota va a la alerta y al correo: con techo. Sin él, una larga
        # desbordaba la columna del mensaje del aviso (un 500 en Postgres).
        if len(message) > REMIND_MESSAGE_MAX:
            raise ValidationError(
                {"message": f"El mensaje no puede pasar de {REMIND_MESSAGE_MAX} caracteres."}
            )
        body_mode = str(request.data.get("body_mode") or "template").strip()
        if body_mode not in ("template", "plain"):
            raise ValidationError({"body_mode": "Modo de correo no válido."})
        if send_email and body_mode == "plain" and not message:
            raise ValidationError({"message": "Escribe el texto del correo."})

        today = timezone.localdate()
        due = None
        if kind == AlertType.ITV_DUE:
            due = vehicle.next_itv_date
        elif kind == AlertType.MAINTENANCE_DUE:
            due = _maintenance_due_map([vehicle.id]).get(vehicle.id)

        # La frase y su código salen del mismo sitio que las de los chequeos
        # (`services/alert_messages.py`). Lo que escribió quien supervisa viaja
        # como dato dentro del mensaje: eso no se traduce en ningún idioma.
        msg = alert_messages.compose(
            "reminder",
            kind=kind,
            due=due.isoformat() if due else "",
            note=message,
        )
        text = msg["message"]

        driver = current_driver_map([vehicle.id]).get(vehicle.id)

        # El correo se compone ANTES de abrir la alerta: si la plantilla saldría
        # con un hueco se rechaza todo, y con la alerta ya creada la respuesta
        # decía que no se había hecho nada con el aviso puesto en la app.
        notice = None
        if send_email and body_mode != "plain":
            # Asunto/cuerpo de la plantilla del tipo si existe (10b); si no,
            # la genérica con el mensaje compuesto. Va al conductor.
            notice = mailer.render_vehicle_notice(vehicle, kind, text, "es", note=message)
            if notice.missing:
                raise ValidationError(
                    {
                        "detail": mailer.missing_reason(kind, notice.missing)
                        + " Escribe un texto propio para mandarlo igualmente."
                    }
                )

        alert_created = False
        if create_alert:
            alert_created = alerts_service.upsert_alert(
                dedup_key=f"reminder:{kind}:{vehicle.pk}:{today.isoformat()}",
                type=kind,
                level=AlertLevel.WARNING,
                **msg,
                vehicle=vehicle,
                user=driver,
                due_date=due,
                queue_email=False,
            )

        email_sent, email_skipped = False, ""
        if send_email:
            if body_mode == "plain":
                # El texto de quien supervisa, tal cual (escapado, con sus
                # saltos de línea), dentro de la caja corporativa que pone
                # `build_message` como a todos.
                subject = f"[Flota] {vehicle.plate} · {AlertType(kind).label}"
                body_html = "<p>" + html.escape(message).replace("\n", "<br>") + "</p>"
                template_key = kind
            else:
                subject, body_html = notice.subject, notice.body_html
                template_key = notice.used_key or kind
            email_sent, email_skipped = mailer.send_notice_now(
                to=driver.email if driver else "",
                subject=subject,
                body_html=body_html,
                template_key=template_key,
                role="driver",
                vehicle=vehicle,
                manual=True,
            )

        return Response(
            {
                "alert_created": alert_created,
                "email_sent": email_sent,
                "email_skipped": email_skipped,
            }
        )

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsManagement],
        url_path="notice-preview",
    )
    def notice_preview(self, request, pk=None):
        """POST /api/v1/vehicles/{id}/notice-preview/ — asunto y cuerpo (HTML)
        que se enviarían con la plantilla indicada, para la vista previa del
        modal de correo, y `document_html`: el correo ENTERO dentro de la
        caja corporativa (`email_layout.wrap`, como lo verá quien lo reciba).
        No envía nada."""
        from .services import email_layout, mailer

        vehicle = self.get_object()
        template_key = (request.data.get("template_key") or "").strip()
        _assert_not_insurance(request.user, template_key)
        message = (request.data.get("message") or "").strip()
        lang = (request.data.get("lang") or "es").strip()
        body_override = (request.data.get("body") or "").strip()
        if body_override:
            body_override = sanitize_email_html(body_override)
        notice = mailer.render_vehicle_notice(vehicle, template_key, message, lang, body_override)
        document_html, _ = email_layout.wrap(notice.body_html, preview=True, title=notice.subject)
        return Response(
            {
                "subject": notice.subject,
                "body_html": notice.body_html,
                "document_html": document_html,
                "has_template": bool(notice.used_key),
                # Lo que le falta al coche para ese correo (vacío = nada): el
                # envío lo rechazaría con este mismo motivo.
                "missing": mailer.missing_reason(template_key, notice.missing),
                # Para avisar en la UI de que la versión inglesa no existe y se
                # está enseñando la castellana.
                "has_en": notice.has_en,
            }
        )

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[IsAdmin],
        url_path="driver-candidates",
    )
    def driver_candidates(self, request, pk=None):
        """GET /api/v1/vehicles/{id}/driver-candidates/ — conductores ordenados
        por su media mensual de km, para el modal de resolver un exceso de km
        proyectado (cambiar el coche a alguien que ruede menos).

        La media de cada conductor es la SUMA de las medias mensuales observadas
        de los vehículos que lleva ahora (la misma proyección de la ficha,
        HU-3.4); sin coche o sin datos suficientes va como `null`, que para este
        caso son los mejores candidatos. Solo admin: es la antesala de
        `set-driver`, que también lo es.
        """
        from .selectors import current_driver_map

        vehicle = self.get_object()
        fleet_ids = list(vehicles_for(request.user).values_list("id", flat=True))
        driver_map = current_driver_map(fleet_ids)  # vehículo → conductor vigente
        by_driver: dict[int, list[int]] = {}
        for vid, drv in driver_map.items():
            by_driver.setdefault(drv.pk, []).append(vid)

        # Solo hace falta el ritmo de los vehículos implicados (los que ya llevan
        # los candidatos y el del aviso). R5-15: y de ellos, solo matrícula y
        # media mensual (`monthly_pace_map`, tres consultas), no el summary
        # completo de casi toda la flota para rellenar un desplegable.
        involved = {vid for vids in by_driver.values() for vid in vids} | {vehicle.pk}
        paces = metrics.monthly_pace_map(request.user, list(involved))

        def monthly_avg(vid: int) -> int | None:
            return (paces.get(vid) or {}).get("monthly_avg")

        current = driver_map.get(vehicle.pk)
        candidates = []
        for person in (
            get_user_model()
            .objects.filter(is_active=True, roles__role=Role.DRIVER)
            .distinct()
            .order_by("first_name", "last_name", "username")
        ):
            if current is not None and person.pk == current.pk:
                continue
            vids = [vid for vid in by_driver.get(person.pk, []) if vid in paces]
            averages = [avg for avg in (monthly_avg(vid) for vid in vids) if avg is not None]
            candidates.append(
                {
                    "id": person.pk,
                    "name": person.get_full_name() or person.username,
                    "vehicles": [{"id": vid, "plate": paces[vid]["plate"]} for vid in vids],
                    "monthly_avg": sum(averages) if averages else None,
                }
            )
        # Sin datos primero (no ruedan o no se les puede medir), luego de menos a más.
        candidates.sort(key=lambda c: (c["monthly_avg"] is not None, c["monthly_avg"] or 0))

        return Response(
            {
                "vehicle": {
                    "id": vehicle.pk,
                    "plate": vehicle.plate,
                    "monthly_avg": monthly_avg(vehicle.pk),
                    "driver": (
                        {"id": current.pk, "name": current.get_full_name() or current.username}
                        if current
                        else None
                    ),
                },
                "candidates": candidates,
            }
        )


# --- Recursos que cuelgan del vehículo -----------------------------------


class ContractViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    serializer_class = ContractSerializer
    permission_classes = [AdminWriteManagementRead]
    queryset = Contract.objects.select_related("vehicle", "renting")
    filterset_fields = ["vehicle", "renting"]
    ordering_fields = ["start_date", "planned_end_date"]


def _pending_change_prefetch():
    """La corrección pendiente de cada lectura/consumo, en UNA consulta por
    respuesta (`pending_changes`, que lee `pending_reading_change`)."""
    return models.Prefetch(
        "change_requests",
        queryset=ReadingChangeRequest.objects.filter(status=ReadingChangeStatus.PENDING),
        to_attr="pending_changes",
    )


class KmReadingViewSet(
    IdempotentCreateMixin, DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet
):
    """Lecturas de km. El conductor registra las de su vehículo (HU-3.1).

    El alta acepta `client_ref` (R3-34): el reenvío de la cola offline de la
    PWA no duplica la lectura si el POST original ya había llegado.
    """

    serializer_class = KmReadingSerializer
    permission_classes = [ManagementOrDriverReadWrite | HseReadOnly]
    hse_reads = True
    # Front público (internet): acota las escrituras del conductor.
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = KmReading.objects.select_related("vehicle").prefetch_related(
        _pending_change_prefetch()
    )
    # M10: la pantalla de Kilometraje trabaja MES A MES pero se traía todas las
    # lecturas de la flota (histórico completo, ~36 páginas encadenadas en una
    # flota de 500). Con el rango por fecha pide solo la ventana que pinta.
    filterset_fields = {"vehicle": ["exact"], "reading_date": ["exact", "gte", "lte"]}
    # `id` para desempatar dos lecturas del mismo día (`-reading_date,-id`):
    # sin él, cuál es «la última» lo decidía la base de datos.
    ordering_fields = ["reading_date", "km_reading", "id"]

    def perform_create(self, serializer):
        # Lectura + evento de negocio (HU-3.1) en una transacción.
        with transaction.atomic():
            super().perform_create(serializer)
            events.emit_km_reading(serializer.instance)

    def _require_management(self):
        # SEC4: para el conductor el registro es append-only — editar o borrar
        # la última lectura permitiría esquivar el no-retroceso.
        if not self.request.user.is_management:
            raise PermissionDenied("Solo la gestión puede modificar o borrar lecturas.")

    def perform_update(self, serializer):
        self._require_management()
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._require_management()
        super().perform_destroy(instance)

    @action(detail=False, methods=["get"], permission_classes=[IsAuthenticated])
    def window(self, request):
        """GET /km-readings/window/ — estado de la ventana de registro (N8a).

        La app de campo lo usa para avisar y deshabilitar el formulario fuera
        de plazo (la autoridad real es la validación del serializer).
        """
        from .services import km_window

        today = timezone.localdate()
        return Response(
            {
                # Exento el admin, NO el supervisor (es campo) — ver el
                # validador de `KmReadingSerializer`, que manda de verdad.
                "open": km_window.field_window_open(today) or request.user.is_admin,
                # `enabled=False` (FLEET_KM_WINDOW_START=0): no hay plazo, y el
                # front oculta todo lo relativo a él en vez de darlo por abierto.
                "enabled": bool(settings.FLEET_KM_WINDOW_START),
                "start_day": settings.FLEET_KM_WINDOW_START,
                "last_day": km_window.last_day_of_month(today),
                "today": today,
                "admin_exempt": request.user.is_admin,
            }
        )

    @action(detail=False, methods=["get", "post"], permission_classes=[IsAdmin])
    def estimate(self, request):
        """N8b — completar km faltantes del mes anterior (solo admin, días 1-10).

        - `GET`: recuento de vehículos sin lectura del mes anterior + ventana.
        - `POST {months: 1|2|3|6}`: crea las lecturas estimadas (media mensual
          de los N últimos meses, redondeada, nunca retrocede, `estimated=True`)
          y devuelve el resumen. Idempotente por periodo.
        """
        from .services import km_window

        today = timezone.localdate()
        window_open = km_window.estimate_window_open(today)
        if request.method == "GET":
            missing = km_window.missing_last_month(today)
            return Response(
                {
                    "open": window_open,
                    # Ídem N8b: sin ventana configurada, el front no enseña plazos.
                    "window_enabled": bool(settings.FLEET_KM_ESTIMATE_WINDOW_END),
                    "window_end_day": settings.FLEET_KM_ESTIMATE_WINDOW_END,
                    "missing_count": len(missing),
                    "missing": [{"vehicle": v.id, "plate": v.plate} for v in missing],
                }
            )
        # `override`: la administración puede forzar el cálculo fuera de la
        # ventana (p. ej. tras confirmar las advertencias en la interfaz).
        override = bool(request.data.get("override", False))
        if not window_open and not override:
            raise ValidationError(
                {
                    "detail": (
                        "El cálculo de km faltantes solo está disponible del día 1 al "
                        f"{settings.FLEET_KM_ESTIMATE_WINDOW_END} del mes."
                    )
                }
            )
        try:
            months = int(request.data.get("months", 0))
        except (TypeError, ValueError):
            months = 0
        if months not in (1, 2, 3, 6):
            raise ValidationError({"months": "Indica la media a usar: 1, 2, 3 o 6 meses."})
        with transaction.atomic():
            result = km_window.estimate_missing(months, today)
        return Response(result)


class AssignmentViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    """Asignaciones. Escritura solo admin; conductor lee las suyas.

    El ciclo propuesta → aceptada/rechazada va por las acciones `accept`/`reject`
    (HU-2.4): son la transición de negocio completa (cierran la vigente y emiten
    el evento), no un simple cambio de `status`.
    """

    serializer_class = AssignmentSerializer
    permission_classes = [AdminWriteManagementOrDriverRead]
    queryset = Assignment.objects.select_related("vehicle", "driver")
    filterset_fields = ["vehicle", "driver", "status"]
    ordering_fields = ["start_date", "created_at"]

    def scope_queryset(self, qs, user):
        """El conductor lee LAS SUYAS, no las del coche: por el vehículo le
        llegaba el histórico entero de quién lo llevó antes, con nombres."""
        if not user.is_management:
            return qs.filter(driver=user)
        return super().scope_queryset(qs, user)

    def perform_create(self, serializer):
        # Nueva asignación, atómico. El evento de cambio de conductor solo se
        # emite si nace ACEPTADA: una propuesta (HU-2.3) no altera nada hasta
        # que la gestión la confirme.
        with transaction.atomic():
            super().perform_create(serializer)
            assignment = serializer.instance
            if assignment.status == AssignmentStatus.ACCEPTED:
                events.emit_driver_change(
                    assignment.vehicle, old_driver=None, new_driver=assignment.driver
                )
                alerts.resolve_no_driver_alerts(assignment.vehicle, by=self.request.user)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def accept(self, request, pk=None):
        """POST /assignments/{id}/accept/ — confirma una propuesta (HU-2.4).

        Cierra la asignación vigente (fin = inicio de la nueva), acepta la
        propuesta y emite el evento de cambio de conductor, todo atómico.
        """
        assignment = self.get_object()
        if assignment.status != AssignmentStatus.PROPOSED:
            raise ValidationError({"status": "Solo se puede aceptar una propuesta."})
        with transaction.atomic():
            # R3-02: cierra también una vigente con fin programado.
            current = (
                Assignment.objects.select_for_update()
                .filter(current_assignment_q(), vehicle=assignment.vehicle)
                .exclude(pk=assignment.pk)
                .select_related("driver")
                .first()
            )
            old_driver = current.driver if current else None
            if current:
                current.status = AssignmentStatus.FINISHED
                current.end_date = assignment.start_date or timezone.localdate()
                current.save(update_fields=["status", "end_date", "updated_at"])
            assignment.status = AssignmentStatus.ACCEPTED
            if not assignment.start_date:
                assignment.start_date = timezone.localdate()
            # Un coche por conductor a la vez (+ sustituto aparte). Se mira
            # DESPUÉS de cerrar la vigente del vehículo: un relevo del mismo
            # conductor en su coche no debe chocar consigo mismo. El atomic
            # revierte ese cierre si la regla corta aquí.
            clash = driver_assignment_clash(
                assignment.driver_id,
                is_substitute=assignment.vehicle.is_substitute,
                start_date=assignment.start_date,
                end_date=assignment.end_date,
                exclude_pk=assignment.pk,
                exclude_vehicle_id=assignment.vehicle_id,
            )
            if clash:
                raise ValidationError({"driver": driver_clash_message(clash)})
            assignment.save(update_fields=["status", "start_date", "updated_at"])
            events.emit_driver_change(
                assignment.vehicle, old_driver=old_driver, new_driver=assignment.driver
            )
            alerts.resolve_no_driver_alerts(assignment.vehicle, by=request.user)
        return Response(self.get_serializer(assignment).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def reject(self, request, pk=None):
        """POST /assignments/{id}/reject/ — rechaza la propuesta sin tocar la vigente.

        C1: además de marcar el estado, CIERRA la asignación (`end_date`). Una
        propuesta rechazada con `end_date=NULL` seguía contando como "en curso"
        para el ámbito del conductor (`scoping.vehicles_for`), así que un rechazo
        dejaba abierto el acceso al vehículo para siempre.
        """
        assignment = self.get_object()
        if assignment.status != AssignmentStatus.PROPOSED:
            raise ValidationError({"status": "Solo se puede rechazar una propuesta."})
        assignment.status = AssignmentStatus.REJECTED
        # Cierre coherente con `accept`: nunca anterior al inicio propuesto.
        assignment.end_date = assignment.start_date or timezone.localdate()
        assignment.save(update_fields=["status", "end_date", "updated_at"])
        return Response(self.get_serializer(assignment).data)

    @action(
        detail=False,
        methods=["post"],
        permission_classes=[IsDriver],
        # SEC9: escritura alcanzable desde internet — mismo scope que km/docs.
        throttle_classes=[UserRateThrottle, PublicWriteThrottle],
    )
    def propose(self, request):
        """POST /assignments/propose/ — el conductor propone fechas (HU-2.3).

        Crea una asignación `proposed` a su nombre sobre un vehículo de su
        ámbito. NO altera la asignación vigente: queda pendiente en la bandeja
        de la gestión (accept/reject).
        """
        data = {
            "vehicle": request.data.get("vehicle"),
            "driver": request.user.pk,
            "start_date": request.data.get("start_date"),
            "end_date": request.data.get("end_date"),
            "status": AssignmentStatus.PROPOSED,
        }
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        vehicle = serializer.validated_data["vehicle"]
        if not vehicles_for(request.user, write=True).filter(pk=vehicle.pk).exists():
            raise PermissionDenied("El vehículo está fuera de tu ámbito.")
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SupervisorPeriodViewSet(
    DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet
):
    """Histórico de supervisores con fechas (uno por coche a la vez).

    Escribir aquí es corregir el histórico, así que es cosa de admin; la
    gestión lo lee. Cada escritura **sincroniza el vigente** del vehículo
    (`Vehicle.supervisor`) con el periodo que cubre hoy, y ese cambio deja su
    evento como cualquier otro relevo.
    """

    serializer_class = SupervisorPeriodSerializer
    permission_classes = [AdminWriteManagementRead]
    queryset = SupervisorPeriod.objects.select_related("vehicle", "supervisor")
    filterset_fields = ["vehicle", "supervisor"]
    ordering_fields = ["start_date", "created_at"]

    def _guardar(self, serializer):
        with transaction.atomic():
            serializer.save()
            supervisors.sync_vehicle_supervisor(serializer.instance.vehicle)

    def perform_create(self, serializer):
        self._guardar(serializer)

    def perform_update(self, serializer):
        self._guardar(serializer)

    def perform_destroy(self, instance):
        # N7: se desactiva, no se borra — y el vigente se recalcula.
        with transaction.atomic():
            super().perform_destroy(instance)
            supervisors.sync_vehicle_supervisor(instance.vehicle)


class VehicleUsageViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    """Reparto de uso. Admin (toda la flota) o supervisor (su grupo) — HU-2.5."""

    serializer_class = VehicleUsageSerializer
    permission_classes = [ManagementReadWrite]
    queryset = VehicleUsage.objects.select_related("vehicle", "driver")
    filterset_fields = ["vehicle", "driver"]

    def _assert_driver_reachable(self, serializer) -> None:
        """AUTH-9 también en el CRUD: `set/` ya exigía que las personas del
        reparto fueran del ámbito de quien reparte, pero un `POST` o un
        `PATCH {"driver": X}` sueltos solo miraban el coche. Como el reparto
        vigente da ámbito de lectura Y escritura sin mirar el rol, un
        supervisor metía en un coche suyo a cualquier persona de la empresa."""
        user = self.request.user
        driver = serializer.validated_data.get("driver")
        if user.is_admin or driver is None:
            return
        if not users_for(user).filter(pk=driver.pk).exists():
            raise PermissionDenied("La persona del reparto está fuera de tu ámbito.")

    def perform_create(self, serializer):
        self._assert_driver_reachable(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._assert_driver_reachable(serializer)
        super().perform_update(serializer)

    @action(
        detail=False,
        methods=["get"],
        url_path="mine",
        url_name="mine",
        permission_classes=[IsDriver | IsManagement],
    )
    def mine(self, request):
        """GET /vehicle-usages/mine/ — los coches de REPARTO de quien pregunta
        (la cara «Reparto» de la app de campo): cada reparto vigente en el que
        está, con el coche, su parte, el periodo, si además es su conductor
        vigente y **con quién lo reparte** (las demás personas del reparto
        vigente de ese coche, con su parte). Un conductor lleva un coche, pero
        puede tener varios repartidos —por horarios, por días, solapados—, y
        cada uno de ellos ENTRA EN SU ÁMBITO mientras el reparto esté vigente
        (`scoping.vehicles_for`): desde esta pantalla se abre su ficha y se
        registra sobre él, igual que en «Flota». Lo que el reparto no da es ser
        su conductor: el coche tiene su titular, y a él se le reclama la
        lectura del mes.
        """
        from .selectors import current_driver_map, current_usage_q

        # El criterio de «vigente» vivía aquí escrito a mano. Ahora que un
        # reparto vigente DA ÁMBITO (`scoping.vehicles_for`) tiene que ser uno
        # solo: si esta pantalla y el ámbito contaran distinto, habría tarjetas
        # que enlazan a un coche que el back no sirve.
        vigente = current_usage_q()
        mios = list(
            VehicleUsage.objects.filter(vigente, driver=request.user)
            .select_related("vehicle")
            .order_by("vehicle__plate", "-start_date")
        )
        ids = [u.vehicle_id for u in mios]

        def hora(valor):
            return valor.strftime("%H:%M") if valor is not None else None

        companeros: dict[int, list[dict]] = {}
        for otro in (
            VehicleUsage.objects.filter(vigente, vehicle_id__in=ids)
            .exclude(driver=request.user)
            .select_related("driver")
            .order_by("-usage_percent", "driver__first_name", "driver__last_name")
        ):
            companeros.setdefault(otro.vehicle_id, []).append(
                {
                    "id": otro.driver_id,
                    "name": otro.driver.get_full_name() or otro.driver.get_username(),
                    "usage_percent": float(otro.usage_percent or 0),
                    # Cuándo lo usa cada uno: es lo que permite saber cuándo
                    # está libre el coche.
                    "weekdays": otro.weekday_list,
                    "time_from": hora(otro.time_from),
                    "time_to": hora(otro.time_to),
                }
            )
        conduce = current_driver_map(ids)
        return Response(
            [
                {
                    "id": u.pk,
                    "vehicle": {
                        "id": u.vehicle_id,
                        "plate": u.vehicle.plate,
                        "brand": u.vehicle.brand,
                        "model": u.vehicle.model,
                        "state": u.vehicle.state,
                        "state_display": u.vehicle.get_state_display(),
                    },
                    "usage_percent": float(u.usage_percent or 0),
                    "start_date": u.start_date,
                    "end_date": u.end_date,
                    "weekdays": u.weekday_list,
                    "time_from": hora(u.time_from),
                    "time_to": hora(u.time_to),
                    "is_driver": getattr(conduce.get(u.vehicle_id), "pk", None) == request.user.pk,
                    "shared_with": companeros.get(u.vehicle_id, []),
                }
                for u in mios
            ]
        )

    @action(detail=False, methods=["post"], url_path="set", url_name="set")
    def set_split(self, request):
        """POST /vehicle-usages/set/ — aplica el reparto completo de un vehículo.

        Valida que la suma sea **exactamente 100** (HU-2.5) y, en una
        transacción, cierra el reparto vigente (fin = inicio del nuevo) y crea
        las filas nuevas. Así el invariante no se rompe fila a fila.
        """
        serializer = UsageSplitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        vehicle = data["vehicle"]
        user = request.user
        if not user.is_admin and not vehicles_for(user, write=True).filter(pk=vehicle.pk).exists():
            raise PermissionDenied("El vehículo está fuera de tu ámbito.")
        if not user.is_admin:
            # AUTH-9: las personas del reparto tienen que ser de su ámbito
            # (`users_for`), igual que el coche; si no, un supervisor mete en
            # su reparto a cualquier conductor de la empresa.
            propuestos = {item["driver"].pk for item in data["items"]}
            alcanzables = set(
                users_for(user).filter(pk__in=propuestos).values_list("pk", flat=True)
            )
            if propuestos - alcanzables:
                raise PermissionDenied("Hay personas del reparto fuera de tu ámbito.")
        with transaction.atomic():
            # R3-24: cierre fila a fila (no `queryset.update()`) — VehicleUsage
            # está auditado y el diff del cierre debe quedar, con su updated_at.
            # Candado sobre el coche: dos `set/` a la vez duplicaban el reparto.
            Vehicle.objects.select_for_update().filter(pk=vehicle.pk).first()
            inicio = data["start_date"]
            # Se cierra TODO lo que siga vigente al empezar el nuevo: también
            # las filas con fin programado (antes solo las de fin vacío, y el
            # reparto quedaba al 200 % con esa persona conservando el ámbito).
            # Las que empiezan después no se tocan: cerrarlas en `inicio`
            # dejaría su fin por delante de su principio.
            for usage in VehicleUsage.objects.filter(
                models.Q(end_date__isnull=True) | models.Q(end_date__gt=inicio),
                models.Q(start_date__isnull=True) | models.Q(start_date__lte=inicio),
                vehicle=vehicle,
                is_active=True,
            ):
                usage.end_date = data["start_date"]
                usage.save(update_fields=["end_date", "updated_at"])
            rows = VehicleUsage.objects.bulk_create(
                VehicleUsage(
                    vehicle=vehicle,
                    driver=item["driver"],
                    usage_percent=item["usage_percent"],
                    start_date=data["start_date"],
                    end_date=data.get("end_date"),
                    weekdays=item.get("weekdays", ""),
                    time_from=item.get("time_from"),
                    time_to=item.get("time_to"),
                )
                for item in data["items"]
            )
        return Response(
            VehicleUsageSerializer(rows, many=True).data, status=status.HTTP_201_CREATED
        )


class VehicleLinkViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    serializer_class = VehicleLinkSerializer
    permission_classes = [AdminWriteManagementRead]
    queryset = VehicleLink.objects.select_related("main_vehicle", "substitute_vehicle")
    vehicle_lookup = "main_vehicle"
    # `reason` NO se expone como filtro: choca con el `?reason=` del motivo de
    # baja de N7 (`DeactivateOnDestroyMixin`), que viaja por query en los DELETE
    # sin cuerpo del front. Con ambos, django-filter validaba el motivo contra
    # las opciones de `LinkReason` y el DELETE respondía 400. Ningún cliente
    # filtra por motivo; si hiciera falta, exponerlo como `link_reason`.
    filterset_fields = ["main_vehicle", "substitute_vehicle"]


class EventPermission(BasePermission):
    """Lectura para cualquier rol (scoping por queryset); alta para todos los
    roles PERO el serializer restringe el conductor a registrar solo ITV
    (HU-5.1/2.8) y los tipos manuales permitidos. Sin edición ni borrado."""

    message = "No tienes permiso para esta operación sobre eventos."

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not (user and user.is_authenticated):
            return False
        if request.method in SAFE_METHODS or request.method == "POST":
            return user.is_management or user.is_driver
        return False


class _ItvEffectsCreateMixin:
    """Añade a la respuesta del alta los efectos del registro de una ITV.

    Va DETRÁS de `IdempotentCreateMixin` en el MRO a propósito: así la
    respuesta que se guarda en el recibo del `client_ref` ya lleva
    `alerts_resolved` / `incident_closed` / `vehicle_reactivated`, y el reenvío
    de la cola offline devuelve exactamente lo mismo que el primer intento.
    """

    def create(self, request, *args, **kwargs):
        self._itv_effects = None
        response = super().create(request, *args, **kwargs)
        if self._itv_effects:
            response.data.update(self._itv_effects)
        return response


class EventViewSet(
    IdempotentCreateMixin,
    _ItvEffectsCreateMixin,
    ScopedByVehicleMixin,
    mixins.CreateModelMixin,
    viewsets.ReadOnlyModelViewSet,
):
    """Histórico de eventos + registro manual (Fase A1).

    Los procesos de negocio siguen emitiendo los suyos; por API solo se dan de
    alta los tipos manuales (`MANUAL_EVENT_TYPES`): **ITV** (HU-5.1 — al crearse
    su `EventItv`, la señal refresca `next_itv_date` y `services/itv.register_itv`
    cierra las alertas CON actor, cierra la incidencia «En ITV» y, si se pide
    `return_to_active`, devuelve el coche a Activo), cambio de **cuota** y de
    **ubicación** (HU-1.4). El conductor solo ITV, de sus vehículos (scoping).
    El alta acepta `client_ref` (R3-34): el reenvío offline de una ITV no crea
    un segundo evento.
    """

    serializer_class = EventSerializer
    permission_classes = [EventPermission]
    # PR1: los subtipos son one-to-one inversos que get_details toca fila a
    # fila — sin select_related eran hasta 5 queries por evento. R3-03: la
    # lista es EXACTAMENTE lo que lee el serializer (faltaban driver_change y
    # penalty, y los FK internos de project/pep — 1-2 queries extra por fila).
    queryset = Event.objects.select_related(
        "vehicle",
        "itv__workshop",
        "fee_change",
        "location_change",
        "project_change__old_project",
        "project_change__new_project",
        "pep_change__old_pep",
        "pep_change__new_pep",
        "driver_change",
        # `supervisor_change` resuelve nombres en get_details → trae los dos FK.
        "supervisor_change__old_supervisor",
        "supervisor_change__new_supervisor",
        "insurance_renewal",
        "penalty",
    )
    filterset_fields = ["vehicle", "event_type"]
    ordering_fields = ["event_date"]

    #: Lo que el histórico le cuenta a quien CONDUCE: lo que le pasa al coche
    #: y él mismo registra. El resto es de gestión.
    DRIVER_EVENT_TYPES = (
        EventType.ITV,
        EventType.KM_READING,
        EventType.MAINTENANCE,
        EventType.BREAKDOWN,
    )

    def scope_queryset(self, qs, user):
        """El ámbito es por coche, pero el histórico no es todo del conductor.

        Sin este recorte, por tener el coche leía los cambios de cuota (la
        anterior y la nueva), las sanciones con su importe, las renovaciones
        del seguro (X1) y los relevos de conductor y supervisor con sus
        nombres — justo lo que `/contracts/` y el resto le niegan.
        """
        qs = super().scope_queryset(qs, user)
        if not user.is_management:
            qs = qs.filter(event_type__in=self.DRIVER_EVENT_TYPES)
        return qs

    def perform_create(self, serializer):
        # Evento + subtipo + efectos de la ITV (alertas, incidencia «En ITV»,
        # vuelta a Activo) en UNA transacción: o queda todo o no queda nada.
        with transaction.atomic():
            super().perform_create(serializer)
            event = serializer.instance
            if event.event_type == EventType.ITV:
                flag = str(self.request.data.get("return_to_active", "")).lower() in ("1", "true")
                effects = itv.register_itv(event, actor=self.request.user, return_to_active=flag)
                effects["blocked_by"] = substitution.blocked_payload(effects.get("blocked_by"))
                self._itv_effects = effects


class InvoiceViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    serializer_class = InvoiceSerializer
    permission_classes = [AdminWriteManagementRead]
    queryset = Invoice.objects.select_related("vehicle")
    filterset_fields = ["vehicle"]
    ordering_fields = ["date", "amount"]

    @action(detail=True, methods=["post"])
    def allocate(self, request, pk=None):
        """POST /invoices/{id}/allocate/ — refacturación por líneas (Épica 7).

        Sustituye las imputaciones de la factura por las líneas recibidas.
        Valida que los % sumen **exactamente 100**; si una línea no trae
        importe, se calcula desde el total de la factura. Todo atómico.
        (Escritura = solo admin, por el permiso del viewset.)
        """
        invoice = self.get_object()
        serializer = InvoiceAllocateSerializer(data=request.data, context={"invoice": invoice})
        serializer.is_valid(raise_exception=True)
        lines = serializer.validated_data["lines"]
        with transaction.atomic():
            # A2/R0: el reparto anterior se DESACTIVA, no se borra. `delete()`
            # destruía físicamente a qué proyecto/CECO se había imputado la
            # factura —el dato que necesita una revisión contable— y lo hacía
            # desde la pantalla de Facturas, cuando el borrado definitivo solo
            # existe en Ajustes → Borrado.
            for previous in invoice.allocations.filter(is_active=True):
                previous.deactivate(by=request.user, reason="Refacturación de la factura")
            rows = InvoiceAllocation.objects.bulk_create(
                InvoiceAllocation(
                    invoice=invoice,
                    target_type=line["target_type"],
                    project=line.get("project"),
                    cost_center=line.get("cost_center"),
                    percentage=line["percentage"],
                    amount=line.get("amount")
                    if line.get("amount") is not None
                    else (invoice.amount * line["percentage"] / Decimal("100")).quantize(
                        Decimal("0.01")
                    ),
                )
                for line in lines
            )
        return Response(
            InvoiceAllocationSerializer(rows, many=True).data, status=status.HTTP_201_CREATED
        )


class InvoiceAllocationViewSet(
    DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet
):
    serializer_class = InvoiceAllocationSerializer
    permission_classes = [AdminWriteManagementRead]
    queryset = InvoiceAllocation.objects.select_related("invoice", "project", "cost_center")
    vehicle_lookup = "invoice__vehicle"
    filterset_fields = ["invoice", "target_type"]


# --- Documentación e incidencias (Épica 4 / 6) ---------------------------


class DocumentPermission(BasePermission):
    """Lee/crea gestión o conductor; edita la gestión; borra solo el admin.

    El conductor sube documentos de su vehículo (HU-4.1) y los suyos personales
    (permiso de conducir); la gestión los administra (HU-4.4). El scoping por
    vehículo/usuario lo aplica el queryset.

    El borrado directo es de la administración: la supervisión —como el
    conductor— PIDE el borrado (`document-deletion-requests`) y lo decide el
    admin. Con el `DELETE` abierto a toda la gestión, esa bandeja se saltaba
    con una sola llamada.
    """

    message = "No tienes permiso para esta operación sobre documentos."

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not (user and user.is_authenticated):
            return False
        if request.method in SAFE_METHODS or request.method == "POST":
            return user.is_management or user.is_driver
        if request.method == "DELETE":
            return user.is_admin
        return user.is_management  # PUT / PATCH


class IncidentViewSet(
    IdempotentCreateMixin, DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet
):
    """Incidencias / mantenimiento. Gestión escribe todo (admin toda la flota;
    supervisor su grupo); el conductor LEE las de sus vehículos y CREA las suyas
    (C3: comunicar una avería desde la app de campo), pero no las cierra.

    El alta acepta `client_ref` (R3-34/R3-27): el parte encolado sin cobertura
    se reenvía sin riesgo de crear dos incidencias idénticas.
    """

    serializer_class = IncidentSerializer
    permission_classes = [IsManagementOrDriverCreate]
    # Front público (internet): el alta del conductor va acotada, como la de
    # documentos — es la misma superficie expuesta a la red abierta.
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = (
        Incident.objects.select_related("vehicle", "accident_report", "workshop", "resolved_by")
        .prefetch_related("accident_report__third_parties", "accident_report__injured")
        # Hay una petición de modificar el parte sin decidir: el campo pinta
        # la fila de otro color (`IncidentSerializer.change_pending`).
        .annotate(
            change_pending=models.Exists(
                IncidentChangeRequest.objects.filter(
                    incident=models.OuterRef("pk"), status=IncidentChangeStatus.PENDING
                )
            )
        )
    )
    filterset_fields = ["vehicle", "type", "status", "priority"]
    ordering_fields = ["date", "created_at"]

    def perform_create(self, serializer):
        super().perform_create(serializer)
        incident = serializer.instance
        # Si quien lo comunica dice que el coche necesita sustituto, la petición
        # abre además su SOLICITUD en la bandeja de vehículos: aquí no se toca
        # el estado del coche ni se vincula nada — incluir el coche o no lo
        # decide la administración desde esa bandeja.
        vehicle_requests.open_substitute_request(incident, actor=self.request.user)
        # Un registro que nace ya CERRADO (p. ej. un mantenimiento realizado que
        # se anota a posteriori) deja igualmente actor y momento del cierre.
        if incident.status == IncidentStatus.CLOSED and incident.resolved_at is None:
            incident.resolved_at = timezone.now()
            incident.resolved_by = self.request.user
            incident.resolution_date = incident.resolution_date or incident.date
            incident.save(
                update_fields=["resolved_at", "resolved_by", "resolution_date", "updated_at"]
            )

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def report(self, request, pk=None):
        """POST /api/v1/incidents/{id}/report/ — añade una actualización a la
        incidencia (sello de fecha y autor en la descripción) y, opcionalmente,
        cambia el estado. Es el parte rápido del supervisor desde la app de
        campo; el sello lo pone el servidor para que la autoría no se falsee.
        """
        self.get_object()  # scoping + 404; el candado va sobre la fila fresca
        text = (request.data.get("text") or "").strip()
        new_status = (request.data.get("status") or "").strip()
        if not text and not new_status:
            raise ValidationError({"text": "La actualización no puede estar vacía."})
        if new_status and new_status not in IncidentStatus.values:
            raise ValidationError({"status": "Estado no válido."})
        # Cerrar es la fase 3 con sus datos (fecha, coste, taller, actor…): va
        # por `/resolve/`. Por aquí se dejaba cerrada sin rastro de quién ni cómo.
        if new_status == IncidentStatus.CLOSED:
            raise ValidationError(
                {"status": "Para cerrar una incidencia usa la acción de resolver (/resolve/)."}
            )
        # R3-09: dos partes simultáneos concatenan AMBAS notas en vez de
        # pisarse (lectura-modificación-escritura bajo candado), y el
        # `update_fields` no arrastra el resto de la fila.
        with transaction.atomic():
            incident = Incident.objects.select_for_update().get(pk=self.kwargs["pk"])
            if text:
                author = request.user.get_full_name() or request.user.get_username()
                note = f"[{timezone.localdate().isoformat()} · {author}] {text}"
                incident.description = f"{incident.description}\n\n{note}".strip()
            if new_status:
                incident.status = new_status
            incident.save(update_fields=["description", "status", "updated_at"])
        return Response(self.get_serializer(incident).data)

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def manage(self, request, pk=None):
        """POST /api/v1/incidents/{id}/manage/ — fase 2 del ciclo de una
        incidencia (avería, mantenimiento, neumáticos…): la GESTIÓN. Guarda el
        código postal de la ubicación preferente desde la que se buscará el
        taller más cercano y deja la incidencia EN CURSO.
        """
        self.get_object()  # scoping + 404
        postal_code = (request.data.get("workshop_postal_code") or "").strip()
        if not postal_code.isdigit() or len(postal_code) != 5:
            raise ValidationError({"workshop_postal_code": "Indica un código postal de 5 cifras."})
        # Taller del catálogo, opcional: es la fase en la que se decide a dónde va.
        workshop = None
        workshop_id = request.data.get("workshop")
        if workshop_id not in (None, ""):
            workshop = Workshop.objects.filter(pk=workshop_id, is_active=True).first()
            if workshop is None:
                raise ValidationError({"workshop": "Taller no válido."})
        # R3-09: candado + update_fields — no pisa un parte concurrente.
        with transaction.atomic():
            incident = Incident.objects.select_for_update().get(pk=self.kwargs["pk"])
            # Gestionar una CERRADA la reabría en silencio: la fase 2 no aplica.
            if incident.status == IncidentStatus.CLOSED:
                raise ValidationError({"status": "La incidencia está cerrada."})
            incident.workshop_postal_code = postal_code
            incident.status = IncidentStatus.IN_PROGRESS
            fields = ["workshop_postal_code", "status", "updated_at"]
            if workshop is not None:
                incident.workshop = workshop
                fields.append("workshop")
            incident.save(update_fields=fields)
        return Response(self.get_serializer(incident).data)

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def resolve(self, request, pk=None):
        """POST /api/v1/incidents/{id}/resolve/ — fase 3 del ciclo: la SOLUCIÓN.

        Cuerpo tipado (`IncidentResolutionSerializer`): `resolution_date`*,
        `observations`, `cost` (alias legado `overcost`, R3-41), `workshop` del
        catálogo, `km`, `return_to_active`, y el bloque propio del tipo
        (`tires` / `accident`; `maintenance_plan` en mantenimiento). El servicio
        deja actor y momento, devuelve el vehículo a Activo si procede (con su
        evento) y, en mantenimiento, reancla el plan y cierra SUS alertas.
        Responde la incidencia + `vehicle_reactivated` y `alerts_resolved`.
        """
        incident = self.get_object()  # scoping + 404
        serializer = IncidentResolutionSerializer(
            data=request.data, context={"incident": incident, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        result = incidents.resolve_incident(
            incident, actor=request.user, **serializer.to_service_kwargs()
        )
        data = self.get_serializer(result["incident"]).data
        data["vehicle_reactivated"] = result["vehicle_reactivated"]
        data["alerts_resolved"] = result["alerts_resolved"]
        # R5-02: si otra petición abierta impidió la vuelta a Activo, se dice cuál.
        data["blocked_by"] = substitution.blocked_payload(result.get("blocked_by"))
        return Response(data)

    @action(
        detail=True,
        methods=["post"],
        permission_classes=[IsAdmin],
        url_path="purge-third-parties",
    )
    def purge_third_parties(self, request, pk=None):
        """POST /api/v1/incidents/{id}/purge-third-parties/ — RGPD.

        Borra los datos de los terceros y de los lesionados de un ACCIDENTE
        que lleva creado `THIRD_PARTY_RETENTION_MONTHS` meses o más
        (`third_parties_purge_due` en la fila). Solo admin; antes de tiempo,
        ya borrado o en otro tipo de incidencia, 400. Devuelve la incidencia.
        """
        incident = self.get_object()  # scoping + 404
        try:
            accidents.purge_third_parties(incident, actor=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        incident.refresh_from_db()
        return Response(self.get_serializer(incident).data)


def _document_filename(document, mime: str) -> str:
    """Nombre con el que se guarda un documento al descargarlo.

    El tipo, la matrícula (si es del coche) y el id, que es lo que distingue
    dos pólizas del mismo vehículo. En **ASCII** a propósito (`slugify`): un
    nombre con acentos en la cabecera obliga al RFC 5987 y no todos los
    navegadores lo leen igual; aquí no aporta nada.
    """
    partes = [slugify(document.get_type_display()) or "documento"]
    if document.vehicle_id:
        partes.append(slugify(document.vehicle.plate))
    partes.append(str(document.pk))
    return "-".join(parte for parte in partes if parte) + extension_of(mime)


class DocumentViewSet(
    IdempotentCreateMixin, DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet
):
    """Documentos del vehículo o PERSONALES de un usuario (permiso de conducir).

    El conductor sube los de su vehículo (HU-4.1) y los suyos propios; el
    titular es un vehículo O un usuario, nunca ambos (lo valida el serializer).
    La subida acepta `client_ref` (R3-34): el reenvío offline no duplica el
    documento (ni su archivado en Drive).
    """

    serializer_class = DocumentSerializer
    # HSE lee los del vehículo (y su binario por `preview`/`download`); los
    # personales los deja fuera `readable_documents`, y `verify`/`purge` van
    # con su propio permiso.
    permission_classes = [DocumentPermission]
    # Front público (internet): acota la subida de documentos del conductor.
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = Document.objects.select_related(
        "vehicle", "user", "incident", "event", "alert", "uploaded_by", "responsible"
    ).annotate(
        # Si hay pedido su borrado y nadie lo ha decidido todavía. Va anotado y
        # no resuelto por fila: la lista de la ficha son decenas de documentos.
        deletion_pending=models.Exists(
            DocumentDeletionRequest.objects.filter(
                document=models.OuterRef("pk"),
                status=DocumentDeletionStatus.PENDING,
                kind__in=ONE_PER_DOCUMENT_KINDS,
            )
        )
    )
    filterset_fields = ["vehicle", "user", "type", "status", "incident", "event", "alert"]
    ordering_fields = ["created_at", "expiry_date"]

    def get_serializer_context(self):
        """`?access_for=<id>` (solo admin): el listado «visto como» esa persona.

        La bandeja de solicitudes enseña la documentación del titular para
        decidir a quién se le da acceso a qué, y para eso necesita saber qué
        LISTA esa persona y qué puede hacer con cada documento (`can_view`,
        `can_download`, `view_request`…), que el serializer calcula para quien
        pregunta. Con este parámetro los calcula para el sujeto, y añade
        `subject_lists`: si ese documento le sale siquiera en su lista.
        """
        context = super().get_serializer_context()
        raw = self.request.query_params.get("access_for") if self.request else None
        if raw and getattr(self.request.user, "is_admin", False):
            try:
                sujeto = get_user_model().objects.filter(pk=int(raw), is_active=True).first()
            except (TypeError, ValueError):
                sujeto = None
            if sujeto is not None:
                context["access_subject"] = sujeto
        return context

    def scope_queryset(self, qs, user):
        # El ámbito (de qué documentos se puede hablar) y la confidencialidad
        # (cuáles de esos se leen) van juntos y viven los dos en `scoping`:
        # `readable_documents` es la MISMA regla que aplican la descarga del
        # binario y el informe de documentos.
        return readable_documents(user, qs, write=self.acting())

    def _assert_user_in_scope(self, serializer) -> None:
        # SEC1 para el titular PERSONA: un conductor solo se sube documentos a
        # sí mismo; un supervisor, a sí mismo o a sus conductores en curso. El
        # RESPONSABLE va por lo mismo: sin esto, un supervisor podría poner de
        # responsable a cualquiera de la organización.
        request_user = self.request.user
        if request_user.is_admin:
            return
        data = serializer.validated_data
        for campo in ("user", "responsible"):
            target = data.get(campo)
            if target is None:
                continue
            if not users_for(request_user).filter(pk=target.pk).exists():
                raise PermissionDenied("El usuario está fuera de tu ámbito.")

    def _fill_responsible(self, serializer) -> None:
        """Responsable por defecto, antes de guardar.

        `"responsible" in data` y no `is not None`: la gestión puede mandarlo a
        `null` a propósito, y eso no es lo mismo que no mandarlo. Para quien no
        es gestión el campo es de solo lectura, así que nunca está y el defecto
        se aplica siempre.
        """
        data = serializer.validated_data
        if "responsible" in data:
            return
        responsible = default_responsible(user=data.get("user"), vehicle=data.get("vehicle"))
        if responsible is not None:
            data["responsible"] = responsible

    def perform_update(self, serializer):
        self._assert_user_in_scope(serializer)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        super().perform_destroy(instance)
        # La gestión también elimina desde la ficha del coche, sin pasar por la
        # bandeja: si alguien había pedido su borrado, ya está hecho y la
        # petición no debe seguir esperando decisión.
        document_requests.close_pending_as_deleted(instance, actor=self.request.user)

    def extra_create_kwargs(self) -> dict:
        return {"uploaded_by": self.request.user}

    def perform_create(self, serializer):
        self._assert_user_in_scope(serializer)
        self._fill_responsible(serializer)
        # PR3: el archivado hace I/O de red (hasta >90 s con reintentos) — se
        # dispara en on_commit, FUERA de la transacción. Hasta entonces el
        # documento nace `pendiente_archivar` (estado veraz en la respuesta);
        # si el archivado falla, lo reintenta el job.
        with transaction.atomic():
            super().perform_create(serializer)
            document = serializer.instance
            if not document.drive_url and document.status != DocumentStatus.PENDING_ARCHIVE:
                document.status = DocumentStatus.PENDING_ARCHIVE
                document.save(update_fields=["status", "updated_at"])
            transaction.on_commit(lambda: archive_document(document))

    def _serve_file(self, document, *, as_attachment: bool):
        """El binario de un documento, servido sin dejar copia en ningún sitio.

        Lo trae la **cuenta de servicio** (`fetch_document`: el staging local
        si aún está ahí y, si no, Drive) y se responde con la MISMA regla de
        siempre — `get_object` ya pasó por `readable_documents`, así que se
        sirve lo que se puede leer y nada más.

        No se guarda copia de nada: los bytes van a memoria y de ahí a la
        respuesta (`no-store`). Se sirve **inline** solo lo que es imagen o PDF
        (`INLINE_MIME_TYPES`) y no se ha pedido como descarga; cualquier otra
        cosa va como `attachment`, porque un HTML pintado en el origen de la
        API sería un XSS.
        """
        archivo = fetch_document(document)
        if archivo is None:
            raise Http404("Ese documento no tiene archivo que enseñar.")
        content, mime = archivo
        conocido = mime in INLINE_MIME_TYPES
        inline = conocido and not as_attachment
        tipo = mime if conocido else "application/octet-stream"
        response = HttpResponse(content, content_type=tipo)
        disposition = "inline" if inline else "attachment"
        nombre = _document_filename(document, mime)
        response["Content-Disposition"] = f'{disposition}; filename="{nombre}"'
        # Sin rastro en cachés intermedias ni en el disco del navegador.
        response["Cache-Control"] = "no-store, private"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    @action(detail=True, methods=["get"])
    def preview(self, request, pk=None):
        """GET /documents/{id}/preview/ — el archivo, para VERLO en el front.

        Quien conduce **no tiene cuenta en Drive**: el enlace a la carpeta no
        le abre nada, así que el archivo lo trae el back. Lo que llega al móvil
        vive en un blob que la ventana suelta al cerrarse.

        Y cuando la lectura del tipo (o del documento) va «con solicitud»
        (`DriverActionMode.REQUEST`), al conductor le hace falta tenerla
        concedida (`scoping.view_needs_grant` / `has_access_grant`): si no,
        403 — el documento existe para él, lo que no tiene es el permiso. Y
        con «no permitir» (`DENY`), 403 sin más: no hay nada que pedir.
        """
        document = self.get_object()
        acceso = document.effective_access()
        if view_denied(request.user, acceso):
            raise PermissionDenied("Este documento no se puede ver desde la app de campo.")
        if view_needs_grant(request.user, acceso) and not has_access_grant(
            request.user, document.pk, DocumentRequestKind.VIEW
        ):
            raise PermissionDenied(
                "Para ver este documento hay que pedirlo y que la gestión lo conceda."
            )
        return self._serve_file(document, as_attachment=False)

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        """GET /documents/{id}/download/ — el archivo, para GUARDARLO.

        Lo mismo que `preview` pero como `attachment` y con nombre: la descarga
        tampoco puede ir por Drive (`uc?export=download`), que a un conductor
        sin cuenta en esa carpeta le contesta «no tienes acceso». Aquí baja por
        la misma puerta que ya autoriza la lectura.

        Y puede ir **previa solicitud** (`scoping.download_needs_grant`: al
        conductor cuando el tipo o el documento lo dicen, a la supervisión
        siempre): sin una petición de descarga concedida, 403 — el documento
        existe para quien pide; lo que no tiene es el permiso. La
        administración se lo baja siempre. Y con «no permitir» (`DENY`),
        403 sin más: no hay nada que pedir.
        """
        document = self.get_object()
        acceso = document.effective_access()
        if download_denied(request.user, acceso):
            raise PermissionDenied("Este documento no se puede descargar desde la app de campo.")
        if download_needs_grant(request.user, acceso) and not has_access_grant(
            request.user, document.pk, DocumentRequestKind.DOWNLOAD
        ):
            raise PermissionDenied(
                "Para descargar este documento hay que pedirlo y que la gestión lo conceda."
            )
        return self._serve_file(document, as_attachment=True)

    @action(detail=False, methods=["post"], permission_classes=[IsAdmin])
    def verify(self, request):
        """Comprueba que los archivos de los documentos de un titular siguen
        donde se archivaron (`{vehicle}` o `{user}`).

        La lista de gestión lo llama en cada carga: lo que no se encuentra
        queda marcado (`drive_missing_at`) y la fila ofrece el borrado
        definitivo, porque ya no hay archivo que conservar. Solo los activos:
        lo desactivado se resuelve en erratas.
        """
        vehicle = request.data.get("vehicle")
        user = request.data.get("user")
        if not vehicle and not user:
            raise ValidationError({"vehicle": "Indica el vehículo o el usuario a comprobar."})
        # INP-6: un id que no es un entero era un 500 al filtrar.
        try:
            vehicle = int(vehicle) if vehicle else None
            user = int(user) if user else None
        except (TypeError, ValueError) as exc:
            raise ValidationError({"vehicle": "El identificador debe ser numérico."}) from exc
        rows = Document.objects.filter(is_active=True).select_related(
            "vehicle", "user", "uploaded_by"
        )
        rows = rows.filter(vehicle_id=vehicle) if vehicle else rows.filter(user_id=user)
        return Response(verify_documents(rows))

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def grant(self, request, pk=None):
        """POST /documents/{id}/grant/ — concede a una persona la lectura o la
        descarga de ESTE documento sin petición previa.

        Cuerpo: `{"user": <id>, "kind": "view" | "download", "note": "…"}`.
        Es lo que hace la bandeja de solicitudes al decidir, documento a
        documento, a quién se le da acceso a la documentación del titular (o
        al que acaba de subir para atender una petición). La fila que deja es
        la misma que una petición concedida: `has_access_grant` la lee igual.
        Solo a quien alcance el documento (`readable_documents`): a quien ni lo
        lista —su tipo cerrado al conductor— hay que abrírselo antes con el
        ajuste del documento, y conceder sin eso sería un permiso sin puerta.
        """
        document = self.get_object()
        kind = str(request.data.get("kind", "") or "")
        if kind not in ACCESS_REQUEST_KINDS:
            raise ValidationError(
                {"kind": f"Indica qué se concede: {', '.join(ACCESS_REQUEST_KINDS)}."}
            )
        try:
            user_id = int(request.data.get("user"))
        except (TypeError, ValueError):
            raise ValidationError({"user": "Indica a quién se le concede."}) from None
        persona = get_user_model().objects.filter(pk=user_id, is_active=True).first()
        if persona is None:
            raise ValidationError({"user": "Esa persona no existe o está desactivada."})
        if not readable_documents(persona).filter(pk=document.pk).exists():
            raise ValidationError(
                {
                    "user": (
                        "Esa persona no alcanza este documento: abre antes su acceso "
                        "(lo que lista) con el ajuste del documento."
                    )
                }
            )
        note = str(request.data.get("note", "") or "").strip()[:255]
        fila = document_requests.grant_access(
            document, user=persona, kind=kind, actor=request.user, note=note
        )
        return Response(DocumentDeletionRequestSerializer(fila, context={"request": request}).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def purge(self, request, pk=None):
        """Borrado DEFINITIVO desde la lista, solo de un documento cuyo archivo
        ya no existe (lo dijo `verify`): no hay nada que conservar ni que
        restaurar. Lo demás sigue el camino de siempre: eliminar (erratas) y,
        desde allí, purgar el superusuario, que borra también en Drive.
        """
        document = self.get_object()
        if document.drive_missing_at is None:
            raise ValidationError(
                {
                    "detail": (
                        "Ese archivo existe: elimínalo (irá al espacio de erratas) y, desde "
                        "allí, el superusuario lo borra definitivamente."
                    )
                }
            )
        try:
            result = purge_document(document)
        except ExternalDeleteError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(result)


class DocumentDeletionRequestViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Peticiones de borrado de un documento: el campo pide, la gestión decide.

    La papelera de la app de conductores **no borra**: abre una petición aquí y
    el documento se queda como estaba, marcado «Pendiente de borrado»
    (`Document.deletion_pending`). La administración la resuelve en su bandeja
    de solicitudes con `resolve`, y solo entonces el documento desaparece de la
    vista del conductor — por baja (erratas) o por candado.

    No hay `PUT`/`PATCH`/`DELETE`: una petición no se corrige, se resuelve. Y
    lo que se resuelve queda: es el rastro de quién pidió y quién decidió.
    """

    serializer_class = DocumentDeletionRequestSerializer
    permission_classes = [DocumentPermission]
    # Misma superficie pública que la subida: el alta llega de internet.
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = DocumentDeletionRequest.objects.select_related(
        "document", "document__vehicle", "document__user", "requested_by", "resolved_by"
    )
    filterset_fields = ["status", "document"]
    ordering_fields = ["created_at", "resolved_at"]

    def get_queryset(self):
        """Cada uno ve lo suyo; la gestión, todo lo de su ámbito.

        Las propias van por delante del documento a propósito: al resolverse,
        el documento deja de ser legible (se va a erratas o queda protegido) y
        sin esto quien la abrió perdería de vista su propia petición y no
        sabría en qué quedó.
        """
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        # Al conductor, solo las suyas: leer un documento compartido no es
        # leer lo que OTRO pidió sobre él (quién y con qué motivo). La marca
        # «pendiente» del documento va anotada en su listado, no sale de aquí.
        if not user.is_management:
            return qs.filter(requested_by=user)
        # Es una bandeja de decisión: lo que HSE solo lee no abre peticiones.
        legibles = readable_documents(user, write=True).values("id")
        return qs.filter(
            models.Q(requested_by=user) | models.Q(document_id__in=legibles)
        ).distinct()

    def create(self, request, *args, **kwargs):
        """Pide algo sobre un documento (o devuelve la petición ya abierta).

        Las clases: **borrarlo** (la de siempre), **corregirlo** (`kind`
        = `"change"` con `changes`), el **acceso** (ver, bajar), las
        **excepcionales** (la descarga o el borrado cuando el mando está
        cerrado) y **otra petición** (libre). El documento tiene que estar
        **en el ámbito de quien pide**: se comprueba con `readable_documents`, la misma
        regla que sirve el listado y el binario — pedir algo sobre lo que no se
        puede ni leer no es una petición, es una sonda.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        document = datos["document"]
        alcanzable = readable_documents(
            request.user, Document.objects.filter(pk=document.pk), write=True
        )
        if not alcanzable.exists():
            raise PermissionDenied("Ese documento está fuera de tu ámbito.")
        if not document.is_active:
            raise ValidationError({"document": "Ese documento ya está dado de baja."})
        kind = datos.get("kind") or DocumentRequestKind.DELETE
        cambios = datos.get("changes") or {}
        # Lo que vale para ese documento (su ajuste o su tipo), una sola vez.
        acceso = document.effective_access()
        # El borrado puede estar cerrado al conductor en su tipo o en ese
        # documento (`driver_delete=deny`): ni se abre la petición.
        if kind == DocumentRequestKind.DELETE and delete_denied(request.user, acceso):
            raise ValidationError({"kind": "No se puede pedir el borrado: no está permitido."})
        # Una de ACCESO solo tiene sentido si hace falta: a quien ya puede ver
        # o bajarse el documento no se le abre una fila que decidir, y a quien
        # NO se le permite («no permitir») tampoco: no hay nada que conceder.
        if kind in ACCESS_REQUEST_KINDS:
            cerrado = (
                view_denied(request.user, acceso)
                if kind == DocumentRequestKind.VIEW
                else download_denied(request.user, acceso)
            )
            if cerrado:
                raise ValidationError({"kind": "No se puede pedir: no está permitido."})
            hace_falta = (
                view_needs_grant(request.user, acceso)
                if kind == DocumentRequestKind.VIEW
                else download_needs_grant(request.user, acceso)
            )
            if not hace_falta:
                raise ValidationError({"kind": "No hace falta pedirlo: ya puedes hacerlo."})
        # Las EXCEPCIONALES piden justo lo que está cerrado: solo se abren si
        # lo está. Lo que va «con solicitud» sigue su camino de siempre, y lo
        # directo no se pide.
        if kind == DocumentRequestKind.ALLOW_DOWNLOAD and not download_denied(request.user, acceso):
            raise ValidationError(
                {"kind": "La descarga no está cerrada: pídela por el camino de siempre."}
            )
        if kind == DocumentRequestKind.ALLOW_DELETE and not delete_denied(request.user, acceso):
            raise ValidationError(
                {"kind": "El borrado no está cerrado: pídelo por el camino de siempre."}
            )
        # En estas y en la libre, la nota es todo lo que lee quien decide.
        if (kind in EXCEPTION_REQUEST_KINDS or kind == DocumentRequestKind.OTHER) and not str(
            datos.get("reason", "") or ""
        ).strip():
            raise ValidationError({"reason": "Di qué pides: es lo único que lee quien decide."})
        if kind == DocumentRequestKind.CHANGE and not document_requests.clean_document_changes(
            cambios, document=document
        ):
            # Sin nada que cambiar no hay corrección que decidir: se dice aquí
            # en vez de llenar la bandeja de filas vacías.
            raise ValidationError({"changes": "No hay nada que corregir en ese documento."})
        peticion = document_requests.open_request(
            document,
            actor=request.user,
            reason=datos.get("reason", ""),
            kind=kind,
            changes=cambios,
        )
        salida = self.get_serializer(peticion)
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    @transaction.atomic
    def resolve(self, request, pk=None):
        """POST /document-deletion-requests/{id}/resolve/ — la decide la gestión.

        Cuerpo: `{"decision": …, "note": "…"}`. En una de **borrado**, `delete`
        la manda a erratas, `hide` la deja en la flota pero protegida y a
        nombre de quien decide, y `reject` no toca el documento; en una de
        **corrección**, `apply` escribe los cambios y `reject` no; en una de
        **acceso** (y en la descarga excepcional), `grant` o `reject`; en un
        borrado excepcional, las del borrado; y en **otra petición**, `done`
        o `reject`. Todas la sacan de pendiente, que es lo que quita la marca
        en el campo.
        """
        peticion = _lock_row(self.get_object())
        if peticion.status != DocumentDeletionStatus.PENDING:
            raise ValidationError({"status": "Esa petición ya está resuelta."})
        decision = str(request.data.get("decision", "") or "")
        # Cada clase tiene SUS salidas: aplicar un borrado o dar de baja un
        # documento porque su fecha estaba mal son cosas distintas, y una
        # lectura se concede o no.
        posibles = document_requests.decisions_for(peticion.kind)
        if decision not in posibles:
            raise ValidationError({"decision": f"Indica una decisión: {', '.join(posibles)}."})
        note = str(request.data.get("note", "") or "").strip()[:255]
        document_requests.resolve(peticion, decision=decision, actor=request.user, note=note)
        return Response(self.get_serializer(peticion).data)


# --- Alertas (Épicas 3/5/10) ---------------------------------------------


class AlertViewSet(ScopedByVehicleMixin, viewsets.ReadOnlyModelViewSet):
    """Bandeja de alertas. Solo lectura + cierre.

    Las alertas las generan los trabajos programados (`fleet/services/alerts.py`);
    por API no se crean ni editan, solo se **resuelven** (gestión). El conductor
    ve las de sus vehículos (p. ej. la lectura de km pendiente).

    Una alerta solo tiene dos estados: abierta o resuelta. `dismiss` existió y
    se retiró — descartar silenciaba el aviso sin resolver el problema y
    duplicaba el camino de cierre sin que nada aguas abajo distinguiera ambos
    estados (el motor solo mira `OPEN`).
    """

    serializer_class = AlertSerializer
    permission_classes = [IsManagementOrDriverReadOnly]
    # BG11: `level` es texto — ordenar por él ponía warning antes que critical.
    # Se expone `level_rank` (0=critical) anotado para ordenar por gravedad real.
    queryset = Alert.objects.select_related(
        "vehicle", "vehicle__supervisor", "user", "resolved_by"
    ).annotate(
        level_rank=models.Case(
            models.When(level="critical", then=0),
            models.When(level="warning", then=1),
            default=2,
            output_field=models.IntegerField(),
        )
    )
    filterset_fields = ["vehicle", "type", "level", "status"]
    ordering_fields = ["created_at", "due_date", "level_rank"]
    ordering = ["-created_at"]

    def get_queryset(self):
        """X1: el seguro es asunto de administración — fuera de la app de campo.

        `insurance_due` se emite sobre el VEHÍCULO (no sobre un usuario), y el
        scoping del mixin es por vehículo: sin este filtro, el conductor y el
        supervisor veían en su bandeja el vencimiento del seguro de su coche.
        El admin la sigue viendo entera (su front y su flujo con el renting);
        nadie más, tampoco quien sume HSE a otro rol: el ámbito ampliado de
        HSE es solo de los cuatro endpoints de su pantalla, y las alertas no
        están entre ellos.
        """
        qs = super().get_queryset()
        user = self.request.user
        if not user.is_admin:
            qs = qs.exclude(type=AlertType.INSURANCE_DUE)
        # El exceso de km PROYECTADO es de gestión (supervisor y admin): se
        # arregla cambiando quién lleva el coche, y eso no lo decide quien
        # conduce. Al conductor no se le enseña (ni la alerta ni, en los
        # resúmenes, la proyección de la que sale).
        if not user.is_management:
            # Y «ITV sin cita» también: la cita la pone la gestión, y a quien
            # conduce solo se le enseña lo que puede atender.
            qs = qs.exclude(type__in=[AlertType.KM_OVERAGE, AlertType.ITV_UNSCHEDULED])
        return qs

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    def resolve(self, request, pk=None):
        """POST /api/alerts/{id}/resolve/ — marca la alerta como resuelta.

        Admite `note` opcional (qué se hizo): queda en la bandeja de resueltas.
        """
        alert = self.get_object()
        note = str(request.data.get("note", "") or "").strip()[:255]
        alert.close(status=AlertStatus.RESOLVED, by=request.user, note=note)
        return Response(self.get_serializer(alert).data)


# --- Solicitudes de vehículo (Épica 8) -----------------------------------


class VehicleRequestViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """Solicitudes de vehículo. Gestión (front VPN) + self-service (Fase A2).

    Tres orígenes: importadas aprobadas desde Jira (`import_vehicle_requests`),
    alta a mano por la gestión, o **`mine`** — el usuario sin vehículo registra
    su solicitud con la clave del ticket de Jira para seguirla. El estado se
    sincroniza con Jira (`sync_jira_requests`); si no se puede saber, la
    administración **concede a mano** (`grant` = asignar vehículo) o rechaza.
    """

    serializer_class = VehicleRequestSerializer
    permission_classes = [ManagementReadWrite]
    queryset = VehicleRequest.objects.select_related(
        "requester", "vehicle", "incident", "incident__vehicle"
    )

    def _assert_fields_in_scope(self, serializer) -> None:
        """Lo que un supervisor ESCRIBE en una solicitud también va acotado:
        el queryset ya lo estaba (A10), pero `vehicle`, `requester` e
        `incident` admitían cualquier fila del modelo, así que podía apuntar
        una solicitud suya a un coche de otro grupo, a una persona ajena o
        a la incidencia de otro coche (y leerla por `incident_plate`)."""
        user = self.request.user
        if user.is_admin:
            return
        data = serializer.validated_data
        scope = vehicles_for(user, write=True)
        vehicle = data.get("vehicle")
        if vehicle is not None and not scope.filter(pk=vehicle.pk).exists():
            raise PermissionDenied("El vehículo está fuera de tu ámbito.")
        incident = data.get("incident")
        if incident is not None and not scope.filter(pk=incident.vehicle_id).exists():
            raise PermissionDenied("La incidencia es de un vehículo fuera de tu ámbito.")
        requester = data.get("requester")
        if (
            requester is not None
            and requester.pk != user.pk
            and not users_for(user).filter(pk=requester.pk).exists()
        ):
            raise PermissionDenied("El solicitante está fuera de tu ámbito.")

    def perform_create(self, serializer):
        self._assert_fields_in_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._assert_fields_in_scope(serializer)
        serializer.save()

    def get_queryset(self):
        """A10: el supervisor ve las solicitudes de SU ámbito, no las de todos.

        Era el único viewset de `fleet` sin acotar: cualquier supervisor
        listaba, editaba y borraba las solicitudes de toda la empresa.
        Criterio: las suyas propias y las de los conductores de sus
        vehículos (o las que ya apuntan a un vehículo de su grupo).
        """
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        # Bandeja de decisión: el ámbito de actuación, sin lo que HSE solo lee.
        scope = vehicles_for(user, write=True)
        # R3-22: «sus conductores» = el criterio canónico de `users_for`
        # (asignación aceptada VIGENTE). Antes bastaba CUALQUIER asignación
        # histórica —incluso una propuesta rechazada— para exponer las
        # solicitudes de esa persona al supervisor para siempre.
        return qs.filter(
            models.Q(requester=user)
            | models.Q(vehicle__in=scope)
            | models.Q(requester__in=users_for(user))
        ).distinct()

    filterset_fields = ["status", "requester", "vehicle", "requested_type"]
    search_fields = ["jira_key", "notes"]
    ordering_fields = ["created_at", "start_date"]

    @action(
        detail=False,
        methods=["get", "post"],
        permission_classes=[IsAuthenticated],
        # SEC9: el POST de la solicitud self-service llega desde internet.
        throttle_classes=[UserRateThrottle, PublicWriteThrottle],
    )
    def mine(self, request):
        """GET/POST /vehicle-requests/mine/ — la solicitud del propio usuario.

        - `GET`: sus solicitudes (para pintar el estado en el portón de acceso).
        - `POST`: crea su solicitud `pending` (o **actualiza la abierta**, p. ej.
          para añadir la `jira_key` cuando ya ha abierto el ticket). Vale para
          cualquier usuario autenticado, incluso sin rol todavía (recién creado
          por Google): es justo el caso "existe pero no tiene coche".
        """
        open_statuses = [VehicleRequestStatus.PENDING, VehicleRequestStatus.APPROVED]
        if request.method == "GET":
            # Sin las desactivadas: una solicitud que la administración mandó
            # a erratas no sigue «pendiente» en el portón de la PWA.
            requests = VehicleRequest.objects.filter(
                requester=request.user, is_active=True
            ).order_by("-created_at")
            return Response(VehicleRequestMineSerializer(requests, many=True).data)
        # R3-10: el «crea o actualiza la abierta» era get→save sin candado —
        # dos POST simultáneos (doble tap, reintento offline) creaban dos
        # solicitudes `pending`. La fila del propio usuario hace de mutex:
        # el segundo POST espera y ve la solicitud del primero.
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            existing = (
                VehicleRequest.objects.filter(
                    requester=request.user, status__in=open_statuses, is_active=True
                )
                .order_by("-created_at")
                .first()
            )
            serializer = VehicleRequestMineSerializer(
                instance=existing, data=request.data, partial=existing is not None
            )
            serializer.is_valid(raise_exception=True)
            if existing is None:
                serializer.save(requester=request.user, status=VehicleRequestStatus.PENDING)
                code = status.HTTP_201_CREATED
            else:
                serializer.save()  # actualiza la abierta (jira_key, fechas, notas)
                code = status.HTTP_200_OK
        return Response(serializer.data, status=code)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def grant(self, request, pk=None):
        """POST /vehicle-requests/{id}/grant/ — concede el vehículo (Fase A2).

        Cuerpo: `{"vehicle": <id>}`. Atómico: asegura el rol conductor del
        solicitante, cierra la asignación vigente del vehículo, crea la nueva
        **aceptada**, emite el evento y marca la solicitud `assigned`. Es la vía
        manual cuando Jira no puede confirmar la concesión.
        """
        vehicle_request = self.get_object()
        if vehicle_request.status not in (
            VehicleRequestStatus.PENDING,
            VehicleRequestStatus.APPROVED,
        ):
            raise ValidationError({"status": "Solo se conceden solicitudes pendientes/aprobadas."})
        if vehicle_request.requester is None:
            raise ValidationError({"requester": "La solicitud no tiene solicitante."})
        try:
            vehicle = Vehicle.objects.get(pk=request.data.get("vehicle"))
        except (Vehicle.DoesNotExist, TypeError, ValueError) as exc:
            raise ValidationError({"vehicle": "Indica un vehículo válido."}) from exc
        if vehicle.state in OUT_OF_FLEET:
            raise ValidationError(
                {"vehicle": "No se puede conceder un vehículo que ya no está en la flota."}
            )
        requester = vehicle_request.requester
        start = vehicle_request.start_date or timezone.localdate()
        with transaction.atomic():
            # El concedido pasa a ser conductor si aún no lo era (usuario nuevo).
            UserRole.objects.get_or_create(user=requester, role=Role.DRIVER)
            requester.__dict__.pop("role_values", None)  # invalida el caché por instancia
            # R3-02: cierra también una vigente con fin programado.
            current = (
                Assignment.objects.select_for_update()
                .filter(current_assignment_q(), vehicle=vehicle)
                .select_related("driver")
                .first()
            )
            old_driver = current.driver if current else None
            if current:
                current.status = AssignmentStatus.FINISHED
                current.end_date = start
                current.save(update_fields=["status", "end_date", "updated_at"])
            # Un coche por conductor a la vez: si el solicitante ya lleva otro
            # en ese periodo, se resuelve ese primero (el atomic revierte).
            clash = driver_assignment_clash(
                requester.pk,
                is_substitute=vehicle.is_substitute,
                start_date=start,
                end_date=vehicle_request.end_date,
                exclude_vehicle_id=vehicle.pk,
            )
            if clash:
                raise ValidationError({"driver": driver_clash_message(clash)})
            Assignment.objects.create(
                vehicle=vehicle,
                driver=requester,
                start_date=start,
                end_date=vehicle_request.end_date,
                status=AssignmentStatus.ACCEPTED,
            )
            events.emit_driver_change(vehicle, old_driver=old_driver, new_driver=requester)
            alerts.resolve_no_driver_alerts(vehicle, by=request.user)
            vehicle_request.vehicle = vehicle
            vehicle_request.status = VehicleRequestStatus.ASSIGNED
            vehicle_request.save(update_fields=["vehicle", "status", "updated_at"])
        return Response(self.get_serializer(vehicle_request).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    def reject(self, request, pk=None):
        """POST /vehicle-requests/{id}/reject/ — rechaza la solicitud (vía manual)."""
        vehicle_request = self.get_object()
        if vehicle_request.status not in (
            VehicleRequestStatus.PENDING,
            VehicleRequestStatus.APPROVED,
        ):
            raise ValidationError({"status": "Solo se rechazan solicitudes pendientes/aprobadas."})
        vehicle_request.status = VehicleRequestStatus.REJECTED
        vehicle_request.save(update_fields=["status", "updated_at"])
        return Response(self.get_serializer(vehicle_request).data)


# --- Summary de flota (dashboard G1) --------------------------------------


class FleetSummaryView(APIView):
    """GET /api/summary/ — agregados de la flota para el dashboard (Fase A1).

    Totales por estado/uso, asignados/sin asignar, coste mensual (contratos
    vigentes), facturado del mes y del anterior (tendencia), ITV en 30 días y
    vencidas, y alertas abiertas por tipo. Acotado por rol: el supervisor ve
    los agregados de **su grupo**; HSE, los de toda la flota.
    """

    permission_classes = [IsManagement]

    def get(self, request):
        return Response(metrics.fleet_summary(request.user))


class VehicleSummariesView(APIView):
    """GET /api/summary/vehicles/ — summaries de TODO el ámbito en UNA respuesta.

    O2 de OPTIMIZACION_Y_ERRORES.md: la app de campo hacía un
    GET /vehicles/<id>/summary/ por coche (N+1 por HTTP). Mismo scoping por rol
    que el listado de vehículos (conductor: los suyos; supervisor: su grupo;
    admin: toda la flota) y consultas acotadas en el servicio.
    """

    permission_classes = [IsManagementOrDriverReadOnly]

    def get(self, request):
        # PR5/PF4: `?ids=1,2,3` acota la respuesta a esos vehículos (dentro del
        # ámbito del rol) — quien necesita unos pocos no carga toda la flota.
        ids_param = (request.query_params.get("ids") or "").strip()
        ids = None
        if ids_param:
            try:
                ids = [int(x) for x in ids_param.split(",") if x.strip()]
            except ValueError as exc:
                raise ValidationError({"ids": "Lista de ids separados por comas."}) from exc
        return Response(metrics.vehicle_summaries(request.user, ids=ids))


# --- Informes / exportación (Épica 10) -----------------------------------


class ReportsView(APIView):
    """GET /api/reports/?kind=&fmt=&<filtros> — descarga un informe (Excel/CSV).

    `kind` ∈ `reports.REPORT_KINDS` (`vehicles` es el documento completo, una
    hoja por bloque) y `fmt` ∈ {xlsx, csv}. (Se usa `fmt` y no `format`, que DRF
    reserva para la negociación de contenido.) Admite además los filtros del
    informe pedido (`reports.REPORT_FILTERS[kind]`) como query params; el resto
    se ignora. Los envíos programados usan el mismo servicio, pero solo en CSV.
    Acotado por rol: el admin exporta toda la flota; el supervisor solo su grupo.

    `fmt=json` no descarga: devuelve las MISMAS tablas del documento (título,
    cabeceras y filas) para la vista previa de Descargas — lo que se ve es
    exactamente lo que se baja, generado por el mismo código. `fmt=columns`
    (solo `kind=vehicles`) tampoco: devuelve qué columnas aporta cada bloque
    (resumen del súper registro + hoja de detalle) para la ayuda «?» del
    selector de campos.

    HSE descarga **solo el suyo** (`kind=hse`): los demás llevan costes,
    personas o lo que le pasa al coche, que es justo lo que su vista no enseña.
    """

    permission_classes = [IsManagement | HseReadOnly]

    def get(self, request):
        kind = request.query_params.get("kind", "fleet")
        fmt = request.query_params.get("fmt", "xlsx")
        if kind not in reports.REPORT_KINDS:
            valid = ", ".join(reports.REPORT_KINDS)
            return Response(
                {"detail": f"Informe desconocido: {kind}. Válidos: {valid}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Aquí solo llegan gestión y HSE (ver `permission_classes`), así que
        # «no es gestión» es «es HSE puro»: de los informes, el suyo y nada
        # más. El de usuarios, además, es la plantilla de personas.
        if kind != "hse" and not request.user.is_management:
            raise PermissionDenied(
                "El rol HSE solo descarga el informe de HSE: el resto lleva costes, "
                "personas o incidencias."
            )
        # El informe de usuarios es la plantilla entera, con el correo y el
        # teléfono de cada persona: solo la administración. Un supervisor
        # lleva coches, no personas, y
        # aunque el servicio lo acote a su gente no le hace falta para eso.
        if kind == "users" and not request.user.is_admin:
            raise PermissionDenied("El informe de usuarios solo lo descarga la administración.")
        if fmt not in ("json", "columns") and fmt not in reports.FORMATS:
            return Response(
                {"detail": f"Formato no soportado: {fmt}. Válidos: {', '.join(reports.FORMATS)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if fmt == "columns":
            if kind != "vehicles":
                return Response(
                    {"detail": "fmt=columns solo aplica al documento completo de vehículos."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return Response({"sections": reports.vehicle_report_columns(request.user)})
        # Solo las claves que el informe declara: mismas que valida un envío
        # programado, para que la descarga a mano y lo programado coincidan.
        filters = {
            key: request.query_params.get(key, "") for key in reports.REPORT_FILTERS.get(kind, ())
        }
        # `fields` es el selector de secciones del documento completo (columnas
        # del súper registro + hojas de detalle). Solo en la descarga a mano:
        # los envíos programados van SIEMPRE completos (no está en REPORT_FILTERS).
        # Un filtro con un valor imposible es un 400, no un 500 al construir
        # el informe (`?vehicle=abc`, `?status=zzz`).
        vehiculo = str(filters.get("vehicle") or "").strip()
        if vehiculo and not vehiculo.isdigit():
            raise ValidationError({"vehicle": "Vehículo no válido."})
        estado = str(filters.get("status") or "").strip()
        if kind == "alerts" and estado and estado not in AlertStatus.values:
            raise ValidationError({"status": "Estado no válido."})
        if kind == "vehicles":
            filters["fields"] = request.query_params.get("fields", "")
        # HSE: las casillas de su pantalla («incluir parados / devueltos y
        # bajas»). Como `fields`, solo en la descarga a mano.
        if kind == "hse":
            try:
                filters["include"] = reports.hse_include(request.query_params.get("include"))
            except ValueError as exc:
                raise ValidationError({"include": str(exc)}) from exc
        if fmt == "json":
            tables = reports.build_report(kind, request.user, filters)
            return Response(
                {
                    "tables": [
                        {"title": title, "headers": headers, "rows": rows}
                        for title, headers, rows in tables
                    ]
                }
            )
        tables = reports.build_report(kind, request.user, filters)
        filename, content_type, payload = reports.render(
            kind, request.user, fmt, filters, tables=tables
        )
        # Rastro de la exportación: quién, qué, con qué filtros y desde dónde.
        # La vista previa (`json`) no cuenta: se mira en pantalla, no sale.
        ReportExport.record(
            request.user,
            ReportExport.Source.DOWNLOAD,
            kind,
            fmt,
            filters=filters,
            row_count=reports.row_count(tables),
            request=request,
        )
        response = HttpResponse(payload, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


# --- Catálogos (lectura gestión, escritura admin) ------------------------


class CountryViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = Country.objects.all()
    serializer_class = CountrySerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["name"]


class BusinessUnitViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = BusinessUnit.objects.all()
    serializer_class = BusinessUnitSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["code", "name"]


class ProjectViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = Project.objects.select_related("cost_center")
    serializer_class = ProjectSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["project_name", "cost_center__code", "cost_center__name"]


class PepViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = Pep.objects.all()
    serializer_class = PepSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["code", "name"]


class RentingViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = Renting.objects.all()
    serializer_class = RentingSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["name"]


class BrandViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = Brand.objects.all()
    serializer_class = BrandSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["name"]


class VehicleModelViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """N5: `?brand=<id>` alimenta el desplegable dependiente del alta."""

    queryset = VehicleModel.objects.select_related("brand")
    serializer_class = VehicleModelSerializer
    permission_classes = [AdminWriteManagementRead]
    filterset_fields = ["brand"]
    search_fields = ["name", "brand__name"]


class CompanyViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = Company.objects.all()
    serializer_class = CompanySerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["code", "name", "description"]


class FuelTypeViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """GAP-1: catálogo de combustibles (lista HSE de factores de emisión)."""

    queryset = FuelType.objects.all()
    serializer_class = FuelTypeSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["name"]


class SiteViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """GAP-4: catálogo de sedes/oficinas."""

    queryset = Site.objects.all()
    serializer_class = SiteSerializer
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["name"]


class WorkshopViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """Catálogo de talleres y estaciones de ITV (dónde se cita el vehículo).

    Lo lee también el CONDUCTOR: al lanzar una avería desde la app de campo
    elige el taller en la fase de gestión, y el desplegable sale de aquí.
    """

    queryset = Workshop.objects.all()
    serializer_class = WorkshopSerializer
    permission_classes = [AdminWriteManagementOrDriverRead]
    filterset_fields = ["kind"]
    search_fields = ["name", "address", "postal_code"]


class FuelConsumptionViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    """GAP-2: anotaciones del consumo medio del ordenador de a bordo.

    Cada fila es lo que marcaba el ordenador en una FECHA (l/100km o kWh/100km, el
    del último trayecto o ciclo de repostaje). Lo anota el conductor desde la
    PWA (`add/`) igual que registra los km, y también la gestión desde la
    ficha; siempre con el ámbito del rol acotando.

    Como en las lecturas de km (SEC4), para el conductor el registro es
    **append-only**: editar o borrar una anotación es cosa de gestión.
    """

    serializer_class = FuelConsumptionSerializer
    permission_classes = [ManagementOrDriverReadWrite | HseReadOnly]
    hse_reads = True
    # Front público (internet): acota las escrituras del conductor, igual que
    # en las lecturas de km.
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = FuelConsumption.objects.select_related("vehicle").prefetch_related(
        _pending_change_prefetch()
    )
    filterset_fields = {"vehicle": ["exact"], "reading_date": ["exact", "gte", "lte"]}
    ordering_fields = ["reading_date", "avg_consumption", "id"]
    ordering = ["-reading_date", "-pk"]

    def _require_management(self):
        if not self.request.user.is_management:
            raise PermissionDenied("Solo la gestión puede modificar o borrar el consumo.")

    def perform_create(self, serializer):
        # R3-38: el alta por el CRUD genérico (con la fecha libre) es de
        # GESTIÓN. El conductor anota por `add/`, que acota la fecha a lo
        # reciente y lleva la clave de idempotencia de la cola offline.
        self._require_management()
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._require_management()
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._require_management()
        super().perform_destroy(instance)

    @action(detail=False, methods=["post"])
    def add(self, request):
        """POST /api/v1/fuel-consumptions/add/ — la anotación de campo.

        `{vehicle, avg_consumption, reading_date?, client_ref?}` crea una
        anotación del consumo medio que marcaba el ordenador de a bordo (por
        defecto, de hoy). Cada anotación es una fila: dos del mismo día son dos
        lecturas distintas y las dos valen (la última manda en el KPI).

        `client_ref` (R3-34): el reenvío de la cola offline con la misma
        referencia devuelve la respuesta original y no crea otra fila.
        """
        return run_idempotent(request, lambda: self._add_reading(request))

    def _add_reading(self, request):
        try:
            vehicle_id = int(request.data.get("vehicle") or 0)
        except (TypeError, ValueError) as exc:
            raise ValidationError({"vehicle": "Vehículo no válido."}) from exc
        # Se resuelve YA acotado (SEC1): en el camino bueno es UNA consulta, y
        # solo cuando falla se distingue "no existe" (400) de "no es tuyo" (403).
        vehicle = vehicles_for(request.user, write=True).filter(pk=vehicle_id).first()
        if vehicle is None:
            if Vehicle.objects.filter(pk=vehicle_id).exists():
                raise PermissionDenied("El vehículo está fuera de tu ámbito.")
            raise ValidationError({"vehicle": "Vehículo no válido."})
        # Sobre un coche que ya salió de la flota no se anota desde el campo.
        if vehicle.state in OUT_OF_FLEET and not request.user.is_admin:
            raise ValidationError({"vehicle": "Ese vehículo ya no está en la flota."})
        today = timezone.localdate()
        raw_date = str(request.data.get("reading_date") or "")
        reading_date = parse_date(raw_date) if raw_date else today
        if reading_date is None:
            raise ValidationError({"reading_date": "Fecha no válida."})
        if reading_date > today:
            raise ValidationError({"reading_date": "La fecha no puede ser futura."})
        # R4-08: la fecha existe para el reenvío offline que llega días después
        # (R3-37) y para anotar lo que se miró ayer. El conductor no reescribe
        # meses viejos de la serie; eso es de gestión, por el CRUD (R3-38).
        if not request.user.is_management:
            previous_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
            if reading_date < previous_month:
                raise ValidationError(
                    {"reading_date": "Solo se puede anotar el mes en curso o el anterior."}
                )
        raw = request.data.get("avg_consumption")
        if raw in (None, ""):
            raise ValidationError({"avg_consumption": "Este campo es obligatorio."})
        try:
            avg_consumption = Decimal(str(raw))
        except ArithmeticError as exc:
            raise ValidationError({"avg_consumption": "Valor no válido."}) from exc
        # `NaN` e `Infinity` se construyen sin error y revientan después.
        if not avg_consumption.is_finite():
            raise ValidationError({"avg_consumption": "Valor no válido."})
        if avg_consumption < 0:
            raise ValidationError({"avg_consumption": "No puede ser negativo."})
        row = FuelConsumption.objects.create(
            vehicle=vehicle, reading_date=reading_date, avg_consumption=avg_consumption
        )
        serializer = self.get_serializer(row)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class MaintenanceProgramViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """Catálogo COMÚN de programas de mantenimiento («cada X km / X meses»).

    No cuelga de ningún vehículo: se define una vez para toda la flota y el
    modal «Programar ITV y mantenimiento» elige de aquí. Lo mantiene la
    gestión igual que el resto de catálogos.
    """

    queryset = MaintenanceProgram.objects.all()
    serializer_class = MaintenanceProgramSerializer
    # HSE lo lee: es lo que da sentido al plan de cada coche («cada X km»).
    permission_classes = [AdminWriteManagementRead]
    search_fields = ["name", "notes"]


class MaintenancePlanViewSet(DeactivateOnDestroyMixin, ScopedByVehicleMixin, viewsets.ModelViewSet):
    """GAP-8: el mantenimiento programado de cada vehículo (uno a la vez)."""

    serializer_class = MaintenancePlanSerializer
    # El CONDUCTOR lee el plan de su coche: la app de campo lo necesita para
    # «Mantenimiento» (nav de Mi vehiculo, «Te queda poco» y la alerta
    # `maintenance_due`), que abre el plan y lo marca hecho. Con solo gestion
    # ese boton acababa en un 403 para quien conduce. Y lo PROGRAMA la
    # gestion: tambien el supervisor, que responde de esos coches y lo hace
    # desde la PWA; el ambito lo acota el mixin (su grupo), asi que un plan
    # sobre un coche ajeno sigue siendo un 403 del scope.
    permission_classes = [ManagementWriteDriverRead]
    queryset = MaintenancePlan.objects.select_related("vehicle", "program")
    filterset_fields = ["vehicle"]
    search_fields = ["name", "vehicle__plate"]

    def perform_destroy(self, instance):
        """Retirar el mantenimiento programado (N7: se desactiva) cierra con
        actor los avisos abiertos de ESE plan: hablan de un ciclo que ya no
        existe y nada más los cerraría, porque el chequeo solo mira planes
        activos. Queda en el histórico de la ficha por la auditoría del plan."""
        with transaction.atomic():
            super().perform_destroy(instance)
            prefijo = f"maintenance:{instance.pk}:"
            for alert in Alert.objects.filter(
                vehicle_id=instance.vehicle_id,
                type=AlertType.MAINTENANCE_DUE,
                status=AlertStatus.OPEN,
            ):
                if alert.dedup_key.startswith(prefijo):
                    alert.close(
                        status=AlertStatus.RESOLVED,
                        by=self.request.user,
                        note="Mantenimiento programado retirado.",
                    )

    #: Lo que solo decide la gestion al marcar un mantenimiento: cerrar una
    #: incidencia, devolver el coche a Activo y elegir el taller del catalogo.
    DONE_MANAGEMENT_ONLY = ("incident", "return_to_active", "workshop")

    @action(detail=True, methods=["post"], permission_classes=[IsManagement | IsDriver])
    def done(self, request, pk=None):
        """POST /api/v1/maintenance-plans/{id}/done/ — marca el plan como
        realizado (gestion, supervisor solo su grupo, y el CONDUCTOR el de su
        coche — editar el plan sigue siendo de admin).

        El conductor manda fecha, km, coste y nota, que es lo que sabe desde
        el taller; `incident`, `return_to_active` y `workshop` son decisiones
        de gestion y a el le contestan 403 (`DONE_MANAGEMENT_ONLY`), igual que
        cerrar una incidencia o cambiar el estado del coche.

        Cuerpo: `{date?, km?, cost?, note?, workshop?, return_to_active?,
        incident?}`. `services/maintenance.mark_plan_done` reancla el ciclo
        (fecha dada o hoy; si cicla por km, la lectura dada o la última), deja
        SIEMPRE una incidencia de mantenimiento cerrada como registro (o cierra
        la abierta que se indique en `incident`), cierra las alertas DE ESE PLAN
        (y los recordatorios manuales), emite el evento y, si se pide, devuelve
        el coche a Activo. Responde el plan + `alerts_resolved`, `incident`,
        `vehicle_reactivated`, `event`.
        """
        plan = self.get_object()
        if not request.user.is_management:
            vetados = [
                k for k in self.DONE_MANAGEMENT_ONLY if request.data.get(k) not in (None, "")
            ]
            if vetados:
                raise PermissionDenied(
                    "Solo la gestion decide " + ", ".join(vetados) + " al marcar un mantenimiento."
                )
        note = str(request.data.get("note", "") or "").strip()[:255]
        cost = None
        raw_cost = request.data.get("cost")
        if raw_cost not in (None, ""):
            try:
                cost = Decimal(str(raw_cost))
            except ArithmeticError as exc:
                raise ValidationError({"cost": "Coste no válido."}) from exc
            # `Decimal("NaN")` e `Infinity` se construyen sin error y revientan
            # al compararlos o al guardarlos.
            if not cost.is_finite():
                raise ValidationError({"cost": "Coste no válido."})
            if cost < 0:
                raise ValidationError({"cost": "El coste no puede ser negativo."})
        done_date = parse_date(str(request.data.get("date") or "")) or None
        km = None
        raw_km = request.data.get("km")
        if raw_km not in (None, ""):
            try:
                km = int(raw_km)
            except (TypeError, ValueError) as exc:
                raise ValidationError({"km": "Kilometraje no válido."}) from exc
            if km < 0:
                raise ValidationError({"km": "Kilometraje no válido."})
            # El km dado REANCLA el ciclo (`last_done_km`): desde el campo no
            # puede ser cualquiera. Con 9.999.999 el ciclo por km quedaba
            # apagado para siempre. Se acota a la última lectura del coche más
            # un margen holgado (lo que se rueda entre una lectura y el taller).
            if not request.user.is_management:
                ultima = (
                    KmReading.objects.filter(
                        vehicle=plan.vehicle, km_reading__isnull=False, is_active=True
                    )
                    .order_by("-reading_date", "-id")
                    .values_list("km_reading", flat=True)
                    .first()
                )
                base = max(ultima or 0, plan.last_done_km or 0)
                if km > base + DONE_KM_FIELD_MARGIN:
                    raise ValidationError(
                        {
                            "km": (
                                "El kilometraje no cuadra con la última lectura del "
                                f"vehículo ({base} km): revísalo o pide a gestión que lo anote."
                            )
                        }
                    )
        workshop = None
        workshop_id = request.data.get("workshop")
        if workshop_id not in (None, ""):
            workshop = Workshop.objects.filter(pk=workshop_id, is_active=True).first()
            if workshop is None:
                raise ValidationError({"workshop": "Taller no válido."})
        source_incident = None
        incident_id = request.data.get("incident")
        if incident_id not in (None, ""):
            source_incident = Incident.objects.filter(
                pk=incident_id, vehicle=plan.vehicle, type=IncidentType.MAINTENANCE, is_active=True
            ).first()
            if source_incident is None:
                raise ValidationError(
                    {"incident": "La incidencia no es de mantenimiento de este vehículo."}
                )
        flag = str(request.data.get("return_to_active", "")).lower() in ("1", "true")

        result = maintenance.mark_plan_done(
            plan,
            actor=request.user,
            done_date=done_date,
            km=km,
            cost=cost,
            note=note,
            workshop=workshop,
            return_to_active=flag,
            source_incident=source_incident,
        )
        data = self.get_serializer(result["plan"]).data
        data["alerts_resolved"] = result["alerts_resolved"]
        data["incident"] = result["incident"].pk
        data["vehicle_reactivated"] = result["vehicle_reactivated"]
        data["event"] = result["event"].pk
        data["blocked_by"] = substitution.blocked_payload(result.get("blocked_by"))
        return Response(data)


class CatalogsBundleView(APIView):
    """GET /api/v1/catalogs/ — los catálogos del alta de vehículo en UNA respuesta.

    El formulario de vehículo necesita todos los maestros a la vez y hacía
    **siete** peticiones, cada una con su ronda de red, su autenticación y su
    paginación; el reparto de facturas hacía dos. Aquí van juntos.

    Devuelve los MISMOS objetos que los endpoints individuales (mismos
    serializers), no una versión reducida: los selects usan campos como
    `cost_center` del proyecto para autorrellenar, así que recortarlos sería un
    cambio de comportamiento y no una optimización.

    No incluye los modelos de vehículo a propósito: se consumen por marca
    (`/vehicle-models/?brand=<id>`) y meterlos aquí enteros sería mandar todo el
    catálogo para usar una parte. Tampoco pagina: son catálogos y el cliente los
    quiere completos, que es lo que ya hacía encadenando páginas.
    """

    permission_classes = [AdminWriteManagementRead]

    def get(self, request):
        # Las claves son las del recurso en la API, para que el front las use tal cual.
        return Response(
            {
                "countries": CountrySerializer(
                    Country.objects.filter(is_active=True), many=True
                ).data,
                "business-units": BusinessUnitSerializer(
                    BusinessUnit.objects.filter(is_active=True), many=True
                ).data,
                "projects": ProjectSerializer(
                    Project.objects.filter(is_active=True).select_related("cost_center"),
                    many=True,
                ).data,
                "peps": PepSerializer(Pep.objects.filter(is_active=True), many=True).data,
                "rentings": RentingSerializer(
                    Renting.objects.filter(is_active=True), many=True
                ).data,
                "brands": BrandSerializer(Brand.objects.filter(is_active=True), many=True).data,
                "companies": CompanySerializer(
                    Company.objects.filter(is_active=True), many=True
                ).data,
                # GAP-1/GAP-4: combustibles y sedes, también en el alta.
                "fuel-types": FuelTypeSerializer(
                    FuelType.objects.filter(is_active=True), many=True
                ).data,
                "sites": SiteSerializer(Site.objects.filter(is_active=True), many=True).data,
            }
        )


class NotificationScheduleViewSet(viewsets.ModelViewSet):
    """Envíos programados del usuario (Ajustes → Notificaciones).

    Cada uno ve y gestiona SOLO los suyos: el contenido se genera con el ámbito
    del dueño, así que un envío ajeno sería una vía para leer datos de otro rol.
    Por eso no hay parámetro de usuario ni listado global, ni siquiera para el
    admin, que para eso ya tiene el admin de Django.

    `DELETE` borra de verdad: es configuración personal y no histórico de
    negocio (ver el modelo). Para dejar de recibir sin perderla está `enabled`.
    """

    serializer_class = NotificationScheduleSerializer
    permission_classes = [IsManagement]
    filterset_fields = ["enabled", "content", "frequency"]

    def get_queryset(self):
        return NotificationSchedule.objects.filter(user=self.request.user).select_related("user")

    def perform_create(self, serializer):
        # `last_run_at` arranca en «ahora» para que crear un envío cuya hora ya
        # pasó hoy no lo dispare de inmediato: el primero sale en su próximo
        # turno, que es lo que espera quien lo acaba de configurar.
        serializer.save(user=self.request.user, last_run_at=timezone.now())

    @action(detail=True, methods=["post"])
    def run(self, request, pk=None):
        """POST /{id}/run/ — lo manda ahora mismo, para probarlo.

        No toca el calendario más que en `last_run_at`, así que la prueba puede
        adelantar el envío programado de ese periodo; es lo razonable: acabas de
        recibirlo.
        """
        schedule = self.get_object()
        resultado = notifications.run_schedule(schedule)
        if resultado["queued"] and mailer.email_enabled():
            # R3-15: entrega SOLO lo recién encolado — sin el filtro, la prueba
            # de UN envío se ponía a repartir hasta 200 correos pendientes de
            # otros dentro del request (con el timeout de gunicorn en contra).
            mailer.send_outbox(entry_ids=resultado["outbox_ids"])
        schedule.refresh_from_db()
        return Response(
            {
                "queued": resultado["queued"],
                "drive_url": resultado["drive_url"],
                "error": resultado["error"],
                "last_status": schedule.last_status,
            },
            status=status.HTTP_200_OK,
        )


# --- N10: plantillas de correo (gestor maestro, solo admin) -----------------


class EmailSignatureViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    queryset = EmailSignature.objects.all()
    serializer_class = EmailSignatureSerializer
    permission_classes = [IsAdmin]
    search_fields = ["name"]


class EmailTemplateViewSet(DeactivateOnDestroyMixin, viewsets.ModelViewSet):
    """CRUD de plantillas (N10b) + previsualización y envío de prueba (10c)."""

    queryset = EmailTemplate.objects.select_related("signature")
    serializer_class = EmailTemplateSerializer
    permission_classes = [IsAdmin]

    SAMPLE_CONTEXT = {
        "matricula": "1234KLM",
        "conductor": "Carlos Ruiz",
        "empresa": "ALD Automotive",
        "fecha_vencimiento": "2026-08-15",
        "km_exceso": "11.525",
        "dias_sin_lectura": "37",
        "ultima_lectura": "2026-07-09",
        "periodo": "2026-08",
        "enlace_app": "https://app-de-campo.example",
        "mensaje": "Seguro en 15 día(s) (vence el 2026-08-15).",
        "nota": "Pásate por la oficina con la documentación.",
    }

    @staticmethod
    def _edited_lang(request) -> str:
        """Idioma que se está editando (es/en); cualquier otro valor cae a `es`."""
        lang = (request.data.get("lang") or "es").strip()
        return "en" if lang == "en" else "es"

    def create(self, request, *args, **kwargs):
        """Personalizar un tipo que YA tuvo plantilla y se retiró (N7: la fila
        sigue, desactivada, y `key` es única) la restaura y la reescribe en
        vez de chocar con la restricción: para quien edita, es la misma
        acción que crearla."""
        key = str(request.data.get("key") or "")
        retirada = EmailTemplate.objects.filter(key=key, is_active=False).first() if key else None
        if retirada is None:
            return super().create(request, *args, **kwargs)
        serializer = self.get_serializer(retirada, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        retirada.restore()
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    #: Ajustes de aspecto que la vista previa admite SIN guardar (Ajustes →
    #: Correo → «Aspecto»: lo que se teclea se ve antes de guardarlo).
    LAYOUT_OVERRIDES = ("layout_enabled", "brand_name", "brand_color", "footer_text")

    def _layout_override(self, request):
        """(cfg, logo) para la vista previa: la fila de ajustes con lo que
        venga en la petición puesto encima, sin guardar nada. `logo` es el
        archivo recién elegido (validado como en el alta) y `logo_clear`
        enseña el de fábrica."""
        from .services import email_layout

        datos = request.data
        if (
            not any(k in datos for k in (*self.LAYOUT_OVERRIDES, "logo_clear"))
            and not request.FILES
        ):
            return None, None
        cfg = EmailSettings.get_solo()
        if "layout_enabled" in datos:
            cfg.layout_enabled = str(datos["layout_enabled"]).lower() in ("1", "true", "on")
        for campo in ("brand_name", "brand_color", "footer_text"):
            if campo in datos:
                setattr(cfg, campo, str(datos[campo])[:1000])
        logo = None
        archivo = request.FILES.get("logo")
        if archivo is not None:
            contenido = archivo.read()
            try:
                logo = (contenido, email_layout.validate_logo(contenido))
            except ValueError as exc:
                raise ValidationError({"logo": str(exc)}) from exc
        elif str(datos.get("logo_clear", "")).lower() in ("1", "true", "on"):
            cfg.logo = ""
        return cfg, logo

    def _preview_of(self, request, template: EmailTemplate) -> dict:
        """El render con datos de ejemplo de una plantilla, guardada o genérica,
        en la versión que se esté editando (`lang`) y con los ajustes de
        aspecto que traiga la petición puestos encima.

        Admite también el **texto sin guardar** del editor (`subject`,
        `body_html`, `signature`): la columna de vista previa del editor
        enseña lo que se está escribiendo, y el cuerpo pasa por el mismo
        saneado (nh3) que al guardar, así que lo que se ve es lo que saldría.
        """
        from .services import email_layout, mailer

        raw_subject, raw_body = template.parts(self._edited_lang(request))
        datos = request.data
        if "subject" in datos:
            raw_subject = str(datos["subject"])[:200]
        if "body_html" in datos:
            raw_body = sanitize_email_html(str(datos["body_html"]))
        signature = template.signature
        if "signature" in datos:
            sig_id = str(datos["signature"] or "")
            signature = (
                EmailSignature.objects.filter(pk=sig_id, is_active=True).first()
                if sig_id.isdigit()
                else None
            )
        body = mailer.render(raw_body, self.SAMPLE_CONTEXT)
        if signature is not None and signature.is_active:
            body += signature.body_html
        subject = mailer.render(raw_subject, self.SAMPLE_CONTEXT)
        cfg, logo = self._layout_override(request)
        # `document_html`: el correo ENTERO tal y como saldrá, con la caja
        # corporativa y el logotipo (como data: URI, que el navegador sí pinta).
        document, _ = email_layout.wrap(body, cfg=cfg, preview=True, title=subject, logo=logo)
        return {
            "subject": subject,
            "body_html": body,
            "document_html": document,
            "sample_context": self.SAMPLE_CONTEXT,
        }

    @action(detail=True, methods=["post"], parser_classes=[JSONParser, MultiPartParser, FormParser])
    def preview(self, request, pk=None):
        """POST /email-templates/{id}/preview/ — render con datos de ejemplo, en
        la versión que se esté editando (`lang`). Admite los ajustes de
        aspecto sin guardar (`LAYOUT_OVERRIDES`, `logo`, `logo_clear`)."""
        return Response(self._preview_of(request, self.get_object()))

    @action(detail=False, methods=["get"])
    def defaults(self, request):
        """GET /email-templates/defaults/ — la versión genérica de cada tipo
        (`email_defaults`): lo que sale mientras no haya personalizada."""
        from .services import email_defaults

        return Response(email_defaults.as_rows())

    @action(
        detail=False,
        methods=["post"],
        url_path="preview-default",
        parser_classes=[JSONParser, MultiPartParser, FormParser],
    )
    def preview_default(self, request):
        """POST /email-templates/preview-default/ {key, lang} — la vista previa
        de la versión genérica de un tipo, con los mismos datos de ejemplo y
        los mismos ajustes de aspecto sin guardar que `preview`."""
        from .services import email_defaults

        key = str(request.data.get("key") or "")
        if key not in email_defaults.DEFAULT_TEMPLATES:
            raise ValidationError({"key": "Tipo de correo desconocido."})
        return Response(self._preview_of(request, email_defaults.template_for(key)))

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        """POST /email-templates/{id}/test/ — envía la prueba a MI correo."""
        return self._send_test(request, self.get_object())

    @action(detail=False, methods=["post"], url_path="test-default")
    def test_default(self, request):
        """POST /email-templates/test-default/ {key, lang} — la prueba de la
        versión genérica de un tipo, que es lo que sale sin personalizada."""
        from .services import email_defaults

        key = str(request.data.get("key") or "")
        if key not in email_defaults.DEFAULT_TEMPLATES:
            raise ValidationError({"key": "Tipo de correo desconocido."})
        return self._send_test(request, email_defaults.template_for(key))

    def _send_test(self, request, template: EmailTemplate):
        from .services import mailer

        if not request.user.email:
            raise ValidationError({"detail": "Tu usuario no tiene email configurado."})
        if not mailer.email_enabled():
            raise ValidationError(
                {"detail": "El correo saliente no está configurado (EMAIL_HOST)."}
            )
        raw_subject, raw_body = template.parts(self._edited_lang(request))
        subject = mailer.render(raw_subject, self.SAMPLE_CONTEXT)
        body = mailer.render(raw_body, self.SAMPLE_CONTEXT)
        if template.signature is not None and template.signature.is_active:
            body += template.signature.body_html
        message = mailer.build_message(f"[PRUEBA] {subject}", body, [request.user.email])
        # M8: el resto del correo es best-effort y traza en `EmailLog`; este
        # envío lanzaba y devolvía un 500 opaco, sin registro del intento.
        traza = {
            "template_key": template.key,
            "recipient": request.user.email,
            "recipient_role": "test",
            "batch": mailer.new_batch(),
            "subject": subject[:200],
            "body_html": body,
        }
        try:
            message.send(fail_silently=False)
        except Exception as exc:  # noqa: BLE001 — se traza y se informa
            EmailLog.objects.create(
                **traza, status=EmailLog.Status.FAILED, error=mailer.describe_error(exc)
            )
            raise ValidationError({"detail": f"No se pudo enviar la prueba: {exc}"}) from exc
        EmailLog.objects.create(**traza, status=EmailLog.Status.SENT)
        return Response({"sent_to": request.user.email})


class DocumentTypeAccessViewSet(viewsets.ViewSet):
    """GET /api/v1/document-type-access/ y PATCH /{type}/ — quién lee cada
    tipo de documento (Documentos → Ajustes, admin).

    El listado trae SIEMPRE los doce tipos, con la fila guardada o la de
    fábrica; el `PATCH` crea la fila si no existía. Lo que cambia aquí lo
    aplica `scoping.readable_documents` en la siguiente petición, en las tres
    puertas (listado, binario e informe).
    """

    permission_classes = [IsAdmin]

    def list(self, request):
        rows = DocumentTypeAccess.rules().values()
        return Response(DocumentTypeAccessSerializer(rows, many=True).data)

    def partial_update(self, request, pk=None):
        if pk not in DocumentType.values:
            raise Http404
        row, _ = DocumentTypeAccess.objects.get_or_create(type=pk)
        serializer = DocumentTypeAccessSerializer(row, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class EmailSettingsView(APIView):
    """GET/POST /api/v1/email-settings/ — ajustes del correo (fila única, admin).

    `POST` admite JSON o multipart: con multipart puede venir `logo` (PNG/JPG,
    hasta 300 KB) y `logo_clear=1` para volver al logotipo por defecto. Lo
    demás son los campos del serializer. El recordatorio de km lee esta fila
    en cada pasada del job, así que el cambio vale desde la siguiente.
    """

    permission_classes = [IsAdmin]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        return Response(EmailSettingsSerializer(EmailSettings.get_solo()).data)

    def post(self, request):
        from .services import email_layout

        cfg = EmailSettings.get_solo()
        datos = {k: v for k, v in request.data.items() if k not in ("logo", "logo_clear")}
        serializer = EmailSettingsSerializer(cfg, data=datos, partial=True)
        serializer.is_valid(raise_exception=True)
        logo = request.FILES.get("logo")
        if logo is not None:
            contenido = logo.read()
            try:
                mime = email_layout.validate_logo(contenido)
            except ValueError as exc:
                raise ValidationError({"logo": str(exc)}) from exc
            ext = "png" if mime == "image/png" else "jpg"
            if cfg.logo:
                cfg.logo.delete(save=False)
            from django.core.files.base import ContentFile

            cfg.logo.save(f"logo.{ext}", ContentFile(contenido), save=False)
        elif str(request.data.get("logo_clear", "")).lower() in ("1", "true", "on"):
            if cfg.logo:
                cfg.logo.delete(save=False)
            cfg.logo = ""
        serializer.save()
        return Response(EmailSettingsSerializer(EmailSettings.get_solo()).data)


class EmailLogViewSet(viewsets.ReadOnlyModelViewSet):
    """Traza de envíos (soporte). Solo lectura, solo admin — salvo `resend`."""

    queryset = EmailLog.objects.select_related("alert")
    serializer_class = EmailLogSerializer
    permission_classes = [IsAdmin]
    filterset_fields = ["status", "template_key"]
    search_fields = ["recipient", "subject"]

    @action(detail=True, methods=["post"])
    def resend(self, request, pk=None):
        """POST /email-logs/{id}/resend/ — vuelve a mandar ese mismo correo
        (asunto, cuerpo y destinatario) y devuelve la fila nueva de la traza."""
        from .services import mailer

        try:
            nuevo = mailer.resend_log(self.get_object())
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(EmailLogSerializer(nuevo).data, status=status.HTTP_201_CREATED)


class ReportExportViewSet(mixins.CreateModelMixin, viewsets.ReadOnlyModelViewSet):
    """Rastro de exportaciones (quién se bajó qué). Solo admin.

    `GET` lista el registro; `POST` lo escribe **una pantalla** cuyo CSV se
    compone en el navegador (hoy, Usuarios): el back no ve ese fichero y es
    lo único que puede dejar constancia de él. El actor, la IP y el origen los
    pone esta vista, no el cliente. Las descargas de `/reports/` y los envíos
    programados se anotan solos, en el back.
    """

    queryset = ReportExport.objects.select_related("user")
    serializer_class = ReportExportSerializer
    permission_classes = [IsAdmin]
    filterset_fields = ["source", "kind", "user"]

    def perform_create(self, serializer):
        from accounts.ratelimit import client_ip

        serializer.save(
            user=self.request.user,
            source=ReportExport.Source.SCREEN,
            ip=client_ip(self.request),
        )


class DriverChangeRequestViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Propuestas de cambio de conductor: el campo propone, la gestión decide.

    Nace al resolver la alerta de **km contratados**: si el coche va camino de
    pasarse de los km del contrato, lo que lo arregla es que lo lleve otra
    persona, y eso no lo hace quien supervisa. Se propone a alguien de su
    ámbito (o se escribe una nota) y la fila espera en `/solicitudes`.

    No hay `PUT`/`PATCH`/`DELETE`: una propuesta no se corrige, se resuelve. Y
    resolverla NO mueve la asignación (`resolve` lo explica): el cambio se hace
    en «Cambiar conductor», que es el gesto de siempre.
    """

    serializer_class = DriverChangeRequestSerializer
    permission_classes = [ManagementOrDriverReadWrite]
    # Misma superficie pública que el resto de escrituras de campo (SEC9).
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = DriverChangeRequest.objects.select_related(
        "vehicle", "alert", "requested_by", "proposed_driver", "resolved_by"
    )
    filterset_fields = ["status", "vehicle"]
    ordering_fields = ["created_at", "resolved_at"]

    def get_queryset(self):
        """El admin ve la bandeja entera; el resto, lo suyo y lo de su ámbito.

        Las propias van por delante del vehículo a propósito: quien propuso
        tiene que poder ver en qué quedó aunque el coche salga de su ámbito
        (justo lo que pasa cuando se le cambia el conductor).
        """
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        # Al conductor, SOLO las que él abrió: la propuesta de cambiarle el
        # coche —con su nota y su candidato— no se le enseña (su coche está en
        # su ámbito de escritura, así que por el vehículo le llegaba entera).
        if not user.is_management:
            return qs.filter(requested_by=user)
        # Bandeja de decisión: el ámbito de actuación, sin lo que HSE solo lee.
        return qs.filter(
            models.Q(requested_by=user) | models.Q(vehicle__in=vehicles_for(user, write=True))
        ).distinct()

    def create(self, request, *args, **kwargs):
        """Propone un cambio de conductor (o devuelve la propuesta ya abierta).

        El coche tiene que estar en el ámbito de quien propone, y el candidato
        también: proponer a alguien de quien no se puede hablar no es una
        propuesta. Para cualquier otra persona está la nota, que es lo que lee
        la administración.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        vehicle = datos["vehicle"]
        if not vehicles_for(request.user, write=True).filter(pk=vehicle.pk).exists():
            raise PermissionDenied("Ese vehículo está fuera de tu ámbito.")
        propuesto = datos.get("proposed_driver")
        if propuesto is not None and not users_for(request.user).filter(pk=propuesto.pk).exists():
            raise PermissionDenied("Esa persona está fuera de tu ámbito.")
        alerta = datos.get("alert")
        if alerta is not None and alerta.vehicle_id != vehicle.pk:
            raise ValidationError({"alert": "La alerta es de otro vehículo."})
        # Solo el exceso de km: es la única alerta que se arregla cambiando de
        # conductor, y la respuesta trae su `alert_message` — citando otra, un
        # supervisor leía la frase del seguro (X1) que `/alerts/` le oculta.
        if alerta is not None and (
            alerta.type != AlertType.KM_OVERAGE or not request.user.is_management
        ):
            raise ValidationError({"alert": "Esa alerta no admite una propuesta de conductor."})
        peticion = driver_requests.open_request(
            vehicle,
            actor=request.user,
            alert=alerta,
            proposed_driver=propuesto,
            proposed_name=datos.get("proposed_name", ""),
            proposed_email=datos.get("proposed_email", ""),
            note=datos.get("note", ""),
        )
        salida = self.get_serializer(peticion)
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"])
    def candidates(self, request):
        """GET /driver-change-requests/candidates/ — a quién se puede proponer.

        Los conductores del ámbito de quien pregunta, con el coche que llevan
        hoy: se busca a alguien que ruede menos, así que la matrícula es parte
        de la elección. Cuando el directorio de Google esté conectado se suman
        los suyos con `source: "directory"`.
        """
        return Response(driver_requests.candidates_for(request.user))

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    @transaction.atomic
    def resolve(self, request, pk=None):
        """POST /driver-change-requests/{id}/resolve/ — la decide la gestión.

        Cuerpo: `{"decision": "done" | "reject", "note": "…"}`. Las dos salidas
        la sacan de pendiente; ninguna toca la asignación.
        """
        peticion = _lock_row(self.get_object())
        if peticion.status != DriverChangeStatus.PENDING:
            raise ValidationError({"status": "Esa propuesta ya está resuelta."})
        decision = str(request.data.get("decision", "") or "")
        if decision not in driver_requests.DECISIONS:
            raise ValidationError(
                {"decision": f"Indica una decisión: {', '.join(driver_requests.DECISIONS)}."}
            )
        note = str(request.data.get("note", "") or "").strip()[:255]
        driver_requests.resolve(peticion, decision=decision, actor=request.user, note=note)
        return Response(self.get_serializer(peticion).data)


class ProfileChangeRequestViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Peticiones de corregir la ficha personal: la persona pide, gestión decide.

    En la app de campo «Mi perfil» es de lectura, así que la corrección se pide
    desde ahí y espera en `/solicitudes` con las otras tres. Se pide **sobre la
    propia ficha y nada más**: `user` no viaja en el cuerpo, lo pone la sesión.

    No hay `PUT`/`PATCH`/`DELETE`: una petición no se corrige, se resuelve.
    """

    serializer_class = ProfileChangeRequestSerializer
    permission_classes = [ManagementOrDriverReadWrite]
    # Misma superficie pública que el resto de escrituras de campo (SEC9).
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = ProfileChangeRequest.objects.select_related("user", "requested_by", "resolved_by")
    filterset_fields = ["status", "user"]
    ordering_fields = ["created_at", "resolved_at"]

    def get_queryset(self):
        """El admin ve la bandeja entera; cualquier otro, solo la de su ficha.

        Ni siquiera quien supervisa ve las de su gente: son datos personales de
        otro (teléfono, permiso), y verlos no es parte de supervisar un coche.
        """
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        return qs.filter(user=user)

    def create(self, request, *args, **kwargs):
        """Pide corregir la PROPIA ficha (o devuelve la petición ya abierta).

        La ficha es la de quien firma: mandar `user` en el cuerpo no sirve de
        nada porque es de solo lectura, y así no hay forma de abrir una
        petición sobre la ficha de otra persona.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        cambios = datos.get("changes") or {}
        # El correo identifica a la persona en otras tablas: si el nuevo ya
        # es de otra cuenta se dice AQUÍ, y no cuando alguien intente
        # aplicar una petición que nunca pudo aplicarse.
        choque = profile_requests.conflicts(cambios, user=request.user)
        if choque:
            raise ValidationError(choque)
        peticion = profile_requests.open_request(
            request.user,
            actor=request.user,
            changes=cambios,
            note=datos.get("note", ""),
        )
        salida = self.get_serializer(peticion)
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    @transaction.atomic
    def resolve(self, request, pk=None):
        """POST /profile-change-requests/{id}/resolve/ — la decide la gestión.

        Cuerpo: `{"decision": "done" | "reject", "note": "…"}`. `done` **aplica**
        lo pedido sobre la ficha (`services.profile_requests.resolve` dice por
        qué); `reject` no toca nada. Las dos la sacan de pendiente.
        """
        peticion = _lock_row(self.get_object())
        if peticion.status != ProfileChangeStatus.PENDING:
            raise ValidationError({"status": "Esa petición ya está resuelta."})
        decision = str(request.data.get("decision", "") or "")
        if decision not in profile_requests.DECISIONS:
            raise ValidationError(
                {"decision": f"Indica una decisión: {', '.join(profile_requests.DECISIONS)}."}
            )
        note = str(request.data.get("note", "") or "").strip()[:255]
        try:
            profile_requests.resolve(peticion, decision=decision, actor=request.user, note=note)
        except profile_requests.ConflictingProfileChange as choque:
            # Otra cuenta se ha quedado ese correo: la petición sigue
            # pendiente y se dice qué campo estorba, que es lo accionable.
            raise ValidationError(choque.errors) from choque
        peticion.refresh_from_db()
        return Response(self.get_serializer(peticion).data)


class IncidentChangeRequestViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Peticiones de MODIFICAR el parte de una incidencia: el campo propone.

    Quien comunicó una incidencia no tiene lápiz en la app de campo: propone
    desde la fila de la incidencia y la propuesta espera en `/solicitudes`
    (sexta bandeja). Se pide sobre una incidencia **del ámbito de escritura**
    (`vehicles_for(write=True)`, donde cuenta el reparto de uso) y que siga
    abierta. No hay `PUT`/`PATCH`/`DELETE`: una petición se resuelve.
    """

    serializer_class = IncidentChangeRequestSerializer
    permission_classes = [ManagementOrDriverReadWrite]
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = IncidentChangeRequest.objects.select_related(
        "incident", "incident__vehicle", "requested_by", "resolved_by"
    )
    filterset_fields = ["status", "incident"]
    ordering_fields = ["created_at", "resolved_at"]

    def get_queryset(self):
        """La gestión ve las de su ámbito (admin, toda la flota; supervisor,
        su grupo); quien conduce, solo las que abrió él."""
        qs = super().get_queryset()
        user = self.request.user
        if user.is_management:
            return qs.filter(incident__vehicle__in=vehicles_for(user).values("id"))
        return qs.filter(requested_by=user)

    def create(self, request, *args, **kwargs):
        """Propone cambios al parte (o devuelve la petición ya abierta)."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        incident = datos["incident"]
        # Como el alta de una incidencia: el coche tiene que estar en el ámbito
        # de ESCRITURA de quien pide; fuera de él, ni existe.
        if not vehicles_for(request.user, write=True).filter(pk=incident.vehicle_id).exists():
            raise NotFound()
        try:
            peticion = incident_requests.open_request(
                incident,
                actor=request.user,
                changes=datos.get("changes") or {},
                note=datos.get("note", ""),
            )
        except incident_requests.IncidentClosed:
            raise ValidationError(
                {"incident": "La incidencia ya está cerrada: no hay parte que modificar."}
            ) from None
        salida = self.get_serializer(peticion)
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], permission_classes=[IsManagement])
    @transaction.atomic
    def resolve(self, request, pk=None):
        """POST /incident-change-requests/{id}/resolve/ — la decide la gestión.

        Cuerpo: `{"decision": "done" | "reject", "note": "…"}`. `done`
        **aplica** lo pedido sobre la incidencia; `reject` no toca nada.
        """
        peticion = _lock_row(self.get_object())
        # Bandeja de decisión: el ámbito de ACTUACIÓN, no el de lectura. El
        # listado va con `vehicles_for(user)` (un supervisor+hse lee la flota),
        # pero aplicar o rechazar la propuesta de un coche que no supervisa
        # escribe en la incidencia de otro grupo.
        user = request.user
        if (
            not user.is_admin
            and not vehicles_for(user, write=True).filter(pk=peticion.incident.vehicle_id).exists()
        ):
            raise NotFound()
        if peticion.status != IncidentChangeStatus.PENDING:
            raise ValidationError({"status": "Esa petición ya está resuelta."})
        decision = str(request.data.get("decision", "") or "")
        if decision not in incident_requests.DECISIONS:
            raise ValidationError(
                {"decision": f"Indica una decisión: {', '.join(incident_requests.DECISIONS)}."}
            )
        note = str(request.data.get("note", "") or "").strip()[:255]
        try:
            incident_requests.resolve(peticion, decision=decision, actor=request.user, note=note)
        except incident_requests.IncidentClosed:
            raise ValidationError(
                {"incident": "La incidencia ya está cerrada: rechaza la petición."}
            ) from None
        peticion.refresh_from_db()
        return Response(self.get_serializer(peticion).data)


class ReadingChangeRequestViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Peticiones de CORREGIR una lectura de km o un consumo: el campo pide.

    Para quien conduce esas anotaciones son append-only (SEC4); la corrección
    de la ÚLTIMA se pide desde su formulario y espera en `/solicitudes`
    (séptima bandeja). Se pide sobre un coche **del ámbito de escritura**
    (`vehicles_for(write=True)`, donde cuenta el reparto de uso). La decide la
    **administración**: quien supervisa es personal de campo y también pide.
    No hay `PUT`/`PATCH`/`DELETE`: una petición se resuelve.
    """

    serializer_class = ReadingChangeRequestSerializer
    permission_classes = [ManagementOrDriverReadWrite]
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = ReadingChangeRequest.objects.select_related(
        "vehicle", "km_reading", "fuel_consumption", "requested_by", "resolved_by"
    )
    filterset_fields = ["status", "kind", "vehicle"]
    ordering_fields = ["created_at", "resolved_at"]

    def get_queryset(self):
        """El admin, todas; quien supervisa, las de su grupo y las suyas;
        quien conduce, solo las que abrió él."""
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        if user.is_management:
            return qs.filter(
                models.Q(vehicle__in=vehicles_for(user).values("id")) | models.Q(requested_by=user)
            )
        return qs.filter(requested_by=user)

    def create(self, request, *args, **kwargs):
        """Pide la corrección (o devuelve la petición ya abierta)."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        kind = datos["kind"]
        target = datos["km_reading"] if kind == ReadingChangeKind.KM else datos["fuel_consumption"]
        # El coche tiene que estar en el ámbito de ESCRITURA de quien pide;
        # fuera de él, la anotación ni existe.
        if not vehicles_for(request.user, write=True).filter(pk=target.vehicle_id).exists():
            raise NotFound()
        try:
            peticion = reading_requests.open_request(
                kind,
                target,
                actor=request.user,
                changes=datos.get("changes") or {},
                note=datos.get("note", ""),
            )
        except reading_requests.ReadingRequestError as exc:
            raise ValidationError(exc.messages) from None
        salida = self.get_serializer(peticion)
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    @transaction.atomic
    def resolve(self, request, pk=None):
        """POST /reading-change-requests/{id}/resolve/ — la decide el admin.

        Cuerpo: `{"decision": "done" | "reject", "note": "…"}`. `done`
        **escribe** lo pedido en la anotación; `reject` no toca nada.
        """
        peticion = _lock_row(self.get_object())
        if peticion.status != ReadingChangeStatus.PENDING:
            raise ValidationError({"status": "Esa petición ya está resuelta."})
        decision = str(request.data.get("decision", "") or "")
        if decision not in reading_requests.DECISIONS:
            raise ValidationError(
                {"decision": f"Indica una decisión: {', '.join(reading_requests.DECISIONS)}."}
            )
        note = str(request.data.get("note", "") or "").strip()[:255]
        try:
            reading_requests.resolve(peticion, decision=decision, actor=request.user, note=note)
        except reading_requests.ReadingRequestError as exc:
            raise ValidationError(exc.messages) from None
        peticion.refresh_from_db()
        return Response(self.get_serializer(peticion).data)


class DocumentSupplyRequestViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Peticiones de documento: el campo pide el papel que le falta.

    Las otras cuatro peticiones sobre documentos hablan de uno que ya existe y
    que quien pide ya ve; esta es la de antes —«necesito la ficha técnica de mi
    coche y no está»—, y espera en `/solicitudes` con las demás.

    No hay `PUT`/`PATCH`/`DELETE`: una petición no se corrige, se resuelve.
    """

    serializer_class = DocumentSupplyRequestSerializer
    permission_classes = [ManagementOrDriverReadWrite]
    # Misma superficie pública que el resto de escrituras de campo (SEC9).
    throttle_classes = [UserRateThrottle, PublicWriteThrottle]
    throttle_scope = "public_write"
    queryset = DocumentSupplyRequest.objects.select_related(
        "vehicle", "user", "requested_by", "resolved_by", "document"
    )
    filterset_fields = ["status", "vehicle", "user", "type"]
    ordering_fields = ["created_at", "resolved_at"]

    def get_queryset(self):
        """El admin ve la bandeja entera; cualquier otro, solo las suyas.

        Como las de ficha: lo que uno pidió es suyo, y la bandeja de decisión es
        de administración. Quien supervisa no necesita leer lo que piden los
        demás —no la decide él—, y así esta lista dice lo mismo en las dos
        pantallas que la usan: la bandeja y «lo mío» del perfil de campo.
        """
        qs = super().get_queryset()
        user = self.request.user
        if user.is_admin:
            return qs
        return qs.filter(requested_by=user)

    def create(self, request, *args, **kwargs):
        """Pide un documento (o devuelve la petición ya abierta).

        Dos puertas que el serializer no puede mirar porque dependen de quién
        firma: el **coche** tiene que estar en su ámbito de escritura
        (`vehicles_for(write=True)`, donde cuenta también el reparto de uso), y
        el titular **persona** solo puede ser uno mismo — los papeles
        personales de otro no se piden por aquí, ni siquiera supervisándole.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data
        vehicle = datos.get("vehicle")
        titular = datos.get("user")
        if vehicle is not None:
            if not vehicles_for(request.user, write=True).filter(pk=vehicle.pk).exists():
                raise PermissionDenied("El vehículo está fuera de tu ámbito.")
        elif titular != request.user:
            raise ValidationError({"user": "Solo puedes pedir tus propios documentos personales."})
        peticion = document_supply.open_request(
            vehicle=vehicle,
            user=titular,
            doc_type=datos["type"],
            actor=request.user,
            note=datos.get("note", ""),
        )
        salida = self.get_serializer(peticion)
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], permission_classes=[IsAdmin])
    @transaction.atomic
    def resolve(self, request, pk=None):
        """POST /document-supply-requests/{id}/resolve/ — la decide la gestión.

        Cuerpo: `{"decision": "done" | "reject", "note": "…", "document": <id>}`.
        El documento es opcional y solo cuenta en una atendida: es el que se
        acaba de subir desde la bandeja, y queda en la fila para que cuente la
        historia entera. Si se entregó por otra vía, va sin él.

        **Atenderla no da acceso por sí sola**: lo subido se lee con la regla de
        su tipo y la de cada documento. Que atender implicara compartir sería
        saltarse `DocumentTypeAccess` por la puerta de atrás.
        """
        peticion = _lock_row(self.get_object())
        if peticion.status != DocumentSupplyStatus.PENDING:
            raise ValidationError({"status": "Esa petición ya está resuelta."})
        decision = str(request.data.get("decision", "") or "")
        if decision not in document_supply.DECISIONS:
            raise ValidationError(
                {"decision": f"Indica una decisión: {', '.join(document_supply.DECISIONS)}."}
            )
        documento = None
        doc_id = request.data.get("document")
        if doc_id:
            try:
                documento = Document.objects.filter(pk=int(doc_id)).first()
            except (TypeError, ValueError):
                documento = None
            if documento is None:
                raise ValidationError({"document": "Ese documento no existe."})
            # Con un documento del MISMO titular: atender la petición de un
            # coche con el papel de otro (o de otra persona) no la atiende.
            if documento.vehicle_id != peticion.vehicle_id or documento.user_id != peticion.user_id:
                raise ValidationError(
                    {"document": "Ese documento no es del titular de la petición."}
                )
        note = str(request.data.get("note", "") or "").strip()[:255]
        document_supply.resolve(
            peticion, decision=decision, actor=request.user, note=note, document=documento
        )
        peticion.refresh_from_db()
        return Response(self.get_serializer(peticion).data)
