import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createHash } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

test('create a calculation, upload nested input, edit and submit', async ({ twoContexts }) => {
  test.setTimeout(process.env.ORCA_TEST_AGENT === "1" ? 180_000 : 60_000)
  const page = await twoContexts[0].newPage()
  const root = await mkdtemp(join(tmpdir(), 'orca-browser-'))
  const folder = join(root, 'sample')
  const name = `SCF study ${Date.now()}`
  try {
    await mkdir(folder, { recursive: true })
    await writeFile(join(folder, 'molecule.xyz'), '1\nHydrogen serial test\nH 0 0 0\n')
    await writeFile(join(folder, 'main.inp'), '! SP\n* xyzfile 0 1 molecule.xyz\n' +
      (process.env.ORCA_TEST_AGENT === '1' ? '# ORCA_FAKE_MODE=isolation\n# ORCA_FAKE_BINARY_BYTES=9437187\n' : ''))
    await page.goto('/login')
    await page.getByLabel('Имя пользователя').fill(process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
    await page.getByLabel('Пароль').fill(process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
    await page.getByRole('button', { name: 'Войти' }).click()
    await expect(page).toHaveURL(/dashboard/)
    await page.getByRole('link', { name: 'Проекты' }).click()
    await expect(page.getByRole('heading', { name: 'Проекты' })).toBeVisible()
    await page.getByRole('button', { name: 'Создать проект' }).click()
    await page.getByLabel('Название проекта').fill(name)
    await page.getByRole('button', { name: 'Сохранить' }).click()
    await page.getByRole('link', { name: new RegExp(name) }).click()
    await page.getByRole('button', { name: 'Создать расчёт' }).click()
    await page.getByLabel('Название расчёта').fill('Single point')
    await page.getByRole('button', { name: 'Сохранить' }).click()
    await page.getByRole('link', { name: 'Single point', exact: true }).click()
    await expect(page).toHaveURL(/jobs\/.*from=projects/)
    await expect(page.getByText('Загрузить папку')).toHaveCount(0)
    await page.locator('input[type=file][multiple]').setInputFiles([join(folder, 'molecule.xyz'), join(folder, 'main.inp')])
    await page.getByRole('button', { name: 'molecule.xyz', exact: true }).click()
    await expect(page.locator('.editor-panel')).toContainText('molecule.xyz')
    await page.getByRole('button', { name: 'main.inp', exact: true }).click()
    const editor = page.locator('.cm-content')
    await expect(editor).toContainText('xyzfile')
    await editor.click()
    await page.keyboard.press('ControlOrMeta+End')
    await page.keyboard.type('\n# browser save')
    await page.getByRole('button', { name: 'Сохранить изменения' }).click()
    await expect(page.getByRole('button', { name: 'Сохранить изменения' })).toHaveCount(0)
    await page.getByRole('button', { name: 'Основной .inp' }).click()
    await page.getByRole('combobox', { name: 'Выберите компьютер' }).click()
    await page.getByRole('option', { name: 'computer-one' }).click()
    await page.getByRole('button', { name: 'Поставить в очередь' }).click()
    await expect(page.locator('.status').first()).toHaveText(/В очереди|Подготовка|Выполняется|Передача результатов|Завершён/)

    if (process.env.ORCA_TEST_AGENT === '1') {
      await expect(page.locator('.status').first()).toHaveText('Завершён', { timeout: 120_000 })
      await page.getByRole('link', { name: 'Progress' }).click()
      const evaluation = page.getByRole('treeitem', { name: 'Evaluation', exact: true })
      await evaluation.getByRole('button').click()
      await page.getByRole('treeitem', { name: 'SCF', exact: true }).getByText('SCF', { exact: true }).click()
      await expect(page.getByRole('heading', { name: 'Энергия SCF' })).toBeVisible()
      await expect(page.locator('.chart canvas').first()).toBeVisible()
      await page.getByRole('link', { name: 'Output' }).click()
      await expect(page.locator('pre')).toContainText('ORCA TERMINATED NORMALLY')
      await page.getByRole('link', { name: 'Files' }).click()
      await expect(page.getByRole('heading', { name: 'Результаты', exact: true })).toBeVisible()
      await expect(page.getByText('Исполненный .inp', { exact: false })).toHaveCount(0)
      await page.getByRole('link', { name: 'Input', exact: true }).click()
      await expect(page.getByText('Исполненный .inp', { exact: false })).toBeVisible()
      const original = page.locator('.file-row').filter({ has: page.getByText('main.inp', { exact: true }) })
      await original.getByRole('button', { name: 'Просмотр' }).click()
      await expect(page.locator('pre')).toContainText('# browser save')
      const executed = page.locator('.file-row').filter({ hasText: 'Исполненный .inp' })
      await executed.getByRole('button', { name: 'Просмотр' }).click()
      await expect(page.locator('pre')).toContainText('%maxcore')
      const download = page.waitForEvent('download')
      await executed.getByRole('link', { name: 'Скачать' }).click()
      expect((await download).suggestedFilename()).toBe('main.inp')
      const id = new URL(page.url()).pathname.split('/').at(-1)!
      const attempts = await (await page.request.get(`/api/v1/jobs/${id}/attempts`)).json()
      const attemptId = attempts.items[0].id
      const files = await (await page.request.get(`/api/v1/attempts/${attemptId}/files`)).json()
      for (const entry of files.result_entries) {
        const response = await page.request.get(`/api/v1/attempts/${attemptId}/files/${entry.id}`)
        expect(response.ok()).toBeTruthy()
        const bytes = await response.body()
        expect(bytes.length).toBe(entry.size_bytes)
        expect(createHash('sha256').update(bytes).digest('hex')).toBe(entry.sha256)
        if (entry.relative_path.endsWith('.isolation.json')) {
          expect(Object.values(JSON.parse(bytes.toString())).every(value => value === true)).toBeTruthy()
        }
      }
      expect(files.result_entries.some((entry: {relative_path: string}) => entry.relative_path.endsWith('.isolation.json'))).toBeTruthy()
      expect(files.result_entries.some((entry: {size_bytes: number}) => entry.size_bytes === 9437187)).toBeTruthy()
    }
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})
