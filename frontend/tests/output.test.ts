import { flushPromises, mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import { expect, test, vi } from 'vitest'
import OutputView from '../src/components/OutputView.vue'

const log = Array.from({ length: 100 }, (_, index) => `Строка ${index + 1}`).join('\n')
const nextTail = log.slice(log.indexOf('\n') + 1) + '\nСтрока 101'

function mountOutput() {
  const wrapper = mount(OutputView, {
    props: { attemptId: 'attempt', stdout: slice(log), stderr: slice('') }, global: { plugins: [PrimeVue] },
  })
  const pane = wrapper.get('pre')
  Object.defineProperties(pane.element, {
    clientHeight: { value: 500 },
    scrollHeight: { get: () => (pane.element.textContent?.split('\n').length ?? 0) * 20 },
  })
  return { wrapper, pane }
}

function slice(text: string, start = 0) {
  return { text, start, end: start + Buffer.byteLength(text), complete: true }
}

test('keeps the log and scroll position stable when a reader scrolls up and the tail rotates', async () => {
  const { wrapper, pane } = mountOutput()
  pane.element.scrollTop = 400
  await pane.trigger('scroll')
  await wrapper.setProps({ stdout: slice(nextTail) })

  expect(pane.element.textContent).toBe(log)
  expect(pane.element.scrollTop).toBe(400)

  await wrapper.get('button[aria-label="К последним строкам"]').trigger('click')
  expect(pane.element.textContent).toBe(nextTail)
  expect(pane.element.scrollTop).toBeGreaterThanOrEqual(1500)
})

test('follows new output at the bottom and allows updates to be paused explicitly', async () => {
  const { wrapper, pane } = mountOutput()
  pane.element.scrollTop = 1500
  await pane.trigger('scroll')
  const appendedLog = log + '\nСтрока 101'
  await wrapper.setProps({ stdout: slice(appendedLog) })
  expect(pane.element.textContent).toBe(appendedLog)
  expect(pane.element.scrollTop).toBeGreaterThanOrEqual(1520)

  await wrapper.get('button[aria-label="Пауза"]').trigger('click')
  await wrapper.setProps({ stdout: slice(appendedLog + '\nСтрока 102') })
  expect(pane.element.textContent).toBe(appendedLog)

  await wrapper.get('button[aria-label="stderr"]').trigger('click')
  await wrapper.setProps({ stderr: slice('Диагностика') })
  expect(pane.element.textContent).toBe('Диагностика')
})

test('loads the bytes preceding the visible tail when scrolling to its top', async () => {
  const { wrapper, pane } = mountOutput()
  const older = Buffer.from('Более ранние строки\n 573.   -0.00')
  const tail = '182275\n 574.   -0.00517788\n' + log
  const fetchMock = vi.fn<typeof fetch>(async () => Response.json({
    data_base64: older.toString('base64'), next_offset: older.length,
    committed_offset: older.length + Buffer.byteLength(tail), final: true,
  }))
  vi.stubGlobal('fetch', fetchMock)
  try {
    await wrapper.setProps({ stdout: slice(tail, older.length) })
    pane.element.scrollTop = 0
    await pane.trigger('scroll')
    await flushPromises()
    expect(pane.element.textContent?.startsWith('Более ранние строки\n 573.   -0.00182275\n')).toBe(true)
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      `/api/v1/attempts/attempt/logs/stdout?offset=0&limit_bytes=${older.length}`,
    ])
  } finally {
    vi.unstubAllGlobals()
  }
})

test('can reload newer log pages after browsing beyond the visible window', async () => {
  const { wrapper, pane } = mountOutput()
  const pageSize = 256 * 1024
  const tailStart = 4 * pageSize
  const fetchMock = vi.fn<typeof fetch>(async input => {
    const { searchParams } = new URL(String(input), 'http://localhost')
    const offset = Number(searchParams.get('offset'))
    const limit = Number(searchParams.get('limit_bytes'))
    const bytes = offset === tailStart ? Buffer.from(log) : Buffer.alloc(limit, '\n')
    return Response.json({
      data_base64: bytes.toString('base64'), next_offset: offset + bytes.length,
      committed_offset: tailStart + Buffer.byteLength(log), final: true,
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  try {
    await wrapper.setProps({ stdout: slice(log, tailStart) })
    for (const expectedStart of [3 * pageSize, 2 * pageSize, pageSize, 0]) {
      pane.element.scrollTop = 0
      await pane.trigger('scroll')
      await flushPromises()
      expect(pane.get('span').attributes('data-log-start')).toBe(String(expectedStart))
    }
    expect(pane.element.textContent).not.toContain(log)
    expect(pane.findAll('span')).toHaveLength(4)

    pane.element.scrollTop = pane.element.scrollHeight - pane.element.clientHeight
    await pane.trigger('scroll')
    await flushPromises()
    expect(pane.element.textContent?.endsWith(log)).toBe(true)
    expect(pane.findAll('span')).toHaveLength(4)
  } finally {
    vi.unstubAllGlobals()
  }
})
