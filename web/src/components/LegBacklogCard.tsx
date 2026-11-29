import React, { useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronRight, Clock, FileText, MapPin, Plus, Trash2 } from 'lucide-react'
import { Button, SelectInput, StatusBadge } from '@yggdrasil-lab/ui'

import type { Day, ItineraryItem, Leg, Place } from '../types'
import { partitionDaysForLeg } from '../utils/backlog'
import { formatEventLocalTimeLabel } from '../utils/time'

export interface LegBacklogCardProps {
  leg: Leg
  items: ItineraryItem[]
  days: Day[]
  placesById: Map<string, Place>
  readOnly: boolean
  companionMode: boolean
  onOpenNewItem: (target: { dayId: string | null; legId: string | null }) => void
  onMoveItemDay: (itemId: string, dayId: string | null) => Promise<void>
  onDeleteItem: (itemId: string) => Promise<void>
}

const DayOptionGroup: React.FC<{ label: string; days: Day[] }> = ({ label, days }) =>
  days.length > 0 ? (
    <optgroup label={label}>
      {days.map((day) => (
        <option key={day.id} value={day.id}>
          {day.date}
          {day.title ? ` - ${day.title}` : ''}
        </option>
      ))}
    </optgroup>
  ) : null

const LegScheduleDaySelect: React.FC<{
  item: ItineraryItem
  leg: Leg
  days: Day[]
  readOnly: boolean
  onMoveItemDay: (itemId: string, dayId: string | null) => Promise<void>
}> = ({ item, leg, days, readOnly, onMoveItemDay }) => {
  if (days.length === 0) return null
  const { legDays, otherDays } = partitionDaysForLeg(days, leg)
  const otherLabel = legDays.length > 0 ? 'Other Trip Days' : 'Trip Days'

  return (
    <SelectInput
      aria-label={`Schedule ${item.title} to day`}
      variant="brand"
      disabled={readOnly}
      value=""
      containerClassName="w-44"
      placeholder="Schedule day..."
      onChange={(e) => {
        if (e.target.value) void onMoveItemDay(item.id, e.target.value)
      }}
    >
      <DayOptionGroup label={`${leg.name} Days`} days={legDays} />
      <DayOptionGroup label={otherLabel} days={otherDays} />
    </SelectInput>
  )
}

const LegBacklogItemMeta: React.FC<{
  timeLabel: string | null
  placeDisplay: string | null
  notes: string | null
}> = ({ timeLabel, placeDisplay, notes }) => {
  if (!timeLabel && !placeDisplay && !notes) return null
  return (
    <div className="flex flex-wrap items-center gap-3 text-[11px] text-muted">
      {Boolean(timeLabel) && (
        <span className="inline-flex items-center gap-1 font-mono text-accent">
          <Clock className="w-3 h-3 shrink-0" />
          <span>{timeLabel}</span>
        </span>
      )}
      {Boolean(placeDisplay) && (
        <span className="inline-flex items-center gap-1">
          <MapPin className="w-3 h-3 shrink-0 text-accent" />
          <span>{placeDisplay}</span>
        </span>
      )}
      {Boolean(notes) && (
        <span className="inline-flex items-center gap-1 truncate max-w-[260px]">
          <FileText className="w-3 h-3 shrink-0 text-muted" />
          <span className="truncate">{notes}</span>
        </span>
      )}
    </div>
  )
}

