import { createHash, randomUUID } from 'node:crypto'
import { test, expect } from '../../frontend/tests/twoContexts'

test('shared terminal history archive and confirmed delete', async ({ twoContexts }) => {
  const [alice, bob] = await Promise.all(twoContexts.map(context => context.newPage()))
  for (const [index, page] of [alice, bob].entries()) {
    await page.goto('/login')
    await page.getByLabel('Имя пользователя').fill(index ? process.env.ORCA_TEST_USERNAME_TWO ?? 'researcher-two' : process.env.ORCA_TEST_USERNAME ?? 'researcher-one')
    await page.getByLabel('Пароль').fill(index ? process.env.ORCA_TEST_PASSWORD_TWO ?? 'bob-password' : process.env.ORCA_TEST_PASSWORD ?? 'alice-password')
    await page.getByRole('button', { name: 'Войти' }).click()
    await expect(page).toHaveURL(/dashboard/)
  }
  const session = await (await alice.request.get('/api/v1/session')).json()
  const headers = { Origin: new URL(alice.url()).origin, 'X-CSRF-Token': session.csrf_token }
  const node = (await (await alice.request.get('/api/v1/computers')).json())[0]
  const queueUrl = `/api/v1/computers/${node.id}/queue`
  const queue = await (await alice.request.get(queueUrl)).json()
  const project = await (await alice.request.post('/api/v1/projects', { headers, data: { name: `History ${Date.now()}` } })).json()
  const title = `Cancelled ${Date.now()}`
  const job = await (await alice.request.post('/api/v1/jobs', { headers, data: { project_id: project.id, title } })).json()
  const base = `/api/v1/jobs/${job.id}`
  try {
    const paused = await alice.request.put(queueUrl + '/pause', { headers, data: { queue_revision: queue.queue_revision, paused: true } })
    expect(paused.ok()).toBeTruthy()
    const content = Buffer.from('! SP\n* xyz 0 1\nH 0 0 0\n*\n'), digest = createHash('sha256').update(content).digest('hex')
    const transfer = await (await alice.request.post(base + '/input/transfers', { headers, data: { client_transfer_id: randomUUID(), revision: job.revision, relative_path: 'main.inp', size_bytes: content.length, sha256: digest } })).json()
    const url = base + '/input/transfers/' + transfer.transfer_id
    expect((await alice.request.put(url + '/chunks', { headers: { ...headers, 'Content-Type': 'application/octet-stream', 'Upload-Offset': '0', 'X-Chunk-SHA256': digest }, data: content })).ok()).toBeTruthy()
    const completed = await (await alice.request.post(url + '/complete', { headers, data: { revision: job.revision } })).json()
    const patched = await (await alice.request.patch(base + '/draft', { headers, data: { revision: completed.revision, main_input_path: 'main.inp', computer_id: node.id } })).json()
    const submitted = await (await alice.request.post(base + '/submit', { headers, data: { revision: patched.revision, computer_id: node.id } })).json()
    expect((await alice.request.post(base + '/cancel', { headers, data: { revision: submitted.revision } })).ok()).toBeTruthy()
    await bob.goto(`/projects?folder=${project.id}`)
    await bob.getByRole('link', { name: title, exact: true }).click()
    await expect(bob.getByRole('heading', { name: title })).toBeVisible()
    await expect(bob.getByRole('link', { name: 'Input', exact: true })).toBeEnabled()
    for (const tab of ['Summary', 'Progress', 'Output', 'Files']) {
      await expect(bob.getByRole('link', { name: tab, exact: true })).toBeDisabled()
    }
    await bob.getByRole('navigation', { name: 'Путь расчёта' }).getByRole('link', { name: project.name }).click()
    const menu = bob.getByRole('button', { name: `Действия: ${title}`, exact: true })
    await menu.click()
    await bob.getByRole('menuitem', { name: 'Архивировать', exact: true }).click()
    await bob.getByRole('dialog', { name: 'Архивировать?', exact: true }).getByRole('button', { name: 'Архивировать' }).click()
    await expect(menu).toHaveCount(0)
    await alice.goto(`/jobs?view=archived&project=${project.id}`)
    await expect(alice.getByRole('link', { name: title, exact: true })).toBeVisible()
    await bob.getByRole('button', { name: 'Архив', exact: true }).click()
    await bob.getByRole('textbox', { name: 'Поиск по имени' }).fill(project.name)
    await bob.getByRole('link', { name: project.name, exact: true }).click()
    await menu.click()
    await bob.getByRole('menuitem', { name: 'Вернуть из архива' }).click()
    await expect(menu).toHaveCount(0)
    await bob.goto(`/projects?folder=${project.id}`)
    await menu.click()
    await bob.getByRole('menuitem', { name: 'Удалить' }).click()
    await expect(bob.getByRole('dialog', { name: 'Удалить окончательно?', exact: true })).toBeVisible()
    await bob.getByRole('button', { name: 'Удалить окончательно' }).click()
    await expect(menu).toHaveCount(0)
    await expect(bob).toHaveURL(new RegExp(`\\?folder=${project.id}$`))
    expect((await alice.request.get(base)).status()).toBe(404)
  } finally {
    const current = await (await alice.request.get(queueUrl)).json()
    await alice.request.put(queueUrl + '/pause', { headers, data: { queue_revision: current.queue_revision, paused: queue.paused } })
  }
})
