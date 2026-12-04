// Contrato v1 del backend (G0): multi-rol + esquema nuevo de vehículo.

/** `hse` (prevención/seguridad) solo LEE la flota desde la web de gestión:
 * vehículos, incidencias, accidentes y alertas. El back le corta el resto. */
export type Role = 'admin' | 'supervisor' | 'driver' | 'hse'

export interface FlotaUser {
  id: number
  username: string
  email: string
  first_name: string
  last_name: string
  /** Multi-rol: una persona puede acumular varios (p. ej. supervisor+driver). */
  roles: Role[]
  fuel_card: boolean
  phone: string
  license_type: string
  is_staff: boolean
  is_superuser: boolean
}

/** GET /auth/config/ — qué métodos de login pinta la UI. */
export interface AuthConfig {
  password_enabled: boolean
  registration_enabled: boolean
  google_enabled: boolean
  google_client_id: string
  /** Solo desarrollo (DEBUG + FLEET_SEED_DATA): selector de usuarios de prueba. */
  dev_login_enabled: boolean
}

/** Usuario del selector de desarrollo (GET /auth/dev-login/). */
export interface DevUser {
  username: string
  name: string
  roles: Role[]
}

export interface Driver {
  id: number
  username: string
  name: string
}

/**
 * Estado técnico (lista cerrada del back). Tres familias: el coche rueda
 * (`active`), está parado (el resto de «no activo», incluido
 * `pending_return`) o ya no es de la flota — `returned` si se devolvió a la
 * renting y `retired` si se dio de baja; para preguntar por esos dos a la vez
 * está `isOutOfFleet` de `@flota/ui/domain`.
 */
export type VehicleState =
  | 'active'
  | 'maintenance'
  | 'itv'
  | 'broken'
  | 'pending_return'
  | 'returned'
  | 'retired'
  | 'non_active'
  | 'accidente'
  | ''

export interface Vehicle {
  id: number
  plate: string
  brand: string
  model: string
  year: number | null
  vin: string
  registration_date: string | null
  version: string
  state: VehicleState
  state_display: string
  is_substitute: boolean
  supervisor: number | null
  supervisor_name: string
  business_unit: number | null
  country: number | null
  /** País y proyecto por nombre: HSE no lee los catálogos. */
  country_display: string | null
  project: number | null
  project_display: string | null
  cost_center: number | null
  /** GAP-4: sede/oficina cuando no está en obra. */
  site: number | null
  site_display: string
  /** GAP-1: el texto queda denormalizado desde el catálogo (como brand). */
  fuel: string
  fuel_ref: number | null
  /** GAP-3: ¿reposta con tarjeta de combustible? */
  fuel_card: boolean
  /** GAP-2: última anotación del consumo medio (cadena con 2 decimales o
   * null, l/100km o kWh/100km) y de qué día es. Lo resuelve el back en bloque para
   * el listado; la serie completa vive en `fuel-consumptions`. */
  fuel_avg_consumption: string | null
  fuel_avg_date: string | null
  /** Fechas de servicio del contrato VIGENTE (inicio y fin PREVISTO), que el
   * back resuelve en bloque como el conductor o la última lectura. Son columna
   * de la vista de HSE —y de su informe—, y así esa pantalla no necesita leer
   * `/contracts/`, donde está la cuota. `null` en un coche propio (sin
   * contrato). El resto del contrato se sigue consultando en su endpoint. */
  contract_start_date: string | null
  contract_end_date: string | null
  /** El fin REAL de ese contrato: vacío mientras siga vigente (sin
   * contrato vigente manda el último cerrado, que es el que lo trae). */
  contract_real_end_date: string | null
  /** Kilometraje mensual: lo recorrido en el mes de la última lectura, y
   * desde qué lectura (de un mes anterior) se cuenta. `null` sin las dos. */
  km_month: number | null
  km_month_from: string | null
  /** Consumo mensual ESTIMADO (l o kWh): esos km por el último consumo
   * medio anotado. No hay litros repostados que sumar. */
  fuel_month_estimate: string | null
  /** Última lectura de km: cuántos y de cuándo (y si la estimó el sistema).
   * Como el gasto del mes, la resuelve el back en bloque para el listado: la
   * tabla del panel pinta el odómetro y cuánto lleva sin leerse. */
  km_current: number | null
  km_reading_date: string | null
  km_estimated: boolean
  type: string
  size: string
  market_segment: string
  veh_use: string
  property: string
  business_use: string
  /** Decimal del back: llega como cadena («6.50»). */
  consumption: string | null
  km_start: number | null
  km_end: number | null
  /** N5: marca/modelo por catálogo (el texto brand/model queda denormalizado). */
  brand_ref: number | null
  model_ref: number | null
  company: number | null
  company_display: string
  /** N3: sin proyección de km ni alertas de exceso. */
  unlimited_km: boolean
  /**
   * Coche de pool: lo usa un número indeterminado de personas, así que NO
   * tiene conductor asociado y de él responde su supervisor, que es quien
   * registra sus km y su combustible (con la administración). El histórico
   * admite tantos conductores como haga falta, solapados, pero ninguno de
   * ellos ve el coche.
   */
  is_multiuser: boolean
  /** N2: vencimiento del seguro (editable; lo sincroniza también la póliza). */
  insurance_expiry_date: string | null
  /** Denormalizado del último EventItv; lo mantiene el back. */
  next_itv_date: string | null
  /** La cita la programó la gestión a mano (no sale del histórico de ITV). */
  next_itv_manual: boolean
  /** CP preferente para buscar la estación de ITV más cercana. */
  itv_postal_code: string
  /** Conductor con asignación aceptada vigente (lo resuelve el back en bloque). */
  driver_name: string
  /** Id del conductor vigente (para enlazar a su ficha); null si no hay. */
  driver_id: number | null
  /** Carpeta documental del vehículo en Google Drive (Fase A3). */
  drive_folder_url: string
  drive_folder_id: string
  created_at: string
  updated_at: string
}

