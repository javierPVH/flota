// DX4: primeros tests de la tabla unificada (1.654 líneas, 13 usos) — cubren
// el contrato básico y la fila expandible de N4.
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import {
  TableWithPanel,
  type TableWithPanelColumn,
  type TableWithPanelProps,
} from './TableWithPanel.tsx'

interface Row {
  id: number
  plate: string
  km: number
}

const ROWS: Row[] = [
  { id: 1, plate: '1111AAA', km: 1000 },
  { id: 2, plate: '2222BBB', km: 2000 },
]

const COLUMNS: Array<TableWithPanelColumn<Row>> = [
  { key: 'plate', label: 'Matrícula', getValue: (r) => r.plate },
  { key: 'km', label: 'Km', getValue: (r) => r.km },
]

const MANY: Row[] = Array.from({ length: 30 }, (_, i) => ({
  id: i + 1,
  plate: `${String(i + 1).padStart(4, '0')}AAA`,
  km: (i + 1) * 100,
}))

describe('TableWithPanel', () => {
  it('pagina: 25 por página y la segunda muestra el resto', () => {
    render(
      <TableWithPanel<Row>
        rows={MANY}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        enablePagination
        defaultPageSize={25}
      />,
    )
    expect(screen.getByText('0001AAA')).toBeInTheDocument()
    expect(screen.queryByText('0030AAA')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Página siguiente' }))
    expect(screen.getByText('0030AAA')).toBeInTheDocument()
    expect(screen.queryByText('0001AAA')).not.toBeInTheDocument()
  })

  it('pinta cabeceras con scope=col y las filas', () => {
    render(<TableWithPanel<Row> rows={ROWS} columns={COLUMNS} rowKey={(r) => String(r.id)} />)
    const headers = screen.getAllByRole('columnheader')
    expect(headers.length).toBeGreaterThanOrEqual(2)
    headers.forEach((th) => expect(th).toHaveAttribute('scope', 'col'))
    expect(screen.getByText('1111AAA')).toBeInTheDocument()
    expect(screen.getByText('2222BBB')).toBeInTheDocument()
  })

  describe('cabecera de grupos', () => {
    interface Wide {
      id: number
      plate: string
      kmDate: string
      km: number
      fuelDate: string
      fuel: string
    }
    const WIDE_ROWS: Wide[] = [
      { id: 1, plate: '1111AAA', kmDate: '2026-10-01', km: 1000, fuelDate: '2026-10-02', fuel: '6,8' },
    ]
    const WIDE_COLUMNS: Array<TableWithPanelColumn<Wide>> = [
      { key: 'plate', label: 'Matrícula', getValue: (r) => r.plate },
      { key: 'kmDate', label: 'Última lectura', getValue: (r) => r.kmDate },
      { key: 'km', label: 'Kilómetros', getValue: (r) => r.km },
      { key: 'fuelDate', label: 'Último consumo', getValue: (r) => r.fuelDate },
      { key: 'fuel', label: 'Consumo medio', getValue: (r) => r.fuel },
    ]
    const GRUPOS = [
      { key: 'km', label: 'Kilometraje', columnKeys: ['kmDate', 'km'] },
      { key: 'fuel', label: 'Combustible', columnKeys: ['fuelDate', 'fuel'] },
    ]

    const pintar = (props: Partial<TableWithPanelProps<Wide>> = {}) =>
      render(
        <TableWithPanel<Wide>
          rows={WIDE_ROWS}
          columns={WIDE_COLUMNS}
          rowKey={(r) => String(r.id)}
          columnGroups={GRUPOS}
          {...props}
        />,
      )

    it('va encima de las columnas y cada rótulo abarca las suyas', () => {
      pintar()
      const filas = screen.getAllByRole('row')
      // La primera fila de la tabla es la de grupos; la de columnas, debajo.
      const grupos = within(filas[0]).getAllByRole('columnheader')
      expect(grupos.map((th) => th.textContent)).toEqual(['Kilometraje', 'Combustible'])
      grupos.forEach((th) => expect(th).toHaveAttribute('colspan', '2'))
      expect(within(filas[1]).getByText('Última lectura')).toBeInTheDocument()
    })

    it('al esconder una columna, su grupo encoge', () => {
      pintar({ hiddenColumns: ['km'] })
      const grupos = within(screen.getAllByRole('row')[0]).getAllByRole('columnheader')
      expect(grupos[0]).toHaveAttribute('colspan', '1') // Kilometraje, ya solo la fecha
      expect(grupos[1]).toHaveAttribute('colspan', '2')
    })

    it('un grupo partido por una columna ajena se rotula dos veces', () => {
      // El rótulo abarca lo que tiene al lado: un `colSpan` que saltara por
      // encima de «Matrícula» diría que esa columna también es de kilometraje.
      pintar({ columnOrder: ['kmDate', 'plate', 'km', 'fuelDate', 'fuel'] })
      const grupos = within(screen.getAllByRole('row')[0]).getAllByRole('columnheader')
      expect(grupos.map((th) => th.textContent)).toEqual([
        'Kilometraje',
        'Kilometraje',
        'Combustible',
      ])
    })

    it('un grupo plegable se comprime a su primera columna y vuelve', () => {
      pintar({ collapsibleColumnGroups: true })
      fireEvent.click(screen.getByRole('button', { name: 'Comprimir el grupo Kilometraje' }))
      const grupos = within(screen.getAllByRole('row')[0]).getAllByRole('columnheader')
      expect(grupos[0]).toHaveAttribute('colspan', '1')
      expect(grupos[1]).toHaveAttribute('colspan', '2')
      // Se queda la primera del grupo; la otra deja de pintarse.
      expect(screen.getByText('Última lectura')).toBeInTheDocument()
      expect(screen.queryByText('Kilómetros')).not.toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Desplegar el grupo Kilometraje' }))
      expect(screen.getByText('Kilómetros')).toBeInTheDocument()
    })

    it('expandida, cada columna lleva su ancho y la tabla puede desbordar', () => {
      const { container } = pintar({ wideColumns: true, wideColumnMinWidth: 120 })
      const cols = container.querySelectorAll('col')
      expect(cols).toHaveLength(WIDE_COLUMNS.length)
      // «Última lectura» son 14 letras: pide más que el mínimo.
      expect(parseInt((cols[1] as HTMLElement).style.width, 10)).toBeGreaterThan(120)
      expect(container.querySelector('table')?.style.width).toMatch(/^max\(100%, \d+px\)$/)
    })

    it('sin grupos no se pinta ninguna fila de más', () => {
      pintar({ columnGroups: undefined })
      expect(within(screen.getAllByRole('row')[0]).getByText('Matrícula')).toBeInTheDocument()
    })
  })

  it('muestra el estado vacío', () => {
    render(
      <TableWithPanel<Row>
        rows={[]}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        emptyStateLabel="Nada que ver"
      />,
    )
    expect(screen.getByText('Nada que ver')).toBeInTheDocument()
  })

  it('M15: con `columnOrder` controlado respeta el orden del consumidor', () => {
    const { rerender } = render(
      <TableWithPanel<Row>
        rows={ROWS}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        columnOrder={['plate', 'km']}
      />,
    )
    const headerText = () => screen.getAllByRole('columnheader').map((th) => th.textContent?.trim())
    expect(headerText()).toEqual(['Matrícula', 'Km'])
    // Sin remontar (misma instancia): el nuevo orden se aplica igualmente.
    rerender(
      <TableWithPanel<Row>
        rows={ROWS}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        columnOrder={['km', 'plate']}
      />,
    )
    expect(headerText()).toEqual(['Km', 'Matrícula'])
  })

  it('M15: `hiddenColumns` controlado oculta y NO guarda estado propio', () => {
    const onHiddenColumnsChange = vi.fn()
    render(
      <TableWithPanel<Row>
        rows={ROWS}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        hiddenColumns={['km']}
        onHiddenColumnsChange={onHiddenColumnsChange}
        showControlPanel
        showColumnsToggle
      />,
    )
    expect(screen.getAllByRole('columnheader').map((th) => th.textContent?.trim())).toEqual([
      'Matrícula',
    ])
    // Al marcar la casilla, la tabla AVISA en vez de cambiarlo por su cuenta.
    fireEvent.click(screen.getByRole('button', { name: 'Opciones' }))
    fireEvent.click(screen.getByRole('button', { name: 'Ocultar orden de columnas' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'Km' }))
    expect(onHiddenColumnsChange).toHaveBeenCalledWith([])
    // Sigue oculta: manda la prop, no un estado interno.
    expect(screen.getAllByRole('columnheader')).toHaveLength(1)
  })

  it('N4: la fila expandible despliega su contenido y lo mantiene montado', async () => {
    render(
      <TableWithPanel<Row>
        rows={ROWS}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        renderExpandedRow={(r) => <div data-testid={`hist-${r.id}`}>Histórico {r.plate}</div>}
      />,
    )
    // Un expansor por fila, cerrado.
    const toggles = screen.getAllByRole('button', { name: 'Desplegar fila' })
    expect(toggles).toHaveLength(2)
    expect(screen.queryByTestId('hist-1')).not.toBeInTheDocument()

    fireEvent.click(toggles[0])
    // La apertura llega tras el doble requestAnimationFrame (animación 0fr→1fr).
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Plegar fila' })).toBeInTheDocument()
    })
    expect(screen.getByTestId('hist-1')).toBeInTheDocument()

    // Plegar NO desmonta (las cargas perezosas conservan estado).
    fireEvent.click(screen.getByRole('button', { name: 'Plegar fila' }))
    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: 'Desplegar fila' })).toHaveLength(2)
    })
    expect(screen.getByTestId('hist-1')).toBeInTheDocument()
  })

  it('N4b: sin nada debajo, esa fila no enseña flecha', async () => {
    render(
      <TableWithPanel<Row>
        rows={ROWS}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        renderExpandedRow={(r) => <div data-testid={`hist-${r.id}`}>Histórico {r.plate}</div>}
        canExpandRow={(r) => r.id === 1}
      />,
    )
    // Solo la fila que tiene algo debajo; la otra mantiene su celda (las
    // columnas siguen alineadas) pero sin botón.
    expect(screen.getAllByRole('button', { name: 'Desplegar fila' })).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Desplegar fila' }))
    await waitFor(() => {
      expect(screen.getByTestId('hist-1')).toBeInTheDocument()
    })
    expect(screen.queryByTestId('hist-2')).not.toBeInTheDocument()
  })

  it('con `expanderInFirstCell` la flecha va en la primera celda y no hay columna', async () => {
    render(
      <TableWithPanel<Row>
        rows={ROWS}
        columns={COLUMNS}
        rowKey={(r) => String(r.id)}
        renderExpandedRow={(r) => <div data-testid={`hist-${r.id}`}>Histórico {r.plate}</div>}
        canExpandRow={(r) => r.id === 1}
        expanderInFirstCell
      />,
    )
    // Una celda menos por fila: la flecha vive DENTRO de la primera.
    const primera = screen.getAllByRole('row')[1]
    expect(within(primera).getAllByRole('cell')).toHaveLength(COLUMNS.length)
    const boton = within(primera).getByRole('button', { name: 'Desplegar fila' })
    expect(boton.closest('td')).toBe(within(primera).getAllByRole('cell')[0])

    // Y sigue abriendo lo mismo.
    fireEvent.click(boton)
    await waitFor(() => expect(screen.getByTestId('hist-1')).toBeInTheDocument())
  })

  it('agrupa por el VALOR de una columna, en un nivel plegable y alfabético', () => {
    interface TypedRow {
      id: number
      plate: string
      type: string
    }
    const rows: TypedRow[] = [
      { id: 1, plate: '1111AAA', type: 'ITV programada' },
      { id: 2, plate: '2222BBB', type: 'Exceso de km' },
      { id: 3, plate: '3333CCC', type: 'ITV programada' },
    ]
    const columns: Array<TableWithPanelColumn<TypedRow>> = [
      { key: 'plate', label: 'Matrícula', getValue: (r) => r.plate },
      { key: 'type', label: 'Tipo', getValue: (r) => r.type },
    ]
    render(
      <TableWithPanel<TypedRow>
        rows={rows}
        columns={columns}
        rowKey={(r) => String(r.id)}
        groupRowsByColumnKey="type"
      />,
    )

    const dividers = [...document.querySelectorAll('tbody button[aria-expanded]')]
    const titleOf = (divider: Element) => divider.querySelectorAll('span')[0]?.textContent
    expect(dividers.map(titleOf)).toEqual(['Exceso de km', 'ITV programada'])
    expect(dividers[1].textContent).toContain('2 registros')

    // Plegar un grupo esconde solo sus filas.
    fireEvent.click(dividers[1])
    expect(screen.queryByText('1111AAA')).not.toBeInTheDocument()
    expect(screen.getByText('2222BBB')).toBeInTheDocument()
  })

  it('con los dos agrupados anida uno dentro del otro, y el orden lo elige quien lo usa', () => {
    interface MixedRow {
      id: number
      plate: string
      type: string
      due: string
    }
    const rows: MixedRow[] = [
      { id: 1, plate: '1111AAA', type: 'ITV', due: '2026-08-10' },
      { id: 2, plate: '2222BBB', type: 'Seguro', due: '2026-08-20' },
      { id: 3, plate: '3333CCC', type: 'ITV', due: '2026-09-05' },
    ]
    const columns: Array<TableWithPanelColumn<MixedRow>> = [
      { key: 'plate', label: 'Matrícula', getValue: (r) => r.plate },
      { key: 'type', label: 'Tipo', getValue: (r) => r.type },
      { key: 'due', label: 'Vence', isDate: true, getValue: (r) => r.due },
    ]
    const titulos = () =>
      [...document.querySelectorAll('tbody button[aria-expanded]')].map(
        (d) => d.querySelectorAll('span')[0]?.textContent,
      )

    // Por fecha fuera: cada mes se parte por tipo.
    const { rerender } = render(
      <TableWithPanel<MixedRow>
        rows={rows}
        columns={columns}
        rowKey={(r) => String(r.id)}
        groupRowsByYearMonth
        groupRowsByColumnKey="type"
        monthSortDateColumnKey="due"
        monthSortDirectionDefault="asc"
      />,
    )
    expect(titulos()).toEqual(['agosto de 2026', 'ITV', 'Seguro', 'septiembre de 2026', 'ITV'])

    // Por tipo fuera: cada tipo se parte por meses.
    rerender(
      <TableWithPanel<MixedRow>
        rows={rows}
        columns={columns}
        rowKey={(r) => String(r.id)}
        groupRowsByYearMonth
        groupRowsByColumnKey="type"
        groupValueFirst
        monthSortDateColumnKey="due"
        monthSortDirectionDefault="asc"
      />,
    )
    expect(titulos()).toEqual(['ITV', 'agosto de 2026', 'septiembre de 2026', 'Seguro', 'agosto de 2026'])

    // Plegar un bloque de fuera esconde sus subgrupos y sus filas.
    fireEvent.click([...document.querySelectorAll('tbody button[aria-expanded]')][0])
    expect(screen.queryByText('1111AAA')).not.toBeInTheDocument()
    expect(screen.getByText('2222BBB')).toBeInTheDocument()
  })

  it('agrupa en dos niveles plegables (año → mes) con filas a todo el ancho', () => {
    interface DatedRow {
      id: number
      plate: string
      closed: string
    }
    const rows: DatedRow[] = [
      { id: 1, plate: 'AGO26', closed: '2026-08-21' },
      { id: 2, plate: 'JUL26', closed: '2026-07-03' },
      { id: 3, plate: 'DIC25', closed: '2025-12-30' },
    ]
    const columns: Array<TableWithPanelColumn<DatedRow>> = [
      { key: 'plate', label: 'Matrícula', getValue: (r) => r.plate },
      { key: 'closed', label: 'Cierre', isDate: true, getValue: (r) => r.closed },
    ]
    render(
      <TableWithPanel<DatedRow>
        rows={rows}
        columns={columns}
        rowKey={(r) => String(r.id)}
        groupRowsByYearMonth
        monthSortDateColumnKey="closed"
      />,
    )

    // Un separador por año y otro por mes, lo más reciente arriba.
    const dividers = [...document.querySelectorAll('tbody button[aria-expanded]')]
    const titleOf = (divider: Element) => divider.querySelectorAll('span')[0]?.textContent
    expect(dividers.map(titleOf)).toEqual(['2026', 'Agosto', 'Julio', '2025', 'Diciembre'])
    // El año suma las filas de sus meses.
    expect(dividers[0].textContent).toContain('2 registros')
    expect(dividers[1].textContent).toContain('1 registro')
    // Cada separador ocupa todas las columnas.
    dividers.forEach((divider) => {
      expect(divider.closest('td')?.getAttribute('colspan')).toBe('2')
    })

    // Plegar el mes esconde solo sus filas.
    fireEvent.click(dividers[1])
    expect(screen.queryByText('AGO26')).not.toBeInTheDocument()
    expect(screen.getByText('JUL26')).toBeInTheDocument()

    // Plegar el año esconde sus meses (y con ellos sus filas).
    fireEvent.click(dividers[0])
    expect(screen.queryByText('Julio')).not.toBeInTheDocument()
    expect(screen.queryByText('JUL26')).not.toBeInTheDocument()
    // El otro año no se entera.
    expect(screen.getByText('DIC25')).toBeInTheDocument()
  })
})
