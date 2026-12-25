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

  await second.goto(`/jobs/${draft.id}?tab=input`)
  second.once('dialog', dialog => dialog.accept('Renamed'))
  await second.getByRole('button', { name: 'Переименовать' }).click()
  await expect(second.getByRole('heading', { name: 'Renamed' })).toBeVisible()
  expect((await (await first.request.get(transfer)).json()).committed_offset).toBe(content.length)
  const completed = await first.request.post(transfer + '/complete', { headers, data: { revision: draft.revision } })
  expect(completed.ok()).toBe(true)
  expect(await (await first.request.post(transfer + '/complete', { headers, data: { revision: draft.revision } })).json())
    .toEqual(await completed.json())

  await second.reload()
  await second.getByText('main.inp', { exact: true }).click()
  second.once('dialog', dialog => dialog.accept('new.inp'))
  await second.getByRole('button', { name: 'Изменить путь' }).click()
  await expect(second.getByRole('treeitem', { name: 'new.inp' })).toBeVisible()
  expect((await first.request.get(path + '/input/files?relative_path=main.inp')).status()).toBe(404)
  expect(await (await first.request.get(path + '/input/files?relative_path=new.inp')).body()).toEqual(content)
})
