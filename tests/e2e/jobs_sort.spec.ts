import { test, expect } from '../../frontend/tests/twoContexts'

test('job creation sort applies across pages and starts again on order change', async ({ twoContexts }) => {
  const page = await twoContexts[0].newPage()
  await page.goto('/login')
  await page.getByLabel('Имя пользователя').fill(process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
  await page.getByLabel('Пароль').fill(process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
  await page.getByRole('button', { name: 'Войти' }).click()
  await expect(page).toHaveURL(/dashboard/)
  const session = await (await page.request.get('/api/v1/session')).json()
  const headers = { Origin: new URL(page.url()).origin, 'X-CSRF-Token': session.csrf_token }
  const project = await (await page.request.post('/api/v1/projects', {
    headers, data: { name: `Creation order ${Date.now()}` },
  })).json()
  const titles = Array.from({ length: 27 }, (_, index) => `Job ${index + 1}`)
  for (const title of titles) {
    const response = await page.request.post('/api/v1/jobs', { headers, data: { project_id: project.id, title } })
    expect(response.ok()).toBeTruthy()
  }

  await page.goto(`/jobs?project=${project.id}`)
  const created = page.getByRole('columnheader', { name: 'Создан', exact: true })
  const jobTitles = page.locator('tbody tr td:first-child')
  await expect(created).toHaveAttribute('aria-sort', 'descending')
  await expect(jobTitles).toHaveText(titles.slice(2).reverse())
  await page.getByRole('button', { name: 'Далее' }).click()
  await expect(jobTitles).toHaveText(titles.slice(0, 2).reverse())

  await created.click()
  await expect(created).toHaveAttribute('aria-sort', 'ascending')
  await expect(page.getByText('Страница 1', { exact: true })).toBeVisible()
  await expect(jobTitles).toHaveText(titles.slice(0, 25))
  await page.getByRole('button', { name: 'Далее' }).click()
  await expect(jobTitles).toHaveText(titles.slice(25))
  await page.getByRole('button', { name: 'Назад' }).click()
  await expect(jobTitles).toHaveText(titles.slice(0, 25))
  await expect(page.getByRole('button', { name: 'Создать расчёт' })).toHaveCount(0)
  await expect(page.locator('tbody tr td:nth-child(2)').first()).toHaveText(project.name)
  await page.getByRole('textbox', { name: 'Поиск', exact: true }).fill('Job 27')
  await page.getByRole('button', { name: 'Найти' }).click()
  await expect(jobTitles).toHaveText(['Job 27'])
  await page.getByRole('link', { name: 'Job 27', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Job 27', exact: true })).toBeVisible()
  const trail = page.getByRole('navigation', { name: 'Путь расчёта' })
  await expect(trail.getByRole('link', { name: 'Расчёты' })).toHaveAttribute('href', '/jobs')
  await expect(trail.getByRole('link', { name: project.name })).toHaveAttribute('href', `/projects?folder=${project.id}`)
})
