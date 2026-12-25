import { createHash, randomUUID } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

test('rename a draft during an upload and move its published input', async ({ twoContexts }) => {
  const [first, second] = await Promise.all(twoContexts.map(context => context.newPage()))
  const credentials = [
    [process.env.ORCA_TEST_USERNAME ?? 'researcher-one', process.env.ORCA_TEST_PASSWORD ?? 'alice-password'],
    [process.env.ORCA_TEST_USERNAME_TWO ?? 'researcher-two', process.env.ORCA_TEST_PASSWORD_TWO ?? 'bob-password'],
  ]
  for (const [i, page] of [first, second].entries()) {
    await page.goto('/login')
    await page.getByLabel('Имя пользователя').fill(credentials[i][0])
    await page.getByLabel('Пароль').fill(credentials[i][1])
    await page.getByRole('button', { name: 'Войти' }).click()
    await expect(page).toHaveURL(/dashboard/)
  }
  const session = await (await first.request.get('/api/v1/session')).json()
  const headers = { Origin: new URL(first.url()).origin, 'X-CSRF-Token': session.csrf_token }
  const project = await (await first.request.post('/api/v1/projects', { headers, data: { name: `Transfers ${randomUUID()}` } })).json()
  const draft = await (await first.request.post('/api/v1/jobs', { headers, data: { project_id: project.id, title: 'Draft' } })).json()
  const content = Buffer.from('! SP\n')
  const digest = createHash('sha256').update(content).digest('hex')
  const path = `/api/v1/jobs/${draft.id}`
  const current = await (await first.request.post(path + '/input/transfers', { headers, data: {
    client_transfer_id: randomUUID(), revision: draft.revision, relative_path: 'main.inp', size_bytes: content.length, sha256: digest,
  } })).json()
  const transfer = path + '/input/transfers/' + current.transfer_id
  expect((await first.request.put(transfer + '/chunks', { data: content, headers: {
    ...headers, 'Content-Type': 'application/octet-stream', 'Upload-Offset': '0', 'X-Chunk-SHA256': digest,
  } })).ok()).toBe(true)

  await first.goto(`/projects?folder=${project.id}`)
  await expect(first.getByRole('link', { name: 'Draft', exact: true })).toBeVisible()
  await second.goto(`/projects?folder=${project.id}`)
  await second.getByRole('button', { name: 'Действия: Draft' }).click()
  await second.getByRole('menuitem', { name: 'Переименовать' }).click()
  const rename = second.getByRole('dialog', { name: 'Переименовать', exact: true })
  await expect(rename).toContainText(`${project.name} / Draft`)
  await rename.getByLabel('Новое имя').fill('Renamed')
  await second.getByRole('button', { name: 'Сохранить' }).click()
  await expect(second.getByRole('link', { name: 'Renamed', exact: true })).toBeVisible()
  await first.getByRole('button', { name: 'Действия: Draft' }).click()
  await first.getByRole('menuitem', { name: 'Удалить' }).click()
  await first.getByRole('button', { name: 'Удалить окончательно' }).click()
  await expect(first.getByRole('alert')).toContainText('revision')
  await expect(first.getByRole('alert')).toContainText(project.relative_path)
  await first.getByRole('button', { name: 'Отмена', exact: true }).click()
  expect((await (await first.request.get(transfer)).json()).committed_offset).toBe(content.length)
  const completed = await first.request.post(transfer + '/complete', { headers, data: { revision: draft.revision } })
  expect(completed.ok()).toBe(true)
  expect(await (await first.request.post(transfer + '/complete', { headers, data: { revision: draft.revision } })).json())
    .toEqual(await completed.json())

  await second.getByRole('link', { name: 'Renamed', exact: true }).click()
  await second.getByText('main.inp', { exact: true }).click()
  second.once('dialog', dialog => dialog.accept('new.inp'))
  await second.getByRole('button', { name: 'Изменить путь' }).click()
  await expect(second.getByRole('treeitem', { name: 'new.inp' })).toBeVisible()
  expect((await first.request.get(path + '/input/files?relative_path=main.inp')).status()).toBe(404)
  expect(await (await first.request.get(path + '/input/files?relative_path=new.inp')).body()).toEqual(content)
})

