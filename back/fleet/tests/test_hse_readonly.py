"""Rol **HSE**: lee CÓMO SE USA toda la flota, y nada más.

Su vista son tres cosas —vehículos, lecturas de km y consumo de combustible— y
el permiso dice lo mismo que la pantalla. Cuatro cosas que se cumplen a la vez:

1. HSE **lee** vehículos (sin conductor, sin supervisor y sin cita de ITV:
   `HSE_HIDDEN_VEHICLE_FIELDS`), lecturas de km, consumos y **su** informe.
2. HSE **no lee** lo que su vista no enseña: ni costes (contratos, facturas,
   imputaciones, resumen de flota), ni personas (asignaciones, periodos de
   supervisor), ni lo que le pasa al coche (incidencias, accidentes, alertas,
   eventos, mantenimiento), ni documentos —tampoco su archivo—. Todo 403.
3. HSE **no escribe**: cualquier método no seguro y cualquier acción POST son
   403; tampoco alcanza personas, Ajustes, erratas ni bandejas.
4. Los roles **se suman sin que la lectura se cuele en la escritura**: admin+hse
   conserva todo lo de admin; hse+driver opera SU coche y lee el resto;
   supervisor+hse lee la flota pero solo resuelve lo de su grupo.
"""

import tempfile
from datetime import date
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Role
from fleet.models import (
    Alert,
    Assignment,
    Contract,
    Document,
    Event,
    FuelConsumption,
    Incident,
    Invoice,
    KmReading,
    MaintenancePlan,
    MaintenanceProgram,
    SupervisorPeriod,
    Vehicle,
    VehicleLink,
)
from fleet.models.enums import (
    AlertLevel,
    AlertStatus,
    AlertType,
    AssignmentStatus,
    EventType,
    LinkReason,
    VehicleState,
)
from fleet.scoping import readable_documents, users_for, vehicles_for

from .helpers import make_user
from .test_accident_tables import accident_payload

API = "/api/v1"


