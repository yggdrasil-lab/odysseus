import '@testing-library/jest-dom/vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { CreateItemModal } from './TripModals'
import { TripDocumentTimeline } from './TripDocumentTimeline'
import type { Day, ItineraryItem, Leg, Trip } from '../types'

afterEach(() => cleanup())

function makeTrip(): Trip {
  return {
    id: 'trip-1',
    title: 'Coastal Explorer',
    slug: 'coastal-explorer',
    status: 'booked',
    start_date: '2027-03-01',
    end_date: '2027-03-04',
    home_timezone: 'Pacific/Auckland',
    budget_nzd: null,
    immich_album_id: null,
    vault_note_path: null,
    chronos_sync_enabled: false,
    chronos_overlay_mode: 'suppress_all_grid_blocks',
    summary: null,
    created_at: '',
    updated_at: '',
  }
}

function makeLegs(): Leg[] {
  return [
    {
      id: 'leg-a',
      trip_id: 'trip-1',
      name: 'Harbor City',
      primary_city: 'Harbor City',
      country_code: 'NZ',
      base_timezone: 'Pacific/Auckland',
      start_date: '2027-03-01',
      end_date: '2027-03-02',
      color: '#38bdf8',
      sort_order: 0,
      notes: null,
      created_at: '',
      updated_at: '',
    },
    {
      id: 'leg-b',
      trip_id: 'trip-1',
      name: 'Island Coast',
      primary_city: 'Island Coast',
      country_code: 'NZ',
      base_timezone: 'Pacific/Auckland',
      start_date: '2027-03-02',
      end_date: '2027-03-03',
      color: '#f59e0b',
      sort_order: 1,
      notes: null,
      created_at: '',
      updated_at: '',
    },
    {
      id: 'leg-empty',
      trip_id: 'trip-1',
      name: 'Silent Ridge',
      primary_city: 'Silent Ridge',
      country_code: 'NZ',
      base_timezone: 'Pacific/Auckland',
      start_date: '2027-03-04',
      end_date: '2027-03-04',
      color: '#34d399',
      sort_order: 2,
      notes: null,
      created_at: '',
      updated_at: '',
    },
  ]
}

function makeDays(): Day[] {
  return [
    { id: 'day-1', trip_id: 'trip-1', date: '2027-03-01', title: 'Arrival', notes: null, created_at: '', updated_at: '' },
    { id: 'day-2', trip_id: 'trip-1', date: '2027-03-02', title: 'Transit', notes: null, created_at: '', updated_at: '' },
    { id: 'day-3', trip_id: 'trip-1', date: '2027-03-03', title: 'Lookout', notes: null, created_at: '', updated_at: '' },
  ]
}

function makeItem(overrides: Partial<ItineraryItem>): ItineraryItem {
  return {
    id: 'item-1',
    trip_id: 'trip-1',
    day_id: null,
    leg_id: null,
    title: 'Sample Idea',
    category: 'activity',
    status: 'idea',
    start_local: null,
    start_tz: null,
    end_local: null,
    end_tz: null,
    start_utc: null,
    end_utc: null,
    place_label: null,
    place_id: null,
    sync_to_chronos: false,
    sort_order: 0,
    notes: null,
    created_at: '',
    updated_at: '',
    ...overrides,
  }
}

