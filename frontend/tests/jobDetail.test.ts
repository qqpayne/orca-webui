import { flushPromises, mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import { afterEach, expect, test, vi } from 'vitest'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import JobDetail from '../src/pages/JobDetail.vue'
import type { Attempt, FileEntry, JobDetail as JobDetailData } from '../src/api/jobs'

const date = '2026-12-25T12:00:00Z'
const currentAttempt: Attempt = {
  id: 'current', number: 2, job_id: 'job', state: 'preparing', computer_id: 'node', orca_version: null,
  stop_pending: false, started_at: null, finalized_at: null, technical_status: null,
  resources: { nprocs: null, memory_budget_mib: null, maxcore_mib: null },
}
const prepared: FileEntry = { id: 'prepared', relative_path: 'job.inp', size_bytes: 12, sha256: '', kind: 'input' }
const executed: FileEntry = { ...prepared, id: 'executed', kind: 'executed_input' }
const result: FileEntry = { ...prepared, id: 'result', relative_path: 'job.xyz', kind: 'work_file' }

async function mountJob(query: string, overrides: Partial<JobDetailData> = {}, respond?: (url: URL) => Response | undefined) {
  const job: JobDetailData = {
    id: 'job', title: 'Test job', project_id: 'project', project_name: 'Test project', state: 'draft',
    project_path: [{ id: 'project', name: 'Test project', source: 'filesystem', virtual: false }],
    revision: 1, computer_id: null, main_input_path: 'job.inp', latest_attempt_id: null,
    author: { id: 'user', username: 'tester' }, created_at: date, updated_at: date, attempts: [], queue_position: null,
    stop_pending: false, archived_at: null, dependencies: [], block_reason: null, final_metrics: [],
    termination_reason: null, finalized_at: null, started_at: null, process_finished_at: null, elapsed_seconds: null,
    ...overrides,
  }
  const fetchMock = vi.fn<typeof fetch>(async input => {
    const url = String(input)
    const custom = respond?.(new URL(url, 'http://localhost'))
    if (custom) return custom
    if (url === '/api/v1/jobs/job') return Response.json(job)
    if (url === '/api/v1/jobs/job/input') return Response.json({
      revision: job.revision, main_input_path: job.main_input_path, frozen: job.state !== 'draft',
      uploaded_entries: [], prepared_entries: [], pending_transfers: [], dependencies: [],
    })
    if (url === '/api/v1/computers') return Response.json([])
    if (url.startsWith('/api/v1/jobs?')) return Response.json({ items: [], next_cursor: null })
    if (url.endsWith('/files')) return Response.json({
      prepared_input_entries: [prepared], executed_input_entry: executed, result_entries: [executed, result],
    })
    if (url.endsWith('/progress')) return Response.json({ tree: null, active_node_id: null, block: null, final: true })
    if (url.includes('/logs/')) return Response.json({ data_base64: '', next_offset: 0, committed_offset: 0, final: true })
    const attempt = job.attempts.find(item => url === `/api/v1/attempts/${item.id}`)
    return attempt ? Response.json({ ...attempt, checks: [] }) : new Response(null, { status: 404 })
  })
  vi.stubGlobal('fetch', fetchMock)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/jobs', name: 'jobs', component: JobDetail },
      { path: '/jobs/:id', name: 'job-detail', component: JobDetail },
      { path: '/projects', name: 'projects', component: { template: '<div />' } },
    ],
  })
  await router.push('/jobs/job' + query)
  const wrapper = mount(RouterView, { global: { plugins: [router, PrimeVue] } })
  await flushPromises()
  return { job, router, wrapper, fetchMock }
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

test('shows Вход for a direct Файлы link until the attempt starts and keeps queued cancellation available', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const { job, router, wrapper, fetchMock } = await mountJob('?tab=files')
  expect(wrapper.get('.tabs .selected').text()).toBe('Вход')
  expect(wrapper.get('nav [aria-disabled="true"]:last-child').text()).toBe('Файлы')
  expect(wrapper.text()).toContain('Зависимости')
  expect(wrapper.text()).toContain('Входные файлы')

  job.state = 'queued'
  job.queue_position = 2
  await vi.advanceTimersByTimeAsync(5000)
  expect(wrapper.findAll('button').some(button => button.text() === 'Отменить')).toBe(true)
  expect(wrapper.text()).toContain('Место в очереди 2')

  job.state = 'preparing'
  job.queue_position = null
  job.latest_attempt_id = currentAttempt.id
  job.attempts = [currentAttempt]
  await vi.advanceTimersByTimeAsync(5000)
  expect(wrapper.findAll('nav [aria-disabled="true"]')).toHaveLength(4)
  expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/attempts/'))).toBe(false)

  job.state = 'running'
  job.attempts = [{ ...currentAttempt, state: 'running', started_at: date }]
  await vi.advanceTimersByTimeAsync(5000)
  await flushPromises()
  expect(wrapper.get('.tabs .selected').text()).toBe('Файлы')
  expect(wrapper.text()).toContain('job.xyz')
  expect(wrapper.text()).not.toContain('Исполненный .inp')
  expect(wrapper.text()).not.toContain('Зависимости')
  expect(wrapper.text()).not.toContain('Входные файлы')

  await router.push({ query: { tab: 'input' } })
  await flushPromises()
  expect(wrapper.text()).toContain('Входные файлы попытки')
  expect(wrapper.text()).toContain('Исполненный .inp')
  expect(wrapper.text()).not.toContain('job.xyz')
})

