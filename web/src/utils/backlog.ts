import type { Day, ItineraryItem, Leg } from '../types'

export interface PartitionedBacklog {
  byLegId: Map<string, ItineraryItem[]>
  tripWide: ItineraryItem[]
}

export interface AnchoredLegBacklogs {
  anchoredBeforeDayId: Map<string, Leg[]>
  unanchoredLegs: Leg[]
}

export interface PartitionedLegDays {
  legDays: Day[]
  otherDays: Day[]
}

export function orderLegsForTimeline(legs: Leg[]): Leg[] {
  return [...legs].sort(
    (a, b) => a.sort_order - b.sort_order || a.start_date.localeCompare(b.start_date),
  )
}

export function partitionBacklogItems(
  items: ItineraryItem[],
  legs: Leg[],
): PartitionedBacklog {
  const knownLegIds = new Set(legs.map((leg) => leg.id))
  const byLegId = new Map<string, ItineraryItem[]>()
  const tripWide: ItineraryItem[] = []

  for (const item of items) {
    if (item.day_id !== null) continue
    if (item.leg_id && knownLegIds.has(item.leg_id)) {
      const bucket = byLegId.get(item.leg_id) ?? []
      bucket.push(item)
      byLegId.set(item.leg_id, bucket)
    } else {
      tripWide.push(item)
    }
  }

  return { byLegId, tripWide }
}

export function anchorLegsToDays(
  legs: Leg[],
  days: Day[],
  byLegId: Map<string, ItineraryItem[]>,
): AnchoredLegBacklogs {
  const anchoredBeforeDayId = new Map<string, Leg[]>()
  const unanchoredLegs: Leg[] = []

  for (const leg of orderLegsForTimeline(legs)) {
    const legItems = byLegId.get(leg.id)
    if (!legItems || legItems.length === 0) continue

    const firstDay = days.find(
      (day) => day.date >= leg.start_date && day.date <= leg.end_date,
    )
    if (firstDay) {
      const anchored = anchoredBeforeDayId.get(firstDay.id) ?? []
      anchored.push(leg)
      anchoredBeforeDayId.set(firstDay.id, anchored)
    } else {
      unanchoredLegs.push(leg)
    }
  }

  return { anchoredBeforeDayId, unanchoredLegs }
}

export function partitionDaysForLeg(days: Day[], leg: Leg): PartitionedLegDays {
  const legDays: Day[] = []
  const otherDays: Day[] = []
  for (const day of days) {
    if (day.date >= leg.start_date && day.date <= leg.end_date) {
      legDays.push(day)
    } else {
      otherDays.push(day)
    }
  }
  return { legDays, otherDays }
}