const LegBacklogItemRow: React.FC<{
  item: ItineraryItem
  leg: Leg
  days: Day[]
  linkedPlace?: Place
  readOnly: boolean
  companionMode: boolean
  onMoveItemDay: (itemId: string, dayId: string | null) => Promise<void>
  onDeleteItem: (itemId: string) => Promise<void>
}> = ({ item, leg, days, linkedPlace, readOnly, companionMode, onMoveItemDay, onDeleteItem }) => (
  <div
    data-testid={`backlog-item-${item.id}`}
    className="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 rounded-ui-control bg-background/70 border border-border/80 px-3 py-2"
  >
    <div className="space-y-1 min-w-0">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-xs font-semibold text-foreground">{item.title}</span>
        <StatusBadge label={item.category} variant="info" size="xs" showDot={false} />
        <StatusBadge label={item.status} variant={item.status === 'confirmed' ? 'info' : 'idle'} size="xs" />
      </div>
      <LegBacklogItemMeta
        timeLabel={formatEventLocalTimeLabel(item)}
        placeDisplay={linkedPlace?.name ?? item.place_label}
        notes={item.notes}
      />
    </div>
    {!companionMode && (
      <div className="flex items-center gap-2 shrink-0">
        <LegScheduleDaySelect item={item} leg={leg} days={days} readOnly={readOnly} onMoveItemDay={onMoveItemDay} />
        <Button
          variant="danger"
          size="xs"
          disabled={readOnly}
          aria-label={`Delete ${item.title}`}
          className="min-h-[44px]"
          icon={<Trash2 className="w-3.5 h-3.5" />}
          onClick={() => void onDeleteItem(item.id)}
        />
      </div>
    )}
  </div>
)

const LegBacklogHeader: React.FC<{
  leg: Leg
  count: number
  expanded: boolean
  readOnly: boolean
  companionMode: boolean
  onToggle: () => void
  onAddIdea: () => void
}> = ({ leg, count, expanded, readOnly, companionMode, onToggle, onAddIdea }) => (
  <div className="flex flex-wrap items-center justify-between gap-2">
    <button
      type="button"
      aria-expanded={expanded}
      aria-controls={`leg-backlog-items-${leg.id}`}
      onClick={onToggle}
      className="flex items-center gap-2 text-left min-h-[44px] sm:min-h-[34px] text-xs font-semibold text-foreground hover:text-accent transition-colors"
    >
      {expanded ? (
        <ChevronDown className="w-4 h-4 text-muted shrink-0" />
      ) : (
        <ChevronRight className="w-4 h-4 text-muted shrink-0" />
      )}
      <span className="w-2.5 h-2.5 rounded-full shrink-0" style={{ backgroundColor: leg.color }} />
      <span>{leg.name} Ideas</span>
      <StatusBadge label={`${count}`} variant="info" size="xs" showDot={false} />
    </button>
    {!companionMode && (
      <Button
        variant="outline"
        size="xs"
        disabled={readOnly}
        className="min-h-[44px] sm:min-h-[34px]"
        icon={<Plus className="w-3.5 h-3.5" />}
        onClick={onAddIdea}
      >
        + Add idea
      </Button>
    )}
  </div>
)

export const LegBacklogCard: React.FC<LegBacklogCardProps> = ({
  leg,
  items,
  days,
  placesById,
  readOnly,
  companionMode,
  onOpenNewItem,
  onMoveItemDay,
  onDeleteItem,
}) => {
  const [expanded, setExpanded] = useState(() => items.length <= 5)
  const prevCountRef = useRef(items.length)

  useEffect(() => {
    const prevWasCompact = prevCountRef.current <= 5
    const nextIsCompact = items.length <= 5
    if (prevWasCompact !== nextIsCompact) setExpanded(nextIsCompact)
    prevCountRef.current = items.length
  }, [items.length])

  if (items.length === 0) return null

  return (
    <section
      data-testid={`leg-backlog-card-${leg.id}`}
      className="rounded-ui-control bg-background/55 border border-dashed border-border px-3.5 py-2.5 space-y-2.5"
    >
      <LegBacklogHeader
        leg={leg}
        count={items.length}
        expanded={expanded}
        readOnly={readOnly}
        companionMode={companionMode}
        onToggle={() => setExpanded((prev) => !prev)}
        onAddIdea={() => onOpenNewItem({ dayId: null, legId: leg.id })}
      />
      {expanded && (
        <div id={`leg-backlog-items-${leg.id}`} className="space-y-2">
          {items.map((item) => (
            <LegBacklogItemRow
              key={item.id}
              item={item}
              leg={leg}
              days={days}
              linkedPlace={item.place_id ? placesById.get(item.place_id) : undefined}
              readOnly={readOnly}
              companionMode={companionMode}
              onMoveItemDay={onMoveItemDay}
              onDeleteItem={onDeleteItem}
            />
          ))}
        </div>
      )}
    </section>
  )
}
