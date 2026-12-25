import { flushPromises, mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import { afterEach, expect, test, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import Projects from '../src/pages/Projects.vue'

const lab = { kind: 'project', id: '11111111-1111-4111-8111-111111111111', name: 'Lab', relative_path: 'Lab', revision: 0, source: 'filesystem', virtual: false }
const series = { ...lab, id: '22222222-2222-4222-8222-222222222222', name: 'Series', relative_path: 'Lab/Series' }
const run = { kind: 'job', id: 'job-id', name: 'Run', relative_path: 'Lab/Series/Run', revision: 0, source: 'filesystem', state: 'draft' }
const file = { kind: 'file', name: 'условия.txt', relative_path: 'Lab/Series/условия.txt' }

function contents(items: object[], overrides: object = {}) {
  return Response.json({ items, archived: false, folder: null, ancestors: [], has_children: Boolean(items.length), next_cursor: null, ...overrides })
}
async function open(path = '/projects') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects', name: 'projects', component: Projects },
      { path: '/jobs/:id', name: 'job-detail', component: { template: '<div />' } },
    ],
  })
  await router.push(path)
  const wrapper = mount(Projects, { global: { plugins: [PrimeVue, router] } })
  await flushPromises()
  return { router, wrapper }
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

test('paginates in both directions and cancels older search and page responses', async () => {
  vi.useFakeTimers()
  let respondToPage!: (response: Response) => void
  const delayedPage = new Promise<Response>(resolve => { respondToPage = resolve })
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([lab], { next_cursor: 'next-page' }))
    .mockResolvedValueOnce(contents([series]))
    .mockResolvedValueOnce(contents([lab], { next_cursor: 'next-page' }))
    .mockReturnValueOnce(delayedPage)
    .mockResolvedValueOnce(contents([lab]))
    .mockResolvedValueOnce(contents([series]))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open()
  const search = wrapper.get('input[aria-label="Поиск по имени"]')
  await wrapper.get('button[aria-label="Далее"]').trigger('click')
  await flushPromises()
  expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/projects/contents?limit=25&cursor=next-page')
  expect(wrapper.get('.project-list').text()).toContain('Series')
  await wrapper.get('button[aria-label="Назад"]').trigger('click')
  await flushPromises()
  await wrapper.get('button[aria-label="Далее"]').trigger('click')
  await search.setValue('L')
  await vi.advanceTimersByTimeAsync(100)
  await search.setValue('Lab')
  expect(fetchMock).toHaveBeenCalledTimes(4)
  expect(fetchMock.mock.calls[3]?.[1]?.signal?.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(250)
  expect(fetchMock.mock.calls[4]?.[0]).toBe('/api/v1/projects/contents?limit=25&search=Lab')

  respondToPage(contents([series]))
  await flushPromises()
  expect(wrapper.get('.project-list').text()).toContain('Lab')
  expect(wrapper.get('.project-list').text()).not.toContain('Series')
  await search.setValue('')
  await vi.advanceTimersByTimeAsync(250)
  expect(fetchMock.mock.calls[5]?.[0]).toBe('/api/v1/projects/contents?limit=25')
  wrapper.unmount()
})

test('opens a folder URL, links to jobs with return context and ignores a superseded folder response', async () => {
  let respondToLab!: (response: Response) => void
  const delayedLab = new Promise<Response>(resolve => { respondToLab = resolve })
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([run, file], { folder: series, ancestors: [lab] }))
    .mockReturnValueOnce(delayedLab)
    .mockResolvedValueOnce(contents([lab]))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper, router } = await open('/projects?folder=' + series.id)
  expect(wrapper.get('.project-list a').attributes('href')).toBe('/jobs/job-id?from=projects&folder=' + series.id)
  expect(wrapper.get('.project-list').text()).toContain('Черновик')
  expect(wrapper.get('a[href*="/projects/file?"]').attributes('href')).toContain('/api/v1/projects/file?')
  await router.push('/projects?folder=' + lab.id)
  await flushPromises()
  await router.push('/projects')
  await flushPromises()
  expect(fetchMock.mock.calls[1]?.[1]?.signal?.aborted).toBe(true)
  respondToLab(contents([series], { folder: lab }))
  await flushPromises()
  expect(wrapper.get('.project-list').text()).toContain('Lab')
  expect(wrapper.get('.project-list').text()).not.toContain('Series')
  wrapper.unmount()
})

test('shows a folder error with its path and distinguishes empty folders from empty search results', async () => {
  vi.useFakeTimers()
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ message: 'Folder unavailable', details: { relative_path: 'Lab/Series', reason: 'Unreadable metadata' } }, { status: 409 }))
    .mockResolvedValueOnce(contents([], { folder: series, ancestors: [lab] }))
    .mockResolvedValueOnce(contents([], { folder: series, ancestors: [lab], has_children: true }))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + series.id)
  expect(wrapper.get('[role="alert"]').text()).toContain('Lab/Series')
  expect(wrapper.get('[role="alert"]').text()).toContain('Unreadable metadata')
  await wrapper.get('button[aria-label="Повторить"]').trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('Папка пуста.')
  await wrapper.get('input[aria-label="Поиск по имени"]').setValue('missing')
  await vi.advanceTimersByTimeAsync(250)
  expect(wrapper.text()).toContain('Совпадений нет.')
  expect(wrapper.text()).not.toContain('Папка пуста.')
  wrapper.unmount()
})
