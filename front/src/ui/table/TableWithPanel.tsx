import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp, ChevronsLeft, ChevronsRight, Lock, LockOpen, Trash2, X } from 'lucide-react'
import { Fragment, useEffect, useId, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { Button, IconButton, MiniToolsButtons, type MiniSortState } from '../buttons'
import { DateMiniFilter } from '../fields'
import styles from '../../styles/_components/table/table-with-panel.module.sass'
import {
  compareValues,
  formatDateInputValue,
  formatDateShort,
  getMonthKey,
  getMonthLabel,
  getMonthNameLabel,
  mergeColumnOrder,
  normalizeString,
  parseDateBoundary,
  readCellValue,
  renderFallbackValue,
  scaleColumnGroupToTotal,
  tableResizeMinWidth,
  toComparableMonthKey,
  toTimestamp,
} from './table-utils.ts'
import { useAppLang } from '../../i18n/langStore.ts'
import { useUiCopy } from '../copy.ts'
import { cx } from '../../utils/cx.ts'

export type TableMonthSortDirection = 'asc' | 'desc'

export type ExpandItemField = { label: string; value: string }
export type ExpandChartPoint = { label: string; value: number }
export type ExpandSection = {
  title?: string
  fields?: ExpandItemField[]
  chart?: ExpandChartPoint[]
}
export type ExpandItemLoader = (item: string) => Promise<ExpandSection[]>

export interface TableWithPanelColumn<RowType extends object> {
  key: string
  label: string
  header?: ReactNode
  align?: 'left' | 'center' | 'right'
  searchable?: boolean
  sortable?: boolean
  isDate?: boolean
  expandable?: boolean
  expandItemLoader?: ExpandItemLoader
  width?: number | string
  render?: (row: RowType) => ReactNode
  getValue?: (row: RowType) => unknown
}

/**
 * Un grupo de columnas: el rótulo que va en la fila de ARRIBA de la cabecera,
 * abarcando las columnas que nombra. Sirve para decir de qué habla cada tramo
 * («Kilometraje», «Combustible») cuando una tabla ancha mezcla familias de
 * datos y las fechas de dos cosas distintas se leen igual.
 */
export interface TableColumnGroup {
  key: string
  label: string
  /** Las columnas que abarca, por su `key`. */
  columnKeys: string[]
}

type CellExpandState =
  | { type: 'balloon'; content: string; rect: DOMRect }
  | { type: 'panel'; items: string[]; label: string; loader?: ExpandItemLoader }

export interface TableWithPanelProps<RowType extends object> {
  rows: RowType[]
  columns: Array<TableWithPanelColumn<RowType>>
  rowKey: (row: RowType, index: number) => string
  className?: string
  /**
   * Espaciado de celdas con el tema VAM: `compact` (12×16 px, por defecto)
   * o `comfortable` (24 px). Con el tema corporativo no cambia nada.
   */
  density?: 'compact' | 'comfortable'
  showControlPanel?: boolean
  defaultPanelOpen?: boolean
  showColumnsToggle?: boolean
  showCreateButton?: boolean
  createButtonLabel?: string
  onCreateClick?: () => void
  emptyStateLabel?: string
  showMonthSortButtons?: boolean
  monthSortDateColumnKey?: string
  monthSortDirectionDefault?: TableMonthSortDirection
  groupRowsByMonth?: boolean
  /**
   * Agrupa en DOS niveles plegables dentro del propio listado: una fila para el
   * año y, debajo, una por cada mes, ambas a todo el ancho y con su chevron.
   * Plegar un año esconde sus meses; plegar un mes, sus filas.
   *
   * Alternativa a `groupRowsByMonth` (un solo nivel, sin plegar); si se activan
   * las dos, manda esta. Necesita también una columna de fecha
   * (`monthSortDateColumnKey`), que es la que decide el grupo.
   */
  groupRowsByYearMonth?: boolean
  /**
   * Agrupa por el VALOR de una columna (su texto), en un solo nivel plegable:
   * una fila separadora por valor, a todo el ancho y con su chevron, y los
   * grupos en orden alfabético. Pensado para columnas de catálogo —el tipo de
   * una alerta, el estado— donde lo que se quiere es leer la tabla por bloques.
   *
   * Se puede combinar con el agrupado por fecha: entonces uno queda DENTRO del
   * otro (`groupValueFirst` decide cuál va fuera) y la fecha pasa a un solo
   * nivel («agosto de 2026»), porque tres niveles plegados uno dentro de otro
   * se leen peor que dos. A solas, manda este.
   */
  groupRowsByColumnKey?: string
  /**
   * Con los dos agrupados activos, ¿el del valor va FUERA? Por defecto el de
   * fecha es el de fuera y el valor parte cada mes.
   */
  groupValueFirst?: boolean
  /**
   * En qué orden van los grupos por valor: alfabético ascendente (defecto) o
   * descendente. Sirve cuando el valor es una marca de tiempo (la tanda de un
   * envío) y la tabla se lee de lo más reciente a lo más antiguo.
   */
  groupValueOrder?: 'asc' | 'desc'
  summaryLeadingSlot?: ReactNode
  panelTrailingSlot?: ReactNode
  enableColumnSort?: boolean
  enableColumnResize?: boolean
  columnResizeDivider?: string
  enablePagination?: boolean
  defaultPageSize?: number
  pageSizeOptions?: number[]
  fillAvailableHeight?: boolean
  fillViewportHeight?: boolean
  viewportOffset?: number
  fixedHeight?: boolean
  fixedHeightPx?: number
  defaultHiddenColumnKeys?: string[]
  /**
   * M15 — orden de columnas CONTROLADO por el consumidor (claves en orden).
   *
   * Sin esto, la tabla guardaba su orden interno y lo reimponía con
   * `mergeColumnOrder`, así que una página con su propio gestor de columnas
   * (Vehículos, Usuarios) solo conseguía aplicar el reordenado remontando la
   * tabla entera con `key=`: se perdían paginación, orden de filas, búsqueda y
   * anchos en cada clic. Si se pasa, la tabla no guarda orden propio y avisa
   * por `onColumnOrderChange` cuando el usuario mueve una columna.
   */
  columnOrder?: string[]
  onColumnOrderChange?: (columnKeys: string[]) => void
  /** M15 — columnas ocultas controladas (análogo a `columnOrder`). */
  hiddenColumns?: string[]
  onHiddenColumnsChange?: (columnKeys: string[]) => void
  rowClassName?: (row: RowType, index: number) => string | undefined
  rowTitle?: (row: RowType, index: number) => string | undefined
  /** N4: fila expandible — al pulsar la fila se despliega este contenido con
   * animación (0fr→1fr, respeta prefers-reduced-motion). El contenido queda
   * montado tras la primera apertura (las cargas perezosas conservan estado). */
  renderExpandedRow?: (row: RowType, index: number) => ReactNode
  /**
   * ¿ESTA fila tiene algo debajo? Sin esto, todas despliegan. Con ello, la
   * columna del expansor se mantiene (las celdas siguen alineadas) pero la
   * fila que no tiene nada no enseña flecha ni responde al clic: una flecha
   * que abre un hueco vacío es una promesa que no se cumple.
   */
  canExpandRow?: (row: RowType, index: number) => boolean
  /** N4c: la flecha va DENTRO de la primera columna, pegada a su contenido, en
   * vez de en una columna propia. Una columna entera para un icono son ~40px
   * que se le quitan a lo que sí se lee; y la flecha pertenece a la fila, que
   * es lo que nombra esa primera celda (la matrícula, el nombre…). Las filas
   * que no se abren dejan el hueco: las celdas siguen alineadas. */
  expanderInFirstCell?: boolean
  /**
   * Una SEGUNDA cabecera, encima de la de columnas, que dice a qué familia
   * pertenece cada tramo. Los tramos se calculan sobre las columnas que se
   * están viendo y en el orden en que se ven: si el usuario esconde o mueve
   * columnas, el rótulo abarca lo que le queda al lado y un grupo partido en
   * dos trozos sale dos veces, que es lo honesto —un `colSpan` que saltara por
   * encima de una columna ajena diría que esa columna también es suya—. Las
   * columnas sin grupo dejan el hueco vacío, y si no queda ningún rótulo la
   * fila no se pinta.
   */
  columnGroups?: TableColumnGroup[]
  /**
   * Los grupos de `columnGroups` se pliegan EN HORIZONTAL: cada rótulo lleva
   * una flecha y, plegado, el grupo se queda en su primera columna (la que lo
   * nombra en la fila: la matrícula, la empresa…). No esconde columnas del
   * selector: es una vista, no una preferencia.
   */
  collapsibleColumnGroups?: boolean
  /**
   * Tabla EXPANDIDA: cada columna toma el ancho que pide su rótulo (al menos
   * `wideColumnMinWidth`) y la tabla desborda con scroll horizontal, en vez de
   * repartir el ancho de la pantalla entre todas y dejar los rótulos en «M…».
   */
  wideColumns?: boolean
  wideColumnMinWidth?: number
}

interface DateFilterState {
  columnKey: string
  from: string
  to: string
}

interface GroupedRows<RowType extends object> {
  key: string
  title: string
  rows: RowType[]
}

/** Nivel superior del agrupado en dos niveles: un año y sus meses. */
interface YearGroup<RowType extends object> {
  key: string
  title: string
  months: Array<GroupedRows<RowType>>
  count: number
}

interface TableWithPanelCopy {
  createButton: string
  optionsToggle: string
  hideOptionsTitle: string
  showOptionsTitle: string
  hideOrderColumns: string
  showAllColumns: string
  searchPlaceholder: string
  panelNoResults: string
  accordionLoading: string
  accordionError: string
  searchLockTitle: string
  searchClearTitle: string
  periodLabel: string
  dateFrom: string
  dateTo: string
  dateSearch: string
  dateLast30: string
  clear: string
  sortMonthsOldToNew: string
  sortMonthsNewToOld: string
  noRecords: string
  noVisibleColumns: string
  monthNoDate: string
  monthRecordCount: (count: number) => string
  recordsLabel: (visible: number, total: number, from: string, to: string) => string
  columnMoveUp: string
  columnMoveDown: string
  sortAsc: string
  sortDesc: string
  sortNone: string
  rowsPerPage: string
  paginationSummary: (from: number, to: number, pageCount: number, filteredCount: number, totalCount: number) => string
  pageSummary: (current: number, total: number) => string
  firstPage: string
  previousPage: string
  nextPage: string
  lastPage: string
  expandRow: string
  collapseRow: string
  columnTools: string
  collapseColumnGroup: (label: string) => string
  expandColumnGroup: (label: string) => string
  close: string
}


interface SingleResizeDragState {
  mode: 'single'
  columnKey: string
  startX: number
  startWidth: number
}

interface ProportionalResizeDragState {
  mode: 'proportional'
  dividerKey: string
  startX: number
  leftKeys: string[]
  rightKeys: string[]
  startWidths: Record<string, number>
  leftTotalWidth: number
  rightTotalWidth: number
  totalWidth: number
}

type ResizeDragState = SingleResizeDragState | ProportionalResizeDragState

function MiniBarChart({ data }: { data: ExpandChartPoint[] }) {
  if (!data.length) return null
  const maxVal = Math.max(...data.map((d) => d.value), 1)
  const n = data.length
  const viewW = 300
  const chartH = 40
  const labelH = 14
  const viewH = chartH + labelH
  const slotW = viewW / n
  const barW = Math.max(2, slotW * 0.65)
  const barOffset = (slotW - barW) / 2
  return (
    <div className={styles.miniChartWrap}>
      <svg width="100%" viewBox={`0 0 ${viewW} ${viewH}`} preserveAspectRatio="xMidYMid meet" className={styles.miniChartSvg}>
        {data.map((pt, i) => {
          const barH = Math.max(2, (pt.value / maxVal) * chartH)
          const x = i * slotW + barOffset
          const y = chartH - barH
          return (
            <g key={i}>
              <rect x={x} y={y} width={barW} height={barH} rx={1.5} className={styles.miniChartBar} />
              <text x={i * slotW + slotW / 2} y={viewH} textAnchor="middle" className={styles.miniChartLabel}>{pt.label}</text>
            </g>
          )
        })}
      </svg>
    </div>
  )
}

interface PanelAccordionItemProps {
  item: string
  loader?: ExpandItemLoader
}

function PanelAccordionItem({ item, loader }: PanelAccordionItemProps) {
  const [open, setOpen] = useState(false)
  const [status, setStatus] = useState<'idle' | 'loading' | 'ok' | 'error'>('idle')
  const [sections, setSections] = useState<ExpandSection[]>([])
  // R5-24: los textos del cajón salen del diccionario del DS, no del JSX.
  const uiCopy = useUiCopy().tableWithPanel

  if (!loader) {
    return (
      <div className={styles.accordionItem}>
        <div className={cx(styles.accordionHeader, styles.accordionHeaderStatic)}>
          <span className={styles.accordionHeaderText}>{item}</span>
        </div>
      </div>
    )
  }

  function toggle() {
    if (!open && status === 'idle') {
      setStatus('loading')
      loader!(item)
        .then((result) => {
          setSections(result)
          setStatus('ok')
        })
        .catch(() => setStatus('error'))
    }
    setOpen((prev) => !prev)
  }

  return (
    <div className={styles.accordionItem}>
      <button className={styles.accordionHeader} onClick={toggle}>
        <span className={styles.accordionHeaderText}>{item}</span>
        <span className={cx(styles.accordionChevron, open && styles.accordionChevronOpen)}>
          <ChevronDown size={13} />
        </span>
      </button>
      {open && (
        <div className={styles.accordionBody}>
          {status === 'loading' && (
            <div className={styles.accordionLoading}>{uiCopy.accordionLoading}</div>
          )}
          {status === 'error' && (
            <div className={styles.accordionError}>{uiCopy.accordionError}</div>
          )}
          {status === 'ok' && sections.map((section, si) => (
            <div key={si} className={styles.accordionSection}>
              {section.title && (
                <div className={styles.accordionSectionTitle}>{section.title}</div>
              )}
              {section.chart && section.chart.length > 0 && (
                <MiniBarChart data={section.chart} />
              )}
              {section.fields && section.fields.length > 0 && (
                <div className={styles.accordionFieldGrid}>
                  {section.fields.map((field, fi) => (
                    <Fragment key={fi}>
                      <span className={styles.accordionFieldLabel}>{field.label}</span>
                      <span className={styles.accordionFieldValue}>{field.value || '-'}</span>
                    </Fragment>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

export function TableWithPanel<RowType extends object>({
  rows,
  columns,
  rowKey,
  className,
  density = 'compact',
  showControlPanel = true,
  defaultPanelOpen = false,
  showColumnsToggle = true,
  showCreateButton = false,
  createButtonLabel,
  onCreateClick,
  emptyStateLabel,
  showMonthSortButtons = true,
  monthSortDateColumnKey,
  monthSortDirectionDefault = 'desc',
  groupRowsByMonth = false,
  groupRowsByYearMonth = false,
  groupRowsByColumnKey,
  groupValueFirst = false,
  groupValueOrder = 'asc',
  summaryLeadingSlot,
  panelTrailingSlot,
  enableColumnSort = true,
  enableColumnResize = true,
  columnResizeDivider,
  enablePagination = false,
  defaultPageSize = 25,
  pageSizeOptions,
  fillAvailableHeight = false,
  fillViewportHeight = false,
  viewportOffset = 320,
  fixedHeight = false,
  fixedHeightPx = 400,
  defaultHiddenColumnKeys,
  columnOrder,
  onColumnOrderChange,
  hiddenColumns,
  onHiddenColumnsChange,
  rowClassName,
  rowTitle,
  renderExpandedRow,
  canExpandRow,
  expanderInFirstCell = false,
  columnGroups,
  collapsibleColumnGroups = false,
  wideColumns = false,
  wideColumnMinWidth = 130,
}: TableWithPanelProps<RowType>) {
  const tableSortScope = useId()
  // Grupos de columnas plegados en horizontal (por clave de grupo).
  const [collapsedColumnGroups, setCollapsedColumnGroups] = useState<ReadonlySet<string>>(new Set())
  const toggleColumnGroup = (key: string) =>
    setCollapsedColumnGroups((prev) => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  // Ancho visible del contenedor con scroll: en la tabla expandida, lo que se
  // despliega bajo una fila se ciñe a él en vez de medir lo que mide la tabla.
  const scrollRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    const node = scrollRef.current
    if (!wideColumns || !node) return undefined
    const medir = () => node.style.setProperty('--table-scroll-w', `${node.clientWidth}px`)
    medir()
    if (typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(medir)
    observer.observe(node)
    return () => observer.disconnect()
  }, [wideColumns])
  // N4: filas abiertas + filas ya montadas (el contenido no se desmonta al
  // plegar: conserva cargas perezosas y permite animar el cierre).
  const [openExpandedRows, setOpenExpandedRows] = useState<ReadonlySet<string>>(new Set())
  const [mountedExpandedRows, setMountedExpandedRows] = useState<ReadonlySet<string>>(new Set())
  const toggleExpandedRow = (key: string) => {
    if (openExpandedRows.has(key)) {
      setOpenExpandedRows((prev) => {
        const next = new Set(prev)
        next.delete(key)
        return next
      })
      return
    }
    if (!mountedExpandedRows.has(key)) {
      // Primera apertura: monta plegado (0fr) y abre en el siguiente frame para
      // que la transición 0fr→1fr se vea también la primera vez.
      setMountedExpandedRows((prev) => new Set(prev).add(key))
      requestAnimationFrame(() =>
        requestAnimationFrame(() => setOpenExpandedRows((prev) => new Set(prev).add(key))),
      )
    } else {
      setOpenExpandedRows((prev) => new Set(prev).add(key))
    }
  }
  const language = useAppLang()
  const copy: TableWithPanelCopy = useUiCopy().tableWithPanel
  const normalizedPageSizeOptions = useMemo(() => {
    const sourceOptions = pageSizeOptions && pageSizeOptions.length > 0
      ? pageSizeOptions
      : [25, 50, 100]
    const nextOptions = [...sourceOptions, defaultPageSize]
      .filter((value) => Number.isFinite(value) && value > 0)
      .map((value) => Math.floor(value))
      .filter((value, index, values) => values.indexOf(value) === index)
      .sort((left, right) => left - right)

    return nextOptions.length > 0 ? nextOptions : [25]
  }, [defaultPageSize, pageSizeOptions])
  const resolvedDefaultPageSize = useMemo(() => {
    const candidate = Number.isFinite(defaultPageSize) && defaultPageSize > 0
      ? Math.floor(defaultPageSize)
      : normalizedPageSizeOptions[0]

    return normalizedPageSizeOptions.includes(candidate)
      ? candidate
      : normalizedPageSizeOptions[0]
  }, [defaultPageSize, normalizedPageSizeOptions])
  const dateColumns = useMemo(
    () => columns.filter((column) => column.isDate),
    [columns],
  )
  const columnByKey = useMemo(
    () => new Map(columns.map((column) => [column.key, column])),
    [columns],
  )

  const defaultDateColumnKey = useMemo(() => {
    if (monthSortDateColumnKey && columnByKey.has(monthSortDateColumnKey)) {
      return monthSortDateColumnKey
    }
    return dateColumns[0]?.key ?? ''
  }, [columnByKey, dateColumns, monthSortDateColumnKey])

  const [isOptionsPanelOpen, setIsOptionsPanelOpen] = useState(defaultPanelOpen)
  const [isColumnsPanelOpen, setIsColumnsPanelOpen] = useState(false)
  const [isSearchLocked, setIsSearchLocked] = useState(false)
  const [searchTerm, setSearchTerm] = useState('')
  const [monthSortDirection, setMonthSortDirection] = useState<TableMonthSortDirection>(monthSortDirectionDefault)
  const [columnSortStates, setColumnSortStates] = useState<Record<string, MiniSortState>>({})
  const [columnLockOrders, setColumnLockOrders] = useState<Record<string, number>>({})
  const [pageSize, setPageSize] = useState(resolvedDefaultPageSize)
  const [currentPage, setCurrentPage] = useState(1)
  // M15: estado interno SOLO si el consumidor no controla estas dos cosas.
  const isOrderControlled = columnOrder !== undefined
  const isHiddenControlled = hiddenColumns !== undefined
  const [internalOrderedColumnKeys, setInternalOrderedColumnKeys] = useState(() =>
    columns.map((column) => column.key),
  )
  const [internalHiddenColumnKeys, setInternalHiddenColumnKeys] = useState<Set<string>>(
    () => new Set(defaultHiddenColumnKeys),
  )
  const orderedColumnKeys = columnOrder ?? internalOrderedColumnKeys
  // Cabeceras cuyas herramientas (candado + orden) están desplegadas. Por defecto
  // ocultas tras un chevron: se muestran solo al pulsarlo (patrón de las visuales).
  const [expandedHeaders, setExpandedHeaders] = useState<Set<string>>(() => new Set())
  const [columnWidths, setColumnWidths] = useState<Record<string, number>>({})
  const resizingRef = useRef<ResizeDragState | null>(null)
  const [draftDateFilter, setDraftDateFilter] = useState<DateFilterState>(() => ({
    columnKey: defaultDateColumnKey,
    from: '',
    to: '',
  }))
  const [appliedDateFilter, setAppliedDateFilter] = useState<DateFilterState>(() => ({
    columnKey: defaultDateColumnKey,
    from: '',
    to: '',
  }))
  const [expandedCell, setExpandedCell] = useState<CellExpandState | null>(null)
  const [panelSearchTerm, setPanelSearchTerm] = useState('')

  function closePanel() {
    setExpandedCell(null)
    setPanelSearchTerm('')
  }
  const effectivePageSize = normalizedPageSizeOptions.includes(pageSize)
    ? pageSize
    : resolvedDefaultPageSize

  const columnKeys = useMemo(
    () => columns.map((column) => column.key),
    [columns],
  )
  const effectiveOrderedColumnKeys = useMemo(
    () => mergeColumnOrder(orderedColumnKeys, columnKeys),
    [columnKeys, orderedColumnKeys],
  )
  const hiddenColumnKeys = useMemo(
    () => (hiddenColumns ? new Set(hiddenColumns) : internalHiddenColumnKeys),
    [hiddenColumns, internalHiddenColumnKeys],
  )
  const effectiveHiddenColumnKeys = useMemo(() => {
    const next = new Set<string>()
    hiddenColumnKeys.forEach((columnKey) => {
      if (columnByKey.has(columnKey)) {
        next.add(columnKey)
      }
    })
    return next
  }, [columnByKey, hiddenColumnKeys])
  const effectiveDraftDateColumnKey = draftDateFilter.columnKey && columnByKey.has(draftDateFilter.columnKey)
    ? draftDateFilter.columnKey
    : defaultDateColumnKey
  const effectiveAppliedDateColumnKey = appliedDateFilter.columnKey && columnByKey.has(appliedDateFilter.columnKey)
    ? appliedDateFilter.columnKey
    : defaultDateColumnKey

  const visibleColumns = useMemo(() => {
    const shown = effectiveOrderedColumnKeys
      .map((key) => columnByKey.get(key))
      .filter((column): column is TableWithPanelColumn<RowType> => Boolean(column))
      .filter((column) => !effectiveHiddenColumnKeys.has(column.key))
    if (!collapsibleColumnGroups || !columnGroups?.length || collapsedColumnGroups.size === 0) {
      return shown
    }
    // Un grupo plegado se queda en su PRIMERA columna visible.
    const grupoDe = new Map<string, string>()
    columnGroups.forEach((group) => {
      if (collapsedColumnGroups.has(group.key)) {
        group.columnKeys.forEach((key) => grupoDe.set(key, group.key))
      }
    })
    const yaPintado = new Set<string>()
    return shown.filter((column) => {
      const grupo = grupoDe.get(column.key)
      if (!grupo) return true
      if (yaPintado.has(grupo)) return false
      yaPintado.add(grupo)
      return true
    })
  }, [
    collapsedColumnGroups,
    collapsibleColumnGroups,
    columnByKey,
    columnGroups,
    effectiveHiddenColumnKeys,
    effectiveOrderedColumnKeys,
  ])

  /** Los tramos de la cabecera de grupos, calculados sobre las columnas que se
   *  ven y en su orden: columnas contiguas del mismo grupo son un tramo, y lo
   *  que no tiene grupo es un hueco. Si no queda ningún rótulo no hay nada que
   *  pintar y la fila no se monta. */
  const headerGroupSpans = useMemo(() => {
    if (!columnGroups?.length) return []
    const porColumna = new Map<string, TableColumnGroup>()
    columnGroups.forEach((group) => {
      group.columnKeys.forEach((key) => porColumna.set(key, group))
    })
    const spans: Array<{ group?: TableColumnGroup; span: number }> = []
    visibleColumns.forEach((column) => {
      const group = porColumna.get(column.key)
      const last = spans[spans.length - 1]
      if (last && last.group === group) last.span += 1
      else spans.push({ group, span: 1 })
    })
    return spans.some((s) => s.group) ? spans : []
  }, [columnGroups, visibleColumns])

  const searchableColumns = useMemo(() => {
    return columns.filter((column) => column.searchable !== false)
  }, [columns])

  const filteredRows = useMemo(() => {
    const normalizedSearchTerm = searchTerm.trim().toLocaleLowerCase()
    const searchEnabled = normalizedSearchTerm.length > 0
    const selectedDateColumn = effectiveAppliedDateColumnKey
      ? columnByKey.get(effectiveAppliedDateColumnKey)
      : null
    const fromBoundary = parseDateBoundary(appliedDateFilter.from, 'start')
    const toBoundary = parseDateBoundary(appliedDateFilter.to, 'end')
    // El filtro por fecha SOLO actúa cuando hay un rango aplicado (desde/hasta).
    // Sin él, tener una columna de fecha no debe ocultar filas con fecha vacía
    // (p. ej. vehículos sin ITV, documentos sin caducidad).
    const hasDateRange = fromBoundary !== null || toBoundary !== null

    return rows.filter((row) => {
      if (searchEnabled) {
        const matchesSearch = searchableColumns.some((column) => {
          const value = normalizeString(readCellValue(row, column))
          return value.toLocaleLowerCase().includes(normalizedSearchTerm)
        })
        if (!matchesSearch) {
          return false
        }
      }

      if (!selectedDateColumn || !hasDateRange) {
        return true
      }

      const rowTimestamp = toTimestamp(readCellValue(row, selectedDateColumn))
      if (rowTimestamp === null) {
        return false
      }

      if (fromBoundary !== null && rowTimestamp < fromBoundary) {
        return false
      }
      if (toBoundary !== null && rowTimestamp > toBoundary) {
        return false
      }

      return true
    })
  }, [
    effectiveAppliedDateColumnKey,
    appliedDateFilter.from,
    appliedDateFilter.to,
    columnByKey,
    rows,
    searchTerm,
    searchableColumns,
  ])

  const monthSortColumn = useMemo(() => {
    if (monthSortDateColumnKey && columnByKey.has(monthSortDateColumnKey)) {
      return columnByKey.get(monthSortDateColumnKey) ?? null
    }

    if (effectiveAppliedDateColumnKey && columnByKey.has(effectiveAppliedDateColumnKey)) {
      return columnByKey.get(effectiveAppliedDateColumnKey) ?? null
    }

    return dateColumns[0] ?? null
  }, [columnByKey, dateColumns, effectiveAppliedDateColumnKey, monthSortDateColumnKey])

  const sortedRows = useMemo(() => {
    if (!monthSortColumn) {
      return filteredRows
    }

    const enrichedRows = filteredRows.map((row, index) => ({
      row,
      index,
      timestamp: toTimestamp(readCellValue(row, monthSortColumn)),
    }))

    enrichedRows.sort((left, right) => {
      if (left.timestamp === null && right.timestamp === null) {
        return left.index - right.index
      }
      if (left.timestamp === null) {
        return 1
      }
      if (right.timestamp === null) {
        return -1
      }

      if (left.timestamp === right.timestamp) {
        return left.index - right.index
      }

      const compare = left.timestamp - right.timestamp
      return monthSortDirection === 'asc' ? compare : -compare
    })

    return enrichedRows.map((item) => item.row)
  }, [filteredRows, monthSortColumn, monthSortDirection])

  const activeSortCriteria = useMemo(() => {
    // Cadena de orden: las columnas con candado ordenan por prioridad (según el
    // orden del candado 1, 2, 3…), y su dirección se toma de su estado de orden
    // (por defecto asc). Además, cualquier columna SIN candado con orden activo
    // se añade al final de la cadena. Así, con un candado puesto, primero ordena
    // esa columna y, dentro de ese orden, la siguiente columna que se ordene.
    const lockedKeys = new Set(Object.keys(columnLockOrders))
    const locked = Object.entries(columnLockOrders)
      .sort((a, b) => a[1] - b[1])
      .map(([key]) => ({
        key,
        direction: (columnSortStates[key] === 'desc' ? 'desc' : 'asc') as 'asc' | 'desc',
      }))
    const unlocked = Object.entries(columnSortStates)
      .filter(([key, state]) => state !== 'neutral' && !lockedKeys.has(key))
      .map(([key, state]) => ({ key, direction: state as 'asc' | 'desc' }))
    return [...locked, ...unlocked]
  }, [columnLockOrders, columnSortStates])

  const columnSortedRows = useMemo(() => {
    if (activeSortCriteria.length === 0) return sortedRows

    const enriched = sortedRows.map((row, index) => ({ row, index }))

    enriched.sort((a, b) => {
      if (groupRowsByMonth && monthSortColumn) {
        const aMonthNum = toComparableMonthKey(getMonthKey(toTimestamp(readCellValue(a.row, monthSortColumn))))
        const bMonthNum = toComparableMonthKey(getMonthKey(toTimestamp(readCellValue(b.row, monthSortColumn))))
        if (aMonthNum !== bMonthNum) {
          if (aMonthNum === null) return 1
          if (bMonthNum === null) return -1
          const cmp = aMonthNum - bMonthNum
          return monthSortDirection === 'asc' ? cmp : -cmp
        }
      }

      for (const criterion of activeSortCriteria) {
        const col = columnByKey.get(criterion.key)
        if (!col) continue
        const result = compareValues(readCellValue(a.row, col), readCellValue(b.row, col))
        if (result !== 0) return criterion.direction === 'asc' ? result : -result
      }

      return a.index - b.index
    })

    return enriched.map((item) => item.row)
  }, [activeSortCriteria, columnByKey, groupRowsByMonth, monthSortColumn, monthSortDirection, sortedRows])

  const totalPages = useMemo(() => {
    if (!enablePagination || columnSortedRows.length === 0) {
      return 1
    }
    return Math.max(1, Math.ceil(columnSortedRows.length / effectivePageSize))
  }, [effectivePageSize, enablePagination, columnSortedRows.length])

  const effectiveCurrentPage = enablePagination ? Math.min(currentPage, totalPages) : 1

  const paginatedRows = useMemo(() => {
    if (!enablePagination) {
      return columnSortedRows
    }

    const startIndex = (effectiveCurrentPage - 1) * effectivePageSize
    return columnSortedRows.slice(startIndex, startIndex + effectivePageSize)
  }, [effectiveCurrentPage, effectivePageSize, enablePagination, columnSortedRows])

  const groupedRows = useMemo<Array<GroupedRows<RowType>>>(() => {
    if (!(groupRowsByMonth || groupRowsByYearMonth) || !monthSortColumn) {
      return []
    }

    const grouped = new Map<string, RowType[]>()
    paginatedRows.forEach((row) => {
      const monthKey = getMonthKey(toTimestamp(readCellValue(row, monthSortColumn)))
      const currentRows = grouped.get(monthKey) ?? []
      currentRows.push(row)
      grouped.set(monthKey, currentRows)
    })

    const sortedMonthKeys = [...grouped.keys()].sort((left, right) => {
      const leftComparable = toComparableMonthKey(left)
      const rightComparable = toComparableMonthKey(right)

      if (leftComparable === null && rightComparable === null) {
        return 0
      }
      if (leftComparable === null) {
        return 1
      }
      if (rightComparable === null) {
        return -1
      }

      const compare = leftComparable - rightComparable
      return monthSortDirection === 'asc' ? compare : -compare
    })

    return sortedMonthKeys.map((monthKey) => ({
      key: monthKey,
      title: getMonthLabel(monthKey, language, copy.monthNoDate),
      rows: grouped.get(monthKey) ?? [],
    }))
  }, [
    copy.monthNoDate,
    groupRowsByMonth,
    groupRowsByYearMonth,
    language,
    monthSortColumn,
    monthSortDirection,
    paginatedRows,
  ])

  // Dos niveles: los meses ya vienen ordenados, así que agrupar por año
  // respetando ese recorrido deja también los años en orden.
  const yearGroups = useMemo<Array<YearGroup<RowType>>>(() => {
    if (!groupRowsByYearMonth) {
      return []
    }
    const byYear = new Map<string, Array<GroupedRows<RowType>>>()
    groupedRows.forEach((month) => {
      const yearKey = month.key === 'sin-fecha' ? 'sin-fecha' : month.key.slice(0, 4)
      byYear.set(yearKey, [...(byYear.get(yearKey) ?? []), month])
    })
    return [...byYear.entries()].map(([yearKey, months]) => ({
      key: yearKey,
      title: yearKey === 'sin-fecha' ? copy.monthNoDate : yearKey,
      months: months.map((month) => ({
        ...month,
        title: getMonthNameLabel(month.key, language, copy.monthNoDate),
      })),
      count: months.reduce((total, month) => total + month.rows.length, 0),
    }))
  }, [copy.monthNoDate, groupRowsByYearMonth, groupedRows, language])

  /** Agrupado por el valor de una columna: un nivel, en orden alfabético. */
  const valueGroups = useMemo<Array<GroupedRows<RowType>>>(() => {
    const column = groupRowsByColumnKey ? columnByKey.get(groupRowsByColumnKey) : undefined
    if (!column) return []

    const grouped = new Map<string, RowType[]>()
    paginatedRows.forEach((row) => {
      const title = normalizeString(readCellValue(row, column)).trim() || '—'
      // R5-23: `push` sobre el acumulado (copiar el array por fila era O(n²)).
      const bucket = grouped.get(title)
      if (bucket) bucket.push(row)
      else grouped.set(title, [row])
    })

    return [...grouped.entries()]
      .sort((left, right) =>
        groupValueOrder === 'desc'
          ? right[0].localeCompare(left[0], language)
          : left[0].localeCompare(right[0], language),
      )
      .map(([title, rows]) => ({ key: `valor-${title}`, title, rows }))
  }, [columnByKey, groupRowsByColumnKey, groupValueOrder, language, paginatedRows])

  /** Los DOS agrupados a la vez: el de fuera parte las filas y el de dentro
   * parte cada uno de esos bloques. Vacío si no están los dos activos. */
  const nestedGroups = useMemo<Array<YearGroup<RowType>>>(() => {
    const valueColumn = groupRowsByColumnKey ? columnByKey.get(groupRowsByColumnKey) : undefined
    const porFecha = (groupRowsByMonth || groupRowsByYearMonth) && monthSortColumn
    if (!valueColumn || !porFecha || !monthSortColumn) return []

    const porValor = (filas: RowType[]): Array<GroupedRows<RowType>> => {
      const grupos = new Map<string, RowType[]>()
      filas.forEach((row) => {
        const title = normalizeString(readCellValue(row, valueColumn)).trim() || '—'
        const bucket = grupos.get(title)
        if (bucket) bucket.push(row)
        else grupos.set(title, [row])
      })
      return [...grupos.entries()]
        .sort((left, right) =>
          groupValueOrder === 'desc'
            ? right[0].localeCompare(left[0], language)
            : left[0].localeCompare(right[0], language),
        )
        .map(([title, rows]) => ({ key: `valor-${title}`, title, rows }))
    }

    const porMes = (filas: RowType[]): Array<GroupedRows<RowType>> => {
      const grupos = new Map<string, RowType[]>()
      filas.forEach((row) => {
        const monthKey = getMonthKey(toTimestamp(readCellValue(row, monthSortColumn)))
        const bucket = grupos.get(monthKey)
        if (bucket) bucket.push(row)
        else grupos.set(monthKey, [row])
      })
      return [...grupos.keys()]
        .sort((left, right) => {
          const a = toComparableMonthKey(left)
          const b = toComparableMonthKey(right)
          if (a === null && b === null) return 0
          if (a === null) return 1
          if (b === null) return -1
          return monthSortDirection === 'asc' ? a - b : b - a
        })
        .map((monthKey) => ({
          key: `mes-${monthKey}`,
          title: getMonthLabel(monthKey, language, copy.monthNoDate),
          rows: grupos.get(monthKey) ?? [],
        }))
    }

    const fuera = groupValueFirst ? porValor : porMes
    const dentro = groupValueFirst ? porMes : porValor

    return fuera(paginatedRows).map((grupo) => ({
      key: grupo.key,
      title: grupo.title,
      count: grupo.rows.length,
      months: dentro(grupo.rows).map((hijo) => ({
        ...hijo,
        key: `${grupo.key}|${hijo.key}`,
      })),
    }))
  }, [
    columnByKey,
    copy.monthNoDate,
    groupRowsByColumnKey,
    groupRowsByMonth,
    groupRowsByYearMonth,
    groupValueFirst,
    groupValueOrder,
    language,
    monthSortColumn,
    monthSortDirection,
    paginatedRows,
  ])

  /** Grupos plegados (año o mes). Vacío = todo desplegado. */
  const [collapsedGroups, setCollapsedGroups] = useState<ReadonlySet<string>>(new Set())
  const toggleGroup = (key: string) =>
    setCollapsedGroups((prev) => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })

  const paginationRange = useMemo(() => {
    if (sortedRows.length === 0) {
      return { from: 0, to: 0 }
    }

    if (!enablePagination) {
      return { from: 1, to: sortedRows.length }
    }

    const from = ((effectiveCurrentPage - 1) * effectivePageSize) + 1
    const to = Math.min(effectiveCurrentPage * effectivePageSize, sortedRows.length)
    return { from, to }
  }, [effectiveCurrentPage, effectivePageSize, enablePagination, sortedRows.length])

  const summaryText = useMemo(() => {
    const summaryDateColumn = monthSortColumn
    if (!summaryDateColumn) {
      return copy.recordsLabel(filteredRows.length, rows.length, '--/--/--', '--/--/--')
    }

    const timestamps = filteredRows
      .map((row) => toTimestamp(readCellValue(row, summaryDateColumn)))
      .filter((timestamp): timestamp is number => timestamp !== null)

    if (timestamps.length === 0) {
      return copy.recordsLabel(filteredRows.length, rows.length, '--/--/--', '--/--/--')
    }

    const minTimestamp = Math.min(...timestamps)
    const maxTimestamp = Math.max(...timestamps)
    return copy.recordsLabel(
      filteredRows.length,
      rows.length,
      formatDateShort(minTimestamp),
      formatDateShort(maxTimestamp),
    )
  }, [copy, filteredRows, monthSortColumn, rows.length])

  /** M15: aplica el cambio al estado interno o lo delega si viene controlado. */
  function updateColumnOrder(compute: (previous: string[]) => string[]) {
    if (isOrderControlled) {
      onColumnOrderChange?.(compute(mergeColumnOrder(orderedColumnKeys, columnKeys)))
      return
    }
    setInternalOrderedColumnKeys((previous) => compute(mergeColumnOrder(previous, columnKeys)))
  }

  function updateHiddenColumns(compute: (previous: Set<string>) => Set<string>) {
    if (isHiddenControlled) {
      onHiddenColumnsChange?.([...compute(hiddenColumnKeys)])
      return
    }
    setInternalHiddenColumnKeys((previous) => compute(previous))
  }

  function moveColumn(columnKey: string, direction: 'up' | 'down') {
    updateColumnOrder((normalizedPrevious) => {
      const index = normalizedPrevious.indexOf(columnKey)
      if (index < 0) {
        return normalizedPrevious
      }

      const targetIndex = direction === 'up' ? index - 1 : index + 1
      if (targetIndex < 0 || targetIndex >= normalizedPrevious.length) {
        return normalizedPrevious
      }

      const next = [...normalizedPrevious]
      const [currentColumn] = next.splice(index, 1)
      next.splice(targetIndex, 0, currentColumn)
      return next
    })
  }

  function toggleColumnVisibility(columnKey: string) {
    updateHiddenColumns((previous) => {
      const next = new Set(previous)
      if (next.has(columnKey)) {
        next.delete(columnKey)
        return next
      }

      const visibleCount = columnKeys.length - next.size
      if (visibleCount <= 1) {
        return previous
      }

      next.add(columnKey)
      return next
    })
  }

  function showAllColumns() {
    updateHiddenColumns(() => new Set())
  }

  function applyDateFilter() {
    if (enablePagination) {
      setCurrentPage(1)
    }
    setAppliedDateFilter({
      ...draftDateFilter,
      columnKey: effectiveDraftDateColumnKey,
    })
  }

  function applyLast30Days() {
    const today = new Date()
    const last30 = new Date(today)
    last30.setDate(today.getDate() - 30)

    const nextFilter: DateFilterState = {
      columnKey: effectiveDraftDateColumnKey,
      from: formatDateInputValue(last30),
      to: formatDateInputValue(today),
    }

    setDraftDateFilter(nextFilter)
    if (enablePagination) {
      setCurrentPage(1)
    }
    setAppliedDateFilter(nextFilter)
  }

  function handleColumnSortChange(columnKey: string, state: MiniSortState) {
    // Bail-out si no hay cambio: los MiniToolsButtons de cada cabecera notifican
    // su estado en cada render (su efecto depende de la identidad del callback);
    // sin este guard, cada notificación crearía un objeto nuevo → re-render →
    // bucle infinito ("Maximum update depth exceeded").
    setColumnSortStates((prev) => (prev[columnKey] === state ? prev : { ...prev, [columnKey]: state }))
    if (enablePagination) setCurrentPage(1)
  }

  function handleColumnLockChange(columnKey: string, locked: boolean, badge: number | null) {
    if (locked) {
      setColumnLockOrders((prev) =>
        columnKey in prev ? prev : { ...prev, [columnKey]: badge ?? (Object.keys(prev).length + 1) },
      )
    } else {
      setColumnLockOrders((prev) => {
        // No estaba bloqueada → nada que cambiar. Devolver `prev` evita el
        // re-render y rompe el bucle de notificación de los MiniToolsButtons.
        if (!(columnKey in prev)) return prev
        const next = { ...prev }
        delete next[columnKey]
        return next
      })
    }
  }

  function clearFilters() {
    if (!isSearchLocked) {
      setSearchTerm('')
    }

    const clearedFilter: DateFilterState = {
      columnKey: effectiveDraftDateColumnKey,
      from: '',
      to: '',
    }
    setDraftDateFilter(clearedFilter)
    if (enablePagination) {
      setCurrentPage(1)
    }
    setAppliedDateFilter(clearedFilter)
  }

  function handleExpandClick(event: React.MouseEvent<HTMLElement>, value: unknown, columnLabel: string, loader?: ExpandItemLoader) {
    event.stopPropagation()
    const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
    const items = Array.isArray(value)
      ? value.map(String).filter(Boolean)
      : [normalizeString(value)]
    if (items.length > 1 || (items.length === 1 && !!loader)) {
      setExpandedCell({ type: 'panel', items, label: columnLabel, loader })
    } else {
      setExpandedCell({ type: 'balloon', content: items[0] || '', rect })
    }
  }

  function renderCellContent(row: RowType, column: TableWithPanelColumn<RowType>): ReactNode {
    if (!column.expandable) {
      return column.render ? column.render(row) : renderFallbackValue(readCellValue(row, column))
    }
    const value = readCellValue(row, column)
    const items = Array.isArray(value) ? value.map(String).filter(Boolean) : null
    if (items && items.length > 1) {
      return (
        <button
          className={styles.expandCellTrigger}
          onClick={(e) => handleExpandClick(e, value, column.label, column.expandItemLoader)}
        >
          <span className={styles.expandBadge}>{items.length}</span>
        </button>
      )
    }
    const displayContent = column.render ? column.render(row) : renderFallbackValue(value)
    const textContent = items ? (items[0] || '') : normalizeString(value)
    return (
      <button
        className={cx(styles.expandCellTrigger, styles.expandCellSingle)}
        onClick={(e) => handleExpandClick(e, textContent, column.label, column.expandItemLoader)}
      >
        {displayContent}
      </button>
    )
  }

  function handleResizeStart(event: React.MouseEvent<HTMLDivElement>, columnKey: string) {
    if (!enableColumnResize) return
    event.preventDefault()
    event.stopPropagation()

    const isDivider = columnResizeDivider === columnKey
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    if (isDivider) {
      const dividerIndex = visibleColumns.findIndex((c) => c.key === columnKey)
      if (dividerIndex < 0 || dividerIndex >= visibleColumns.length - 1) return

      const leftKeys = visibleColumns.slice(0, dividerIndex + 1).map((c) => c.key)
      const rightKeys = visibleColumns.slice(dividerIndex + 1).map((c) => c.key)

      const startWidths: Record<string, number> = {}
      ;[...leftKeys, ...rightKeys].forEach((key) => {
        const th = document.querySelector(`th[data-column-key="${key}"]`) as HTMLTableCellElement | null
        startWidths[key] = columnWidths[key] ?? th?.getBoundingClientRect().width ?? 150
      })

      const leftTotal = leftKeys.reduce((s, k) => s + (startWidths[k] ?? 0), 0)
      const rightTotal = rightKeys.reduce((s, k) => s + (startWidths[k] ?? 0), 0)

      resizingRef.current = {
        mode: 'proportional',
        dividerKey: columnKey,
        startX: event.clientX,
        leftKeys,
        rightKeys,
        startWidths,
        leftTotalWidth: leftTotal,
        rightTotalWidth: rightTotal,
        totalWidth: leftTotal + rightTotal,
      }
    } else {
      const th = (event.currentTarget as HTMLElement).closest('th') as HTMLTableCellElement | null
      const startWidth = columnWidths[columnKey] ?? th?.getBoundingClientRect().width ?? 100
      resizingRef.current = {
        mode: 'single',
        columnKey,
        startX: event.clientX,
        startWidth,
      }
    }
  }

  useEffect(() => {
    if (!enableColumnResize) return undefined

    function onMouseMove(e: MouseEvent) {
      const drag = resizingRef.current
      if (!drag) return

      if (drag.mode === 'single') {
        const delta = e.clientX - drag.startX
        const newWidth = Math.max(tableResizeMinWidth, Math.round(drag.startWidth + delta))
        setColumnWidths((prev) => ({ ...prev, [drag.columnKey]: newWidth }))
        return
      }

      const delta = e.clientX - drag.startX
      const minLeft = drag.leftKeys.length * tableResizeMinWidth
      const minRight = drag.rightKeys.length * tableResizeMinWidth
      const maxLeft = drag.totalWidth - minRight
      const nextLeft = Math.max(minLeft, Math.min(maxLeft, Math.round(drag.leftTotalWidth + delta)))
      const nextRight = drag.totalWidth - nextLeft

      const leftWidths = scaleColumnGroupToTotal(drag.leftKeys, drag.startWidths, nextLeft, tableResizeMinWidth)
      const rightWidths = scaleColumnGroupToTotal(drag.rightKeys, drag.startWidths, nextRight, tableResizeMinWidth)
      setColumnWidths((prev) => ({ ...prev, ...leftWidths, ...rightWidths }))
    }

    function onMouseUp() {
      resizingRef.current = null
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
    }

    window.addEventListener('mousemove', onMouseMove)
    window.addEventListener('mouseup', onMouseUp)
    return () => {
      window.removeEventListener('mousemove', onMouseMove)
      window.removeEventListener('mouseup', onMouseUp)
    }
  }, [enableColumnResize])

  useEffect(() => {
    if (!expandedCell) return undefined
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') closePanel()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [expandedCell])

  const showMonthButtons = showMonthSortButtons && Boolean(monthSortColumn)
  const showPagination = enablePagination && sortedRows.length > 0

  // N4: nº de columnas del cuerpo (con la columna del expansor si aplica).
  // Con la flecha dentro de la primera celda no hay columna que sumar.
  const expanderColumn = Boolean(renderExpandedRow) && !expanderInFirstCell
  const bodyColSpan = visibleColumns.length + (expanderColumn ? 1 : 0)

  // Tabla expandida: el ancho de cada columna lo pide su rótulo (mayúsculas a
  // .78rem ≈ 9px por letra, más la flecha de herramientas y el relleno), salvo
  // que la columna traiga el suyo o el usuario la haya arrastrado.
  const wideWidths = wideColumns
    ? visibleColumns.map((column) => {
      const dragged = columnWidths[column.key]
      if (dragged !== undefined) return dragged
      if (typeof column.width === 'number') return column.width
      return Math.max(wideColumnMinWidth, Math.round(String(column.label).length * 9 + 58))
    })
    : null
  const wideTotal = wideWidths
    ? wideWidths.reduce((sum, width) => sum + width, 0) + (expanderColumn ? 40 : 0)
    : 0

  /** Fila de datos + (si aplica) su fila expandida animada. Compartido por el
   * render agrupado por meses y el plano. */
  /** Fila separadora de un grupo (año o mes): ocupa TODAS las columnas y pliega.
   *
   * El botón lleva el `aria-expanded`, así que el estado de plegado se anuncia;
   * la fila entera es pulsable porque el botón la cubre. */
  function renderGroupDivider({
    groupKey,
    title,
    count,
    open,
    level,
  }: {
    groupKey: string
    title: string
    count: number
    open: boolean
    level: 'year' | 'month'
  }): ReactNode {
    return (
      <tr
        className={cx(
          styles.monthDividerRow,
          level === 'year' ? styles.yearDividerRow : styles.monthLevelDividerRow,
        )}
      >
        <td colSpan={bodyColSpan}>
          <button
            type="button"
            className={styles.groupDividerToggle}
            aria-expanded={open}
            onClick={() => toggleGroup(groupKey)}
          >
            <ChevronDown
              size={15}
              aria-hidden
              className={cx(styles.groupDividerChevron, !open && styles.groupDividerChevronClosed)}
            />
            <span className={styles.monthDividerTitle}>{title}</span>
            <span className={styles.monthDividerCount}>{copy.monthRecordCount(count)}</span>
          </button>
        </td>
      </tr>
    )
  }

  /** La flecha de abrir/cerrar una fila; se pinta en su columna o en la 1ª celda. */
  function expanderButton(resolvedRowKey: string, isOpen: boolean): ReactNode {
    return (
      <button
        type="button"
        className={cx(styles.expanderButton, isOpen && styles.expanderButtonOpen)}
        aria-expanded={isOpen}
        aria-label={isOpen ? copy.collapseRow : copy.expandRow}
        onClick={(event) => {
          event.stopPropagation()
          toggleExpandedRow(resolvedRowKey)
        }}
      >
        <ChevronDown size={15} />
      </button>
    )
  }

  function renderBodyRow(row: RowType, index: number, resolvedRowKey: string): ReactNode {
    const isOpen = openExpandedRows.has(resolvedRowKey)
    // La tabla tiene filas expandibles, y ADEMÁS esta lo es (ver `canExpandRow`).
    const puedeAbrir = Boolean(renderExpandedRow) && (canExpandRow?.(row, index) ?? true)
    return (
      <Fragment key={resolvedRowKey}>
        <tr
          className={
            cx(rowClassName?.(row, index), puedeAbrir && styles.expandableRow) || undefined
          }
          title={rowTitle?.(row, index)}
          onClick={
            puedeAbrir
              ? (event) => {
                  // La fila entera despliega, salvo que el clic sea sobre un
                  // control propio (enlaces, botones de celda…).
                  const target = event.target as HTMLElement
                  if (target.closest('a, button, input, select, textarea, label')) return
                  toggleExpandedRow(resolvedRowKey)
                }
              : undefined
          }
        >
          {expanderColumn && (
            <td className={styles.expanderCell}>
              {puedeAbrir && expanderButton(resolvedRowKey, isOpen)}
            </td>
          )}
          {visibleColumns.map((column, columnIndex) => {
            const cellText = normalizeString(readCellValue(row, column))
            const isCellDivider = enableColumnResize && columnResizeDivider === column.key
            // La flecha vive en la primera celda: va DELANTE de su contenido y,
            // si esta fila no se abre, deja su hueco para no descuadrar la
            // columna (misma razón que `canExpandRow`).
            const conFlecha = Boolean(renderExpandedRow) && expanderInFirstCell && columnIndex === 0
            const contenido = renderCellContent(row, column)
            return (
              <td
                key={`${resolvedRowKey}-${column.key}`}
                className={isCellDivider ? styles.tdDivider : undefined}
                style={column.align ? { textAlign: column.align } : undefined}
                title={column.expandable ? undefined : (cellText || undefined)}
              >
                {conFlecha ? (
                  <span className={styles.cellWithExpander}>
                    {puedeAbrir ? (
                      expanderButton(resolvedRowKey, isOpen)
                    ) : (
                      <span className={styles.expanderSpacer} aria-hidden />
                    )}
                    {contenido}
                  </span>
                ) : (
                  contenido
                )}
              </td>
            )
          })}
        </tr>
        {puedeAbrir && renderExpandedRow && mountedExpandedRows.has(resolvedRowKey) && (
          <tr className={styles.expandedRow}>
            <td colSpan={bodyColSpan}>
              <div
                className={cx(
                  styles.expandOuter,
                  isOpen && styles.expandOuterOpen,
                  wideColumns && styles.expandOuterWide,
                )}
              >
                <div className={styles.expandInner}>
                  <div className={styles.expandContent}>{renderExpandedRow(row, index)}</div>
                </div>
              </div>
            </td>
          </tr>
        )}
      </Fragment>
    )
  }
  const shellStyle: CSSProperties = {
    ...(fillViewportHeight ? { '--table-viewport-offset': `${viewportOffset}px` } as CSSProperties : {}),
    ...(fixedHeight ? { '--table-fixed-height': `${fixedHeightPx}px` } as CSSProperties : {}),
  }

  return (
    <div
      className={cx(
        styles.tableShell,
        density === 'comfortable' && styles.densityComfortable,
        fillAvailableHeight && styles.tableShellFillAvailable,
        className,
      )}
      style={shellStyle}
    >
      {showControlPanel && (
        <div className={styles.tableControlsRow}>
          <div className={styles.columnsOptionsContainer}>
            <div className={cx(styles.columnsOptionsGroup, styles.columnsOptionsLeft)}>
              {summaryLeadingSlot}
              <div className={styles.columnsOptionsSummary}>{summaryText}</div>
            </div>

            <div
              className={cx(
                styles.columnsOptionsGroup,
                styles.columnsOptionsRight,
                isOptionsPanelOpen && styles.columnsOptionsRightOpen,
              )}
            >
              {showCreateButton && (
                <Button
                  variant="secondary"
                  size="xs"
                  className={cx(styles.toolbarButton, styles.createButton)}
                  onClick={onCreateClick}
                >
                  {createButtonLabel || copy.createButton}
                </Button>
              )}

              <Button
                variant="secondary"
                size="xs"
                className={styles.columnsOptionsToggle}
                onClick={() => setIsOptionsPanelOpen((previous) => !previous)}
                title={isOptionsPanelOpen ? copy.hideOptionsTitle : copy.showOptionsTitle}
                aria-expanded={isOptionsPanelOpen}
              >
                <span>{copy.optionsToggle}</span>
                <span className={styles.toggleIcon} aria-hidden="true">
                  {isOptionsPanelOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                </span>
              </Button>
            </div>

            {isOptionsPanelOpen && (
              <div className={cx(styles.columnsOptionsPanel, styles.columnsOptionsPanelOpen)}>
                <div className={styles.columnsPanelHeader}>
                  {showColumnsToggle && (
                    <div className={styles.columnsToggleWrapper}>
                      <Button
                        variant="secondary"
                        size="xs"
                        className={styles.columnsToggleBtn}
                        onClick={() => setIsColumnsPanelOpen((previous) => !previous)}
                        aria-expanded={isColumnsPanelOpen}
                      >
                        {copy.hideOrderColumns}
                      </Button>

                      {isColumnsPanelOpen && (
                        <div className={styles.columnsPanel}>
                          <div className={styles.columnsList}>
                            {effectiveOrderedColumnKeys.map((columnKey) => {
                              const column = columnByKey.get(columnKey)
                              if (!column) {
                                return null
                              }

                              const isHidden = effectiveHiddenColumnKeys.has(columnKey)
                              const index = effectiveOrderedColumnKeys.indexOf(columnKey)
                              const isFirst = index === 0
                              const isLast = index === (effectiveOrderedColumnKeys.length - 1)

                              return (
                                <div key={columnKey} className={styles.columnListItem}>
                                  <label className={styles.columnListLabel}>
                                    <input
                                      type="checkbox"
                                      checked={!isHidden}
                                      onChange={() => toggleColumnVisibility(columnKey)}
                                    />
                                    <span>{column.label}</span>
                                  </label>
                                  <div className={styles.columnSortTools}>
                                    <IconButton
                                      variant="default"
                                      size="xs"
                                      className={styles.columnSortButton}
                                      onClick={() => moveColumn(columnKey, 'up')}
                                      disabled={isFirst}
                                      title={copy.columnMoveUp}
                                      aria-label={copy.columnMoveUp}
                                    >
                                      <ChevronUp size={12} />
                                    </IconButton>
                                    <IconButton
                                      variant="default"
                                      size="xs"
                                      className={styles.columnSortButton}
                                      onClick={() => moveColumn(columnKey, 'down')}
                                      disabled={isLast}
                                      title={copy.columnMoveDown}
                                      aria-label={copy.columnMoveDown}
                                    >
                                      <ChevronDown size={12} />
                                    </IconButton>
                                  </div>
                                </div>
                              )
                            })}
                          </div>

                          <Button
                            variant="secondary"
                            size="xs"
                            className={styles.linkButton}
                            onClick={showAllColumns}
                          >
                            {copy.showAllColumns}
                          </Button>
                        </div>
                      )}
                    </div>
                  )}

                  <span className={styles.columnsDivider} aria-hidden="true" />

                  <div className={styles.searchGroup}>
                    <input
                      type="text"
                      value={searchTerm}
                      onChange={(event) => {
                        if (enablePagination) {
                          setCurrentPage(1)
                        }
                        setSearchTerm(event.target.value)
                      }}
                      placeholder={copy.searchPlaceholder}
                    />

                    <IconButton
                      variant="default"
                      size="xs"
                      className={styles.iconGhostButton}
                      onClick={() => setIsSearchLocked((previous) => !previous)}
                      title={copy.searchLockTitle}
                      aria-label={copy.searchLockTitle}
                    >
                      {isSearchLocked ? <Lock size={12} /> : <LockOpen size={12} />}
                    </IconButton>
                    <IconButton
                      variant="default"
                      size="xs"
                      className={styles.iconGhostButton}
                      onClick={() => {
                        if (enablePagination) {
                          setCurrentPage(1)
                        }
                        setSearchTerm('')
                      }}
                      title={copy.searchClearTitle}
                      aria-label={copy.searchClearTitle}
                    >
                      <Trash2 size={12} />
                    </IconButton>
                  </div>

                  <span className={styles.columnsDivider} aria-hidden="true" />

                  <div className={styles.dateFilterSection}>
                    {dateColumns.length > 1 ? (
                      <select
                        className={styles.dateColumnSelect}
                        value={effectiveDraftDateColumnKey}
                        onChange={(event) => {
                          const columnKey = event.target.value
                          setDraftDateFilter((previous) => ({ ...previous, columnKey }))
                        }}
                        disabled={dateColumns.length === 0}
                      >
                        {dateColumns.map((column) => (
                          <option key={column.key} value={column.key}>
                            {column.label}
                          </option>
                        ))}
                      </select>
                    ) : null}

                    <DateMiniFilter
                      fromLabel={copy.dateFrom}
                      toLabel={copy.dateTo}
                      startDate={draftDateFilter.from}
                      endDate={draftDateFilter.to}
                      disabled={dateColumns.length === 0}
                      onStartDateChange={(from) => {
                        setDraftDateFilter((previous) => ({ ...previous, from }))
                      }}
                      onEndDateChange={(to) => {
                        setDraftDateFilter((previous) => ({ ...previous, to }))
                      }}
                      onApply={applyDateFilter}
                      onClear={clearFilters}
                      onApplyLast30Days={applyLast30Days}
                    />
                  </div>

                  {showMonthButtons && (
                    <div className={styles.monthSortSegment}>
                      <Button
                        variant={monthSortDirection === 'asc' ? 'navy' : 'secondary'}
                        size="xs"
                        className={cx(
                          styles.monthSortSegmentButton,
                          monthSortDirection === 'asc' && styles.monthSortSegmentButtonActive,
                        )}
                        onClick={() => {
                          if (enablePagination) {
                            setCurrentPage(1)
                          }
                          setMonthSortDirection('asc')
                        }}
                      >
                        {copy.sortMonthsOldToNew}
                      </Button>
                      <Button
                        variant={monthSortDirection === 'desc' ? 'navy' : 'secondary'}
                        size="xs"
                        className={cx(
                          styles.monthSortSegmentButton,
                          monthSortDirection === 'desc' && styles.monthSortSegmentButtonActive,
                        )}
                        onClick={() => {
                          if (enablePagination) {
                            setCurrentPage(1)
                          }
                          setMonthSortDirection('desc')
                        }}
                      >
                        {copy.sortMonthsNewToOld}
                      </Button>
                    </div>
                  )}

                  {panelTrailingSlot && (
                    <>
                      <span className={styles.columnsDivider} aria-hidden="true" />
                      {panelTrailingSlot}
                    </>
                  )}

                </div>
              </div>
            )}
          </div>
        </div>
      )}

      <div
        ref={scrollRef}
        className={cx(
          styles.tableScroll,
          fillAvailableHeight && styles.tableScrollFillAvailable,
          fillViewportHeight && styles.tableScrollFillViewport,
          fixedHeight && styles.tableScrollFixedHeight,
        )}
      >
        <table
          className={styles.dataTable}
          style={wideWidths ? { width: `max(100%, ${wideTotal}px)` } : undefined}
        >
          {wideWidths && (
            // Con `table-layout: fixed` y una primera fila de `colSpan` (la de
            // grupos), los anchos solo se respetan si los dice un <colgroup>.
            <colgroup>
              {expanderColumn && <col style={{ width: '40px' }} />}
              {visibleColumns.map((column, index) => (
                <col key={column.key} style={{ width: `${wideWidths[index]}px` }} />
              ))}
            </colgroup>
          )}
          <thead className={headerGroupSpans.length > 0 ? styles.theadGrouped : undefined}>
            {headerGroupSpans.length > 0 && (
              <tr className={styles.groupHeaderRow}>
                {expanderColumn && <th aria-hidden className={styles.groupHeaderEmpty} />}
                {headerGroupSpans.map(({ group, span }, index) =>
                  group ? (
                    <th
                      key={`${group.key}-${index}`}
                      scope="colgroup"
                      colSpan={span}
                      className={cx(
                        styles.groupHeaderCell,
                        collapsibleColumnGroups && styles.groupHeaderCellCollapsible,
                        collapsedColumnGroups.has(group.key) && styles.groupHeaderCellCollapsed,
                      )}
                      title={group.label}
                    >
                      {collapsibleColumnGroups ? (
                        <button
                          type="button"
                          className={styles.groupHeaderToggle}
                          aria-expanded={!collapsedColumnGroups.has(group.key)}
                          aria-label={
                            collapsedColumnGroups.has(group.key)
                              ? copy.expandColumnGroup(group.label)
                              : copy.collapseColumnGroup(group.label)
                          }
                          onClick={() => toggleColumnGroup(group.key)}
                        >
                          {collapsedColumnGroups.has(group.key)
                            ? <ChevronsRight size={13} aria-hidden />
                            : <ChevronsLeft size={13} aria-hidden />}
                          <span className={styles.groupHeaderToggleLabel}>{group.label}</span>
                        </button>
                      ) : group.label}
                    </th>
                  ) : (
                    // Un tramo sin grupo: hueco, pero tiene que ocupar su sitio
                    // o las columnas de debajo se desalinearían del rótulo.
                    <th key={`sin-grupo-${index}`} aria-hidden colSpan={span} className={styles.groupHeaderEmpty} />
                  ),
                )}
              </tr>
            )}
            <tr>
              {expanderColumn && <th scope="col" className={styles.expanderCell} aria-label={copy.expandRow} />}
              {visibleColumns.map((column) => {
                const isSortable = enableColumnSort && column.sortable !== false && !column.header
                const resolvedWidth = columnWidths[column.key] !== undefined
                  ? columnWidths[column.key]
                  : column.width
                const thStyle: CSSProperties = resolvedWidth !== undefined
                  ? { width: typeof resolvedWidth === 'number' ? `${resolvedWidth}px` : resolvedWidth }
                  : {}
                const isDividerColumn = enableColumnResize && columnResizeDivider === column.key
                return (
                  <th key={column.key} scope="col" style={thStyle} data-column-key={column.key} title={column.label} className={isDividerColumn ? styles.thDivider : undefined}>
                    <div className={styles.thContent}>
                      {isSortable && (
                        <>
                          {/* Chevron: despliega en línea (con animación) el candado + las flechas. */}
                          <button
                            type="button"
                            className={cx(
                              styles.thToolsToggle,
                              expandedHeaders.has(column.key) && styles.thToolsToggleOpen,
                            )}
                            aria-label={copy.columnTools}
                            aria-expanded={expandedHeaders.has(column.key)}
                            onClick={(event) => {
                              event.stopPropagation()
                              setExpandedHeaders((prev) => {
                                const next = new Set(prev)
                                if (next.has(column.key)) next.delete(column.key)
                                else next.add(column.key)
                                return next
                              })
                            }}
                          >
                            <ChevronRight size={10} />
                          </button>
                          <div
                            className={cx(
                              styles.thMiniToolsWrap,
                              expandedHeaders.has(column.key) && styles.thMiniToolsWrapOpen,
                            )}
                          >
                            <MiniToolsButtons
                              size="xs"
                              showLock
                              showSort
                              showSearch={false}
                              showDelete={false}
                              lockSortWhenLocked={false}
                              sortScope={tableSortScope}
                              relatedGroup={tableSortScope}
                              progressionEnabled
                              className={styles.thMiniTools}
                              onSortChange={(state) => handleColumnSortChange(column.key, state)}
                              onLockChange={(locked, badge) => handleColumnLockChange(column.key, locked, badge)}
                            />
                          </div>
                        </>
                      )}
                      <span className={styles.thLabel}>
                        {column.header ?? column.label}
                      </span>
                    </div>
                    {enableColumnResize && (
                      <div
                        className={cx(
                          styles.resizeHandle,
                          isDividerColumn && styles.resizeHandleProportional,
                        )}
                        onMouseDown={(e) => handleResizeStart(e, column.key)}
                      />
                    )}
                  </th>
                )
              })}
            </tr>
          </thead>

          <tbody>
            {visibleColumns.length === 0 && (
              <tr>
                <td colSpan={1} className={styles.emptyCell}>{copy.noVisibleColumns}</td>
              </tr>
            )}

            {visibleColumns.length > 0 && paginatedRows.length === 0 && (
              <tr>
                <td colSpan={bodyColSpan} className={styles.emptyCell}>
                  {emptyStateLabel || copy.noRecords}
                </td>
              </tr>
            )}

            {visibleColumns.length > 0 && paginatedRows.length > 0 && (
              nestedGroups.length > 0
                // Los dos agrupados: bloques de fuera y, dentro, los de dentro.
                ? nestedGroups.map((grupo) => {
                  const abierto = !collapsedGroups.has(grupo.key)
                  return (
                    <Fragment key={grupo.key}>
                      {renderGroupDivider({
                        groupKey: grupo.key,
                        title: grupo.title,
                        count: grupo.count,
                        open: abierto,
                        level: 'year',
                      })}

                      {abierto && grupo.months.map((hijo) => {
                        const hijoAbierto = !collapsedGroups.has(hijo.key)
                        return (
                          <Fragment key={hijo.key}>
                            {renderGroupDivider({
                              groupKey: hijo.key,
                              title: hijo.title,
                              count: hijo.rows.length,
                              open: hijoAbierto,
                              level: 'month',
                            })}

                            {hijoAbierto && hijo.rows.map((row, index) =>
                              renderBodyRow(row, index, `${hijo.key}-${rowKey(row, index)}`),
                            )}
                          </Fragment>
                        )
                      })}
                    </Fragment>
                  )
                })
                : valueGroups.length > 0
                // Un nivel: una fila separadora por valor de la columna.
                ? valueGroups.map((group) => {
                  const open = !collapsedGroups.has(group.key)
                  return (
                    <Fragment key={group.key}>
                      {renderGroupDivider({
                        groupKey: group.key,
                        title: group.title,
                        count: group.rows.length,
                        open,
                        level: 'month',
                      })}

                      {open && group.rows.map((row, index) =>
                        renderBodyRow(row, index, `${group.key}-${rowKey(row, index)}`),
                      )}
                    </Fragment>
                  )
                })
                : groupRowsByYearMonth && monthSortColumn
                // Dos niveles plegables: fila del año y, dentro, fila de cada mes.
                ? yearGroups.map((year) => {
                  const yearOpen = !collapsedGroups.has(year.key)
                  return (
                    <Fragment key={year.key}>
                      {renderGroupDivider({
                        groupKey: year.key,
                        title: year.title,
                        count: year.count,
                        open: yearOpen,
                        level: 'year',
                      })}

                      {yearOpen && year.months.map((month) => {
                        const monthOpen = !collapsedGroups.has(month.key)
                        return (
                          <Fragment key={month.key}>
                            {renderGroupDivider({
                              groupKey: month.key,
                              title: month.title,
                              count: month.rows.length,
                              open: monthOpen,
                              level: 'month',
                            })}

                            {monthOpen && month.rows.map((row, index) =>
                              renderBodyRow(row, index, `${month.key}-${rowKey(row, index)}`),
                            )}
                          </Fragment>
                        )
                      })}
                    </Fragment>
                  )
                })
                : groupRowsByMonth && monthSortColumn
                  ? groupedRows.map((group) => (
                    <Fragment key={group.key}>
                      <tr className={styles.monthDividerRow}>
                        <td colSpan={bodyColSpan}>
                          <div className={styles.monthDividerContent}>
                            <span className={styles.monthDividerTitle}>{group.title}</span>
                            <span className={styles.monthDividerCount}>
                              {copy.monthRecordCount(group.rows.length)}
                            </span>
                          </div>
                        </td>
                      </tr>

                      {group.rows.map((row, index) =>
                        renderBodyRow(row, index, `${group.key}-${rowKey(row, index)}`),
                      )}
                    </Fragment>
                  ))
                  : paginatedRows.map((row, index) => renderBodyRow(row, index, rowKey(row, index)))
            )}
          </tbody>
        </table>
      </div>

      {expandedCell?.type === 'balloon' && (() => {
        const left = Math.max(8, Math.min(expandedCell.rect.left, window.innerWidth - 376))
        const top = expandedCell.rect.bottom + 8
        return (
          <>
            <div className={styles.balloonBackdrop} onClick={() => setExpandedCell(null)} />
            <div className={styles.balloon} style={{ top, left }}>
              {expandedCell.content || '-'}
            </div>
          </>
        )
      })()}

      {expandedCell?.type === 'panel' && (() => {
        const filteredItems = panelSearchTerm.trim()
          ? expandedCell.items.filter((item) =>
              item.toLowerCase().includes(panelSearchTerm.trim().toLowerCase()),
            )
          : expandedCell.items
        return (
          <div className={styles.panelBackdrop} onClick={closePanel}>
            <div className={styles.panelDrawer} onClick={(e) => e.stopPropagation()}>
              <div className={styles.panelDrawerHeader}>
                <h3 className={styles.panelDrawerTitle}>{expandedCell.label}</h3>
                <span className={styles.panelDrawerCount}>{expandedCell.items.length}</span>
                <button className={styles.panelDrawerClose} onClick={closePanel} aria-label={copy.close}>
                  <X size={14} />
                </button>
              </div>
              <div className={styles.panelSearchBar}>
                <input
                  className={styles.panelSearchInput}
                  type="text"
                  value={panelSearchTerm}
                  onChange={(e) => setPanelSearchTerm(e.target.value)}
                  placeholder={copy.searchPlaceholder}
                />
                {panelSearchTerm && (
                  <button className={styles.panelSearchClear} onClick={() => setPanelSearchTerm('')} aria-label={copy.searchClearTitle}>
                    <X size={12} />
                  </button>
                )}
              </div>
              <div className={styles.panelDrawerBody}>
                {filteredItems.length === 0 ? (
                  <div className={styles.panelNoResults}>{copy.panelNoResults}</div>
                ) : (
                  filteredItems.map((item, index) => (
                    <PanelAccordionItem key={item + index} item={item} loader={expandedCell.loader} />
                  ))
                )}
              </div>
            </div>
          </div>
        )
      })()}

      {showPagination && (
        <div className={styles.paginationRow}>
          <div className={styles.paginationMeta}>
            <span className={styles.paginationInfo}>
              {copy.paginationSummary(paginationRange.from, paginationRange.to, paginatedRows.length, sortedRows.length, rows.length)}
            </span>
            <label className={styles.pageSizeGroup}>
              <span>{copy.rowsPerPage}</span>
              <select
                value={String(effectivePageSize)}
                onChange={(event) => {
                  setCurrentPage(1)
                  setPageSize(Number(event.target.value))
                }}
              >
                {normalizedPageSizeOptions.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <div className={styles.paginationControls}>
            <div className={styles.paginationButtons}>
              <IconButton
                variant="default"
                size="xs"
                className={styles.paginationIconBtn}
                onClick={() => setCurrentPage(1)}
                disabled={effectiveCurrentPage === 1}
                title={copy.firstPage}
                aria-label={copy.firstPage}
              >
                <ChevronsLeft size={13} />
              </IconButton>
              <IconButton
                variant="default"
                size="xs"
                className={styles.paginationIconBtn}
                onClick={() => setCurrentPage((previous) => Math.max(1, previous - 1))}
                disabled={effectiveCurrentPage === 1}
                title={copy.previousPage}
                aria-label={copy.previousPage}
              >
                <ChevronLeft size={13} />
              </IconButton>
              <span className={styles.paginationPageIndicator}>
                {effectiveCurrentPage}/{totalPages}
              </span>
              <IconButton
                variant="default"
                size="xs"
                className={styles.paginationIconBtn}
                onClick={() => setCurrentPage((previous) => Math.min(totalPages, previous + 1))}
                disabled={effectiveCurrentPage === totalPages}
                title={copy.nextPage}
                aria-label={copy.nextPage}
              >
                <ChevronRight size={13} />
              </IconButton>
              <IconButton
                variant="default"
                size="xs"
                className={styles.paginationIconBtn}
                onClick={() => setCurrentPage(totalPages)}
                disabled={effectiveCurrentPage === totalPages}
                title={copy.lastPage}
                aria-label={copy.lastPage}
              >
                <ChevronsRight size={13} />
              </IconButton>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