class HseFixtureMixin:
    """La flota mínima con la que se prueba el rol: tres coches y de todo colgando."""

    def build_fleet(self):
        self.admin = make_user("hse-admin", Role.ADMIN)
        self.sup = make_user("hse-sup", Role.SUPERVISOR)
        self.driver = make_user("hse-driver", Role.DRIVER)
        self.hse = make_user("hse", Role.HSE)
        self.admin_hse = make_user("ana-hse", Role.ADMIN, Role.HSE)
        self.driver_hse = make_user("driver-hse", Role.DRIVER, Role.HSE)
        self.sup_hse = make_user("sup-hse", Role.SUPERVISOR, Role.HSE)

        # Los cuatro ACTIVOS: es el corte de la tabla de HSE (solo los que
        # ruedan), y sin estado no saldría ninguno.
        # v1: grupo del supervisor, lo conduce `driver`.
        self.v1 = Vehicle.objects.create(
            plate="HSE-0001",
            brand="a",
            model="b",
            supervisor=self.sup,
            state=VehicleState.ACTIVE,
        )
        Assignment.objects.create(
            vehicle=self.v1,
            driver=self.driver,
            start_date=date(2026, 1, 1),
            status=AssignmentStatus.ACCEPTED,
        )
        # v2: sin supervisor ni conductor — solo el admin (y HSE) lo alcanza.
        self.v2 = Vehicle.objects.create(
            plate="HSE-0002", brand="a", model="b", state=VehicleState.ACTIVE
        )
        # v3: grupo de `sup_hse`, lo conduce `driver_hse`.
        self.v3 = Vehicle.objects.create(
            plate="HSE-0003",
            brand="a",
            model="b",
            supervisor=self.sup_hse,
            state=VehicleState.ACTIVE,
        )
        Assignment.objects.create(
            vehicle=self.v3,
            driver=self.driver_hse,
            start_date=date(2026, 1, 1),
            status=AssignmentStatus.ACCEPTED,
        )
        # v4: sustituto de v2 (vínculo activo).
        self.v4 = Vehicle.objects.create(
            plate="HSE-0004",
            brand="a",
            model="b",
            is_substitute=True,
            state=VehicleState.ACTIVE,
        )
        VehicleLink.objects.create(
            main_vehicle=self.v2,
            substitute_vehicle=self.v4,
            reason=LinkReason.BREAKDOWN,
            start_date=date(2026, 6, 1),
        )

        self.alert_v1 = Alert.objects.create(
            type=AlertType.KM_OVERAGE,
            level=AlertLevel.WARNING,
            status=AlertStatus.OPEN,
            vehicle=self.v1,
            message="km",
            dedup_key="hse:km:v1",
        )
        self.alert_v2_insurance = Alert.objects.create(
            type=AlertType.INSURANCE_DUE,
            level=AlertLevel.WARNING,
            status=AlertStatus.OPEN,
            vehicle=self.v2,
            message="seguro",
            dedup_key="hse:seguro:v2",
        )
        self.alert_v3 = Alert.objects.create(
            type=AlertType.ITV_DUE,
            level=AlertLevel.WARNING,
            status=AlertStatus.OPEN,
            vehicle=self.v3,
            message="itv",
            dedup_key="hse:itv:v3",
        )

        # Documentos: uno de vehículo sin compartir y sin responsable (v2), uno
        # protegido (v1) y uno PERSONAL del conductor.
        self.doc_v2 = Document.objects.create(vehicle=self.v2, type="other", notes="del coche")
        self.doc_v1_protegido = Document.objects.create(
            vehicle=self.v1, type="other", protected=True, responsible=self.driver
        )
        self.doc_personal = Document.objects.create(
            user=self.driver, type="driving_license", expiry_date=date(2030, 1, 1)
        )

        self.reading = KmReading.objects.create(
            vehicle=self.v2, reading_date=date(2026, 8, 1), km_reading=100
        )
        FuelConsumption.objects.create(
            vehicle=self.v2, reading_date=date(2026, 8, 1), avg_consumption=Decimal("0.061")
        )
        self.contract = Contract.objects.create(
            vehicle=self.v2,
            contract_number="CTR-HSE",
            start_date=date(2026, 1, 1),
            planned_end_date=date(2029, 1, 1),
        )
        self.invoice = Invoice.objects.create(
            vehicle=self.v2, code="F-HSE", date=date(2026, 6, 1), amount=Decimal("200.00")
        )
        self.program = MaintenanceProgram.objects.create(name="Revisión anual", every_months=12)
        self.plan = MaintenancePlan.objects.create(
            vehicle=self.v2,
            program=self.program,
            name="Revisión anual",
            every_months=12,
            last_done_date=date(2026, 1, 10),
        )
        SupervisorPeriod.objects.create(
            vehicle=self.v1, supervisor=self.sup, start_date=date(2026, 1, 1)
        )
        Event.objects.create(
            vehicle=self.v2, event_type=EventType.CREATION, event_date=date.today()
        )

        # Un accidente comunicado como lo hace la PWA: el parte se materializa.
        self.client.force_authenticate(self.admin)
        resp = self.client.post(f"{API}/incidents/", accident_payload(self.v2.pk), format="json")
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        self.accident = Incident.objects.get(pk=resp.data["id"])
        self.client.force_authenticate(None)

    def ids(self, resp) -> set[int]:
        data = resp.data["results"] if isinstance(resp.data, dict) else resp.data
        return {row["id"] for row in data}