describe('LegBacklogCard and timeline anchoring', () => {
  it('anchors non-empty legs once before their first day, hides empty legs, and isolates trip-wide backlog', () => {
    const legs = makeLegs()
    const days = makeDays()
    const items: ItineraryItem[] = [
      makeItem({ id: 'i-a1', leg_id: 'leg-a', title: 'Harbor Kayak', place_label: 'Pier 1', notes: 'Bring dry bag' }),
      makeItem({ id: 'i-b1', leg_id: 'leg-b', title: 'Coastal Hike' }),
      makeItem({ id: 'i-wide', leg_id: null, title: 'Packing Tape' }),
    ]

    const { container } = render(
      <TripDocumentTimeline
        trips={[makeTrip()]}
        trip={makeTrip()}
        legs={legs}
        days={days}
        items={items}
        onSelectTrip={vi.fn()}
        onOpenNewTrip={vi.fn()}
        onOpenNewLeg={vi.fn()}
        onOpenNewItem={vi.fn()}
        onToggleItemDone={vi.fn(async () => {})}
        onMoveItemDay={vi.fn(async () => {})}
        onDeleteItem={vi.fn(async () => {})}
      />,
    )

    expect(screen.getAllByTestId('leg-backlog-card-leg-a')).toHaveLength(1)
    expect(screen.getAllByTestId('leg-backlog-card-leg-b')).toHaveLength(1)
    expect(screen.queryByTestId('leg-backlog-card-leg-empty')).not.toBeInTheDocument()

    const timeline = container.querySelector('#section-timeline')!
    const nodes = Array.from(timeline.querySelectorAll('[data-testid^="leg-backlog-card-"], [data-testid^="day-card-"]'))
    expect(nodes.map((el) => el.getAttribute('data-testid'))).toEqual([
      'leg-backlog-card-leg-a',
      'day-card-2027-03-01',
      'leg-backlog-card-leg-b',
      'day-card-2027-03-02',
      'day-card-2027-03-03',
    ])

    expect(within(screen.getByTestId('leg-backlog-card-leg-a')).getByText('Bring dry bag')).toBeInTheDocument()
    const tripBacklog = container.querySelector('#section-backlog') as HTMLElement
    expect(within(tripBacklog).getByText('Packing Tape')).toBeInTheDocument()
    expect(within(tripBacklog).queryByText('Harbor Kayak')).not.toBeInTheDocument()
  })

  it('defaults expanded for <= 5 items, collapsed for > 5 items, and supports toggle', () => {
    const legs = makeLegs().slice(0, 2)
    const days = makeDays()
    const items: ItineraryItem[] = [
      makeItem({ id: 'a-1', leg_id: 'leg-a', title: 'Compact Idea' }),
      ...Array.from({ length: 6 }, (_, idx) =>
        makeItem({ id: `b-${idx}`, leg_id: 'leg-b', title: `Crowded Idea ${idx + 1}` }),
      ),
    ]

    render(
      <TripDocumentTimeline
        trips={[makeTrip()]}
        trip={makeTrip()}
        legs={legs}
        days={days}
        items={items}
        onSelectTrip={vi.fn()}
        onOpenNewTrip={vi.fn()}
        onOpenNewLeg={vi.fn()}
        onOpenNewItem={vi.fn()}
        onToggleItemDone={vi.fn(async () => {})}
        onMoveItemDay={vi.fn(async () => {})}
        onDeleteItem={vi.fn(async () => {})}
      />,
    )

    const cardA = screen.getByTestId('leg-backlog-card-leg-a')
    const cardB = screen.getByTestId('leg-backlog-card-leg-b')
    expect(within(cardA).getByRole('button', { expanded: true })).toBeInTheDocument()
    expect(within(cardA).getByText('Compact Idea')).toBeInTheDocument()

    const toggleB = within(cardB).getByRole('button', { expanded: false })
    expect(within(cardB).queryByText('Crowded Idea 1')).not.toBeInTheDocument()

    fireEvent.click(toggleB)
    expect(within(cardB).getByRole('button', { expanded: true })).toBeInTheDocument()
    expect(within(cardB).getByText('Crowded Idea 1')).toBeInTheDocument()
  })

  it('orders leg days first in schedule dropdown and fires onOpenNewItem with legId', async () => {
    const onOpenNewItem = vi.fn()
    const onMoveItemDay = vi.fn(async () => {})
    const legs = makeLegs().slice(0, 2)
    const days = makeDays()
    const items = [makeItem({ id: 'b-1', leg_id: 'leg-b', title: 'Snorkel Cove' })]

    render(
      <TripDocumentTimeline
        trips={[makeTrip()]}
        trip={makeTrip()}
        legs={legs}
        days={days}
        items={items}
        onSelectTrip={vi.fn()}
        onOpenNewTrip={vi.fn()}
        onOpenNewLeg={vi.fn()}
        onOpenNewItem={onOpenNewItem}
        onToggleItemDone={vi.fn(async () => {})}
        onMoveItemDay={onMoveItemDay}
        onDeleteItem={vi.fn(async () => {})}
      />,
    )

    const cardB = screen.getByTestId('leg-backlog-card-leg-b')
    const select = within(cardB).getByLabelText('Schedule Snorkel Cove to day') as HTMLSelectElement
    const optionValues = Array.from(select.querySelectorAll('option')).map((opt) => opt.value)
    expect(optionValues).toEqual(['', 'day-2', 'day-3', 'day-1'])

    fireEvent.change(select, { target: { value: 'day-2' } })
    await waitFor(() => expect(onMoveItemDay).toHaveBeenCalledWith('b-1', 'day-2'))

    fireEvent.click(within(cardB).getByRole('button', { name: /\+ Add idea/i }))
    expect(onOpenNewItem).toHaveBeenCalledWith({ dayId: null, legId: 'leg-b' })
  })

  it('hides author actions in companionMode while preserving read-only inspection', () => {
    const legs = makeLegs().slice(0, 1)
    const days = makeDays()
    const items = [makeItem({ id: 'a-1', leg_id: 'leg-a', title: 'Sunset Walk' })]

    render(
      <TripDocumentTimeline
        trips={[makeTrip()]}
        trip={makeTrip()}
        legs={legs}
        days={days}
        items={items}
        readOnly
        companionMode
        onSelectTrip={vi.fn()}
        onOpenNewTrip={vi.fn()}
        onOpenNewLeg={vi.fn()}
        onOpenNewItem={vi.fn()}
        onToggleItemDone={vi.fn(async () => {})}
        onMoveItemDay={vi.fn(async () => {})}
        onDeleteItem={vi.fn(async () => {})}
      />,
    )

    const cardA = screen.getByTestId('leg-backlog-card-leg-a')
    expect(within(cardA).getByText('Sunset Walk')).toBeInTheDocument()
    expect(within(cardA).queryByRole('button', { name: /\+ Add idea/i })).not.toBeInTheDocument()
    expect(within(cardA).queryByLabelText('Schedule Sunset Walk to day')).not.toBeInTheDocument()
    expect(within(cardA).queryByLabelText('Delete Sunset Walk')).not.toBeInTheDocument()
  })

  it('preselects defaultLegId and defaults status to idea in CreateItemModal when dayId is null', async () => {
    const onSubmit = vi.fn(async () => {})
    render(
      <CreateItemModal
        isOpen
        days={makeDays()}
        legs={makeLegs().slice(0, 2)}
        defaultDayId={null}
        defaultLegId="leg-b"
        defaultTimezone="Pacific/Auckland"
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    )

    expect(screen.getByLabelText('Link to Leg (optional)')).toHaveValue('leg-b')
    expect(screen.getByLabelText('Status')).toHaveValue('idea')

    fireEvent.change(screen.getByLabelText(/Activity Title/), { target: { value: 'Harbor Tram' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Item' }))

    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          day_id: null,
          leg_id: 'leg-b',
          status: 'idea',
          title: 'Harbor Tram',
        }),
      ),
    )
  })

  it('renders unanchored non-empty leg at end of #section-timeline above #section-backlog', () => {
    const unanchoredLeg: Leg = {
      ...makeLegs()[0],
      id: 'leg-future',
      name: 'Future Island',
      start_date: '2027-04-01',
      end_date: '2027-04-02',
      sort_order: 5,
    }
    const items = [makeItem({ id: 'i-fut', leg_id: 'leg-future', title: 'Island Boat Charter' })]

    const { container } = render(
      <TripDocumentTimeline
        trips={[makeTrip()]}
        trip={makeTrip()}
        legs={[makeLegs()[0], unanchoredLeg]}
        days={makeDays()}
        items={items}
        onSelectTrip={vi.fn()}
        onOpenNewTrip={vi.fn()}
        onOpenNewLeg={vi.fn()}
        onOpenNewItem={vi.fn()}
        onToggleItemDone={vi.fn(async () => {})}
        onMoveItemDay={vi.fn(async () => {})}
        onDeleteItem={vi.fn(async () => {})}
      />,
    )

    const timeline = container.querySelector('#section-timeline')!
    const nodes = Array.from(timeline.querySelectorAll('[data-testid^="leg-backlog-card-"], [data-testid^="day-card-"]'))
    expect(nodes.map((el) => el.getAttribute('data-testid'))).toEqual([
      'day-card-2027-03-01',
      'day-card-2027-03-02',
      'day-card-2027-03-03',
      'leg-backlog-card-leg-future',
    ])
  })
})
