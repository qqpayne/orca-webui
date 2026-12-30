<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import { useRoute } from 'vue-router'
import Button from 'primevue/button'
import Column from 'primevue/column'
import DataTable from 'primevue/datatable'
import Dialog from 'primevue/dialog'
import Select from 'primevue/select'
import { computers, type Computer } from '../api/computers'
import { getJob, statusLabel, type Job } from '../api/jobs'
import { cancelJob, getQueue, moveJob, orderQueue, pauseQueue, type Queue } from '../api/queues'
import { errorMessage } from '../api/client'
import { formatRelative, useNow } from '../dateTime'

const route = useRoute()
const nodes = ref<Computer[]>([])
const queues = ref<Record<string, Queue>>({})
const selected = computed(() => typeof route.query.computer === 'string' ? route.query.computer : null)
const visibleNodes = computed(() => selected.value ? nodes.value.filter(node => node.id === selected.value) : nodes.value)
const error = ref('')
const busy = ref(false)
const lastUpdated = ref<Date | null>(null)
const now = useNow()
const moving = ref<Job | null>(null)
const destination = ref<string | null>(null)
const destinations = computed(() => nodes.value.filter(node => node.active && node.id !== moving.value?.computer_id))
let timer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined
let stopped = false

async function refresh() {
  controller?.abort()
  const current = new AbortController()
  controller = current
  try {
    const list = await computers(current.signal)
    const snapshots = await Promise.all(list.map(node => getQueue(node.id, current.signal)))
    if (current.signal.aborted) return
    nodes.value = list
    queues.value = Object.fromEntries(snapshots.map(queue => [queue.computer_id, queue]))
    lastUpdated.value = new Date()
    error.value = ''
  } catch (cause) { if (!current.signal.aborted) error.value = errorMessage(cause) }
}
async function poll() {
  if (!busy.value) await refresh()
  if (!stopped) timer = setTimeout(poll, 5000)
}
async function mutate(action: () => Promise<unknown>) {
  if (busy.value) return
  busy.value = true
  controller?.abort()
  let failure = ''
  try { await action() }
  catch (cause) { failure = errorMessage(cause) }
  finally {
    await refresh()
    if (failure) error.value = failure
    busy.value = false
  }
}
function shift(queue: Queue, index: number, direction: number) {
  const ids = queue.waiting.map(job => job.id)
  const other = index + direction
  if (other < 0 || other >= ids.length) return
  const moved = ids[index]
  ids[index] = ids[other]
  ids[other] = moved
  void mutate(() => orderQueue(queue, ids))
}
function openMove(job: Job) { moving.value = job; destination.value = null }
async function saveMove() {
  const job = moving.value, target = destination.value
  if (!job?.computer_id || !target) return
  await mutate(async () => {
    await moveJob(job, queues.value[job.computer_id!], queues.value[target])
    moving.value = null
  })
}
function cancel(job: Job) {
  if (window.confirm(`Отменить расчёт «${job.title}»?`)) void mutate(() => cancelJob(job))
}
function stop(queue: Queue) {
  if (!queue.active_attempt || !window.confirm('Запросить остановку активного расчёта?')) return
  const attempt = queue.active_attempt
  void mutate(async () => {
    const job = await getJob(attempt.job_id)
    if (job.latest_attempt_id !== attempt.id) throw new Error('Попытка изменилась')
    await cancelJob(job)
  })
}
onMounted(poll)
onBeforeUnmount(() => { stopped = true; clearTimeout(timer); controller?.abort() })
</script>

<template>
  <header class="page-header page-heading">
    <h1>Очереди</h1>
    <RouterLink v-if="selected" class="table-link" to="/jobs/queue">Все компьютеры</RouterLink>
    <span v-if="lastUpdated" class="muted">Обновлено {{ formatRelative(lastUpdated, now) }}</span>
  </header>
  <div v-if="error" role="alert" class="error-message">{{ error }}</div>
  <section v-for="node in visibleNodes" :key="node.id" class="panel" :aria-label="node.name">
    <template v-if="queues[node.id]">
      <div class="page-heading">
        <h2>{{ node.name }}</h2>
        <div class="button-group">
          <span class="status" :data-state="node.online ? 'succeeded' : ''">{{ node.online ? 'В сети' : 'Не в сети' }}</span>
          <Button :label="queues[node.id].paused ? 'Возобновить' : 'Приостановить'" severity="secondary" :disabled="busy"
            @click="mutate(() => pauseQueue(queues[node.id], !queues[node.id].paused))" />
        </div>
      </div>
      <div v-if="queues[node.id].active_attempt" class="file-row">
        <strong>Активный расчёт <RouterLink class="table-link" :to="`/jobs/${queues[node.id].active_attempt!.job_id}`">{{ node.active_job?.title ?? queues[node.id].active_attempt!.job_id }}</RouterLink></strong>
        <span class="status">{{ statusLabel(queues[node.id].active_attempt!.state) }}</span>
        <span v-if="queues[node.id].active_attempt!.stop_pending" class="muted">Остановка запрошена</span>
        <Button v-else label="Остановить" severity="danger" outlined :disabled="busy || queues[node.id].active_attempt!.state === 'uploading'" @click="stop(queues[node.id])" />
      </div>
      <DataTable :value="queues[node.id].waiting" data-key="id" row-hover>
        <template #empty>Очередь пуста.</template>
        <Column field="queue_position" header="Позиция" />
        <Column header="Расчёт"><template #body="{ data }"><RouterLink :to="`/jobs/${data.id}`" class="table-link">{{ data.title }}</RouterLink></template></Column>
        <Column field="project_name" header="Проект" />
        <Column header="Состояние"><template #body="{ data }">{{ statusLabel(data.state) }}<p v-if="data.block_reason" class="muted">{{ data.block_reason.message }}</p></template></Column>
        <Column header="Действия"><template #body="{ data, index }">
          <div class="button-group">
            <Button label="↑" aria-label="Выше" size="small" severity="secondary" :disabled="busy || index === 0" @click="shift(queues[node.id], index, -1)" />
            <Button label="↓" aria-label="Ниже" size="small" severity="secondary" :disabled="busy || index === queues[node.id].waiting.length - 1" @click="shift(queues[node.id], index, 1)" />
            <Button label="Перенести" size="small" severity="secondary" :disabled="busy" @click="openMove(data)" />
            <Button label="Отменить" size="small" severity="danger" text :disabled="busy" @click="cancel(data)" />
          </div>
        </template></Column>
      </DataTable>
    </template>
  </section>
  <Dialog :visible="!!moving" header="Перенос расчёта" modal @update:visible="value => { if (!value) moving = null }">
    <form class="field-form" @submit.prevent="saveMove">
      <label for="target-computer">Компьютер назначения</label>
      <Select input-id="target-computer" v-model="destination" :options="destinations" option-label="name" option-value="id" />
      <Button type="submit" label="Перенести" :disabled="!destination || busy" />
    </form>
  </Dialog>
</template>