class HseScopingTests(HseFixtureMixin, APITestCase):
    """El ámbito en `scoping.py`: lectura de toda la flota, escritura de nada."""

    def setUp(self):
        self.build_fleet()

    def test_vehicles_for_reads_all_and_writes_nothing(self):
        todos = set(Vehicle.objects.values_list("id", flat=True))
        # El ámbito ampliado solo lo dan los endpoints de HSE (`hse=True`).
        self.assertEqual(set(vehicles_for(self.hse, hse=True).values_list("id", flat=True)), todos)
        self.assertEqual(vehicles_for(self.hse).count(), 0)
        self.assertEqual(vehicles_for(self.hse, write=True).count(), 0)
        # Sumado a otro rol: en SU pantalla lee todo; fuera de ella y al
        # escribir, lo suyo.
        self.assertEqual(
            set(vehicles_for(self.driver_hse, hse=True).values_list("id", flat=True)), todos
        )
        self.assertEqual(
            list(vehicles_for(self.driver_hse).values_list("id", flat=True)), [self.v3.pk]
        )
        self.assertEqual(
            list(vehicles_for(self.driver_hse, write=True).values_list("id", flat=True)),
            [self.v3.pk],
        )
        self.assertEqual(
            list(vehicles_for(self.sup_hse, write=True).values_list("id", flat=True)),
            [self.v3.pk],
        )

    def test_users_for_hse_is_only_itself(self):
        self.assertEqual(list(users_for(self.hse).values_list("id", flat=True)), [self.hse.pk])

    def test_readable_documents_adds_nothing_for_hse(self):
        """Los documentos no están en su vista: tampoco en su ámbito.

        Leía todos los del coche; ahora no añade ninguno —ni para leer ni para
        actuar—, y es lo que cierra también `/media` y `preview`/`download`,
        que beben de esta misma función.
        """
        self.assertEqual(readable_documents(self.hse).count(), 0)
        self.assertEqual(readable_documents(self.hse, write=True).count(), 0)


