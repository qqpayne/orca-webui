import { readFile, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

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
  await Promise.all(Array.from({ length: 26 }, (_, index) => project(`Subfolder ${String(index).padStart(2, '0')}`, folder.id)))
  const filesRoot = process.env.ORCA_TEST_FILES_ROOT
  const filename = 'условия опыта.txt'
  const bytes = Buffer.from('Файл проекта\n')
  if (filesRoot) await writeFile(join(filesRoot, 'projects', folder.relative_path, filename), bytes)

  await page.goto(href)
  await page.reload()
  const trail = page.getByRole('navigation', { name: 'Путь проекта' })
  await expect(trail.getByText('Runs', { exact: true })).toBeVisible()
  await expect(trail.getByRole('link', { name: 'Series' })).toHaveAttribute('href', '/projects?folder=' + series.id)
  await page.getByRole('button', { name: 'Далее' }).click()
  await expect(page.getByRole('link', { name: 'Subfolder 25' })).toBeVisible()
  await page.getByRole('button', { name: 'Назад' }).click()
  await expect(page.getByRole('link', { name: 'Subfolder 00' })).toBeVisible()
  const search = page.getByRole('textbox', { name: 'Поиск по имени' })
  await search.fill('Длинный')
  const run = page.getByRole('link', { name: longName, exact: true })
  await expect(run).toBeVisible()
  expect(await run.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  await run.focus()
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(new RegExp(`/jobs/${job.id}\\?from=projects&folder=${folder.id}`))
  await page.getByRole('link', { name: '← Проекты' }).click()
  await expect(page).toHaveURL(new RegExp(`${folder.id}$`))
  await expect(search).toHaveValue('')
  await expect(trail.getByRole('link', { name: 'Series' })).toBeVisible()

  await page.route('**/api/v1/projects/contents?*', route => route.fulfill({
    status: 409, json: { message: 'Папка недоступна', details: { relative_path: folder.relative_path, reason: 'Ошибка чтения' } },
  }), { times: 1 })
  await search.fill('Длинный')
  await expect(page.getByRole('alert')).toContainText(folder.relative_path)
  await expect(trail.getByRole('link', { name: 'Series' })).toBeVisible()
  await page.getByRole('button', { name: 'Повторить' }).click()
  await expect(run).toBeVisible()

  if (filesRoot) {
    await search.fill(filename)
    const downloadEvent = page.waitForEvent('download')
    await page.getByRole('link', { name: filename, exact: true }).click()
    const download = await downloadEvent
    expect(download.suggestedFilename()).toBe(filename)
    expect(await readFile((await download.path())!)).toEqual(bytes)
    await unlink(join(filesRoot, 'projects', folder.relative_path, filename))
    await page.getByRole('link', { name: filename, exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('File not found')
    await expect(page).toHaveURL(new RegExp(`${folder.id}$`))
    await search.clear()
  }

  await page.getByRole('button', { name: 'Создать подпроект' }).click()
  await page.getByLabel('Название проекта').fill('Empty project')
  await page.getByRole('button', { name: 'Сохранить' }).click()
  await page.getByRole('link', { name: 'Empty project', exact: true }).click()
  await expect(page.getByText('Папка пуста.')).toBeVisible()
  await trail.getByRole('link', { name: 'Все проекты' }).click()
  await expect(page).toHaveURL(/\/projects$/)
})
