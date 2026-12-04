"""GAP-1…GAP-8 (menos GAP-5): lo que el levantamiento HSE pedía y faltaba.

Ver ANALISIS_GAP.md. Cubre: el catálogo de combustibles y su denormalizado en
el vehículo (GAP-1), la serie mensual de consumo con su informe (GAP-2), la
tarjeta por vehículo (GAP-3), la sede y su evento de cambio (GAP-4), el tipo de
incidencia «neumáticos» (GAP-6), la devolución guiada (GAP-7) y las alertas de
mantenimiento preventivo (GAP-8).
"""

import io
from datetime import date, timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import Role
from fleet.models import (
    Alert,
    Assignment,
    Contract,
    Event,
    FuelConsumption,
    FuelType,
    KmReading,
    MaintenancePlan,
    Site,
    Vehicle,
    Workshop,
)
from fleet.models.enums import (
    AlertLevel,
    AlertStatus,
    AlertType,
    AssignmentStatus,
    EventType,
    IncidentPriority,
    IncidentType,
    VehicleState,
)
from fleet.services import alerts, metrics

from .helpers import make_user


class FuelCatalogTests(APITestCase):
    """GAP-1: el combustible es un catálogo y el texto se denormaliza."""

    def setUp(self):
        self.admin = make_user("gap-admin", Role.ADMIN)
        self.client.force_authenticate(self.admin)

    def test_fuel_ref_fills_the_legacy_text(self):
        diesel = FuelType.objects.create(name="Diésel (B7)")
        resp = self.client.post(
            reverse("vehicle-list"),
            {"plate": "GAP-0001", "brand": "Seat", "model": "León", "fuel_ref": diesel.pk},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        vehicle = Vehicle.objects.get(plate="GAP-0001")
        self.assertEqual(vehicle.fuel, "Diésel (B7)")
        self.assertEqual(vehicle.fuel_ref, diesel)

    def test_free_text_fuel_still_works(self):
        """Como la marca: el texto vale sin catálogo (datos legados/importes)."""
        resp = self.client.post(
            reverse("vehicle-list"),
            {"plate": "GAP-0002", "brand": "Seat", "model": "León", "fuel": "Biogás"},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(Vehicle.objects.get(plate="GAP-0002").fuel, "Biogás")

    def test_duplicate_name_is_rejected_case_insensitively(self):
        FuelType.objects.create(name="Gasolina")
        resp = self.client.post(reverse("fueltype-list"), {"name": "GASOLINA"})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)

    def test_inactive_name_returns_409_with_context(self):
        viejo = FuelType.objects.create(name="Queroseno")
        viejo.deactivate(by=self.admin, reason="no aplica")
        resp = self.client.post(reverse("fueltype-list"), {"name": "queroseno"})
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT, resp.data)
        self.assertEqual(resp.data["code"], "inactive_conflict")
        self.assertEqual(resp.data["context"]["kind"], "fuel-types")

    def test_bundle_includes_fuel_types_and_sites(self):
        FuelType.objects.create(name="GLP")
        Site.objects.create(name="Oficina Almería")
        resp = self.client.get(reverse("catalogs-bundle"))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        # El PHEV lo da de alta la migración 0102 en todos los despliegues.
        self.assertEqual(
            sorted(f["name"] for f in resp.data["fuel-types"]),
            ["GLP", "Gasolina - Híbrido enchufable (PHEV)"],
        )
        self.assertEqual([x["name"] for x in resp.data["sites"]], ["Oficina Almería"])


class FuelCardTests(APITestCase):
    """GAP-3: la tarjeta de combustible es un atributo del vehículo."""

    def test_fuel_card_roundtrip(self):
        admin = make_user("card-admin", Role.ADMIN)
        self.client.force_authenticate(admin)
        resp = self.client.post(
            reverse("vehicle-list"),
            {"plate": "GAP-0003", "brand": "Seat", "model": "León", "fuel_card": True},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertTrue(resp.data["fuel_card"])
        vehicle_id = resp.data["id"]
        resp = self.client.patch(reverse("vehicle-detail", args=[vehicle_id]), {"fuel_card": False})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertFalse(Vehicle.objects.get(pk=vehicle_id).fuel_card)


class SiteTests(APITestCase):
    """GAP-4: la sede vive en el vehículo y cambiarla deja su evento."""

    def setUp(self):
        self.admin = make_user("site-admin", Role.ADMIN)
        self.client.force_authenticate(self.admin)
        self.almeria = Site.objects.create(name="Oficina Almería")
        self.madrid = Site.objects.create(name="Oficina Madrid")
        self.vehicle = Vehicle.objects.create(plate="GAP-SITE", brand="a", model="b")

    def _patch_site(self, value):
        return self.client.patch(reverse("vehicle-detail", args=[self.vehicle.pk]), {"site": value})

    def test_site_change_emits_location_change_event(self):
        self.assertEqual(self._patch_site(self.almeria.pk).status_code, status.HTTP_200_OK)
        resp = self._patch_site(self.madrid.pk)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["site_display"], "Oficina Madrid")
        eventos = Event.objects.filter(
            vehicle=self.vehicle, event_type=EventType.LOCATION_CHANGE
        ).order_by("id")
        self.assertEqual(eventos.count(), 2)  # sin sede → Almería, Almería → Madrid
        ultimo = eventos.last().location_change
        self.assertEqual(ultimo.old_location, "Oficina Almería")
        self.assertEqual(ultimo.new_location, "Oficina Madrid")

    def test_same_site_does_not_emit(self):
        self._patch_site(self.almeria.pk)
        Event.objects.filter(event_type=EventType.LOCATION_CHANGE).delete()
        self._patch_site(self.almeria.pk)
        self.assertFalse(Event.objects.filter(event_type=EventType.LOCATION_CHANGE).exists())