// --- G1: alertas de la vista general ---------------------------------------

export type AlertType =
  | 'itv_due'
  | 'itv_unscheduled'
  | 'insurance_due'
  | 'km_reading_pending'
  | 'fuel_reading_pending'
  | 'km_overage'
  | 'maintenance_due'
  | 'no_driver'
export type AlertLevel = 'info' | 'warning' | 'critical'

export interface Alert {
  id: number
  type: AlertType
  type_display: string
  level: AlertLevel
  level_display: string
  /** Solo dos estados: o está abierta o se resolvió (descartar se retiró). */
  status: 'open' | 'resolved'
  status_display: string
  vehicle: number | null
  vehicle_plate: string
  /** Estado del vehículo (lo adjunta el back): decide si «Resolver» ofrece
   * devolverlo a Activo sin cargar la ficha. Vacío en una alerta sin coche. */
  vehicle_state: VehicleState
  user: number | null
  message: string
  /** El MISMO mensaje dicho como dato, para poder escribirlo en inglés:
   * el código de la plantilla y sus números. Van vacíos en las alertas
   * anteriores a esto, que se siguen pintando con `message`. */
  message_code?: string
  message_args?: Record<string, unknown>
  due_date: string | null
  created_at: string
  /** Clave de idempotencia del motor de alertas. En mantenimiento codifica el
   * plan (`maintenance:{plan}:…`): el modal de resolver lo preselecciona. */
  dedup_key: string
  /** Conductor vigente del vehículo (lo resuelve el back en bloque). */
  driver_id: number | null
  driver_name: string
  /** Responsable del vehículo (`Vehicle.supervisor`). */
  supervisor_id: number | null
  supervisor_name: string
  /** Cierre: cuándo, quién y qué se hizo. Nulos/vacía mientras está abierta. */
  resolved_at: string | null
  resolved_by: number | null
  resolved_by_name: string
  resolution_note: string
}

// --- G2: ficha del vehículo -------------------------------------------------

