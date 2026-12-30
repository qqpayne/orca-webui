import { onBeforeUnmount, onMounted, ref } from 'vue'

const dateFormatter = new Intl.DateTimeFormat('ru-RU', {
  day: '2-digit',
  month: '2-digit',
  year: 'numeric',
})

const timeFormatter = new Intl.DateTimeFormat('ru-RU', {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
})

const relativeFormatter = new Intl.RelativeTimeFormat('ru-RU', { numeric: 'always' })

const durationUnits = [
  { unit: 'day', seconds: 86400 },
  { unit: 'hour', seconds: 3600 },
  { unit: 'minute', seconds: 60 },
  { unit: 'second', seconds: 1 },
].map(({ unit, seconds }) => ({
  seconds,
  formatter: new Intl.NumberFormat('ru-RU', { style: 'unit', unit, unitDisplay: 'long' }),
}))

function validDate(value: Date | string | null) {
  if (value === null) return null
  const date = typeof value === 'string' ? new Date(value) : value
  return Number.isNaN(date.getTime()) ? null : date
}

export function formatDateTime(value: Date | string | null) {
  const date = validDate(value)
  return date ? `${dateFormatter.format(date)} ${timeFormatter.format(date)}` : '—'
}

export function formatTime(value: Date | string) {
  const date = validDate(value)
  return date ? timeFormatter.format(date) : '—'
}

export function formatDuration(elapsedSeconds: number) {
  let remaining = Math.floor(elapsedSeconds)
  const parts: string[] = []
  for (const { seconds, formatter } of durationUnits) {
    const value = Math.floor(remaining / seconds)
    if (value > 0 || (seconds === 1 && parts.length === 0)) {
      parts.push(formatter.format(value))
    }
    remaining %= seconds
  }
  return parts.join(' ')
}

export function formatRelative(value: Date | string | null, now: number = Date.now()) {
  const date = validDate(value)
  if (!date || Number.isNaN(now)) return '—'
  const seconds = Math.round((date.getTime() - now) / 1000)
  const absolute = Math.abs(seconds)
  if (absolute < 60) return 'только что'
  const sign = seconds < 0 ? -1 : 1
  if (absolute < 3600) return relativeFormatter.format(sign * Math.floor(absolute / 60), 'minute')
  if (absolute < 86400) return relativeFormatter.format(sign * Math.floor(absolute / 3600), 'hour')
  const days = Math.floor(absolute / 86400)
  if (days < 7) return relativeFormatter.format(sign * days, 'day')
  if (days < 30) return relativeFormatter.format(sign * Math.floor(days / 7), 'week')
  if (days < 365) return relativeFormatter.format(sign * Math.floor(days / 30), 'month')
  return relativeFormatter.format(sign * Math.floor(days / 365), 'year')
}

export function useNow(intervalMs = 30_000) {
  const now = ref(Date.now())
  let timer: ReturnType<typeof setInterval> | undefined
  onMounted(() => {
    timer = setInterval(() => { now.value = Date.now() }, intervalMs)
  })
  onBeforeUnmount(() => {
    if (timer !== undefined) clearInterval(timer)
  })
  return now
}
