import { test, expect } from '../../frontend/tests/twoContexts'

test('two accounts see the same registered computers and shared project', async ({ twoContexts }) => {
  const [alice, bob] = await Promise.all(twoContexts.map(context => context.newPage()))
  const credentials = [
    [process.env.ORCA_TEST_USERNAME ?? 'researcher-one', process.env.ORCA_TEST_PASSWORD ?? 'alice-password'],
    [process.env.ORCA_TEST_USERNAME_TWO ?? 'researcher-two', process.env.ORCA_TEST_PASSWORD_TWO ?? 'bob-password'],
  ]
  for (const [index, page] of [alice, bob].entries()) {
    await page.goto('/login')
    await page.getByLabel('Имя пользователя').fill(credentials[index][0])
    await page.getByLabel('Пароль').fill(credentials[index][1])
    await page.getByRole('button', { name: 'Войти' }).click()
    await expect(page).toHaveURL(/dashboard/)
  }
  const project = `Shared study ${Date.now()}`
  await alice.goto('/projects')
  await alice.getByRole('button', { name: 'Создать проект' }).click()
  await alice.getByLabel('Название проекта').fill(project)
  await alice.getByRole('button', { name: 'Сохранить' }).click()
  await bob.goto('/projects')
  await bob.getByRole('textbox', { name: 'Поиск по имени' }).fill(project)
  await expect(bob.getByRole('link', { name: project })).toBeVisible()
  for (const page of [alice, bob]) {
    await page.goto('/computers')
    await expect(page.getByRole('heading', { name: 'Компьютеры' })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'computer-one' })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'computer-two' })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Очередь' })).toHaveCount(2)
    if (process.env.ORCA_TEST_AGENT === '1') {
      await expect(page.getByText('В сети', { exact: true })).toHaveCount(2, { timeout: 30_000 })
    }
  }
})