test('a finalized attempt with a launch failure keeps its diagnostics accessible', async () => {
  const failed = { ...currentAttempt, id: 'failed', state: 'failed', finalized_at: date }
  const { wrapper } = await mountJob('?tab=output&attempt=failed', {
    state: 'preparing', latest_attempt_id: currentAttempt.id, attempts: [failed, currentAttempt],
  })
  expect(wrapper.get('.tabs .selected').text()).toBe('Выход')
  expect(wrapper.findAll('nav [aria-disabled="true"]')).toHaveLength(0)
  expect(wrapper.text()).not.toContain('Зависимости')
})

test('opens the exact log line from results and from a manual line number', async () => {
  const attempt = { ...currentAttempt, state: 'failed', finalized_at: date }
  const node = { id: 'cycle', label: 'Cycle 1', open: false, children: [] }
  const lines = ['Заголовок\r\n', 'Цикл SCF\r\n', 'Итог\n']
  const bytes = Buffer.from(lines.join(''))
  const { wrapper, router, fetchMock } = await mountJob('?tab=progress&from=projects', {
    state: 'failed', latest_attempt_id: attempt.id, attempts: [attempt],
  }, url => {
    if (url.pathname.endsWith('/progress')) return Response.json({ tree: node, active_node_id: null, final: true,
      last_update: date, elapsed_seconds: null,
      block: { id: node.id, label: node.label, start_line: 2, end_line: 3, facts: {}, charts: [], checks: [] } })
    if (url.pathname.endsWith('/logs/stdout') && url.searchParams.has('line')) {
      const line = Number(url.searchParams.get('line'))
      if (line > lines.length) return Response.json({ code: 'log_line_not_found', message: '' }, { status: 404 })
      return Response.json({ data_base64: bytes.toString('base64'), next_offset: bytes.length, committed_offset: bytes.length,
        final: true, line_offset: Buffer.byteLength(lines.slice(0, line - 1).join('')) })
    }
  })

  expect(wrapper.get('a[href*="line=3"]').text()).toBe('3')
  await wrapper.get('a[href*="line=2"]').trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query).toMatchObject({ tab: 'output', line: '2', attempt: attempt.id, from: 'projects' })
  expect(wrapper.get('pre mark').text()).toBe('Цикл SCF')

  await wrapper.get('#log-line').setValue('1')
  await wrapper.get('form.log-line-form').trigger('submit')
  await flushPromises()
  expect(router.currentRoute.value.query.line).toBe('1')
  expect(wrapper.get('pre mark').text()).toBe('Заголовок')

  await wrapper.get('#log-line').setValue('50')
  await wrapper.get('form.log-line-form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('Строка 50 отсутствует')
  expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/attempts/current/logs/stdout?'))).toBe(true)
})

test('returns to the project area and folder after switching tabs and attempts', async () => {
  const ancestor = '11111111-1111-4111-8111-111111111111'
  const folder = '22222222-2222-4222-8222-222222222222'
  const failed = { ...currentAttempt, id: 'failed', state: 'failed', finalized_at: date }
  const { wrapper, router } = await mountJob('?from=projects&folder=' + folder, {
    state: 'failed', latest_attempt_id: failed.id, attempts: [failed], archived_at: date,
    project_path: [
      { id: ancestor, name: 'Lab', source: 'filesystem', virtual: true },
      { id: folder, name: 'Series', source: 'filesystem', virtual: false },
    ],
  })
  await wrapper.get('a[href*="tab=files"]').trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.query).toMatchObject({ from: 'projects', folder, tab: 'files' })
  wrapper.findComponent({ name: 'Select' }).vm.$emit('update:modelValue', failed.id)
  await flushPromises()
  expect(router.currentRoute.value.query).toMatchObject({ folder, attempt: failed.id })
  const trail = wrapper.get('nav[aria-label="Путь расчёта"]')
  expect(trail.get('h1[aria-current="location"]').text()).toBe('Test job')
  expect(trail.findAll('a').map(link => [link.text(), link.attributes('href')])).toEqual([
    ['Архив', '/projects?archived=true'],
    ['Lab', `/projects?folder=${ancestor}&archived=true`],
    ['Series', `/projects?folder=${folder}&archived=true`],
  ])
  await trail.get(`a[href*="folder=${ancestor}"]`).trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.meta.projectPath).toEqual([
    { id: ancestor, name: 'Lab', source: 'filesystem', virtual: true },
  ])
  wrapper.unmount()
})

test('uses the jobs table when a card is opened directly', async () => {
  const { wrapper } = await mountJob('?folder=https://example.com')
  const trail = wrapper.get('nav[aria-label="Путь расчёта"]')
  expect(trail.findAll('a').map(link => [link.text(), link.attributes('href')])).toEqual([
    ['Расчёты', '/jobs'], ['Test project', '/projects?folder=project'],
  ])
  wrapper.unmount()
})

test('keeps execution and attempt files accessible while omitting whole-calculation actions', async () => {
  const attempt = { ...currentAttempt, id: 'interrupted', state: 'interrupted', started_at: date, finalized_at: date }
  const { wrapper } = await mountJob('?tab=files', {
    state: 'interrupted', latest_attempt_id: attempt.id, attempts: [attempt], relative_path: 'Project/Run',
  })
  expect(wrapper.get('button[aria-label="Повторить расчёт"]').text()).toBe('Повторить расчёт')
  expect(wrapper.text()).toContain('job.xyz')
  expect(wrapper.find('a[href="/api/v1/jobs/job/download"]').exists()).toBe(false)
  for (const label of ['Переименовать', 'Архивировать', 'Удалить расчёт']) {
    expect(wrapper.find(`button[aria-label="${label}"]`).exists()).toBe(false)
  }
  wrapper.unmount()
})
