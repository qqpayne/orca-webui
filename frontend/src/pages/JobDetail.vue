<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import Select from 'primevue/select'
import Button from 'primevue/button'
import { getJob, retryJob, statusLabel, type Job, type JobDetail } from '../api/jobs'
import { cancelJob } from '../api/queues'
import { errorMessage } from '../api/client'
import { getComputer, type Computer } from '../api/computers'
import { parseLogLine, type LogChannel } from '../api/logs'
import InputEditor from '../components/InputEditor.vue'
import AttemptSummary from '../components/AttemptSummary.vue'
import ProgressView from '../components/ProgressView.vue'
import OutputView from '../components/OutputView.vue'
import AttemptFiles from '../components/AttemptFiles.vue'
import BreadcrumbHeading from '../components/BreadcrumbHeading.vue'
import { useAttemptPolling } from '../composables/useAttemptPolling'
import { formatRelative, useNow } from '../dateTime'
import { projectPlace, projectRoute } from '../router'

const route = useRoute(), router = useRouter()
const now = useNow()
const job = ref<JobDetail | null>(null), error = ref('')
const breadcrumbs = computed(() => {
  const current = job.value
  if (!current) return []
  const archived = Boolean(current.archived_at)
  const root = route.query.from === 'projects'
    ? { key: 'root', label: archived ? 'Архив' : 'Проекты', route: projectRoute({ archived }) }
    : { key: 'root', label: 'Расчёты', route: '/jobs' }
  return [
    root,
    ...current.project_path.map(folder => ({
      key: folder.id, label: folder.name, route: projectRoute({ archived, folder: folder.id }),
    })),
    { key: 'job', label: current.title, route: null },
  ]
})
const node = ref<Computer | null>(null)
const nodeError = ref('')
const actionBusy = ref(false), actionError = ref('')
const canCancel = computed(() => job.value && !job.value.stop_pending &&
  ['queued', 'waiting_dependency', 'blocked', 'preparing', 'running'].includes(job.value.state))
const canRetry = computed(() => job.value && !job.value.archived_at && !node.value?.archived_at &&
  ['interrupted', 'failed', 'cancelled'].includes(job.value.state))
let controller: AbortController | undefined
const selectedAttempt = computed(() => job.value?.attempts.find(attempt => attempt.id === route.query.attempt)?.id ?? null)
const attemptId = computed(() => {
  const attempt = job.value?.attempts.find(item => item.id === (selectedAttempt.value ?? job.value?.latest_attempt_id))
  return attempt && (attempt.started_at || attempt.finalized_at) ? attempt.id : null
})
const tabs = [{ id: 'summary', label: 'Сводка' }, { id: 'input', label: 'Вход' }, { id: 'output', label: 'Выход' },
  { id: 'progress', label: 'Результаты' }, { id: 'files', label: 'Файлы' }] as const
const tab = computed(() => attemptId.value ? tabs.find(item => item.id === route.query.tab)?.id ?? 'summary' : 'input')
const logLine = computed(() => parseLogLine(route.query.line))
const logChannel = computed(() => route.query.channel === 'stderr' ? 'stderr' : 'stdout')
const { detail, files, progress, progressNode, progressBlockLoading, stdout, stderr,
  error: pollError, lastUpdate } = useAttemptPolling(attemptId, tab)
const attemptInputs = computed(() => {
  if (!files.value) return []
  const { prepared_input_entries, executed_input_entry } = files.value
  return executed_input_entry ? [...prepared_input_entries, executed_input_entry] : prepared_input_entries
})
const attemptResults = computed(() => files.value?.result_entries.filter(entry => entry.kind !== 'executed_input') ?? [])
let timer: ReturnType<typeof setTimeout> | undefined
let stopped = false
async function refresh() {
  controller?.abort()
  const current = new AbortController()
  controller = current
  try {
    job.value = await getJob(String(route.params.id), current.signal); error.value = ''
    if (job.value.computer_id) {
      try { node.value = await getComputer(job.value.computer_id, current.signal); nodeError.value = '' }
      catch (cause) { if (!current.signal.aborted) nodeError.value = errorMessage(cause) }
    } else node.value = null
  } catch (cause) { if (!current.signal.aborted) error.value = errorMessage(cause) }
}
async function poll() {
  await refresh()
  if (!stopped) timer = setTimeout(poll, 5000)
}
async function runAction(action: (current: Job) => Promise<unknown>) {
  if (!job.value || actionBusy.value) return
  actionBusy.value = true
  actionError.value = ''
  try { await action(job.value) }
  catch (cause) { actionError.value = errorMessage(cause) }
  finally { await refresh(); actionBusy.value = false }
}
function cancel() {
  if (window.confirm('Отменить расчёт или запросить остановку?')) void runAction(cancelJob)
}
function logRoute(line: number, channel: LogChannel = 'stdout') {
  return { query: { ...route.query, tab: 'output', attempt: attemptId.value ?? undefined,
    line: String(line), channel: channel === 'stderr' ? channel : undefined } }
}
function jumpToLog(line: number, channel: LogChannel) { void router.push(logRoute(line, channel)) }
function clearLogLine() {
  if (route.query.line !== undefined) void router.replace({ query: { ...route.query, line: undefined, channel: undefined } })
}
function selectAttempt(id: string | null) {
  void router.replace({ query: { ...route.query, attempt: id ?? undefined, line: undefined, channel: undefined } })
}
onBeforeRouteLeave(to => {
  const current = job.value
  if (!current || to.name !== 'projects') return
  const destination = projectPlace(to.query)
  if (destination.archived !== Boolean(current.archived_at)) return
  const index = current.project_path.findIndex(folder => folder.id === destination.folder)
  if (index !== -1) to.meta.projectPath = current.project_path.slice(0, index + 1)
})
onMounted(poll)
onBeforeUnmount(() => { stopped = true; controller?.abort(); if (timer) clearTimeout(timer) })
</script>