/** GET /vehicles/{id}/summary/ — métricas de la ficha (HU-1.2/3.4). */
export interface VehicleSummary {
  vehicle: number
  plate: string
  state: VehicleState
  next_itv_date: string | null
  /** GAP-8: fecha del próximo mantenimiento preventivo (null si no hay plan). */
  next_maintenance_date: string | null
  insurance_expiry_date: string | null
  unlimited_km: boolean
  is_multiuser: boolean
  is_substitute: boolean
  /** N9: principal bloqueado mientras el sustituto opera por él. */
  blocked_by_link: {
    substitute_id: number
    plate: string
    reason: string
    since: string
  } | null
  km_current: number | null
  km_reading_date: string | null
  /** ¿La última lectura fue generada automáticamente (estimada)? */
  km_estimated: boolean
  /** GAP-2: última anotación del consumo medio (cadena con 2 decimales o
   * null) y su fecha, la misma forma que en el listado de vehículos. */
  fuel_avg_consumption: string | null
  fuel_avg_date: string | null
  km_driven: number | null
  driver: { id: number; name: string } | null
  contract: {
    id: number
    month_fee: string | null
    contract_km: number | null
    contract_time: number | null
    penalty_per_km: string | null
    start_date: string
    planned_end_date: string
    /** Enlace al contrato en Google Drive (carpeta o fichero). */
    drive_url: string
  } | null
  projection: {
    km_remaining: number
    monthly_avg: number
    contracted_rate: number | null
    projected_end: number
    pct_of_limit: number
    level: 'within' | 'watch' | 'over'
    overage_km: number
    estimated_penalty: string | null
    // Enfoque anual proporcional (HU-3.4): cupo por año y proyección del año en curso.
    contract_years: number
    annual_km: number
    year_index: number
    year_start_date: string
    year_end_date: string
    year_start_km: number
    annual_projected: number
    annual_pct: number
    annual_level: 'within' | 'watch' | 'over'
    annual_overage_km: number
    annual_estimated_penalty: string | null
  } | null
}

export interface KmReading {
  id: number
  vehicle: number
  reading_date: string | null
  km_reading: number | null
  /** N8b: creada por "completar km faltantes" (media de N meses). */
  estimated?: boolean
  /** La corrección pedida desde campo que la administración aún no ha decidido. */
  pending_change?: { id: number; changes: Record<string, string | number> } | null
}

export interface FlotaEvent {
  id: number
  vehicle: number
  event_type: string
  event_type_display: string
  event_date: string | null
  notes: string
  /** Detalle anidado según el tipo (itv/fee_change/location_change…). */
  details: Record<string, unknown> | null
}

/** Entrada de auditoría de campos (GET /vehicles/{id}/history/).
 * El histórico es exhaustivo: `model` indica el modelo de origen del cambio
 * (vehicle/contract/assignment/kmreading/document/invoice/…). */
export interface AuditEntry {
  id: number
  action: string
  actor: string
  changes: Record<string, [string, string]>
  /** Modelo de origen del cambio (para etiquetar de dónde viene). */
  model: string
  /** Representación del objeto modificado (p. ej. la matrícula, el nº de factura). */
  object_repr: string
  timestamp: string
  /** Id de la entrada que ESTA deshizo (`POST /vehicles/{id}/revert-change/`). */
  reverts?: number | null
  /** Si esta entrada se puede revertir desde la ficha (ficha y contrato, solo modificaciones). */
  revertible?: boolean
}

export interface AssignmentRow {
  id: number
  vehicle: number
  driver: number
  driver_name: string
  start_date: string
  end_date: string | null
  status: string
}

/**
 * Periodo en que alguien supervisa un vehículo. El supervisor VIGENTE sigue
 * siendo `Vehicle.supervisor`; esto es su histórico con fechas, y un coche
 * solo puede tener uno a la vez (lo valida el back).
 */
export interface SupervisorPeriodRow {
  id: number
  vehicle: number
  supervisor: number
  supervisor_name: string
  start_date: string
  end_date: string | null
}

/** Vínculo principal ↔ sustitución (HU-1.8). */
export interface VehicleLinkRow {
  id: number
  main_vehicle: number
  substitute_vehicle: number
  /** M11: matrículas de los dos extremos (las da el serializer del back). */
  main_vehicle_plate: string
  substitute_vehicle_plate: string
  reason: string
  start_date: string
  end_date: string | null
}

/** Detalle de usuario gestionado (GET /auth/users/{id}/, solo admin). */
export interface ManagedUser {
  id: number
  username: string
  first_name: string
  last_name: string
  license_type: string
  fuel_card: boolean
  roles: Role[]
  /** La cuenta de administración del sistema (solo lectura): no se edita ni se
   * desactiva desde la gestión de usuarios. Lo manda el back para que la
   * pantalla no tenga que adivinarlo por el nombre de usuario. */
  is_superuser: boolean
}

// --- G7: documentación e incidencias --------------------------------------

export type DocumentType =
  | 'registration_certificate'
  | 'technical_datasheet'
  | 'insurance'
  | 'contract'
  | 'delivery_report'
  | 'return_report'
  | 'accident_report'
  | 'damage_photos'
  // Justificantes de una resolución (informe de ITV, factura de taller).
  | 'itv_report'
  | 'workshop_invoice'
  | 'driving_license'
  | 'other'

