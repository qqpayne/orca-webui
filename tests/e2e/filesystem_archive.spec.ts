import { randomUUID } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

test('archive a project, download one ZIP and restore it from the archive', async ({ twoContexts }) => {
  const page = await twoContexts[0].newPage()
  await page.goto('/login')
  await page.getByLabel('Имя пользователя').fill(process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
  await page.getByLabel('Пароль').fill(process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
  await page.getByRole('button', { name: 'Войти' }).click()
  await expect(page).toHaveURL(/dashboard/)
  await page.goto('/projects')
  const name = `Archive ${randomUUID()}`
  await page.getByRole('button', { name: 'Создать проект' }).click()
  await page.getByLabel('Название проекта').fill(name)
  await page.getByRole('button', { name: 'Сохранить' }).click()
  const card = page.locator('.project-card').filter({ has: page.getByRole('heading', { name, exact: true }) })
  await card.getByRole('button', { name: 'Архивировать' }).click()
  await expect(card).toHaveCount(0)
  await page.getByRole('button', { name: 'Архив', exact: true }).click()
  await page.getByLabel('Поиск проекта').fill(name)
  await expect(card).toBeVisible()
  await page.route('**/api/v1/projects/*/download', route => route.fulfill({
    status: 503,
    json: { code: 'download_unavailable', message: 'Не удалось подготовить ZIP' },
  }), { times: 1 })
  await card.getByRole('link', { name: 'Скачать' }).click()
  await expect(page.getByRole('alert')).toHaveText('Не удалось подготовить ZIP')
  const download = page.waitForEvent('download')
  await card.getByRole('link', { name: 'Скачать' }).click()
  expect((await download).suggestedFilename()).toBe(name + '.zip')
  await page.route('**/api/v1/projects/*/archive', route => route.fulfill({
    status: 409,
    json: { code: 'destination_exists', message: 'Путь уже занят', details: { relative_path: name } },
  }), { times: 1 })
  await card.getByRole('button', { name: 'Вернуть' }).click()
  await expect(page.getByRole('alert')).toHaveText(`Путь уже занят (${name})`)
  await card.getByRole('button', { name: 'Вернуть' }).click()
  await expect(card).toHaveCount(0)
})
