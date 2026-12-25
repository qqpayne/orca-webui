import { flushPromises, mount } from '@vue/test-utils'
import PrimeVue from 'primevue/config'
import Select from 'primevue/select'
import { afterEach, expect, test, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
import { formatDateTime } from '../src/dateTime'
import Projects from '../src/pages/Projects.vue'

const lab = { kind: 'project', id: '11111111-1111-4111-8111-111111111111', name: 'Lab', relative_path: 'Lab', revision: 0, source: 'filesystem', virtual: false, job_count: 2, subproject_count: 1 }
const series = { ...lab, id: '22222222-2222-4222-8222-222222222222', name: 'Series', relative_path: 'Lab/Series', job_count: 0, subproject_count: 0 }
const run = { kind: 'job', id: 'job-id', name: 'Run', relative_path: 'Lab/Series/Run', revision: 0, source: 'filesystem', state: 'draft', updated_at: '2026-12-25T09:11:12Z' }
const file = { kind: 'file', name: 'условия.txt', relative_path: 'Lab/Series/условия.txt' }

function contents(items: object[], overrides: object = {}) {
  return Response.json({ items, archived: false, folder: null, ancestors: [], has_children: Boolean(items.length), next_cursor: null, ...overrides })
}
const listUrl = '/api/v1/projects/contents?limit=25&sort=updated_desc'
async function open(path = '/projects') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/projects', name: 'projects', component: Projects },
      { path: '/jobs/:id', name: 'job-detail', component: { template: '<div />' } },
    ],
  })
  await router.push(path)
  const wrapper = mount(Projects, { global: { plugins: [PrimeVue, router], stubs: { teleport: true } } })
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
  expect(wrapper.get('.project-item .muted').text()).toBe('Проект · 2 расчёта · 1 подпроект')
  await wrapper.get('button[aria-label="Далее"]').trigger('click')
  await flushPromises()
  expect(fetchMock.mock.calls[1]?.[0]).toBe(listUrl + '&cursor=next-page')
  expect(wrapper.get('.project-list').text()).toContain('Series')
  expect(wrapper.get('.project-item .muted').text()).toBe('Проект · 0 расчётов · 0 подпроектов')
  await wrapper.get('button[aria-label="Назад"]').trigger('click')
  await flushPromises()
  await wrapper.get('button[aria-label="Далее"]').trigger('click')
  await search.setValue('L')
  await vi.advanceTimersByTimeAsync(100)
  await search.setValue('Lab')
  expect(fetchMock).toHaveBeenCalledTimes(4)
  expect(fetchMock.mock.calls[3]?.[1]?.signal?.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(250)
  expect(fetchMock.mock.calls[4]?.[0]).toBe(listUrl + '&search=Lab')

  respondToPage(contents([series]))
  await flushPromises()
  expect(wrapper.get('.project-list').text()).toContain('Lab')
  expect(wrapper.get('.project-list').text()).not.toContain('Series')
  await search.setValue('')
  await vi.advanceTimersByTimeAsync(250)
  expect(fetchMock.mock.calls[5]?.[0]).toBe(listUrl)
  wrapper.unmount()
})

