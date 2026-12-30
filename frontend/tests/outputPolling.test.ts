import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import { useAttemptPolling } from '../src/composables/useAttemptPolling'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

test('shows the latest lines of a large log on the first poll and resumes from the committed offset', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const latest = 'GEOMETRY OPTIMIZATION CYCLE 103\n'
  const windowSize = 1024 * 1024
  const tail = Buffer.concat([
    Buffer.from('я').subarray(1),
    Buffer.alloc(windowSize - Buffer.byteLength(latest) - 2, '\n'),
    Buffer.from(latest),
    Buffer.from('✓').subarray(0, 1),
  ])
  const tailOffset = 38 * windowSize
  const requests: number[] = []
  const fetchMock = vi.fn<typeof fetch>(async input => {
    const url = new URL(String(input), 'http://localhost')
    if (url.pathname.endsWith('/stderr')) {
      return Response.json({ data_base64: '', next_offset: 0, committed_offset: 0, final: true })
    }
    const offset = Number(url.searchParams.get('offset'))
    const limit = Number(url.searchParams.get('limit_bytes') ?? 65536)
    requests.push(offset)
    const final = requests.length > 1
    const data = final ? Buffer.concat([tail, Buffer.from('✓\n').subarray(1)]) : tail
    const committed = tailOffset + data.length
    const start = url.searchParams.get('tail') === 'true' ? Math.max(offset, committed - limit) : offset
    const end = Math.min(start + limit, committed)
    const page = start < tailOffset ? Buffer.alloc(end - start, 'a') : data.subarray(start - tailOffset, end - tailOffset)
    return Response.json({
      data_base64: page.toString('base64'),
      next_offset: end, committed_offset: committed, final,
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(defineComponent({ setup() {
    const { stdout } = useAttemptPolling(ref('attempt'), ref('output'))
    return () => h('pre', stdout.value.text)
  } }))

  await flushPromises()
  expect(requests).toEqual([0])
  const firstOutput = wrapper.get('pre').element.textContent ?? ''
  expect(firstOutput.endsWith(latest)).toBe(true)
  expect(firstOutput).not.toContain('\uFFFD')

  await vi.advanceTimersByTimeAsync(2000)
  expect(requests).toEqual([0, tailOffset + tail.length])
  expect(wrapper.get('pre').element.textContent?.endsWith(latest + '✓\n')).toBe(true)
  expect(wrapper.get('pre').element.textContent?.length).toBeLessThanOrEqual(windowSize)

  await vi.advanceTimersByTimeAsync(4000)
  expect(fetchMock).toHaveBeenCalledTimes(3)
})