class FuelConsumptionTests(APITestCase):
    """GAP-2: anotaciones del consumo medio (ordenador de a bordo), acotadas y
    con su informe. Ni litros, ni importe, ni origen: la serie mensual se retiró."""

    def setUp(self):
        self.admin = make_user("fuel-admin", Role.ADMIN)
        self.supervisor = make_user("fuel-sup", Role.SUPERVISOR)
        self.mio = Vehicle.objects.create(
            plate="FUEL-1", brand="a", model="b", supervisor=self.supervisor
        )
        self.ajeno = Vehicle.objects.create(plate="FUEL-2", brand="a", model="b")

    def _driver(self, username="fuel-driver"):
        driver = make_user(username, Role.DRIVER)
        Assignment.objects.create(
            vehicle=self.mio,
            driver=driver,
            start_date=date(2026, 1, 1),
            status=AssignmentStatus.ACCEPTED,
        )
        return driver

    def _reading(self, vehicle, when, value):
        return FuelConsumption.objects.create(
            vehicle=vehicle, reading_date=when, avg_consumption=Decimal(value)
        )

    def test_driver_crud_create_is_management_only(self):
        """R3-38: el conductor anota por `add/`; el POST del CRUD genérico (con
        la fecha libre) queda para gestión."""
        self.client.force_authenticate(self._driver())
        resp = self.client.post(
            reverse("fuelconsumption-list"),
            {"vehicle": self.mio.pk, "reading_date": "2026-07-01", "avg_consumption": "6.5"},
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN, resp.data)
        # Su camino: `add/`, que anota lo de hoy si no se dice otra fecha.
        resp = self.client.post(
            reverse("fuelconsumption-add"), {"vehicle": self.mio.pk, "avg_consumption": "6.5"}
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["reading_date"], timezone.localdate().isoformat())
        self.assertEqual(resp.data["avg_consumption"], "6.50")
        self.assertNotIn("liters", resp.data)
        self.assertNotIn("amount", resp.data)
        self.assertNotIn("source", resp.data)

    def test_reading_keeps_its_day_and_several_per_vehicle_are_fine(self):
        """Cada anotación es una fila con su DÍA: dos del mismo día son dos
        lecturas (la serie mensual con un mes único por coche ya no existe)."""
        self.client.force_authenticate(self.admin)
        for value in ("6.80", "7.10"):
            resp = self.client.post(
                reverse("fuelconsumption-list"),
                {"vehicle": self.mio.pk, "reading_date": "2026-07-15", "avg_consumption": value},
            )
            self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
            self.assertEqual(resp.data["reading_date"], "2026-07-15")
        self.assertEqual(FuelConsumption.objects.filter(vehicle=self.mio).count(), 2)

    def test_future_date_and_negative_value_are_rejected(self):
        self.client.force_authenticate(self.admin)
        futuro = timezone.localdate() + timedelta(days=1)
        resp = self.client.post(
            reverse("fuelconsumption-list"),
            {"vehicle": self.mio.pk, "reading_date": futuro.isoformat(), "avg_consumption": "6"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        self.assertIn("reading_date", resp.data["errors"])
        resp = self.client.post(
            reverse("fuelconsumption-list"),
            {"vehicle": self.mio.pk, "reading_date": "2026-07-01", "avg_consumption": "-1"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        self.assertIn("avg_consumption", resp.data["errors"])

    def test_supervisor_reads_and_writes_only_their_scope(self):
        """El consumo también se apunta en campo: la gestión escribe SU ámbito."""
        self._reading(self.mio, date(2026, 6, 1), "6.8")
        self._reading(self.ajeno, date(2026, 6, 1), "9")
        self.client.force_authenticate(self.supervisor)
        resp = self.client.get(reverse("fuelconsumption-list"))
        self.assertEqual([r["vehicle_plate"] for r in resp.data["results"]], ["FUEL-1"])
        resp = self.client.post(
            reverse("fuelconsumption-list"),
            {"vehicle": self.mio.pk, "reading_date": "2026-05-01", "avg_consumption": "7"},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        # Fuera de su grupo, no (SEC1).
        resp = self.client.post(
            reverse("fuelconsumption-list"),
            {"vehicle": self.ajeno.pk, "reading_date": "2026-05-01", "avg_consumption": "7"},
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_driver_cannot_add_outside_scope_nor_edit_a_reading(self):
        driver = self._driver("fuel-driver2")
        fila = self._reading(self.mio, timezone.localdate(), "6.9")
        self.client.force_authenticate(driver)
        # Coche ajeno: fuera de su ámbito (SEC1).
        resp = self.client.post(
            reverse("fuelconsumption-add"), {"vehicle": self.ajeno.pk, "avg_consumption": "6"}
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        # Append-only, como en las lecturas de km (SEC4): corregir es de gestión.
        url = reverse("fuelconsumption-detail", args=[fila.pk])
        self.assertEqual(
            self.client.patch(url, {"avg_consumption": "1"}).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.delete(url).status_code, status.HTTP_403_FORBIDDEN)

    def test_driver_reading_date_is_bounded_to_recent_months(self):
        """R4-08: la fecha del conductor cubre el desfase offline y lo mirado
        ayer (mes en curso o anterior), no la reescritura de meses históricos —
        eso es de gestión, por el CRUD (R3-38)."""
        self.client.force_authenticate(self._driver("fuel-driver3"))
        url = reverse("fuelconsumption-add")
        today = timezone.localdate()
        previous_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        old_day = previous_month - timedelta(days=1)
        resp = self.client.post(
            url,
            {"vehicle": self.mio.pk, "avg_consumption": "6", "reading_date": old_day.isoformat()},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        resp = self.client.post(
            url,
            {
                "vehicle": self.mio.pk,
                "avg_consumption": "6",
                "reading_date": previous_month.isoformat(),
            },
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["reading_date"], previous_month.isoformat())
        # La gestión no está acotada: anota cualquier día pasado.
        self.client.force_authenticate(self.admin)
        resp = self.client.post(
            url,
            {"vehicle": self.mio.pk, "avg_consumption": "6", "reading_date": old_day.isoformat()},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)

    def test_add_rejects_bad_values(self):
        self.client.force_authenticate(self.admin)
        url = reverse("fuelconsumption-add")
        self.assertEqual(
            self.client.post(url, {"vehicle": self.mio.pk, "avg_consumption": "-1"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(url, {"vehicle": self.mio.pk}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        futuro = timezone.localdate() + timedelta(days=1)
        self.assertEqual(
            self.client.post(
                url,
                {
                    "vehicle": self.mio.pk,
                    "avg_consumption": "6",
                    "reading_date": futuro.isoformat(),
                },
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(
                url, {"vehicle": self.mio.pk, "avg_consumption": "6", "reading_date": "ayer"}
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        # Un vehículo que no es ni un número: error de campo, no un 500.
        self.assertEqual(
            self.client.post(url, {"vehicle": "no-soy-un-id", "avg_consumption": "6"}).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_summary_and_list_expose_the_latest_reading(self):
        """El KPI de la ficha y la columna de gestión leen la ÚLTIMA anotación."""
        today = timezone.localdate()
        self._reading(self.mio, today - timedelta(days=1), "6.8")
        self._reading(self.mio, today - timedelta(days=30), "9.5")  # más vieja: no manda
        resumen = metrics.vehicle_summary(self.mio)
        # Cadena con 2 decimales, igual que en el listado y en la propia serie.
        self.assertEqual(resumen["fuel_avg_consumption"], "6.80")
        self.assertEqual(resumen["fuel_avg_date"], today - timedelta(days=1))
        self.assertIsNone(metrics.vehicle_summary(self.ajeno)["fuel_avg_consumption"])
        self.assertIsNone(metrics.vehicle_summary(self.ajeno)["fuel_avg_date"])

        self.client.force_authenticate(self.admin)
        resp = self.client.get(reverse("vehicle-list"))
        fila = next(v for v in resp.data["results"] if v["plate"] == "FUEL-1")
        self.assertEqual(fila["fuel_avg_consumption"], "6.80")
        self.assertEqual(fila["fuel_avg_date"], (today - timedelta(days=1)).isoformat())

    def test_fuel_report_lists_readings_and_respects_the_vehicle_filter(self):
        from fleet.services import reports

        self._reading(self.mio, date(2026, 6, 14), "6.8")
        self._reading(self.ajeno, date(2026, 6, 1), "9")
        [(titulo, headers, rows)] = reports.build_report("fuel", self.admin)
        self.assertEqual(titulo, "Consumo de combustible")
        self.assertEqual(headers, ["Vehículo", "Fecha", "Consumo medio real (l/100km o kWh/100km)"])
        self.assertNotIn("Importe", headers)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "2026-06-14")  # con día, no el mes
        [(_, _, rows)] = reports.build_report(
            "fuel", self.admin, filters={"vehicle": str(self.mio.pk)}
        )
        self.assertEqual([r[0] for r in rows], ["FUEL-1"])


class TiresIncidentTests(APITestCase):
    """GAP-6: el cambio de neumáticos ya se puede registrar."""

    def test_tires_incident_is_accepted(self):
        admin = make_user("tires-admin", Role.ADMIN)
        vehicle = Vehicle.objects.create(plate="TIRES-1", brand="a", model="b")
        self.client.force_authenticate(admin)
        resp = self.client.post(
            reverse("incident-list"),
            {
                "vehicle": vehicle.pk,
                "type": IncidentType.TIRES,
                "date": "2026-08-01",
                "description": "Cambio de los cuatro neumáticos",
            },
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["type"], "tires")


class BreakdownLaunchFlowTests(APITestCase):
    """Lanzar una avería desde la app de campo: el taller se elige al lanzar.

    El modal pasa (con animación) de los datos de la avería a la GESTIÓN, donde
    el desplegable sale del catálogo `Workshop` (sin estaciones de ITV) y el
    alta viaja con `details.management.workshop` ya decidido.
    """

    def setUp(self):
        self.driver = make_user("brk-driver", Role.DRIVER)
        self.vehicle = Vehicle.objects.create(plate="BRK-1", brand="a", model="b")
        Assignment.objects.create(
            vehicle=self.vehicle,
            driver=self.driver,
            start_date=date(2026, 1, 1),
            status=AssignmentStatus.ACCEPTED,
        )
        Workshop.objects.create(name="Talleres Norte")
        self.client.force_authenticate(self.driver)

    def test_driver_reads_the_workshop_catalog_but_cannot_write_it(self):
        resp = self.client.get(reverse("workshop-list"))
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual([w["name"] for w in resp.data["results"]], ["Talleres Norte"])
        resp = self.client.post(reverse("workshop-list"), {"name": "Talleres Pirata"})
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_with_workshop_lands_in_management_details(self):
        """La gestión del lanzamiento (taller, cita, coste) viaja en el alta."""
        resp = self.client.post(
            reverse("incident-list"),
            {
                "vehicle": self.vehicle.pk,
                "type": IncidentType.BREAKDOWN,
                "date": "2026-08-26",
                "description": "No arranca.",
                "cost": "95.50",
                "details": {
                    "management": {
                        "workshop": "Talleres Norte",
                        "appointment_at": "2026-09-02T10:30",
                    }
                },
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["details"]["management"]["workshop"], "Talleres Norte")
        self.assertEqual(resp.data["details"]["management"]["appointment_at"], "2026-09-02T10:30")
        self.assertEqual(resp.data["cost"], "95.50")

    def test_create_without_workshop_is_fine(self):
        """La avería se puede comunicar sin taller: la gestión llega después."""
        resp = self.client.post(
            reverse("incident-list"),
            {"vehicle": self.vehicle.pk, "type": IncidentType.BREAKDOWN, "description": "Ruido."},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["status"], "open")

    def test_general_incident_type_is_accepted(self):
        """El modal de incidencia ofrece «General»: solicitudes que quizá no
        tienen que ver con el vehículo (quedan ligadas al coche de la tarjeta)."""
        resp = self.client.post(
            reverse("incident-list"),
            {
                "vehicle": self.vehicle.pk,
                "type": IncidentType.GENERAL,
                "description": "Necesito la tarjeta de combustible.",
            },
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["type_display"], "Petición general")

    def test_priority_is_chosen_by_whoever_opens_the_incident(self):
        """La prioridad la decide quien abre la petición (la alerta, en cambio,
        calcula su nivel por la fecha). Sin indicarla queda «Moderada»."""
        resp = self.client.post(
            reverse("incident-list"),
            {
                "vehicle": self.vehicle.pk,
                "type": IncidentType.BREAKDOWN,
                "priority": IncidentPriority.CRITICAL,
                "description": "Sin frenos: el coche no se puede mover.",
            },
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["priority"], "critical")
        self.assertEqual(resp.data["priority_display"], "Crítica")

        # Por defecto, moderada: lo registrado sin pensarlo no entra como crítico.
        default = self.client.post(
            reverse("incident-list"),
            {"vehicle": self.vehicle.pk, "type": IncidentType.GENERAL, "description": "Duda."},
        )
        self.assertEqual(default.status_code, status.HTTP_201_CREATED, default.data)
        self.assertEqual(default.data["priority"], "moderate")

        # Y se filtra por ella (columna del listado de gestión).
        listed = self.client.get(reverse("incident-list"), {"priority": "critical"})
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertEqual([row["id"] for row in listed.data["results"]], [resp.data["id"]])


class MaintenancePlanTests(APITestCase):
    """GAP-8: planes y sus alertas."""

    def setUp(self):
        self.admin = make_user("maint-admin", Role.ADMIN)
        self.vehicle = Vehicle.objects.create(
            plate="MANT-1", brand="a", model="b", state=VehicleState.ACTIVE
        )
        self.client.force_authenticate(self.admin)

    def test_plan_needs_at_least_one_cycle(self):
        resp = self.client.post(
            reverse("maintenanceplan-list"),
            {"vehicle": self.vehicle.pk, "name": "Revisión"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        self.assertIn("every_km", resp.data["errors"])

    def test_each_cycle_needs_its_anchor(self):
        resp = self.client.post(
            reverse("maintenanceplan-list"),
            {"vehicle": self.vehicle.pk, "name": "Revisión", "every_months": 12},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        self.assertIn("last_done_date", resp.data["errors"])

    def test_summary_exposes_next_maintenance_date(self):
        """El summary (single y bulk) lleva el vencimiento más cercano (GAP-8)."""
        # Plan a 18 meses: la anual obligatoria lo recorta a 12.
        MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revisión general",
            every_months=18,
            last_done_date=date(2026, 1, 10),
        )
        # Un segundo plan más cercano manda sobre el anterior.
        MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revisión de frenos",
            every_months=6,
            last_done_date=date(2026, 3, 1),
        )
        summary = metrics.vehicle_summary(self.vehicle)
        self.assertEqual(summary["next_maintenance_date"], date(2026, 9, 1))
        rows = {r["vehicle"]: r for r in metrics.vehicle_summaries(self.admin)}
        self.assertEqual(rows[self.vehicle.pk]["next_maintenance_date"], date(2026, 9, 1))
        # Sin plan anclado por FECHA (solo km) no hay vencimiento que enseñar.
        otro = Vehicle.objects.create(
            plate="MANT-2", brand="a", model="b", state=VehicleState.ACTIVE
        )
        MaintenancePlan.objects.create(vehicle=otro, name="Solo km", every_km=10000, last_done_km=0)
        self.assertIsNone(metrics.vehicle_summary(otro)["next_maintenance_date"])

    def test_overdue_by_date_raises_a_critical_alert(self):
        MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revisión general",
            every_months=12,
            last_done_date=timezone.localdate() - timedelta(days=400),
        )
        created = alerts.check_maintenance()
        self.assertEqual(created, 1)
        alerta = self.vehicle.alerts.get()
        self.assertEqual(alerta.type, "maintenance_due")
        self.assertEqual(alerta.level, AlertLevel.CRITICAL)
        # Idempotente: la misma pasada no duplica (dedup_key).
        self.assertEqual(alerts.check_maintenance(), 0)

    def test_km_cycle_warns_inside_the_margin_and_escalates_on_target(self):
        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle, name="Cambio de aceite", every_km=10000, last_done_km=0
        )
        KmReading.objects.create(
            vehicle=self.vehicle, reading_date=timezone.localdate(), km_reading=9500
        )
        self.assertEqual(alerts.check_maintenance(), 1)
        aviso = self.vehicle.alerts.get()
        self.assertEqual(aviso.level, AlertLevel.WARNING)
        # Al superar el objetivo escala EL MISMO aviso: es el mismo servicio y
        # el mismo ciclo, así que no se abre otro (antes quedaban los dos: el
        # de «quedan 500 km» y el de «superado el objetivo»).
        KmReading.objects.create(
            vehicle=self.vehicle, reading_date=timezone.localdate(), km_reading=10200
        )
        self.assertEqual(alerts.check_maintenance(), 0)
        aviso.refresh_from_db()
        self.assertEqual(self.vehicle.alerts.count(), 1)
        self.assertEqual(aviso.level, AlertLevel.CRITICAL)
        self.assertIn("superado el objetivo de 10000 km", aviso.message)
        self.assertEqual(aviso.dedup_key, f"maintenance:{plan.pk}:-:10000")

    def test_both_cycles_speak_in_ONE_alert_and_the_km_lead(self):
        """Por fecha y por km es el MISMO servicio: un aviso, no dos.

        Mandan los km (el coche se revisa por lo que ha rodado), así que van
        delante; la fecha se suma detrás. Antes salían dos alertas idénticas en
        la bandeja —una crítica por km y otra de aviso por fecha— y había que
        resolver las dos.
        """
        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revisión general",
            every_months=12,
            every_km=10000,
            last_done_date=timezone.localdate() - timedelta(days=358),  # toca en 7 días
            last_done_km=0,
        )
        KmReading.objects.create(
            vehicle=self.vehicle, reading_date=timezone.localdate(), km_reading=10500
        )
        self.assertEqual(alerts.check_maintenance(), 1)
        alerta = self.vehicle.alerts.get()
        # Los km primero y la fecha detrás, en la misma frase.
        self.assertIn("superado el objetivo de 10000 km (odómetro: 10500 km)", alerta.message)
        self.assertIn("y, por fecha, toca en 7 día(s)", alerta.message)
        # El peor de los dos niveles, y la fecha viaja para que se vea el «Vence».
        self.assertEqual(alerta.level, AlertLevel.CRITICAL)
        self.assertEqual(alerta.due_date, alerts.plan_due_date(plan))

    def test_the_old_split_alerts_are_folded_into_the_current_one(self):
        """Lo que quedó abierto del reparto anterior se cierra solo.

        Si no, un aviso con la clave vieja se quedaba en la bandeja para
        siempre: nada lo cierra salvo resolverlo o registrar el mantenimiento.
        """
        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle, name="Cambio de aceite", every_km=10000, last_done_km=0
        )
        vieja = Alert.objects.create(
            vehicle=self.vehicle,
            type=AlertType.MAINTENANCE_DUE,
            level=AlertLevel.WARNING,
            message="Cambio de aceite: quedan 500 km para el objetivo de 10000 km.",
            dedup_key=f"maintenance:{plan.pk}:10000:km-due",
        )
        KmReading.objects.create(
            vehicle=self.vehicle, reading_date=timezone.localdate(), km_reading=10200
        )
        self.assertEqual(alerts.check_maintenance(), 1)
        vieja.refresh_from_db()
        self.assertEqual(vieja.status, AlertStatus.RESOLVED)
        self.assertIn("Unificada", vieja.resolution_note)
        self.assertEqual(
            self.vehicle.alerts.filter(status=AlertStatus.OPEN).count(), 1, "quedan dos avisos"
        )

    def test_healthy_plan_stays_quiet(self):
        MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revisión general",
            every_months=12,
            last_done_date=timezone.localdate() - timedelta(days=30),
        )
        self.assertEqual(alerts.check_maintenance(), 0)


class ReturnVehicleTests(APITestCase):
    """GAP-7: la devolución es UNA operación y calcula la penalización."""

    def setUp(self):
        self.admin = make_user("ret-admin", Role.ADMIN)
        self.driver = make_user("ret-driver", Role.DRIVER)
        self.vehicle = Vehicle.objects.create(
            plate="RET-1", brand="a", model="b", state=VehicleState.ACTIVE, km_start=10000
        )
        self.contract = Contract.objects.create(
            vehicle=self.vehicle,
            contract_number="C-RET-1",
            contract_km=40000,
            penalty_per_km=Decimal("0.07"),
            start_date=date(2024, 1, 1),
            planned_end_date=date(2027, 1, 1),
        )
        Assignment.objects.create(
            vehicle=self.vehicle,
            driver=self.driver,
            start_date=date(2024, 1, 1),
            status=AssignmentStatus.ACCEPTED,
        )
        KmReading.objects.create(
            vehicle=self.vehicle, reading_date=date(2026, 8, 1), km_reading=52000
        )
        self.url = reverse("vehicle-return-vehicle", args=[self.vehicle.pk])
        self.client.force_authenticate(self.admin)

    def test_full_return_in_one_call(self):
        resp = self.client.post(self.url, {"km_end": 53000, "reason": "Fin de renting"})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        # Exceso: 53000 − 10000 − 40000 = 3000 km → 3000 × 0.07 = 210.00 €.
        self.assertEqual(resp.data["overage_km"], 3000)
        self.assertEqual(resp.data["penalty_estimate"], "210.00")
        self.assertEqual(resp.data["assignments_finished"], 1)

        self.vehicle.refresh_from_db()
        # «Devuelto» y no «Baja»: devolver a la renting al acabar el contrato
        # no es lo mismo que dar de baja por un siniestro o una venta, y desde
        # que son dos estados el histórico lo distingue.
        self.assertEqual(self.vehicle.state, VehicleState.RETURNED)
        self.assertEqual(self.vehicle.km_end, 53000)
        self.contract.refresh_from_db()
        self.assertEqual(self.contract.end_date, timezone.localdate())
        asignacion = Assignment.objects.get(driver=self.driver)
        self.assertEqual(asignacion.status, AssignmentStatus.FINISHED)
        self.assertIsNotNone(asignacion.end_date)
        # R3-24: el cierre va fila a fila (no `queryset.update()`) — deja su
        # diff en la auditoría de campos.
        from auditlog.models import LogEntry

        cierre = (
            LogEntry.objects.get_for_object(asignacion)
            .filter(action=LogEntry.Action.UPDATE)
            .first()
        )
        self.assertIsNotNone(cierre)
        self.assertIn("status", cierre.changes)
        # Lectura final + evento de baja con el motivo.
        self.assertTrue(KmReading.objects.filter(vehicle=self.vehicle, km_reading=53000).exists())
        baja = Event.objects.filter(vehicle=self.vehicle, event_type=EventType.DEACTIVATION).last()
        self.assertIn("Fin de renting", baja.notes)

    def test_return_closes_links_and_resolves_alerts(self):
        """R3-04: la devolución cierra la sustitución activa y resuelve las alertas.

        Sin esto, devolver un principal cubierto dejaba al sustituto «cubriendo»
        un coche de baja (y devolver el sustituto, al principal bloqueado), y
        las alertas abiertas se quedaban en la bandeja para siempre (los
        chequeos excluyen la baja y nada más las cierra).
        """
        from fleet.models import Alert, VehicleLink
        from fleet.models.enums import AlertStatus, AlertType, LinkReason
        from fleet.selectors import active_link_covered_by

        sub = Vehicle.objects.create(plate="RET-SUB", brand="a", model="b", is_substitute=True)
        link = VehicleLink.objects.create(
            main_vehicle=self.vehicle,
            substitute_vehicle=sub,
            reason=LinkReason.BREAKDOWN,
            start_date=date(2026, 8, 1),
        )
        alerta = Alert.objects.create(
            dedup_key=f"itv_due:{self.vehicle.pk}:30",
            type=AlertType.ITV_DUE,
            level=AlertLevel.WARNING,
            vehicle=self.vehicle,
            message="ITV próxima",
        )
        resp = self.client.post(self.url, {"km_end": 53000})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["links_closed"], 1)
        self.assertEqual(resp.data["alerts_resolved"], 1)
        link.refresh_from_db()
        self.assertEqual(link.end_date, timezone.localdate())
        # El sustituto queda libre (ya no cubre a nadie)…
        self.assertIsNone(active_link_covered_by(sub))
        # …y la alerta queda resuelta con su motivo.
        alerta.refresh_from_db()
        self.assertEqual(alerta.status, AlertStatus.RESOLVED)
        self.assertIn("Devolución", alerta.resolution_note)

    def test_odometer_cannot_go_backwards(self):
        resp = self.client.post(self.url, {"km_end": 51000})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.state, VehicleState.ACTIVE)  # nada a medias

    def test_already_retired_is_rejected(self):
        self.vehicle.state = VehicleState.BAJA
        self.vehicle.save(update_fields=["state"])
        resp = self.client.post(self.url, {})
        # 400: el detalle SÍ resuelve los coches de baja (la ficha debe poder
        # abrirse — 2026-09-08), así que la devolución se rechaza con un error
        # explícito en vez de un 404 que escondía el motivo.
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_vehicle_already_returned_is_rejected_too(self):
        """Las DOS salidas cierran la puerta, no solo la baja: devolver dos
        veces el mismo coche volvería a cerrar un contrato ya cerrado."""
        self.vehicle.state = VehicleState.RETURNED
        self.vehicle.save(update_fields=["state"])
        resp = self.client.post(self.url, {})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_only_admin_can_return(self):
        supervisor = make_user("ret-sup", Role.SUPERVISOR)
        self.client.force_authenticate(supervisor)
        resp = self.client.post(self.url, {"km_end": 53000})
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_without_km_no_reading_is_created_but_the_rest_happens(self):
        resp = self.client.post(self.url, {})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertIsNone(resp.data["overage_km"])  # sin km final no hay exceso
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.state, VehicleState.RETURNED)
        self.assertEqual(
            KmReading.objects.filter(vehicle=self.vehicle).count(),
            1,  # solo la previa
        )


class MaintenanceDoneAndIncidentReportTests(APITestCase):
    """Acciones de campo del supervisor: plan realizado y parte de incidencia."""

    def setUp(self):
        self.supervisor = make_user("field-sup", Role.SUPERVISOR)
        self.vehicle = Vehicle.objects.create(
            plate="FIELD-1", brand="a", model="b", supervisor=self.supervisor
        )
        self.client.force_authenticate(self.supervisor)

    def test_done_rejects_a_future_date(self):
        """R4-02: una fecha futura reanclaría el ciclo hacia delante y
        silenciaría las alertas hasta entonces."""
        anchor = timezone.localdate() - timedelta(days=100)
        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle, name="Revisión", every_months=12, last_done_date=anchor
        )
        resp = self.client.post(
            reverse("maintenanceplan-done", args=[plan.pk]),
            {"date": (timezone.localdate() + timedelta(days=5)).isoformat()},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        plan.refresh_from_db()
        self.assertEqual(plan.last_done_date, anchor)  # nada a medias

    def test_done_reanchors_the_plan_and_resolves_open_alerts(self):
        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revision",
            every_months=12,
            every_km=10000,
            last_done_date=timezone.localdate() - timedelta(days=400),
            last_done_km=0,
        )
        KmReading.objects.create(
            vehicle=self.vehicle, reading_date=timezone.localdate(), km_reading=12500
        )
        # Vencida por FECHA y por KM: es el MISMO servicio, así que es UN aviso
        # (con los km delante y la fecha detrás), no uno por ciclo.
        self.assertEqual(alerts.check_maintenance(), 1)

        resp = self.client.post(reverse("maintenanceplan-done", args=[plan.pk]), {})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        plan.refresh_from_db()
        self.assertEqual(plan.last_done_date, timezone.localdate())
        self.assertEqual(plan.last_done_km, 12500)  # reancla a la ultima lectura
        self.assertEqual(resp.data["alerts_resolved"], 1)
        for alerta in self.vehicle.alerts.all():
            self.assertEqual(alerta.status, "resolved")
            self.assertEqual(alerta.resolved_by, self.supervisor)
        # Reanclado: la misma pasada del job ya no vuelve a avisar.
        self.assertEqual(alerts.check_maintenance(), 0)

    def test_done_with_cost_records_a_closed_maintenance_incident(self):
        """El coste del servicio queda como incidencia CERRADA (fecha y km del
        servicio) y la nota viaja al cierre de las alertas (resolution_note)."""
        from fleet.models import Incident

        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revision anual",
            every_months=12,
            last_done_date=timezone.localdate() - timedelta(days=400),
        )
        self.assertEqual(alerts.check_maintenance(), 1)
        resp = self.client.post(
            reverse("maintenanceplan-done", args=[plan.pk]),
            {"cost": "180.50", "note": "Cambio de aceite y filtros."},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

        incident = Incident.objects.get(vehicle=self.vehicle, type=IncidentType.MAINTENANCE)
        self.assertEqual(incident.status, "closed")
        self.assertEqual(incident.cost, Decimal("180.50"))
        self.assertEqual(incident.date, timezone.localdate())
        self.assertIn("Revision anual", incident.description)
        self.assertIn("Cambio de aceite y filtros.", incident.description)

        alerta = self.vehicle.alerts.get()
        self.assertEqual(alerta.status, "resolved")
        self.assertEqual(alerta.resolution_note, "Cambio de aceite y filtros.")

    def test_done_without_cost_still_leaves_a_closed_record(self):
        """2026-09-08: el servicio deja SIEMPRE registro (antes solo con coste,
        así que una revisión sin importe no dejaba rastro): una incidencia de
        mantenimiento CERRADA, con actor, ligada al plan y sin coste."""
        from fleet.models import Incident

        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revision",
            every_months=12,
            last_done_date=timezone.localdate() - timedelta(days=400),
        )
        resp = self.client.post(reverse("maintenanceplan-done", args=[plan.pk]), {})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        record = Incident.objects.get(vehicle=self.vehicle, type=IncidentType.MAINTENANCE)
        self.assertEqual(resp.data["incident"], record.pk)
        self.assertEqual(record.status, "closed")
        self.assertIsNone(record.cost)
        self.assertEqual(record.resolved_by, self.supervisor)
        self.assertEqual(record.details["maintenance_plan"], plan.pk)
        self.assertEqual(record.resolution_date, timezone.localdate())

    def test_done_rejects_an_invalid_cost(self):
        plan = MaintenancePlan.objects.create(
            vehicle=self.vehicle,
            name="Revision",
            every_months=12,
            last_done_date=timezone.localdate() - timedelta(days=400),
        )
        for bad in ("-5", "gratis"):
            resp = self.client.post(reverse("maintenanceplan-done", args=[plan.pk]), {"cost": bad})
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, bad)

    def test_done_is_scoped_and_management_only(self):
        ajeno = Vehicle.objects.create(plate="FIELD-2", brand="a", model="b")
        plan = MaintenancePlan.objects.create(
            vehicle=ajeno, name="Revision", every_months=12, last_done_date=date(2026, 1, 1)
        )
        resp = self.client.post(reverse("maintenanceplan-done", args=[plan.pk]), {})
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_lifecycle_manage_then_resolve(self):
        """Ciclo en tres fases: lanzar (crear) -> gestionar -> solucion."""
        from fleet.models import Incident

        incident = Incident.objects.create(
            vehicle=self.vehicle,
            type=IncidentType.BREAKDOWN,
            date=timezone.localdate() - timedelta(days=3),
            description="No arranca.",
        )
        # Lanzada: cuenta como abierta en el summary (marca de la tarjeta).
        self.assertEqual(metrics.vehicle_summary(self.vehicle)["open_incidents"], 1)

        # Fase 2 (gestión): ubicación preferente -> EN CURSO.
        resp = self.client.post(
            reverse("incident-manage", args=[incident.pk]),
            {"workshop_postal_code": "28001"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        incident.refresh_from_db()
        self.assertEqual(incident.status, "on_going")
        self.assertEqual(incident.workshop_postal_code, "28001")

        # Fase 3: la fecha de solución calcula el tiempo parado y CIERRA.
        # R3-41: `overcost` (el sobrecoste que pide la interfaz de gestión) se
        # guarda en la solución en vez de perderse en silencio.
        resp = self.client.post(
            reverse("incident-resolve", args=[incident.pk]),
            {
                "resolution_date": timezone.localdate().isoformat(),
                "observations": "Bateria fuera de garantia.",
                "overcost": "120.5",
            },
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        incident.refresh_from_db()
        self.assertEqual(incident.status, "closed")
        self.assertEqual(
            incident.details["resolution"]["resolution_date"],
            timezone.localdate().isoformat(),
        )
        self.assertEqual(incident.details["resolution"]["downtime_days"], 3)
        self.assertIn("garantia", incident.details["resolution"]["observations"])
        # `overcost` es alias legado de `cost`: va a la columna (y se espeja en el
        # JSON como `cost`), con actor y momento del cierre.
        self.assertEqual(str(incident.cost), "120.50")
        self.assertEqual(incident.details["resolution"]["cost"], "120.50")
        self.assertIsNotNone(incident.resolved_by)
        self.assertIsNotNone(incident.resolved_at)
        self.assertEqual(incident.resolution_date, timezone.localdate())
        # Cerrada: la marca de la tarjeta desaparece.
        self.assertEqual(metrics.vehicle_summary(self.vehicle)["open_incidents"], 0)

        # Tanto la gestión como la solución exigen sus datos mínimos.
        otra = Incident.objects.create(
            vehicle=self.vehicle, type=IncidentType.TIRES, date=timezone.localdate()
        )
        resp = self.client.post(reverse("incident-manage", args=[otra.pk]), {})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        resp = self.client.post(reverse("incident-resolve", args=[otra.pk]), {})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        # R3-41: un sobrecoste inválido tampoco cierra nada.
        resp = self.client.post(
            reverse("incident-resolve", args=[otra.pk]),
            {"resolution_date": timezone.localdate().isoformat(), "overcost": "-3"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        otra.refresh_from_db()
        self.assertNotEqual(otra.status, "closed")

    def test_report_appends_a_stamped_note_and_can_change_status(self):
        from fleet.models import Incident

        incident = Incident.objects.create(
            vehicle=self.vehicle, type=IncidentType.BREAKDOWN, description="No arranca."
        )
        resp = self.client.post(
            reverse("incident-report", args=[incident.pk]),
            {"text": "El taller confirma que es la bateria.", "status": "on_going"},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        incident.refresh_from_db()
        self.assertTrue(incident.description.startswith("No arranca."))
        self.assertIn("El taller confirma que es la bateria.", incident.description)
        self.assertIn(timezone.localdate().isoformat(), incident.description)
        self.assertIn("field-sup", incident.description)
        self.assertEqual(incident.status, "on_going")
        # Vacio -> 400.
        resp = self.client.post(reverse("incident-report", args=[incident.pk]), {})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class HseReportTests(APITestCase):
    """El informe de HSE: cómo se usa la flota, en dos hojas.

    Es lo que enseña su pantalla y nada más: sin coste, sin conductor y sin
    ITV. Si alguien añade una columna de esas aquí, este test lo dice.
    """

    def setUp(self):
        self.admin = make_user("hse-rep-admin", Role.ADMIN)
        self.activo = Vehicle.objects.create(
            plate="HSEREP-1",
            brand="Seat",
            model="León",
            state=VehicleState.ACTIVE,
            fuel="Diésel",
            year=2024,
            type="car",
            size="medium",
            market_segment="med_low",
            veh_use="passengers",
            property="renting",
            km_start=10,
            fuel_card=True,
        )
        # Parado: no sale en la hoja de vehículos (solo los que ruedan)…
        self.parado = Vehicle.objects.create(
            plate="HSEREP-2", brand="Opel", model="Corsa", state=VehicleState.BROKEN
        )
        Contract.objects.create(
            vehicle=self.activo,
            contract_number="CTR-HSEREP",
            start_date=date(2026, 1, 15),
            planned_end_date=date(2029, 1, 14),
            month_fee=Decimal("500.00"),
        )
        # Dos lecturas: la de mayo es de donde cuenta el mes de la última.
        KmReading.objects.create(
            vehicle=self.activo, reading_date=date(2026, 5, 29), km_reading=11345
        )
        KmReading.objects.create(
            vehicle=self.activo, reading_date=date(2026, 6, 30), km_reading=12345
        )
        # …pero su LECTURA sí sale en la otra hoja: es un hecho del pasado.
        KmReading.objects.create(
            vehicle=self.parado, reading_date=date(2026, 6, 10), km_reading=500
        )
        FuelConsumption.objects.create(
            vehicle=self.activo, reading_date=date(2026, 6, 28), avg_consumption=Decimal("6.80")
        )

    def test_two_sheets_with_the_hse_fields(self):
        from fleet.services import reports

        _resumen, vehiculos, lecturas = reports.build_report("hse", self.admin)
        titulo, headers, rows = vehiculos
        self.assertEqual(titulo, "Vehículos")
        self.assertEqual(
            headers,
            [
                "Matrícula",
                "Estado",
                "Empresa",
                "Proyecto",
                "Proyecto obra/sede",
                "País",
                "Marca",
                "Modelo",
                "Combustible",
                "Año de fabricación",
                "Fecha de inicio",
                "Fecha de fin prevista",
                "Fecha de fin real",
                "Uso del vehículo",
                "Tipo de vehículo",
                "Segmento de mercado",
                "Tamaño del vehículo",
                "Propiedad del vehículo",
                "Kilometraje inicial",
                "Kilometraje mensual",
                "Kilometraje de devolución",
                "Tarjeta de combustible",
                "Consumo mensual estimado (l o kWh)",
                "Fecha de última lectura",
                "Última lectura (km)",
                "Fecha de último consumo",
                "Último consumo (l/100km o kWh/100km)",
                "Días desde la última lectura",
            ],
        )
        # Nada de lo excluido, ni como columna.
        for fuera in ("Conductor", "Supervisor", "Cuota", "Coste", "ITV"):
            with self.subTest(fuera=fuera):
                self.assertNotIn(fuera, " ".join(headers))
        self.assertEqual([r[0] for r in rows], ["HSEREP-1"])
        self.assertEqual(
            rows[0],
            [
                "HSEREP-1",
                "Activo",
                # Sin empresa, proyecto, sede ni país en la ficha: vacíos.
                "",
                "",
                "",
                "",
                "Seat",
                "León",
                "Diésel",
                2024,
                "2026-01-15",
                "2029-01-14",
                # El contrato sigue vigente: no hay fin real.
                "",
                "Pasajeros",
                "Turismo",
                "Mediano inferior",
                "Mediano",
                "Renting",
                10,
                # Lo recorrido en junio: 12345 − 11345 (la última de mayo).
                1000,
                "",
                "Sí",
                # Estimado: 1000 km × 6,80 l/100km.
                Decimal("68.00"),
                "2026-06-30",
                12345,
                "2026-06-28",
                # Decimal, como el resto de informes con cifras (`_fuel_table`):
                # el formato lo pone quien escribe el Excel o el CSV.
                Decimal("6.80"),
                # Antigüedad de la lectura, en días y como número (filtrable).
                (timezone.localdate() - date(2026, 6, 30)).days,
            ],
        )
        # La hoja de lecturas es la de siempre, y con TODA la flota.
        self.assertEqual(lecturas[0], "Kilometraje")
        self.assertEqual({r[0] for r in lecturas[2]}, {"HSEREP-1", "HSEREP-2"})

    def test_a_vehicle_without_contract_leaves_its_dates_empty(self):
        """Un coche propio no tiene contrato: las fechas de servicio van vacías."""
        from fleet.services import reports

        Vehicle.objects.create(
            plate="HSEREP-3", brand="Nissan", model="Leaf", state=VehicleState.ACTIVE
        )
        _, (_, headers, rows), _ = reports.build_report("hse", self.admin)
        fila = next(r for r in rows if r[0] == "HSEREP-3")
        campos = dict(zip(headers, fila, strict=True))
        for columna in ("Fecha de inicio", "Fecha de fin prevista", "Fecha de fin real"):
            with self.subTest(columna=columna):
                self.assertEqual(campos[columna], "")
        # Sin lecturas no hay kilometraje mensual ni consumo que estimar.
        self.assertEqual(campos["Kilometraje mensual"], "")
        self.assertEqual(campos["Consumo mensual estimado (l o kWh)"], "")
        self.assertEqual(fila[-5:], ["", "", "", "", ""])

    def test_a_closed_contract_brings_its_real_end(self):
        """Sin contrato vigente manda el último cerrado, que trae el fin real."""
        from fleet.services import reports

        cerrado = Vehicle.objects.create(
            plate="HSEREP-6", brand="Ford", model="Focus", state=VehicleState.ACTIVE
        )
        Contract.objects.create(
            vehicle=cerrado,
            start_date=date(2023, 1, 1),
            planned_end_date=date(2026, 1, 1),
            end_date=date(2025, 11, 30),
        )
        _, (_, headers, rows), _ = reports.build_report("hse", self.admin)
        campos = dict(zip(headers, next(r for r in rows if r[0] == "HSEREP-6"), strict=True))
        self.assertEqual(campos["Fecha de inicio"], "2023-01-01")
        self.assertEqual(campos["Fecha de fin prevista"], "2026-01-01")
        self.assertEqual(campos["Fecha de fin real"], "2025-11-30")

    def test_one_reading_in_the_month_is_not_a_monthly_mileage(self):
        """El mes se cuenta desde la última lectura de un mes ANTERIOR: dos
        lecturas del mismo mes y ninguna antes no dan cifra."""
        from fleet.services import reports

        nuevo = Vehicle.objects.create(
            plate="HSEREP-7", brand="Kia", model="Ceed", state=VehicleState.ACTIVE
        )
        KmReading.objects.create(vehicle=nuevo, reading_date=date(2026, 6, 2), km_reading=100)
        KmReading.objects.create(vehicle=nuevo, reading_date=date(2026, 6, 28), km_reading=900)
        _, (_, headers, rows), _ = reports.build_report("hse", self.admin)
        campos = dict(zip(headers, next(r for r in rows if r[0] == "HSEREP-7"), strict=True))
        self.assertEqual(campos["Kilometraje mensual"], "")

    def test_the_summary_sheet_says_the_same_as_the_screen(self):
        """La portada lleva las cuatro cifras de la pantalla, sacadas de la
        hoja de vehículos: activos, con lectura y con consumo ESTE mes (y
        cuántos faltan), y sin leer hace más de 30 días."""
        from fleet.services import reports

        hoy = timezone.localdate()
        # Uno al día (lectura y consumo de este mes) y otro sin nada.
        al_dia = Vehicle.objects.create(
            plate="HSEREP-4", brand="Kia", model="Niro", state=VehicleState.ACTIVE
        )
        Vehicle.objects.create(
            plate="HSEREP-5", brand="Fiat", model="500", state=VehicleState.ACTIVE
        )
        KmReading.objects.create(vehicle=al_dia, reading_date=hoy, km_reading=100)
        FuelConsumption.objects.create(
            vehicle=al_dia, reading_date=hoy, avg_consumption=Decimal("5.10")
        )

        resumen, vehiculos, lecturas = reports.build_report("hse", self.admin)
        titulo, headers, rows = resumen
        self.assertEqual(titulo, reports.SUMMARY_TITLE)
        self.assertEqual(headers, ["Indicador", "Valor", "Detalle"])
        cifras = {r[0]: r[1] for r in rows}
        # Tres activos: HSEREP-1 (lectura de junio), 4 (al día) y 5 (sin nada).
        self.assertEqual(cifras["Coches activos"], 3)
        self.assertEqual(cifras["Con lectura de km este mes"], 1)
        self.assertEqual(cifras["Con consumo anotado este mes"], 1)
        # HSEREP-5 no tiene lectura y HSEREP-1 la tiene de junio de 2026.
        self.assertEqual(cifras["Sin leer hace más de 30 días"], 2)
        self.assertEqual(cifras["Lecturas en el histórico"], len(lecturas[2]))
        self.assertEqual(cifras["Generado el"], hoy.isoformat())
        detalle = {r[0]: r[2] for r in rows}
        self.assertEqual(detalle["Con lectura de km este mes"], "2 sin dar.")
        # Las cifras son las de la hoja de vehículos, no otra consulta.
        self.assertEqual(cifras["Coches activos"], len(vehiculos[2]))

    def test_csv_is_the_vehicles_table_and_xlsx_has_the_three_sheets(self):
        """El CSV (un solo fichero plano) salta la portada; el Excel la lleva
        de primera hoja, con el nombre del fichero fechado."""
        from openpyxl import load_workbook

        from fleet.services import reports

        hoy = timezone.localdate().isoformat()
        nombre, _tipo, csv_bytes = reports.render("hse", self.admin, "csv")
        self.assertEqual(nombre, f"informe_hse_{hoy}.csv")
        self.assertTrue(csv_bytes.decode("utf-8-sig").startswith("Matrícula;Estado;"))

        nombre, _tipo, xlsx_bytes = reports.render("hse", self.admin, "xlsx")
        self.assertEqual(nombre, f"informe_hse_{hoy}.xlsx")
        wb = load_workbook(io.BytesIO(xlsx_bytes))
        self.assertEqual(wb.sheetnames, ["Resumen", "Vehículos", "Kilometraje"])
