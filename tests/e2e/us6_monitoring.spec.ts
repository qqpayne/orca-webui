import { createHash, randomUUID } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

test('live frequency chart and output update without reload', async ({ twoContexts }) => {
  test.skip(process.env.ORCA_TEST_AGENT !== '1', 'Requires a disposable Linux agent using fixture replay')
  test.setTimeout(120_000)
  const page = await twoContexts[0].newPage()
  await page.goto('/login')
  await page.getByLabel('Имя пользователя').fill(process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
  await page.getByLabel('Пароль').fill(process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
  await page.getByRole('button', { name: 'Войти' }).click()
  await expect(page).toHaveURL(/dashboard/)
  const session = await (await page.request.get('/api/v1/session')).json()
  const headers = { Origin: new URL(page.url()).origin, 'X-CSRF-Token': session.csrf_token }
  const project = await (await page.request.post('/api/v1/projects', { headers, data: { name: `Monitoring ${Date.now()}` } })).json()
  const job = await (await page.request.post('/api/v1/jobs', { headers, data: { project_id: project.id, title: 'Vibrational frequencies' } })).json()
  const base = `/api/v1/jobs/${job.id}`
  const content = Buffer.from([
    '! HF STO-3G TightSCF Freq',
    '%freq', '  Temp 250, 298.15, 350', 'end',
    '* xyz 0 1',
    'N   0.000000  0.000000  0.0',
    'H   1.000000  0.000000  0.0',
    'H  -0.500000  0.866025  0.0',
    'H  -0.500000 -0.866025  0.0',
    '*',
    '# ORCA_FAKE_FIXTURE=freq/imaginary.out',
    '',
  ].join('\n'))
  const digest = createHash('sha256').update(content).digest('hex')
  const transfer = await (await page.request.post(base + '/input/transfers', { headers, data: { client_transfer_id: randomUUID(), revision: job.revision, relative_path: 'main.inp', size_bytes: content.length, sha256: digest } })).json()
  const upload = base + '/input/transfers/' + transfer.transfer_id
  expect((await page.request.put(upload + '/chunks', { headers: { ...headers, 'Content-Type': 'application/octet-stream', 'Upload-Offset': '0', 'X-Chunk-SHA256': digest }, data: content })).ok()).toBeTruthy()
  const complete = await (await page.request.post(upload + '/complete', { headers, data: { revision: job.revision } })).json()
  const node = (await (await page.request.get('/api/v1/computers')).json()).find((item: { online: boolean }) => item.online)
  expect(node).toBeTruthy()
  const patched = await (await page.request.patch(base + '/draft', { headers, data: { revision: complete.revision, main_input_path: 'main.inp', computer_id: node.id } })).json()
  await page.goto(`/jobs/${job.id}?tab=progress`)
  expect((await page.request.post(base + '/submit', { headers, data: { revision: patched.revision, computer_id: node.id } })).ok()).toBeTruthy()
  await expect(page.getByRole('treeitem', { name: 'Frequencies', exact: true })).toBeVisible({ timeout: 90_000 })
  await page.getByRole('treeitem', { name: 'Frequencies', exact: true }).getByText('Frequencies', { exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Колебательные частоты' })).toBeVisible({ timeout: 90_000 })
  await expect(page.locator('.chart canvas').first()).toBeVisible()
  await expect(page.locator('.status').first()).toHaveText('Завершён', { timeout: 90_000 })
  const completed = await (await page.request.get(base)).json()
  await page.getByRole('link', { name: 'Выход' }).click()
  await expect(page.locator('pre')).toContainText('ORCA TERMINATED NORMALLY')
  await page.getByRole('link', { name: 'Результаты' }).click()
  await expect(page.getByRole('heading', { name: 'Колебательные частоты' })).toBeVisible()
  const progress = await (await page.request.get(`/api/v1/attempts/${completed.latest_attempt_id}/progress`)).json()
  expect(progress.tree.children.map((node: {label: string}) => node.label)).toEqual(['Evaluation', 'Frequencies'])
  expect(progress.block.charts[0].series[0].data).toContainEqual([6, -1117.83])
})