test('changes the update order from the first page and keeps the current search', async () => {
  vi.useFakeTimers()
  const older = { ...run, id: 'older', name: 'Older run', updated_at: '2026-12-23T10:00:00Z' }
  const folder = { folder: series, ancestors: [lab] }
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([run, older], folder))
    .mockResolvedValueOnce(contents([run], { ...folder, next_cursor: 'next-page' }))
    .mockResolvedValueOnce(contents([older], folder))
    .mockResolvedValueOnce(contents([older, run], folder))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + series.id)
  expect(wrapper.get('time').attributes('datetime')).toBe(run.updated_at)
  expect(wrapper.get('time').text()).toBe(formatDateTime(run.updated_at))
  const search = wrapper.get('input[aria-label="Поиск в этом проекте"]')
  await search.setValue('run')
  await vi.advanceTimersByTimeAsync(250)
  await wrapper.get('button[aria-label="Далее"]').trigger('click')
  await flushPromises()
  expect(wrapper.get('nav[aria-label="Страницы папки"]').text()).toContain('Страница 2')

  wrapper.getComponent(Select).vm.$emit('update:modelValue', 'updated_asc')
  await flushPromises()
  expect(fetchMock.mock.calls[3]?.[0]).toBe('/api/v1/projects/contents?limit=25&sort=updated_asc&parent_id=' + series.id + '&search=run')
  expect(wrapper.find('nav[aria-label="Страницы папки"]').exists()).toBe(false)
  expect(wrapper.findAll('.project-item a').map(link => link.text())).toEqual(['Older run', 'Run'])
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
  expect(wrapper.get('button[aria-label="Создать подпроект"]').attributes('disabled')).toBeDefined()
  expect(wrapper.get('button[aria-label="Создать расчёт"]').attributes('disabled')).toBeDefined()
  expect(wrapper.get('[aria-label="Путь проекта"] [aria-current="location"]').text()).toBe('Lab')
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
  await wrapper.get('input[aria-label="Поиск в этом проекте"]').setValue('missing')
  await vi.advanceTimersByTimeAsync(250)
  expect(wrapper.text()).toContain('Совпадений нет.')
  expect(wrapper.text()).not.toContain('Папка пуста.')
  wrapper.unmount()
})

test.each([false, true])('shows the new subproject without filtering (in refreshed page: %s)', async inPage => {
  vi.useFakeTimers()
  const folder = { folder: lab }
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([], folder))
    .mockResolvedValueOnce(contents([], { ...folder, has_children: true }))
    .mockResolvedValueOnce(Response.json({ ...series, parent_id: lab.id }, { status: 201 }))
    .mockResolvedValueOnce(contents(inPage ? [series] : [], { ...folder, has_children: true }))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + lab.id)
  const search = wrapper.get('input[aria-label="Поиск в этом проекте"]')
  expect(search.attributes('placeholder')).toBe('Поиск в этом проекте')
  await search.setValue('Другой проект')
  await vi.advanceTimersByTimeAsync(250)
  await wrapper.get('button[aria-label="Создать подпроект"]').trigger('click')
  await wrapper.get('#project-name').setValue(series.name)
  await wrapper.get('[role="dialog"] form').trigger('submit')
  await flushPromises()

  expect((search.element as HTMLInputElement).value).toBe('')
  expect(fetchMock.mock.calls[3]?.[0]).toBe(listUrl + '&parent_id=' + lab.id)
  expect(wrapper.findAll('.project-item a').map(link => link.text())).toEqual(['Series'])
  wrapper.unmount()
})

test('creates a draft in the resolved working folder, pins it immediately and deduplicates the refreshed page', async () => {
  vi.useFakeTimers()
  let respondToRefresh!: (response: Response) => void
  const refreshed = new Promise<Response>(resolve => { respondToRefresh = resolve })
  const created = { id: run.id, title: run.name, state: run.state, relative_path: run.relative_path, revision: 0, updated_at: run.updated_at }
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([file], { folder: series, ancestors: [lab] }))
    .mockResolvedValueOnce(contents([], { folder: series, ancestors: [lab], has_children: true }))
    .mockResolvedValueOnce(Response.json(created, { status: 201 }))
    .mockReturnValueOnce(refreshed)
    .mockResolvedValueOnce(contents([file], { folder: series, ancestors: [lab] }))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + series.id)
  const search = wrapper.get('input[aria-label="Поиск в этом проекте"]')
  await search.setValue('something')
  await vi.advanceTimersByTimeAsync(250)
  await wrapper.get('button[aria-label="Создать расчёт"]').trigger('click')
  const form = wrapper.get('[role="dialog"]')
  expect(form.text()).toContain(series.relative_path)
  await form.get('#job-title').setValue('Run')
  await form.get('form').trigger('submit')
  await flushPromises()
  expect(fetchMock.mock.calls[2]?.[0]).toBe('/api/v1/jobs')
  expect(JSON.parse(String(fetchMock.mock.calls[2]?.[1]?.body))).toEqual({ project_id: series.id, title: 'Run' })
  expect(fetchMock.mock.calls[3]?.[0]).toBe(listUrl + '&parent_id=' + series.id)
  expect((search.element as HTMLInputElement).value).toBe('')
  expect(wrapper.get('.project-list').text()).toContain('Run')
  respondToRefresh(contents([run, file], { folder: series, ancestors: [lab] }))
  await flushPromises()
  expect(wrapper.findAll('.project-list a').filter(link => link.text() === 'Run')).toHaveLength(1)
  await search.setValue('условия')
  await vi.advanceTimersByTimeAsync(250)
  expect(wrapper.get('.project-list').text()).not.toContain('Run')
  wrapper.unmount()
})