export type DocumentStatus = 'valid' | 'expired' | 'pending_archive'

/** Quién lee un documento y qué puede hacer con él, ya resuelto. */
export interface DocumentEffectiveAccess {
  supervisor_read: boolean
  driver_read: 'none' | 'own' | 'all'
  driver_view: 'allow' | 'request' | 'deny'
  driver_download: 'allow' | 'request' | 'deny'
  driver_delete: 'request' | 'deny'
}

/** Los cinco ajustes por documento (nulo = según el tipo). */
export type DocumentAccessOverrides = Pick<
  FlotaDocument,
  | 'supervisor_read_override'
  | 'driver_read_override'
  | 'driver_view_override'
  | 'driver_download_override'
  | 'driver_delete_override'
>

export interface FlotaDocument {
  id: number
  /** Titular: un vehículo O un usuario (exactamente uno; el otro llega null). */
  vehicle: number | null
  user: number | null
  user_name: string
  type: DocumentType
  type_display: string
  incident: number | null
  /** Registro del coche al que acompaña (la ITV del informe, la renovación de
   * seguro de la póliza, la ITV o el mantenimiento de la factura); excluyente
   * con `incident`. `event_display` lo trae legible («ITV · 2026-03-01»). */
  event: number | null
  event_display: string
  /** Alerta abierta a la que acompaña (el informe de una ITV programada aún
   * sin registrar); al registrar la ITV el back lo pasa a `event`. */
  alert: number | null
  alert_display: string
  /** webViewLink en Google Drive (Fase A3); vacío si aún no está archivado. */
  drive_url: string
  drive_file_id: string
  /** Staging local del multipart; el archivador lo borra al subir a Drive. */
  file: string | null
  file_url: string
  uploaded_by: number | null
  uploaded_by_name: string
  expiry_date: string | null
  status: DocumentStatus
  status_display: string
  /** Versión anterior a la que sustituye (HU-4.4). */
  replaces: number | null
  notes: string
  /** Confidencialidad (solo la escribe gestión). `responsible` lo rellena el
   * alta —el titular si es personal, el conductor vigente si es del coche— y
   * es quien lo lee cuando `shared_read` está apagado; con él encendido, todos
   * los conductores del vehículo. `protected` lo deja solo para gestión. */
  responsible: number | null
  responsible_name: string
  shared_read: boolean
  protected: boolean
  /** Ajuste POR DOCUMENTO de la regla de su tipo (Documentos → Ajustes):
   * nulo = lo del tipo; con valor, manda solo aquí. Solo lo escribe gestión. */
  /** Solo con `?access_for=<id>` (admin): si le sale en su lista a esa
   * persona. Sin sujeto, nulo (y ausente en una copia cacheada vieja). */
  subject_lists?: boolean | null
  supervisor_read_override: boolean | null
  driver_read_override: 'none' | 'own' | 'all' | null
  driver_view_override: 'allow' | 'request' | 'deny' | null
  driver_download_override: 'allow' | 'request' | 'deny' | null
  driver_delete_override: 'request' | 'deny' | null
  /** Lo que vale para ESTE documento (su ajuste o, sin él, su tipo). */
  effective_access: DocumentEffectiveAccess
  /** Si tiene algún ajuste puesto (la chapa «Ajustado» del listado). */
  access_adjusted: boolean
  /** Lo que QUIEN PIDE puede hacer ya con el archivo (en gestión, siempre;
   * con `access_for`, lo que puede ESA persona). */
  can_view: boolean
  can_download: boolean
  /** En qué va la petición de acceso de quien pide (o del sujeto de
   * `access_for`): '' sin pedir, `pending`, `granted` o `denied` (no se puede
   * ni pedir). */
  view_request: '' | 'pending' | 'granted' | 'denied'
  download_request: '' | 'pending' | 'granted' | 'denied'
  /** Desde cuándo la comprobación de existencia (`verifyDocuments`) no
   * encuentra el archivo en Drive/disco; null si existe o no se ha podido
   * comprobar. Con marca, la fila ofrece el borrado definitivo. */
  drive_missing_at: string | null
  created_at: string
  updated_at: string
}

/** `general` es el tipo por defecto de la app de campo (peticiones que no son
 * avería): el back lo emite y gestión tiene que poder listarlo y filtrarlo. */
