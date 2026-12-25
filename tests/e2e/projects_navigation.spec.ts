import { readFile, readdir, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

async function inventory(folder: string) {
  const entries = await readdir(folder, { recursive: true, withFileTypes: true })
  return Object.fromEntries(await Promise.all(entries.map(async entry => {
    const path = join(entry.parentPath, entry.name)
    return [path, entry.isDirectory() ? null : await readFile(path)]
  })))
}

test('opens mixed contents by URL, pages and searches, and returns from a job', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 780 })
  await page.goto('/login')
  await page.getByLabel('Имя пользователя').fill(process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
  await page.getByLabel('Пароль').fill(process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
  await page.getByRole('button', { name: 'Войти' }).click()
  await expect(page).toHaveURL(/dashboard/)
  const session = await (await page.request.get('/api/v1/session')).json()
  const headers = { Origin: new URL(page.url()).origin, 'X-CSRF-Token': session.csrf_token }
  async function project(name: string, parent_id?: string) {
    const result = await page.request.post('/api/v1/projects', { headers, data: { name, parent_id } })
    expect(result.status(), await result.text()).toBe(201)
    return result.json()
  }
  const lab = await project(`Lab ${randomUUID()}`)
  const series = await project('Series', lab.id)
  const folder = await project('Runs', series.id)
  const href = '/projects?folder=' + folder.id
  const longName = 'Длинный'.repeat(16)
  const response = await page.request.post('/api/v1/jobs', { headers, data: { project_id: folder.id, title: longName } })
  expect(response.status()).toBe(201)
  const job = await response.json()
  const subprojects = Array.from({ length: 26 }, (_, index) => `Subfolder ${String(index).padStart(2, '0')}`)
  await Promise.all(subprojects.map(name => project(name, folder.id)))
  const filesRoot = process.env.ORCA_TEST_FILES_ROOT
  const filename = 'условия опыта.txt'
  const bytes = Buffer.from('Файл проекта\n')
  const diskFolder = filesRoot ? join(filesRoot, 'projects', folder.relative_path) : null
  if (diskFolder) await writeFile(join(diskFolder, filename), bytes)
  const before = diskFolder ? await inventory(diskFolder) : null

  await page.goto(href)
  await page.reload()
  const trail = page.getByRole('navigation', { name: 'Путь проекта' })
  await expect(trail.getByRole('heading', { name: 'Runs', level: 1 })).toHaveAttribute('aria-current', 'location')
  await expect(trail.getByRole('link', { name: 'Series' })).toHaveAttribute('href', '/projects?folder=' + series.id)
  const entries = page.locator('.project-item a')
  await expect(entries).toHaveText(subprojects.slice(0, 25))
  await page.getByRole('button', { name: 'Далее' }).click()
  await expect(entries).toHaveText([subprojects[25], longName, ...(diskFolder ? [filename] : [])])
  await page.getByRole('button', { name: 'Назад' }).click()
  await expect(page.getByRole('link', { name: 'Subfolder 00' })).toBeVisible()
  if (diskFolder) expect(await inventory(diskFolder)).toEqual(before)
  const search = page.getByRole('textbox', { name: 'Поиск в этом проекте' })
  await search.fill('Длинный')
  const run = page.getByRole('link', { name: longName, exact: true })
  await expect(run).toBeVisible()
  await expect(page.locator('.project-row').filter({ has: run }).locator('time')).toHaveAttribute('datetime', job.updated_at)
  expect(await run.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  await run.focus()
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(new RegExp(`/jobs/${job.id}\\?from=projects&folder=${folder.id}`))
  await page.reload()
  const jobTrail = page.getByRole('navigation', { name: 'Путь расчёта' })
  await expect(jobTrail.getByRole('link')).toHaveText(['Проекты', lab.name, 'Series', 'Runs'])
  await expect(jobTrail.getByRole('link', { name: 'Series' })).toHaveAttribute('href', '/projects?folder=' + series.id)
  const jobHeading = jobTrail.getByRole('heading', { name: longName, level: 1 })
  await expect(jobHeading).toHaveAttribute('aria-current', 'location')
  expect(await jobHeading.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  let resumeFolderRead!: () => void
  const waitForFolderRead = new Promise<void>(resolve => { resumeFolderRead = resolve })
  await page.route(url => url.pathname === '/api/v1/projects/contents' && url.searchParams.get('parent_id') === folder.id,
    async route => {
      await waitForFolderRead
      await route.continue()
    }, { times: 1 })
  const runsHeading = trail.getByRole('heading', { name: 'Runs', level: 1 })
  const createJob = page.getByRole('button', { name: 'Создать расчёт' })
  let searchPositionOnReturn
  try {
    await jobTrail.getByRole('link', { name: 'Runs' }).click()
    await expect(page).toHaveURL(new RegExp(`${folder.id}$`))
    await expect(page.getByRole('status')).toContainText('Загружается содержимое папки…')
    await expect(runsHeading).toBeVisible({ timeout: 2000 })
    await expect(trail.getByRole('link')).toHaveText(['Проекты', lab.name, 'Series'])
    await expect(createJob).toBeDisabled()
    await expect(search).toHaveValue('')
    searchPositionOnReturn = await search.boundingBox()
  } finally {
    resumeFolderRead()
  }
  await expect(createJob).toBeEnabled()
  expect(await search.boundingBox()).toEqual(searchPositionOnReturn)

  await page.route('**/api/v1/projects/contents?*', route => route.fulfill({
    status: 409, json: { message: 'Папка недоступна', details: { relative_path: folder.relative_path, reason: 'Ошибка чтения' } },
  }), { times: 1 })
  await search.fill('Длинный')
  await expect(page.getByRole('alert')).toContainText(folder.relative_path)
  await expect(trail.getByRole('link', { name: 'Series' })).toBeVisible()
  await page.getByRole('button', { name: 'Повторить' }).click()
  await expect(run).toBeVisible()

  if (diskFolder) {
    await search.fill(filename)
    const downloadEvent = page.waitForEvent('download')
    await page.getByRole('link', { name: filename, exact: true }).click()
    const download = await downloadEvent
    expect(download.suggestedFilename()).toBe(filename)
    expect(await readFile((await download.path())!)).toEqual(bytes)
    await unlink(join(diskFolder, filename))
    await page.getByRole('link', { name: filename, exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('File not found')
    await expect(page).toHaveURL(new RegExp(`${folder.id}$`))
    await search.clear()
  }

  await page.getByRole('button', { name: 'Создать подпроект' }).click()
  const longFolderName = 'ОченьДлиннаяПапка'.repeat(5)
  await page.getByLabel('Название проекта').fill(longFolderName)
  await page.getByRole('button', { name: 'Сохранить' }).click()
  const subproject = page.getByRole('link', { name: longFolderName, exact: true })
  const subprojectUrl = new URL((await subproject.getAttribute('href'))!, page.url())
  let resume!: () => void
  const waitBeforeReading = new Promise<void>(resolve => { resume = resolve })
  await page.route(url => url.pathname === '/api/v1/projects/contents' &&
    url.searchParams.get('parent_id') === subprojectUrl.searchParams.get('folder'), async route => {
    await waitBeforeReading
    await route.continue()
  }, { times: 1 })
  let searchPositionWhileLoading
  try {
    await subproject.click()
    await expect(page.getByRole('status')).toContainText('Загружается содержимое папки…')
    await expect(page.getByRole('button', { name: 'Создать расчёт' })).toBeDisabled()
    searchPositionWhileLoading = await search.boundingBox()
  } finally {
    resume()
  }
  await expect(page.getByText('Папка пуста.')).toBeVisible()
  const heading = trail.getByRole('heading', { name: longFolderName, level: 1 })
  await expect(heading).toBeVisible()
  expect(await heading.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  expect(await search.boundingBox()).toEqual(searchPositionWhileLoading)

  const projectId = subprojectUrl.searchParams.get('folder')
  const jobNames = ['Расчёт А', 'Расчёт Б']
  for (const title of jobNames) {
    const result = await page.request.post('/api/v1/jobs', { headers, data: { project_id: projectId, title } })
    expect(result.status()).toBe(201)
  }
  await page.reload()
  await expect(entries).toHaveText([...jobNames].reverse())
  const sort = page.getByRole('combobox', { name: 'Сортировка расчётов по обновлению' })
  await sort.click()
  await page.getByRole('option', { name: 'Сначала старые' }).click()
  await expect(entries).toHaveText(jobNames)
  await sort.click()
  await page.getByRole('option', { name: 'Сначала новые' }).click()
  await expect(entries).toHaveText([...jobNames].reverse())

  await trail.getByRole('link', { name: 'Проекты', exact: true }).click()
  await expect(page).toHaveURL(/\/projects$/)
  await expect(page.getByRole('heading', { name: 'Проекты', level: 1 })).toBeVisible()
  await expect(trail).toHaveCount(0)
})
