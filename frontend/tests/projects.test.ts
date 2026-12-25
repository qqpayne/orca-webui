import { mount, RouterLinkStub } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import { afterEach, expect, test, vi } from 'vitest'
import type { Page, Project } from '../src/api/jobs'
import Projects from '../src/pages/Projects.vue'

function projectPage(names: string[], next_cursor: string | null = null) {
  const page: Page<Project> = {
    items: names.map(name => ({ id: name, name, description: null, job_count: 0 })),
    next_cursor,
  }
  return Response.json(page)
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

test('typing filters from the first page, ignores an older page response and clearing restores the list', async () => {
  vi.useFakeTimers()
  let respondToNextPage!: (response: Response) => void
  const nextPage = new Promise<Response>(resolve => { respondToNextPage = resolve })
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(projectPage(['Alpha', 'Beta'], 'next-page'))
    .mockReturnValueOnce(nextPage)
    .mockResolvedValueOnce(projectPage(['Alpha']))
    .mockResolvedValueOnce(projectPage(['Alpha', 'Beta'], 'next-page'))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(Projects, { global: { plugins: [PrimeVue], stubs: { RouterLink: RouterLinkStub } } })
  const search = wrapper.get('input[aria-label="Поиск проекта"]')
  await vi.advanceTimersByTimeAsync(0)
  await wrapper.get('button[aria-label="Далее"]').trigger('click')
  expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/projects?limit=25&cursor=next-page')

  await search.setValue('Al')
  await vi.advanceTimersByTimeAsync(100)
  await search.setValue('Alpha')
  expect(fetchMock).toHaveBeenCalledTimes(2)
  expect(fetchMock.mock.calls[1]?.[1]?.signal?.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(250)
  expect(fetchMock.mock.calls[2]?.[0]).toBe('/api/v1/projects?limit=25&search=Alpha')
  expect(wrapper.findAll('.project-card h2').map(heading => heading.text())).toEqual(['Alpha'])

  respondToNextPage(projectPage(['Older results']))
  await vi.advanceTimersByTimeAsync(0)
  expect(wrapper.findAll('.project-card h2').map(heading => heading.text())).toEqual(['Alpha'])

  await search.setValue('')
  await vi.advanceTimersByTimeAsync(250)
  expect(fetchMock.mock.calls[3]?.[0]).toBe('/api/v1/projects?limit=25')
  expect(wrapper.findAll('.project-card h2').map(heading => heading.text())).toEqual(['Alpha', 'Beta'])
})

test('opens direct subprojects and returns to the project root', async () => {
  vi.useFakeTimers()
  const root = { id: 'study', name: 'Study', description: null, job_count: 0, relative_path: 'Study' }
  const child = { id: 'series', name: 'Series', description: null, job_count: 0, relative_path: 'Study/Series' }
  const page = (item: Project) => Response.json({ items: [item], next_cursor: null })
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(page(root))
    .mockResolvedValueOnce(page(child))
    .mockResolvedValueOnce(page(root))
  vi.stubGlobal('fetch', fetchMock)
  const wrapper = mount(Projects, { global: { plugins: [PrimeVue], stubs: { RouterLink: RouterLinkStub } } })
  await vi.advanceTimersByTimeAsync(0)
  await wrapper.get('button[aria-label="Подпроекты Study"]').trigger('click')
  await vi.advanceTimersByTimeAsync(0)
  expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/projects?limit=25&parent_id=study')
  expect(wrapper.get('.project-card h2').text()).toBe('Series')
  await wrapper.get('button[aria-label="Все проекты"]').trigger('click')
  await vi.advanceTimersByTimeAsync(0)
  expect(wrapper.get('.project-card h2').text()).toBe('Study')
  wrapper.unmount()
})