export type IncidentType =
  | 'breakdown'
  | 'maintenance'
  | 'tires'
  | 'inspection'
  | 'accident'
  | 'general'
export type IncidentStatus = 'open' | 'on_going' | 'closed'
/** Prioridad de la petición, de más a menos urgente (la fija quien la abre). */
export type IncidentPriority = 'critical' | 'moderate' | 'functional' | 'informative'

/** Tercero implicado en un accidente (tabla materializada del parte). */
export interface AccidentThirdParty {
  id: number
  name: string
  plate: string
  brand: string
  model: string
  phone: string
  insurance_company: string
  policy_number: string
  damage_description: string
}

/** Lesionado en un accidente. */
export interface AccidentInjured {
  id: number
  name: string
  phone: string
  email: string
  plate: string
  seat: 'driver' | 'passenger'
  seat_display: string
}

/** Parte de accidente materializado (solo lectura; el dato entra por `details`). */
export interface AccidentReport {
  street: string
  street_number: string
  postal_code: string
  locality: string
  province: string
  occurred_at: string
  phone: string
  police_report_ref: string
  third_parties: AccidentThirdParty[]
  injured: AccidentInjured[]
}

export interface Incident {
  id: number
  vehicle: number
  type: IncidentType
  type_display: string
  /** Prioridad que decidió quien la abrió (la alerta, en cambio, calcula su
   * nivel por la fecha). R5-41: el back la manda siempre, y el tipo lo dice. */
  priority: IncidentPriority
  priority_display: string
  date: string | null
  description: string
  /** Parte guiado (GAP-6): kilometraje y CP del taller. */
  mileage: number | null
  workshop_postal_code: string
  /** Datos del parte + fases del ciclo (`management` / `resolution`). */
  details: Record<string, unknown>
  /** Solo accidentes con parte guiado; null en el resto. */
  accident_report: AccidentReport | null
  /** RGPD: si ya toca borrar los datos de terceros (lo decide el back). */
  third_parties_purge_due?: boolean
  /** Hay una propuesta de modificar el parte sin decidir (sexta bandeja). */
  change_pending?: boolean
  status: IncidentStatus
  status_display: string
  /** Coste de la reparación/servicio; lo fija la resolución. */
  cost: string | null
  /** Resolución (fase «solución»): quién, cuándo y dónde. Solo `/resolve/`
   * los escribe; el front los lee. R5-41: el back los manda siempre (nulos o
   * vacíos mientras está abierta), y el tipo ya no finge que pueden faltar. */
  resolution_date: string | null
  resolved_at: string | null
  resolved_by: number | null
  resolved_by_name: string
  /** Taller del catálogo donde se resolvió (id) y su nombre. */
  workshop: number | null
  workshop_name: string
  resolution_km: number | null
  /** Contexto del vehículo que el back adjunta para no cruzar con el índice. */
  vehicle_plate: string
  vehicle_state: VehicleState
  created_at: string
  updated_at: string
}

/** GET /api/v1/google/picker-config/ — config del Google Picker (Fase A3). */
export interface PickerConfig {
  enabled: boolean
  api_key?: string
  app_id?: string
  client_id?: string
  /** false = el usuario aún no ha concedido Drive → tarjeta "Conectar Google". */
  has_drive?: boolean
  access_token?: string | null
}

/** Fichero de la carpeta de Drive del vehículo (folder-files). */
export interface DriveFile {
  id: string
  name: string
  mime: string
  url: string
  iconUrl?: string
  thumbnailUrl?: string
}

/** GET /api/v1/summary/ — agregados del dashboard (Fase A1). */
export interface FleetSummary {
  total: number
  by_state: Record<string, number>
  by_business_use: Record<string, number>
  assigned: number
  unassigned: number
  monthly_cost: string
  invoiced_this_month: string
  invoiced_previous_month: string
  itv_next_30d: number
  itv_overdue: number
  insurance_next_30d: number
  insurance_overdue: number
  /** GAP-8: mantenimiento anual obligatorio — mismo criterio que las alertas
   * (ciclo efectivo = mín(ciclo del plan, 12 meses); solo acreditan planes con
   * ancla de fecha). `no_plan` = activos sin plan que acredite la anual. */
  maintenance_next_30d: number
  maintenance_overdue: number
  maintenance_no_plan: number
  maintenance_ok: number
  open_alerts: Record<string, number>
}

export interface Paginated<T> {
  count: number
  next: string | null
  previous: string | null
  results: T[]
}