<template>
  <div v-if="error" role="alert" class="error-message">{{ error }}</div>
  <template v-if="job">
    <BreadcrumbHeading label="Путь расчёта" :items="breadcrumbs">
      <template #actions>
        <span class="status" :data-state="job.state">{{ statusLabel(job.state) }}</span>
        <span v-if="job.queue_position !== null" class="muted">Место в очереди {{ job.queue_position }}</span>
        <Button v-if="canRetry" label="Повторить расчёт" :loading="actionBusy" @click="runAction(retryJob)" />
        <Button v-else-if="canCancel" :label="['preparing', 'running'].includes(job.state) ? 'Остановить' : 'Отменить'"
          severity="danger" outlined :loading="actionBusy" @click="cancel" />
      </template>
    </BreadcrumbHeading>
    <p v-if="job.archived_at" class="muted">В архиве</p>
    <div v-if="job.storage_reason" role="alert" class="error-message">{{ job.storage_reason }}</div>
    <p v-if="job.stop_pending" class="muted">Остановка запрошена. Ожидание сохранения результатов.</p>
    <div v-if="actionError" role="alert" class="error-message">{{ actionError }}</div>
    <p v-if="node" class="muted">{{ node.name }} · {{ node.archived_at ? 'В архиве' : node.online ? 'В сети' : 'Нет связи' }} · Последняя связь {{ formatRelative(node.last_seen_at, now) }}</p>
    <div v-if="nodeError" role="status" class="error-message">Сведения о компьютере могут быть устаревшими. {{ nodeError }}</div>
    <div v-if="job.attempts.length" class="attempt-selector">
      <Select :model-value="selectedAttempt" :options="job.attempts" option-label="number" option-value="id" placeholder="Последняя попытка" show-clear @update:model-value="selectAttempt" />
      <small v-if="lastUpdate">Обновлено {{ formatRelative(lastUpdate, now) }}</small>
    </div>
    <nav class="tabs" aria-label="Данные расчёта">
      <template v-for="item in tabs" :key="item.id">
        <RouterLink v-if="attemptId || item.id === 'input'"
          :to="{ query: { ...route.query, tab: item.id, line: undefined, channel: undefined } }"
          :class="{ selected: tab === item.id }" :aria-current-value="tab === item.id ? 'page' : 'false'">{{ item.label }}</RouterLink>
        <span v-else role="link" aria-disabled="true" title="Доступно после запуска попытки">{{ item.label }}</span>
      </template>
    </nav>
    <div v-if="pollError" class="error-message" role="status">Данные могут быть устаревшими. {{ pollError }}</div>
    <KeepAlive>
      <InputEditor v-if="tab === 'input'" :key="job.id" :job="job" @changed="refresh" />
    </KeepAlive>
    <AttemptFiles v-if="tab === 'input' && attemptId && attemptInputs.length" :key="`input-${attemptId}`"
      :attempt-id="attemptId" :entries="attemptInputs" heading="Входные файлы попытки" />
    <AttemptSummary v-else-if="tab === 'summary'" :job="job" :attempt="detail" />
    <ProgressView v-else-if="tab === 'progress'" :key="attemptId ?? undefined" v-model:node-id="progressNode"
      :progress="progress" :loading-block="progressBlockLoading" :log-route="logRoute" />
    <OutputView v-else-if="tab === 'output' && attemptId" :key="attemptId" :attempt-id="attemptId"
      :stdout="stdout" :stderr="stderr" :line="logLine" :line-channel="logChannel" @jump="jumpToLog" @clear-line="clearLogLine" />
    <AttemptFiles v-else-if="tab === 'files' && attemptId" :key="`files-${attemptId}`"
      :attempt-id="attemptId" :entries="attemptResults" heading="Результаты" />
  </template>
</template>
