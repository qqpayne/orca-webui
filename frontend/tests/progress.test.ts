import { expect, test } from 'vitest'
import { progressCharts } from '../src/composables/progressSeries'
import type { AttemptTab, Sample } from '../src/composables/useAttemptPolling'

function sample(cursor: number, kind: string, value: number, options: Partial<Sample> = {}): Sample {
  return { cursor, kind, value, stage: 'scf', iteration: null, point: null, unit: null, ...options }
}
test('keeps repeated SCF stages distinct and plots real data', () => {
  const charts = progressCharts([sample(1, 'scf_energy', -10, { iteration: 1 }), sample(2, 'scf_energy', -11, { stage: 'scf:2', iteration: 1 })])
  expect(charts[0].series.map(series => series.data)).toEqual([[[1, -10]], [[1, -11]]])
})
test('uses measured scan coordinates and preserves negative frequencies', () => {
  const charts = progressCharts([sample(1, 'scan_coordinate', 1.1, { point: 2 }), sample(2, 'scan_energy', -9, { point: 2 }),
    sample(3, 'frequency', -250, { stage: 'frequency', iteration: 0 }), sample(4, 'frequency', 500, { stage: 'frequency', iteration: 1 })])
  expect(charts.find(chart => chart.id === 'scan')?.series[0].data).toEqual([[1.1, -9]])
  expect(charts.find(chart => chart.id === 'freq')?.series[0].data).toEqual([[0, -250], [1, 500]])
})

import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { vi } from 'vitest'
import { useAttemptPolling } from '../src/composables/useAttemptPolling'

test('late response from previous attempt is ignored after selection changes', async () => {
  const chosen = ref<string | null>('old')
  let resolveOld!: (response: Response) => void
  const oldResponse = new Promise<Response>(resolve => { resolveOld = resolve })
  const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
    if (url.endsWith('/old')) return oldResponse
    if (url.endsWith('/new')) return new Response(JSON.stringify({ id: 'new' }), { status: 200 })
    if (url.endsWith('/files')) return new Response(JSON.stringify({ prepared_input_entries: [], result_entries: [], executed_input_entry: null }), { status: 200 })
    if (url.includes('/progress?')) return new Response(JSON.stringify({ samples: [], next_cursor: 0, current_stage: null, iteration: null, total_points: null, completed_points: null }), { status: 200 })
    return new Response(JSON.stringify({ data_base64: '', next_offset: 0, committed_offset: 0, final: true }), { status: 200 })
  })
  vi.stubGlobal('fetch', fetchMock)
  try {
    const component = mount(defineComponent({ setup() { const poll = useAttemptPolling(chosen, ref('summary')); return () => h('div', poll.detail.value?.id ?? '') } }))
    await flushPromises()
    chosen.value = 'new'
    await flushPromises()
    expect(fetchMock.mock.calls[0][1].signal?.aborted).toBe(true)
    expect(component.text()).toBe('new')
    resolveOld(new Response(JSON.stringify({ id: 'old' }), { status: 200 }))
    await flushPromises()
    expect(component.text()).toBe('new')
    component.unmount()
  } finally { vi.unstubAllGlobals() }
})

test('loads progress only on its tab and resumes from the saved cursor without redrawing an idle chart', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const tab = ref<AttemptTab>('summary')
  const requestedCursors: number[] = []
  const fetchMock = vi.fn<typeof fetch>(async input => {
    const url = new URL(String(input), 'http://localhost')
    if (url.pathname.endsWith('/progress')) {
      const cursor = Number(url.searchParams.get('after_cursor'))
      requestedCursors.push(cursor)
      return Response.json({ samples: cursor === 0 ? [sample(1, 'opt_energy', -10)] : [], next_cursor: 1 })
    }
    if (url.pathname.includes('/logs/')) {
      return Response.json({ data_base64: '', next_offset: 0, committed_offset: 0, final: true })
    }
    return Response.json({ id: 'attempt' })
  })
  vi.stubGlobal('fetch', fetchMock)
  let poll!: ReturnType<typeof useAttemptPolling>
  const component = mount(defineComponent({
    setup() { poll = useAttemptPolling(ref('attempt'), tab); return () => h('div') },
  }))
  try {
    await flushPromises()
    expect(requestedCursors).toEqual([])
    tab.value = 'progress'
    await flushPromises()
    expect(requestedCursors).toEqual([0])
    const points = poll.samples.value
    expect(points).toHaveLength(1)

    tab.value = 'output'
    await vi.advanceTimersByTimeAsync(6000)
    expect(requestedCursors).toEqual([0])
    tab.value = 'progress'
    await flushPromises()
    expect(requestedCursors).toEqual([0, 1])
    expect(poll.samples.value).toBe(points)
  } finally {
    component.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})

test('pages through a long finalized history without waiting for the next live poll', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const requestedCursors: number[] = []
  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
    const url = new URL(String(input), 'http://localhost')
    if (!url.pathname.endsWith('/progress')) return Response.json({ id: 'attempt' })
    const cursor = Number(url.searchParams.get('after_cursor'))
    requestedCursors.push(cursor)
    const page = Array.from({ length: Math.min(1000, 6200 - cursor) },
      (_, index) => sample(cursor + index + 1, 'opt_energy', -10))
    return Response.json({ samples: page, next_cursor: cursor + page.length, final: true })
  }))
  let poll!: ReturnType<typeof useAttemptPolling>
  const component = mount(defineComponent({
    setup() { poll = useAttemptPolling(ref('attempt'), ref('progress')); return () => h('div') },
  }))
  try {
    await flushPromises()
    await vi.advanceTimersByTimeAsync(100)
    expect(requestedCursors).toEqual([0, 1000, 2000, 3000, 4000, 5000, 6000])
    expect(poll.samples.value.map(item => item.cursor)).toEqual(Array.from({ length: 6200 }, (_, index) => index + 1))
    await vi.advanceTimersByTimeAsync(4000)
    expect(requestedCursors).toHaveLength(7)
  } finally {
    component.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})