test('keeps create failures in the form and ignores the result once another folder has been opened', async () => {
  let finishCreate!: (response: Response) => void
  const lateResponse = new Promise<Response>(resolve => { finishCreate = resolve })
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([], { folder: series, ancestors: [lab] }))
    .mockResolvedValueOnce(Response.json({ message: 'Имя занято' }, { status: 409 }))
    .mockReturnValueOnce(lateResponse)
    .mockResolvedValueOnce(contents([series], { folder: lab }))
    .mockResolvedValueOnce(contents([lab]))
  vi.stubGlobal('fetch', fetchMock)
  const { router, wrapper } = await open('/projects?folder=' + series.id)
  await wrapper.get('button[aria-label="Создать расчёт"]').trigger('click')
  await wrapper.get('#job-title').setValue('Run')
  await wrapper.get('[role="dialog"] form').trigger('submit')
  await flushPromises()
  expect(wrapper.get('[role="dialog"] [role="alert"]').text()).toContain('Имя занято')
  await wrapper.get('[role="dialog"] form').trigger('submit')
  await router.push('/projects?folder=' + lab.id)
  await flushPromises()
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  finishCreate(Response.json({ id: run.id, title: run.name, state: run.state, revision: 0 }, { status: 201 }))
  await flushPromises()
  expect(fetchMock).toHaveBeenCalledTimes(4)
  expect(wrapper.get('.project-list').text()).toContain('Series')
  expect(wrapper.get('.project-list').text()).not.toContain('Run')
  await router.push('/projects')
  await flushPromises()
  expect(wrapper.find('button[aria-label="Создать расчёт"]').exists()).toBe(false)
  wrapper.unmount()
})

test('does not offer calculation creation inside the archive', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(contents([], { archived: true, folder: series, ancestors: [lab] })))
  const { wrapper } = await open('/projects?folder=' + series.id + '&archived=true')
  expect(wrapper.find('button[aria-label="Создать расчёт"]').exists()).toBe(false)
  wrapper.unmount()
})

const editableRows = [
  { item: series, folder: lab, path: 'Lab / Series', endpoint: `/api/v1/projects/${series.id}` },
  { item: run, folder: series, path: 'Lab / Series / Run', endpoint: `/api/v1/jobs/${run.id}` },
]

test.each(editableRows)('renames $item.name and keeps the dialog open on a name conflict', async ({ item, folder, path, endpoint }) => {
  const occupiedPath = `${folder.relative_path}/Occupied`
  const renamed = { ...item, name: 'Renamed', relative_path: `${folder.relative_path}/Renamed`, revision: 1 }
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([item], { folder }))
    .mockResolvedValueOnce(Response.json({
      code: 'path_conflict', message: 'Имя занято', details: { relative_path: occupiedPath },
    }, { status: 409 }))
    .mockResolvedValueOnce(Response.json(item.kind === 'project' ? renamed : { ...renamed, title: renamed.name }))
    .mockResolvedValueOnce(contents([renamed], { folder }))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + folder.id)
  const href = wrapper.get('.project-item a').attributes('href')
  await wrapper.get(`button[aria-label="Действия: ${item.name}"]`).trigger('click')
  await wrapper.get('[role="menuitem"][aria-label="Переименовать"] a').trigger('click')

  const dialog = wrapper.get('[role="dialog"]')
  const input = dialog.get('#rename-name')
  expect(dialog.text()).toContain('Переименовать')
  expect(dialog.get('label[for="rename-name"]').text()).toBe('Новое имя')
  expect((input.element as HTMLInputElement).value).toBe(item.name)
  expect(dialog.get('.project-form-path').text()).toBe(path)
  expect(dialog.get('button[aria-label="Сохранить"]').attributes('disabled')).toBeDefined()

  await input.setValue('Occupied')
  await dialog.get('form').trigger('submit')
  await flushPromises()
  expect(dialog.get('[role="alert"]').text()).toContain(`Имя занято (${occupiedPath})`)
  expect(wrapper.get('.project-item a').text()).toBe(item.name)

  await input.setValue('  Renamed  ')
  await dialog.get('form').trigger('submit')
  await flushPromises()
  const [url, request] = fetchMock.mock.calls[2]!
  expect(url).toBe(item.kind === 'project' ? endpoint : endpoint + '/draft')
  expect(request?.method).toBe('PATCH')
  expect(JSON.parse(request?.body as string)).toEqual({
    [item.kind === 'project' ? 'name' : 'title']: 'Renamed', revision: item.revision,
  })
  expect(fetchMock.mock.calls[3]?.[0]).toBe(listUrl + '&parent_id=' + folder.id)
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  expect(wrapper.get('.project-item a').text()).toBe('Renamed')
  expect(wrapper.get('.project-item a').attributes('href')).toBe(href)
  wrapper.unmount()
})