class HseReadsTheFleetTests(HseFixtureMixin, APITestCase):
    def setUp(self):
        self.build_fleet()
        self.client.force_authenticate(self.hse)

    def test_lists_and_reads_every_vehicle(self):
        resp = self.client.get(f"{API}/vehicles/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(self.ids(resp), {self.v1.pk, self.v2.pk, self.v3.pk, self.v4.pk})
        self.assertEqual(
            self.client.get(f"{API}/vehicles/{self.v2.pk}/").status_code, status.HTTP_200_OK
        )

    def test_the_vehicle_payload_hides_people_and_itv(self):
        """Lo que su pantalla no enseña, tampoco viaja.

        Fuera el conductor, el supervisor y la cita de ITV; dentro las fechas
        de servicio del contrato vigente, que son columna de su tabla (y así no
        tiene que leer `/contracts/`, donde está la cuota).
        """
        ficha = self.client.get(f"{API}/vehicles/{self.v2.pk}/").data
        for campo in (
            "driver_name",
            "driver_id",
            "supervisor",
            "supervisor_name",
            "next_itv_date",
            "next_itv_manual",
            "itv_postal_code",
        ):
            with self.subTest(campo=campo):
                self.assertNotIn(campo, ficha)
        for campo in ("km_current", "km_reading_date", "fuel_avg_consumption", "fuel_avg_date"):
            with self.subTest(campo=campo):
                self.assertIn(campo, ficha)
        self.assertEqual(ficha["contract_start_date"], self.contract.start_date.isoformat())
        self.assertEqual(ficha["contract_end_date"], self.contract.planned_end_date.isoformat())
        # Y el resto de campos HSE: el fin real (vacío con el contrato
        # vigente), el proyecto y la tarjeta —que antes se le recortaban—, el
        # kilometraje mensual y el consumo mensual estimado.
        self.assertIsNone(ficha["contract_real_end_date"])
        for campo in (
            "company_display",
            "project_display",
            "site_display",
            "country_display",
            "fuel_card",
            "km_start",
            "km_end",
            "km_month",
            "km_month_from",
            "fuel_month_estimate",
        ):
            with self.subTest(campo=campo):
                self.assertIn(campo, ficha)
        # Lo que sigue sin viajar: el CECO y la carpeta de Drive.
        for campo in ("cost_center", "business_unit", "drive_folder_url"):
            with self.subTest(campo=campo):
                self.assertNotIn(campo, ficha)

    def test_monthly_mileage_and_estimated_consumption(self):
        """Lo recorrido en el mes de la última lectura, y su consumo estimado."""
        KmReading.objects.create(vehicle=self.v2, reading_date=date(2026, 9, 20), km_reading=600)
        ficha = self.client.get(f"{API}/vehicles/{self.v2.pk}/").data
        # 600 − 100 (la última de agosto, que es de donde cuenta septiembre).
        self.assertEqual(ficha["km_month"], 500)
        self.assertEqual(ficha["km_month_from"], "2026-08-01")
        # 500 km × 0,06 por cada 100 (el consumo se guarda con dos decimales).
        self.assertEqual(ficha["fuel_month_estimate"], "0.30")
        # Y en el listado sale igual, con los mapas por respuesta.
        fila = next(
            r for r in self.client.get(f"{API}/vehicles/").data["results"] if r["id"] == self.v2.pk
        )
        self.assertEqual(fila["km_month"], 500)

    def test_reads_readings_and_fuel_of_the_whole_fleet(self):
        """Lo único que sigue abierto además de los vehículos."""
        for path in ("km-readings", "fuel-consumptions"):
            with self.subTest(path=path):
                resp = self.client.get(f"{API}/{path}/")
                self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        # Y de coches que no son «suyos» (no tiene ninguno).
        self.assertIn(self.reading.pk, self.ids(self.client.get(f"{API}/km-readings/")))

    def test_everything_its_view_does_not_show_is_403(self):
        """Costes, personas y lo que le pasa al coche: cerrado."""
        for path in (
            "incidents",
            "alerts",
            "documents",
            "events",
            "contracts",
            "invoices",
            "invoice-allocations",
            "vehicle-links",
            "assignments",
            "supervisor-periods",
            "maintenance-plans",
            "maintenance-programs",
        ):
            with self.subTest(path=path):
                resp = self.client.get(f"{API}/{path}/")
                self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN, resp.data)
        # Y los resúmenes, que llevan el coste mensual y el conductor; y el
        # histórico del vehículo, que arrastra contratos, facturas e incidencias.
        for url in (
            f"{API}/summary/",
            f"{API}/summary/vehicles/",
            f"{API}/vehicles/{self.v2.pk}/summary/",
            f"{API}/vehicles/{self.v2.pk}/history/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)

    def test_reports_only_its_own(self):
        url = reverse("reports")
        resp = self.client.get(url, {"kind": "hse", "fmt": "csv"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        body = resp.content.decode("utf-8-sig")
        for plate in ("HSE-0001", "HSE-0002", "HSE-0003"):
            self.assertIn(plate, body)
        # El CSV es la tabla principal (vehículos), no la portada.
        self.assertTrue(body.startswith("Matrícula;"))
        # Sus hojas —portada, vehículos y lecturas— y sin nada de lo excluido.
        tablas = self.client.get(url, {"kind": "hse", "fmt": "json"}).data["tables"]
        self.assertEqual([t["title"] for t in tablas], ["Resumen", "Vehículos", "Kilometraje"])
        self.assertNotIn("Conductor", str(tablas[1]["headers"]))
        self.assertIn("Fecha de fin prevista", tablas[1]["headers"])
        # Los demás, 403: llevan costes, personas o incidencias.
        for kind in ("fleet", "vehicles", "documents", "alerts", "invoices", "costs", "users"):
            with self.subTest(kind=kind):
                self.assertEqual(
                    self.client.get(url, {"kind": kind, "fmt": "csv"}).status_code,
                    status.HTTP_403_FORBIDDEN,
                )

    def test_vehicle_list_reaches_returned_and_retired(self):
        """Con `include_baja`, HSE alcanza también los que salieron de la flota:
        sin fila no había dónde desplegar sus anotaciones."""
        devuelto = Vehicle.objects.create(
            plate="HSE-DEV", brand="a", model="b", state=VehicleState.RETURNED
        )
        de_baja = Vehicle.objects.create(
            plate="HSE-BAJ", brand="a", model="b", state=VehicleState.BAJA
        )
        plates = lambda params: {  # noqa: E731
            v["plate"] for v in self.client.get(f"{API}/vehicles/", params).data["results"]
        }
        self.assertFalse({devuelto.plate, de_baja.plate} & plates({}))
        self.assertTrue({devuelto.plate, de_baja.plate} <= plates({"include_baja": "1"}))

    def test_report_include_stopped_and_retired(self):
        """`?include=` elige los cortes de la hoja de vehículos (sin él, los
        activos); la portada sigue contando solo los activos."""
        Vehicle.objects.create(plate="HSE-PAR", brand="a", model="b", state=VehicleState.BROKEN)
        Vehicle.objects.create(plate="HSE-DEV", brand="a", model="b", state=VehicleState.RETURNED)
        Vehicle.objects.create(plate="HSE-BAJ", brand="a", model="b", state=VehicleState.BAJA)
        url = reverse("reports")

        def hoja(include=None):
            params = {"kind": "hse", "fmt": "json"}
            if include is not None:
                params["include"] = include
            resp = self.client.get(url, params)
            self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
            resumen, vehiculos, _ = resp.data["tables"]
            return resumen, {fila[0] for fila in vehiculos["rows"]}

        resumen_base, base = hoja()
        self.assertTrue(base)
        self.assertFalse({"HSE-PAR", "HSE-DEV", "HSE-BAJ"} & base)
        # `include` es la lista exacta: sin «active», los activos se van.
        _, parados = hoja("stopped")
        self.assertEqual(parados, {"HSE-PAR"})
        _, con_activos = hoja("active,stopped")
        self.assertEqual(con_activos, base | {"HSE-PAR"})
        resumen_todo, todo = hoja("active,stopped,retired")
        self.assertTrue({"HSE-PAR", "HSE-DEV", "HSE-BAJ"} <= todo)
        resumen_fuera, fuera = hoja("retired")
        self.assertEqual(fuera, {"HSE-DEV", "HSE-BAJ"})
        resumen_nada, nada = hoja("none")
        self.assertEqual(nada, set())
        # La portada no cambia: habla de los que ruedan, estén o no en la hoja.
        for resumen in (resumen_todo, resumen_fuera, resumen_nada):
            self.assertEqual(resumen_base["rows"][0][1], resumen["rows"][0][1])
        # Un valor desconocido es un 400, no se ignora en silencio.
        resp = self.client.get(url, {"kind": "hse", "fmt": "json", "include": "zzz"})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class HseCannotWriteTests(HseFixtureMixin, APITestCase):
    """Cualquier método no seguro y cualquier acción POST: 403."""

    def setUp(self):
        self.build_fleet()
        self.client.force_authenticate(self.hse)

    def _forbidden(self, method, url, payload=None):
        resp = getattr(self.client, method)(url, payload or {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN, (method, url, resp.data))

    def test_vehicles(self):
        v = self.v2.pk
        self._forbidden(
            "post", f"{API}/vehicles/", {"plate": "HSE-0009", "brand": "a", "model": "b"}
        )
        self._forbidden("patch", f"{API}/vehicles/{v}/", {"brand": "z"})
        self._forbidden("delete", f"{API}/vehicles/{v}/")
        for action in (
            "notify",
            "remind",
            "notice-preview",
            "set-driver",
            "release-substitute",
            "return",
            "renew-insurance",
            "schedule-itv",
            "preview",
            "convert-to-fleet",
        ):
            with self.subTest(action=action):
                self._forbidden("post", f"{API}/vehicles/{v}/{action}/")
        self._forbidden("post", f"{API}/vehicles/bulk-create/", {"rows": []})
        # GET, pero es la antesala de `set-driver` y lista conductores: cerrado.
        self.assertEqual(
            self.client.get(f"{API}/vehicles/{v}/driver-candidates/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_incidents_and_alerts(self):
        self._forbidden(
            "post",
            f"{API}/incidents/",
            {"vehicle": self.v2.pk, "type": "breakdown", "date": "2026-08-01", "description": "x"},
        )
        self._forbidden("patch", f"{API}/incidents/{self.accident.pk}/", {"description": "y"})
        self._forbidden("delete", f"{API}/incidents/{self.accident.pk}/")
        for action in ("resolve", "report", "manage"):
            with self.subTest(action=action):
                self._forbidden("post", f"{API}/incidents/{self.accident.pk}/{action}/")
        self._forbidden("post", f"{API}/alerts/{self.alert_v2_insurance.pk}/resolve/")

    def test_documents(self):
        self._forbidden("post", f"{API}/documents/", {"vehicle": self.v2.pk, "type": "other"})
        self._forbidden("patch", f"{API}/documents/{self.doc_v2.pk}/", {"notes": "y"})
        self._forbidden("delete", f"{API}/documents/{self.doc_v2.pk}/")
        self._forbidden("post", f"{API}/documents/verify/", {"vehicle": self.v2.pk})
        self._forbidden("post", f"{API}/documents/{self.doc_v2.pk}/purge/")
        self._forbidden("post", f"{API}/document-deletion-requests/", {"document": self.doc_v2.pk})

    def test_readings_events_and_maintenance(self):
        self._forbidden(
            "post",
            f"{API}/km-readings/",
            {"vehicle": self.v2.pk, "reading_date": "2026-08-02", "km_reading": 200},
        )
        self._forbidden("post", f"{API}/km-readings/estimate/", {"months": 1})
        self._forbidden(
            "post",
            f"{API}/fuel-consumptions/",
            {"vehicle": self.v2.pk, "reading_date": "2026-08-02", "avg_consumption": "0.06"},
        )
        self._forbidden(
            "post",
            f"{API}/fuel-consumptions/add/",
            {"vehicle": self.v2.pk, "avg_consumption": "0.06"},
        )
        self._forbidden(
            "post",
            f"{API}/events/",
            {"vehicle": self.v2.pk, "event_type": "itv", "event_date": "2026-08-01"},
        )
        self._forbidden(
            "post",
            f"{API}/maintenance-plans/",
            {"vehicle": self.v3.pk, "name": "x", "every_months": 12},
        )
        self._forbidden("post", f"{API}/maintenance-plans/{self.plan.pk}/done/")
        self._forbidden("post", f"{API}/maintenance-programs/", {"name": "x", "every_months": 6})

    def test_contracts_invoices_links_and_people_periods(self):
        self._forbidden(
            "post",
            f"{API}/contracts/",
            {"vehicle": self.v3.pk, "start_date": "2026-01-01", "planned_end_date": "2027-01-01"},
        )
        self._forbidden(
            "post",
            f"{API}/invoices/",
            {"vehicle": self.v3.pk, "code": "F-9", "date": "2026-01-01", "amount": "1.00"},
        )
        self._forbidden("post", f"{API}/invoices/{self.invoice.pk}/allocate/", {"lines": []})
        self._forbidden(
            "post",
            f"{API}/assignments/",
            {"vehicle": self.v2.pk, "driver": self.driver.pk, "start_date": "2026-09-01"},
        )
        self._forbidden("post", f"{API}/assignments/propose/", {"vehicle": self.v2.pk})
        self._forbidden(
            "post",
            f"{API}/supervisor-periods/",
            {"vehicle": self.v2.pk, "supervisor": self.sup.pk, "start_date": "2026-09-01"},
        )
        self._forbidden(
            "post",
            f"{API}/vehicle-links/",
            {"main_vehicle": self.v1.pk, "substitute_vehicle": self.v4.pk, "reason": "breakdown"},
        )
        self._forbidden("post", f"{API}/vehicle-usages/set/", {"vehicle": self.v2.pk, "items": []})


class HseClosedDoorsTests(HseFixtureMixin, APITestCase):
    """Ni leer: personas, Ajustes, erratas, bandejas."""

    def setUp(self):
        self.build_fleet()
        self.client.force_authenticate(self.hse)

    def test_everything_else_is_403(self):
        for url in (
            f"{API}/auth/users/",
            f"{API}/auth/drivers/",
            f"{API}/countries/",
            f"{API}/brands/",
            f"{API}/workshops/",
            f"{API}/sites/",
            f"{API}/catalogs/",
            f"{API}/email-templates/",
            f"{API}/email-signatures/",
            f"{API}/email-logs/",
            f"{API}/notification-schedules/",
            f"{API}/vehicle-requests/",
            f"{API}/document-deletion-requests/",
            f"{API}/driver-change-requests/",
            f"{API}/profile-change-requests/",
            f"{API}/erratas/",
            f"{API}/erratas/items/",
            f"{API}/vehicle-usages/",
            f"{API}/google/picker-config/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)
        for url in (f"{API}/erratas/restore/", f"{API}/erratas/purge/"):
            with self.subTest(url=url):
                self.assertEqual(
                    self.client.post(url, {}, format="json").status_code,
                    status.HTTP_403_FORBIDDEN,
                )

    def test_inactive_rows_stay_hidden(self):
        """`?include_inactive=1` es de gestión: HSE no ve lo que está en erratas.

        Se comprueba sobre las LECTURAS, que es de lo poco que sigue leyendo.
        """
        self.reading.deactivate(by=self.admin, reason="errata")
        resp = self.client.get(f"{API}/km-readings/", {"include_inactive": "1"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.reading.pk, self.ids(resp))


class HseBinaryTests(HseFixtureMixin, APITestCase):
    """Ningún archivo: los documentos no están en la vista de HSE."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = override_settings(MEDIA_ROOT=self.tmp.name)
        self.media.enable()
        self.addCleanup(self.media.disable)
        self.build_fleet()
        self.con_archivo = Document.objects.create(
            vehicle=self.v2,
            type="damage_photos",
            file=SimpleUploadedFile("dano.jpg", b"coche", content_type="application/octet-stream"),
        )
        self.personal_con_archivo = Document.objects.create(
            user=self.driver,
            type="driving_license",
            expiry_date=date(2030, 1, 1),
            file=SimpleUploadedFile(
                "carnet.jpg", b"persona", content_type="application/octet-stream"
            ),
        )
        self.client.force_authenticate(self.hse)

    def test_no_document_binary_at_all(self):
        """Ni el del coche: el endpoint es de `DocumentViewSet`, que ya no es suyo."""
        for name in ("document-preview", "document-download"):
            for doc in (self.con_archivo, self.personal_con_archivo):
                with self.subTest(name=name, doc=doc.pk):
                    resp = self.client.get(reverse(name, args=[doc.pk]))
                    self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(DEBUG=False)
    def test_media_follows_the_same_rule(self):
        """Con la URL en la mano tampoco: `/media` lee `readable_documents`."""
        for doc in (self.con_archivo, self.personal_con_archivo):
            with self.subTest(doc=doc.pk):
                resp = self.client.get(f"/media/{doc.file.name}")
                self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)


@override_settings(FLEET_KM_WINDOW_START=0)
class HseCombinedRolesTests(HseFixtureMixin, APITestCase):
    """Los roles se suman, y la lectura de HSE no se cuela en la escritura.

    Con la ventana N8a apagada: aquí se prueban PERMISOS, y con ella puesta el
    alta de una lectura fallaba por el día del mes (del 1 al 19) y el test
    pasaba o no según el día en que se ejecutara.
    """

    def setUp(self):
        self.build_fleet()

    def test_admin_plus_hse_keeps_admin(self):
        self.client.force_authenticate(self.admin_hse)
        resp = self.client.patch(f"{API}/vehicles/{self.v2.pk}/", {"brand": "z"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        # Ve también los documentos personales y el informe de usuarios.
        self.assertIn(self.doc_personal.pk, self.ids(self.client.get(f"{API}/documents/")))
        self.assertEqual(
            self.client.get(reverse("reports"), {"kind": "users", "fmt": "csv"}).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(self.client.get(f"{API}/auth/users/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(f"{API}/countries/").status_code, status.HTTP_200_OK)
        resp = self.client.post(
            f"{API}/alerts/{self.alert_v2_insurance.pk}/resolve/", {"note": "ok"}, format="json"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

    def test_driver_plus_hse_reads_all_and_writes_only_its_car(self):
        self.client.force_authenticate(self.driver_hse)
        listado = self.client.get(f"{API}/vehicles/")
        self.assertEqual(self.ids(listado), {self.v1.pk, self.v2.pk, self.v3.pk, self.v4.pk})
        # Anota en SU coche…
        mio = self.client.post(
            f"{API}/fuel-consumptions/add/",
            {"vehicle": self.v3.pk, "avg_consumption": "0.05"},
            format="json",
        )
        self.assertEqual(mio.status_code, status.HTTP_201_CREATED, mio.data)
        mio = self.client.post(
            f"{API}/km-readings/",
            {"vehicle": self.v3.pk, "reading_date": "2026-08-02", "km_reading": 10},
            format="json",
        )
        self.assertEqual(mio.status_code, status.HTTP_201_CREATED, mio.data)
        # …y en el de otro, no, aunque lo lea.
        ajeno = self.client.post(
            f"{API}/fuel-consumptions/add/",
            {"vehicle": self.v1.pk, "avg_consumption": "0.05"},
            format="json",
        )
        self.assertEqual(ajeno.status_code, status.HTTP_403_FORBIDDEN)
        ajeno = self.client.post(
            f"{API}/km-readings/",
            {"vehicle": self.v1.pk, "reading_date": "2026-08-02", "km_reading": 10},
            format="json",
        )
        self.assertEqual(ajeno.status_code, status.HTTP_403_FORBIDDEN)
        ajeno = self.client.post(
            f"{API}/incidents/",
            {"vehicle": self.v1.pk, "type": "breakdown", "date": "2026-08-01", "description": "x"},
            format="json",
        )
        self.assertEqual(ajeno.status_code, status.HTTP_403_FORBIDDEN)
        # Los documentos personales de otros siguen fuera; los suyos, dentro.
        propio = Document.objects.create(user=self.driver_hse, type="other")
        docs = self.ids(self.client.get(f"{API}/documents/"))
        self.assertIn(propio.pk, docs)
        self.assertNotIn(self.doc_personal.pk, docs)

    def test_supervisor_plus_hse_cannot_decide_change_requests_outside_its_group(self):
        """La propuesta de cambios al parte de un coche de OTRO grupo ni se
        lee (fuera de su pantalla, HSE no añade nada) ni se decide: aplicarla
        escribiría en la incidencia ajena."""
        from fleet.models import IncidentChangeRequest

        propuesta = IncidentChangeRequest.objects.create(
            incident=self.accident, requested_by=self.admin, changes={"description": "z"}
        )
        self.client.force_authenticate(self.sup_hse)
        visibles = self.ids(self.client.get(f"{API}/incident-change-requests/"))
        self.assertNotIn(propuesta.pk, visibles)
        resp = self.client.post(
            f"{API}/incident-change-requests/{propuesta.pk}/resolve/",
            {"decision": "done"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)
        self.accident.refresh_from_db()
        self.assertNotEqual(self.accident.description, "z")

    def test_supervisor_plus_hse_reads_the_fleet_only_in_its_screen(self):
        """Fuera de los cuatro endpoints de HSE, el rol no añade nada: en
        alertas, incidencias o contratos un supervisor+hse ve su grupo, y el
        seguro sigue siendo del admin (X1)."""
        self.client.force_authenticate(self.sup_hse)
        self.assertEqual(
            self.ids(self.client.get(f"{API}/vehicles/")),
            {self.v1.pk, self.v2.pk, self.v3.pk, self.v4.pk},
        )
        alertas = self.ids(self.client.get(f"{API}/alerts/"))
        self.assertEqual(alertas, {self.alert_v3.pk})
        self.assertNotIn(self.accident.pk, self.ids(self.client.get(f"{API}/incidents/")))
        fuera = self.client.post(f"{API}/alerts/{self.alert_v1.pk}/resolve/", {}, format="json")
        self.assertEqual(fuera.status_code, status.HTTP_404_NOT_FOUND)
        dentro = self.client.post(f"{API}/alerts/{self.alert_v3.pk}/resolve/", {}, format="json")
        self.assertEqual(dentro.status_code, status.HTTP_200_OK, dentro.data)
        # Tampoco edita ni resuelve lo de otros coches por otras puertas.
        self.assertEqual(
            self.client.patch(
                f"{API}/incidents/{self.accident.pk}/", {"description": "y"}, format="json"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.post(
                f"{API}/vehicles/{self.v2.pk}/notify/", {"message": "x"}, format="json"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        # Y las bandejas siguen siendo las de su grupo, no las de la flota.
        self.assertEqual(self.client.get(f"{API}/vehicle-requests/").data["count"], 0)
