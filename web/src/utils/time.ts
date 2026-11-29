import type { BookingSegment, ItineraryItem, Leg } from '../types'

/**
 * Extract wall-clock HH:MM directly from a naive ISO timestamp string without
 * converting through the browser's local timezone.
 */
export function extractWallClockHHMM(localIso: string | null): string | null {
  if (!localIso) return null
  const timePart = localIso.split('T')[1]
  if (!timePart) return null
  const match = /^(\d{2}:\d{2})/.exec(timePart)
  return match ? match[1] : null
}

/**
 * Resolve a short timezone label (e.g. NZDT, JST, GMT+9) from an event's
 * UTC instant and IANA timezone name, completely independent of browser TZ.
 */
export function formatEventTimezoneCode(
  utcIso: string | null,
  ianaTimezone: string | null,
): string | null {
  if (!ianaTimezone) return null
  try {
    const instant = utcIso ? new Date(utcIso) : new Date(Date.UTC(2026, 0, 15, 0, 0, 0))
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: ianaTimezone,
      timeZoneName: 'short',
    }).formatToParts(instant)
    const tzPart = parts.find((part) => part.type === 'timeZoneName')?.value
    if (tzPart) return tzPart
  } catch {
    // Fall back to city segment below when Intl lacks an exotic zone
  }
  const city = ianaTimezone.split('/').pop()
  return city ? city.replace(/_/g, ' ') : ianaTimezone
}

/**
 * Format an itinerary item's event-local wall-clock time window + timezone badge
 * without ever shifting to the viewer's browser timezone.
 */
export function formatEventLocalTimeLabel(item: ItineraryItem): string | null {
  const startHm = extractWallClockHHMM(item.start_local)
  if (!startHm) return null
  const endHm = extractWallClockHHMM(item.end_local)
  const tzCode = formatEventTimezoneCode(item.start_utc, item.start_tz)
  const windowText = endHm ? `${startHm} - ${endHm}` : startHm
  return tzCode ? `${windowText} ${tzCode}` : windowText
}

/**
 * Format a YYYY-MM-DD calendar date in UTC so day headers never drift across
 * negative or positive browser UTC offsets.
 */
export function formatCalendarDayLabel(isoDate: string): string {
  const parsed = new Date(`${isoDate}T00:00:00Z`)
  if (Number.isNaN(parsed.getTime())) return isoDate
  return new Intl.DateTimeFormat('en-US', {
    timeZone: 'UTC',
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  }).format(parsed)
}

/**
 * Return all destination Legs covering a given calendar YYYY-MM-DD date.
 */
export function legsCoveringDate(legs: Leg[], isoDate: string): Leg[] {
  return legs.filter((leg) => leg.start_date <= isoDate && isoDate <= leg.end_date)
}

/**
 * Extract the calendar YYYY-MM-DD portion directly from a wall-clock ISO timestamp.
 */
export function extractLocalDate(localIso: string | null): string | null {
  if (!localIso) return null
  const datePart = localIso.split('T')[0]
  return /^\d{4}-\d{2}-\d{2}$/.test(datePart) ? datePart : null
}

/**
 * Format a wall-clock HH:MM + timezone label for booking segments without browser TZ drift.
 */
export function formatSegmentWallClock(
  localIso: string,
  utcIso: string | null,
  ianaTimezone: string,
): string {
  const hm = extractWallClockHHMM(localIso) ?? localIso
  const tzCode = formatEventTimezoneCode(utcIso, ianaTimezone)
  return tzCode ? `${hm} ${tzCode}` : hm
}

type ChronologicalSortableBooking = {
  id: string
  sort_order: number
  segments: BookingSegment[]
  created_at?: string
}

function parseSegmentTimestampMs(segment: BookingSegment): number {
  const utcMs = segment.departure_utc ? Date.parse(segment.departure_utc) : Number.NaN
  if (!Number.isNaN(utcMs)) return utcMs
  return segment.departure_local ? Date.parse(segment.departure_local) : Number.NaN
}

function earliestBookingDepartureMs(booking: ChronologicalSortableBooking): number {
  if (booking.segments.length === 0) return Number.POSITIVE_INFINITY
  let earliest = Number.POSITIVE_INFINITY
  for (const segment of booking.segments) {
    const ts = parseSegmentTimestampMs(segment)
    if (!Number.isNaN(ts) && ts < earliest) earliest = ts
  }
  return earliest
}

/**
 * Order bookings chronologically by earliest segment departure timestamp,
 * placing segment-less bookings last and breaking ties by sort_order, created_at, and id.
 */
export function sortBookingsChronologically<T extends ChronologicalSortableBooking>(
  bookings: readonly T[],
): T[] {
  return [...bookings].sort((a, b) => {
    const aHasSegments = a.segments.length > 0 ? 0 : 1
    const bHasSegments = b.segments.length > 0 ? 0 : 1
    if (aHasSegments !== bHasSegments) return aHasSegments - bHasSegments

    const aTime = earliestBookingDepartureMs(a)
    const bTime = earliestBookingDepartureMs(b)
    if (aTime !== bTime) return aTime - bTime

    if (a.sort_order !== b.sort_order) return a.sort_order - b.sort_order

    const aCreated = a.created_at ?? ''
    const bCreated = b.created_at ?? ''
    if (aCreated !== bCreated) return aCreated < bCreated ? -1 : 1

    if (a.id !== b.id) return a.id < b.id ? -1 : 1
    return 0
  })
}
