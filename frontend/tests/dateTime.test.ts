import { mount } from '@vue/test-utils'
import { defineComponent, h, type Ref } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import { formatDateTime, formatDuration, formatRelative, formatTime, useNow } from '../src/dateTime'

test('formats an API timestamp in the local time zone with a day-first date and 24-hour time', () => {
  const localDate = new Date(2026, 1, 3, 18, 7, 9)

  expect(formatDateTime(localDate.toISOString())).toBe('03.02.2026 18:07:09')
  expect(formatTime(localDate.toISOString())).toBe('18:07:09')
})

test('displays midnight as 00:00:00', () => {
  const midnight = new Date(2026, 1, 3, 0, 0, 0)

  expect(formatDateTime(midnight)).toBe('03.02.2026 00:00:00')
  expect(formatTime(midnight)).toBe('00:00:00')
})

test('displays a dash for missing or invalid timestamps', () => {
  expect(formatDateTime(null)).toBe('—')
  expect(formatDateTime('invalid')).toBe('—')
  expect(formatTime(new Date(NaN))).toBe('—')
})

const relativeNow = new Date(2026, 1, 3, 18, 7, 9)
const shifted = (seconds: number) => new Date(relativeNow.getTime() + seconds * 1000).toISOString()

test.each([
  [0, '0 секунд'],
  [59.9, '59 секунд'],
  [60, '1 минута'],
  [3599, '59 минут 59 секунд'],
  [3601, '1 час 1 секунда'],
  [86399, '23 часа 59 минут 59 секунд'],
  [86400, '1 день'],
  [189638, '2 дня 4 часа 40 минут 38 секунд'],
  [5 * 86400, '5 дней'],
])('formats a duration of %s seconds as %s', (seconds, expected) => {
  expect(formatDuration(seconds)).toBe(expected)
})

test.each([
  [0, 'только что'],
  [-30, 'только что'],
  [-59, 'только что'],
  [-60, '1 минуту назад'],
  [-300, '5 минут назад'],
  [-3540, '59 минут назад'],
  [-3600, '1 час назад'],
  [-3 * 3600, '3 часа назад'],
  [-23 * 3600, '23 часа назад'],
  [-86400, '1 день назад'],
  [-2 * 86400, '2 дня назад'],
  [-6 * 86400, '6 дней назад'],
  [-7 * 86400, '1 неделю назад'],
  [-14 * 86400, '2 недели назад'],
  [-28 * 86400, '4 недели назад'],
  [-30 * 86400, '1 месяц назад'],
  [-60 * 86400, '2 месяца назад'],
  [-365 * 86400, '1 год назад'],
  [-800 * 86400, '2 года назад'],
  [300, 'через 5 минут'],
] as Array<[number, string]>)('formats %i seconds shifted from now as %s', (seconds, expected) => {
  expect(formatRelative(shifted(seconds), relativeNow.getTime())).toBe(expected)
})

test('displays a dash for missing or invalid relative timestamps', () => {
  expect(formatRelative(null, relativeNow.getTime())).toBe('—')
  expect(formatRelative('invalid', relativeNow.getTime())).toBe('—')
  expect(formatRelative(new Date(NaN), relativeNow.getTime())).toBe('—')
})

afterEach(() => {
  vi.useRealTimers()
})

test('useNow advances on its interval and stops after unmount', () => {
  vi.useFakeTimers()
  const start = new Date(2026, 1, 3, 18, 7, 9)
  vi.setSystemTime(start)
  let captured!: Ref<number>
  const wrapper = mount(defineComponent({
    setup() {
      captured = useNow(30_000)
      return () => h('div', String(captured.value))
    },
  }))
  expect(captured.value).toBe(start.getTime())
  vi.advanceTimersByTime(30_000)
  expect(captured.value).toBe(start.getTime() + 30_000)
  wrapper.unmount()
  vi.advanceTimersByTime(60_000)
  expect(captured.value).toBe(start.getTime() + 30_000)
})