test.each(editableRows)('confirms archiving $item.name and shows errors in the dialog', async ({ item, folder, path, endpoint }) => {
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([item], { folder }))
    .mockResolvedValueOnce(Response.json({ code: 'path_conflict', message: 'Имя занято' }, { status: 409 }))
    .mockResolvedValueOnce(Response.json(item))
    .mockResolvedValueOnce(contents([], { folder }))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + folder.id)
  async function openArchive() {
    await wrapper.get(`button[aria-label="Действия: ${item.name}"]`).trigger('click')
    await wrapper.get('[role="menuitem"][aria-label="Архивировать"] a').trigger('click')
    return wrapper.get('[role="dialog"]')
  }

  const dialog = await openArchive()
  expect(dialog.text()).toContain('Архивировать?')
  expect(dialog.get('.project-form-path').text()).toBe(path)
  expect(fetchMock).toHaveBeenCalledTimes(1)
  await dialog.get('button[aria-label="Отмена"]').trigger('click')
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  expect(wrapper.get('.project-item a').text()).toBe(item.name)
  expect(fetchMock).toHaveBeenCalledTimes(1)

  const confirmation = await openArchive()
  await confirmation.get('form').trigger('submit')
  await flushPromises()
  expect(confirmation.get('[role="alert"]').text()).toContain('Имя занято')
  expect(wrapper.get('.project-item a').text()).toBe(item.name)

  await confirmation.get('form').trigger('submit')
  await flushPromises()
  const [url, request] = fetchMock.mock.calls[2]!
  expect(url).toBe(endpoint + '/archive')
  expect(request?.method).toBe('POST')
  expect(JSON.parse(request?.body as string)).toEqual({ revision: item.revision, archived: true })
  expect(fetchMock.mock.calls[3]?.[0]).toBe(listUrl + '&parent_id=' + folder.id)
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  expect(wrapper.find('.project-item a').exists()).toBe(false)
  wrapper.unmount()
})

test.each(editableRows)('confirms deleting $item.name with the same path format', async ({ item, folder, path, endpoint }) => {
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(contents([item], { folder }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(contents([], { folder }))
  vi.stubGlobal('fetch', fetchMock)
  const { wrapper } = await open('/projects?folder=' + folder.id)
  await wrapper.get(`button[aria-label="Действия: ${item.name}"]`).trigger('click')
  await wrapper.get('[role="menuitem"][aria-label="Удалить"] a').trigger('click')

  const dialog = wrapper.get('[role="dialog"]')
  expect(dialog.text()).toContain('Удалить окончательно?')
  expect(dialog.get('.project-form-path').text()).toBe(path)
  expect(fetchMock).toHaveBeenCalledTimes(1)

  await dialog.get('form').trigger('submit')
  await flushPromises()
  const [url, request] = fetchMock.mock.calls[1]!
  expect(url).toBe(endpoint)
  expect(request?.method).toBe('DELETE')
  expect(JSON.parse(request?.body as string)).toEqual({ revision: item.revision, confirm: true })
  expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  expect(wrapper.find('.project-item a').exists()).toBe(false)
  wrapper.unmount()
})
