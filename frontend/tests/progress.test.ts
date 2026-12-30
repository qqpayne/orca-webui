import { flushPromises, mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import { defineComponent, h, ref } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import type { Progress, ProgressBlock } from '../src/api/progress'
import ProgressView from '../src/components/ProgressView.vue'
import { useAttemptPolling, type AttemptTab } from '../src/composables/useAttemptPolling'

const first = { id: 'scf1', label: 'SCF 1', open: false, children: [] }
const second = { id: 'scf2', label: 'SCF 2', open: true, children: [] }
const tree = { id: 'root', label: 'Calculation', open: true, children: [first, second] }
const block = (id: string, value: number): ProgressBlock => ({
  id, label: id === first.id ? first.label : second.label, start_line: 2, end_line: null,
  facts: {}, checks: [],
  charts: [{
    id: 'scf', title: 'Энергия SCF', unit: 'Eh', x_label: 'Итерация', bars: false,
    series: [{ name: 'Энергия', data: [[1, value]] }],
  }],
})
const snapshot = (selected = block(second.id, -11), final = false): Progress => ({
  tree, active_node_id: final ? null : second.id, block: selected, final,
  elapsed_seconds: 10, last_update: '2026-01-01T00:00:00Z',
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

test('renders only the selected block charts and hides stale charts while loading another block', async () => {
  const wrapper = mount(ProgressView, {
    props: { nodeId: null, progress: snapshot(), loadingBlock: false },
    global: { plugins: [PrimeVue], stubs: { ProgressChart: {
      props: ['group'],
      template: '<div data-chart>{{ group.series[0].data[0][1] }}</div>',
    } } },
  })
  expect(wrapper.findAll('[data-chart]').map(item => item.text())).toEqual(['-11'])
  const row = wrapper.findAll('[role="treeitem"]').find(item => item.text() === first.label)
  expect(row).toBeDefined()
  await row!.get('.p-tree-node-content').trigger('click')
  expect(wrapper.emitted('update:nodeId')?.[0]).toEqual([first.id])

  await wrapper.setProps({ nodeId: first.id, loadingBlock: true })
  expect(wrapper.findAll('[data-chart]')).toHaveLength(0)
  await wrapper.setProps({ progress: snapshot(block(first.id, -10)), loadingBlock: false })
  expect(wrapper.findAll('[data-chart]').map(item => item.text())).toEqual(['-10'])
})

test('shows cycle values, tolerances and ORCA results in separate columns', () => {
  const cycle: ProgressBlock = {
    ...block(first.id, -10), label: 'Cycle 2', charts: [],
    criteria: [
      { label: 'Изменение энергии', unit: 'Eh', value: -0.0060718389, tolerance: 5e-6, converged: false },
      { label: 'RMS шага', unit: 'bohr', value: 0.0015, tolerance: 0.002, converged: true },
    ],
  }
  const wrapper = mount(ProgressView, {
    props: { nodeId: first.id, progress: snapshot(cycle), loadingBlock: false },
    global: { plugins: [PrimeVue] },
  })
  const [energy, step] = wrapper.findAll('tbody tr')
  expect(energy.get('th').text()).toBe('Изменение энергии Eh')
  expect(energy.findAll('td').map(cell => cell.text())).toEqual(['-6.07184e-3', '5e-6', 'Нет'])
  expect(energy.get('td').attributes('title')).toBe('-6.0718389e-3')
  expect(step.findAll('td').map(cell => cell.text())).toEqual(['1.5e-3', '2e-3', 'Да'])
})

test('loads progress only on its tab and requests selected blocks even after finalization', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const tab = ref<AttemptTab>('summary')
  const requests: (string | null)[] = []
  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
    const url = new URL(String(input), 'http://localhost')
    if (url.pathname.endsWith('/progress')) {
      const id = url.searchParams.get('node_id')
      requests.push(id)
      return Response.json(id === first.id ? snapshot(block(id, -10), true) : snapshot(undefined, true))
    }
    return Response.json({ id: 'attempt' })
  }))
  let poll!: ReturnType<typeof useAttemptPolling>
  mount(defineComponent({ setup() {
    poll = useAttemptPolling(ref('attempt'), tab)
    return () => h('div')
  } }))

  await flushPromises()
  expect(requests).toEqual([])
  tab.value = 'progress'
  await flushPromises()
  expect(requests).toEqual([null])
  expect(poll.progress.value?.block?.id).toBe(second.id)
  await vi.advanceTimersByTimeAsync(6000)
  expect(requests).toEqual([null])
  poll.progressNode.value = first.id
  await flushPromises()
  expect(requests).toEqual([null, first.id])
  expect(poll.progress.value?.block?.id).toBe(first.id)
})

test('ignores late progress responses and resets the selected block when changing attempts', async () => {
  const attempt = ref<string | null>('old')
  let resolveOld!: (response: Response) => void
  const pending = new Promise<Response>(resolve => { resolveOld = resolve })
  const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
    if (url.includes('/old/progress?')) return pending
    if (url.includes('/old/')) return Response.json(snapshot())
    return Response.json(snapshot(block(second.id, -22), true))
  })
  vi.stubGlobal('fetch', fetchMock)
  let poll!: ReturnType<typeof useAttemptPolling>
  mount(defineComponent({ setup() {
    poll = useAttemptPolling(attempt, ref('progress'))
    return () => h('div')
  } }))
  await flushPromises()
  poll.progressNode.value = first.id
  await flushPromises()
  attempt.value = 'new'
  await flushPromises()
  expect(fetchMock.mock.calls[1]?.[1].signal?.aborted).toBe(true)
  expect(fetchMock.mock.calls[2]?.[0]).toBe('/api/v1/attempts/new/progress')
  expect(poll.progressNode.value).toBeNull()
  resolveOld(Response.json(snapshot(block(first.id, -10))))
  await flushPromises()
  expect(poll.progress.value?.block?.charts[0].series[0].data).toEqual([[1, -22]])
})