test('creates and manages the intended calculation beyond the first page in an identically named branch', async ({ page }) => {
  await page.goto('/login')
  await page.getByLabel('Имя пользователя').fill(process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
  await page.getByLabel('Пароль').fill(process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
  await page.getByRole('button', { name: 'Войти' }).click()
  await expect(page).toHaveURL(/dashboard/)
  const session = await (await page.request.get('/api/v1/session')).json()
  const headers = { Origin: new URL(page.url()).origin, 'X-CSRF-Token': session.csrf_token }
  async function createProject(name: string, parent_id?: string) {
    const response = await page.request.post('/api/v1/projects', { headers, data: { name, parent_id } })
    expect(response.status(), await response.text()).toBe(201)
    return response.json()
  }
  const [left, right] = await Promise.all(['Left', 'Right'].map(side => createProject(`${side} ${randomUUID()}`)))
  const [target, other] = await Promise.all([left, right].map(async parent =>
    createProject('Shared', (await createProject('Series', parent.id)).id)))
  await createProject('Preserved', other.id)
  await Promise.all(Array.from({ length: 25 }, (_, index) => createProject(`Existing ${index}`, target.id)))
  const endpoint = '/api/v1/projects/contents?parent_id='
  const otherBefore = await (await page.request.get(endpoint + other.id)).json()
  const targetUrl = '/projects?folder=' + target.id
  await page.goto(targetUrl)

  const search = page.getByRole('textbox', { name: 'Поиск в этом проекте' })
  await search.fill('Existing 2')
  await page.getByRole('button', { name: 'Создать расчёт' }).click()
  const form = page.getByRole('dialog', { name: 'Новый расчёт' })
  await expect(form).toContainText(target.relative_path)
  const initial = 'ZZ Draft'
  const renamed = 'ZZ Renamed'
  await form.getByLabel('Название расчёта').fill(initial)
  await form.getByRole('button', { name: 'Сохранить' }).click()
  const newLink = page.getByRole('link', { name: initial, exact: true })
  await expect(newLink).toBeVisible()
  await expect(search).toHaveValue('')
  const href = (await newLink.getAttribute('href'))!
  const id = href.split('?')[0].split('/').at(-1)!
  const base = '/api/v1/jobs/' + id
  expect((await (await page.request.get(base)).json()).project_id).toBe(target.id)

  const menu = (name: string) => page.getByRole('button', { name: `Действия: ${name}`, exact: true })
  const action = (name: string) => page.getByRole('menuitem', { name, exact: true })
  await menu(initial).click()
  await action('Переименовать').click()
  await page.getByLabel('Новое имя').fill(renamed)
  await page.getByRole('button', { name: 'Сохранить' }).click()
  await expect(menu(renamed)).toBeVisible()
  const newRow = page.getByRole('listitem').filter({ has: page.getByRole('link', { name: renamed, exact: true }) })
  const download = page.waitForEvent('download')
  await newRow.getByRole('link', { name: 'Скачать' }).click()
  expect((await download).suggestedFilename()).toBe(renamed + '.zip')

  await menu(renamed).click()
  await action('Архивировать').click()
  await page.getByRole('dialog', { name: 'Архивировать?', exact: true }).getByRole('button', { name: 'Архивировать' }).click()
  await expect(menu(renamed)).toHaveCount(0)
  await page.getByRole('navigation', { name: 'Область проектов' }).getByRole('button', { name: 'Архив' }).click()
  await page.getByRole('textbox', { name: 'Поиск по имени' }).fill(left.name)
  await page.getByRole('link', { name: left.name, exact: true }).click()
  await page.getByRole('link', { name: 'Series', exact: true }).click()
  await page.getByRole('link', { name: 'Shared', exact: true }).click()
  await menu(renamed).click()
  await action('Вернуть из архива').click()
  await expect(menu(renamed)).toHaveCount(0)

  await page.goto(targetUrl)
  await search.fill(renamed)
  await menu(renamed).click()
  await action('Удалить').click()
  const confirmation = page.getByRole('dialog', { name: 'Удалить окончательно?', exact: true })
  await expect(confirmation.getByText(`${left.name} / Series / Shared / ${renamed}`, { exact: true })).toBeVisible()
  await confirmation.getByRole('button', { name: 'Отмена', exact: true }).click()
  expect((await page.request.get(base)).status()).toBe(200)
  await menu(renamed).click()
  await action('Удалить').click()
  await confirmation.getByRole('button', { name: 'Удалить окончательно' }).click()
  await expect(menu(renamed)).toHaveCount(0)
  expect((await page.request.get(base)).status()).toBe(404)
  expect(await (await page.request.get(endpoint + other.id)).json()).toEqual(otherBefore)
})
