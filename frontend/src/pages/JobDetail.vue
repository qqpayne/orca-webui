<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Select from 'primevue/select'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import { archiveJob, deleteJob, getJob, patchDraft, retryJob, statusLabel, type Job } from '../api/jobs'
import { cancelJob } from '../api/queues'
import { ApiError, errorMessage } from '../api/client'
import { getComputer, type Computer } from '../api/computers'
import InputEditor from '../components/InputEditor.vue'
import AttemptSummary from '../components/AttemptSummary.vue'
import ProgressView from '../components/ProgressView.vue'
import OutputView from '../components/OutputView.vue'
import AttemptFiles from '../components/AttemptFiles.vue'
import TreeDownload from '../components/TreeDownload.vue'
import { useAttemptPolling } from '../composables/useAttemptPolling'
import { formatDateTime, formatTime } from '../dateTime'
import { projectPlace, projectRoute } from '../router'

const route = useRoute(), router = useRouter()
const fromProjects = computed(() => route.query.from === 'projects')
const backRoute = computed(() => fromProjects.value ? projectRoute(projectPlace(route.query)) : '/jobs')
const job = ref<Job | null>(null), error = ref('')
const node = ref<Computer | null>(null)
const terminal = computed(() => job.value !== null && ['succeeded', 'failed', 'interrupted', 'cancelled'].includes(job.value.state))
const canManage = computed(() => terminal.value || (!!job.value?.relative_path && job.value.state === "draft"))
const confirmDelete = ref(false), historyBusy = ref(false), historyError = ref(''), blockers = ref<string[]>([])
const nodeError = ref('')
const actionBusy = ref(false), actionError = ref('')
const canCancel = computed(() => job.value && !job.value.stop_pending &&
  ['queued', 'waiting_dependency', 'blocked', 'preparing', 'running'].includes(job.value.state))
const canRetry = computed(() => job.value?.state === 'interrupted' && !job.value.archived_at && !node.value?.archived_at)
let controller: AbortController | undefined
const selectedAttempt = computed(() => job.value?.attempts.find(attempt => attempt.id === route.query.attempt)?.id ?? null)
const attemptId = computed(() => {
  const attempt = job.value?.attempts.find(item => item.id === (selectedAttempt.value ?? job.value?.latest_attempt_id))
  return attempt && (attempt.started_at || attempt.finalized_at) ? attempt.id : null
})
const { detail, files, progress, samples, samplesTruncated, stdout, stderr, error: pollError, lastUpdate } = useAttemptPolling(attemptId)
const attemptInputs = computed(() => {
  if (!files.value) return []
  const { prepared_input_entries, executed_input_entry } = files.value
  return executed_input_entry ? [...prepared_input_entries, executed_input_entry] : prepared_input_entries
})
const attemptResults = computed(() => files.value?.result_entries.filter(entry => entry.kind !== 'executed_input') ?? [])
const tabs = [{ id: 'summary', label: 'Summary' }, { id: 'input', label: 'Input' }, { id: 'progress', label: 'Progress' },
  { id: 'output', label: 'Output' }, { id: 'files', label: 'Files' }]
const tab = computed(() => attemptId.value ? tabs.find(item => item.id === route.query.tab)?.id ?? 'summary' : 'input')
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
async function archive() {
  if (!job.value) return
  historyBusy.value = true; historyError.value = ''
  try { job.value = await archiveJob(job.value, !job.value.archived_at) }
  catch (cause) { historyError.value = errorMessage(cause); await refresh() }
  finally { historyBusy.value = false }
}
async function rename() {
  if (!job.value) return
  const title = window.prompt('Новое имя папки расчёта', job.value.title)?.trim()
  if (!title || title === job.value.title) return
  await runAction(current => patchDraft(current.id, current.revision, { title }))
}
async function remove() {
  if (!job.value) return
  historyBusy.value = true; historyError.value = ''; blockers.value = []
  try { await deleteJob(job.value); confirmDelete.value = false; await router.push('/jobs') }
  catch (cause) {
    if (cause instanceof ApiError && Array.isArray(cause.body.details?.blocking_job_ids)) {
      blockers.value = cause.body.details.blocking_job_ids as string[]
      historyError.value = 'Удаление заблокировано зависимыми расчётами.'
    } else historyError.value = errorMessage(cause)
    await refresh()
  } finally { historyBusy.value = false }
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
function selectAttempt(id: string | null) { void router.replace({ query: { ...route.query, attempt: id ?? undefined } }) }
onMounted(poll)
onBeforeUnmount(() => { stopped = true; controller?.abort(); if (timer) clearTimeout(timer) })
</script>

<template>
  <div v-if="error" role="alert" class="error-message">{{ error }}</div>
  <template v-if="job">
    <RouterLink class="table-link" :to="backRoute">{{ fromProjects ? '← Проекты' : '← Расчёты' }}</RouterLink>
    <header class="page-header page-heading detail-heading">
      <div><p class="muted">{{ job.relative_path || job.project_name }}</p><h1>{{ job.title }}</h1></div>
      <div class="button-group"><span class="status" :data-state="job.state">{{ statusLabel(job.state) }}</span>
        <span v-if="job.queue_position !== null" class="muted">Место в очереди {{ job.queue_position }}</span>
        <Button v-if="canRetry" label="Повторить расчёт" :loading="actionBusy" @click="runAction(retryJob)" />
        <Button v-else-if="canCancel" :label="['preparing', 'running'].includes(job.state) ? 'Остановить' : 'Отменить'"
          severity="danger" outlined :loading="actionBusy" @click="cancel" />
        <TreeDownload v-if="job.relative_path" kind="jobs" :id="job.id" @error="actionError = $event">Скачать расчёт</TreeDownload>
        <Button v-if="job.relative_path && job.state === 'draft' && !job.archived_at" label="Переименовать" text @click="rename" />
        <Button v-if="canManage" :label="job.archived_at ? 'Вернуть из архива' : 'Архивировать'" severity="secondary" :disabled="historyBusy" @click="archive" />
        <Button v-if="canManage" label="Удалить расчёт" severity="danger" outlined :disabled="historyBusy" @click="confirmDelete = true; historyError = ''; blockers = []" />
      </div>
    </header>
    <p v-if="job.archived_at" class="muted">В архиве</p>
    <div v-if="job.storage_reason" role="alert" class="error-message">{{ job.storage_reason }}</div>
    <p v-if="job.stop_pending" class="muted">Остановка запрошена. Ожидание сохранения результатов.</p>
    <div v-if="actionError" role="alert" class="error-message">{{ actionError }}</div>
    <Dialog v-model:visible="confirmDelete" modal header="Удалить расчёт окончательно?" :style="{ width: 'min(92vw, 480px)' }">
      <p>Расчёт «{{ job.relative_path || job.title }}», история и файлы будут удалены. Подготовленные файлы других расчётов сохранятся.</p>
      <p v-if="historyError" role="alert" class="error-message">{{ historyError }}</p>
      <ul v-if="blockers.length"><li v-for="id in blockers" :key="id"><RouterLink class="table-link" :to="`/jobs/${id}`">{{ id }}</RouterLink></li></ul>
      <template #footer><Button label="Отмена" severity="secondary" :disabled="historyBusy" @click="confirmDelete = false" /><Button label="Удалить окончательно" severity="danger" :loading="historyBusy" @click="remove" /></template>
    </Dialog>
    <div v-if="historyError && !confirmDelete" role="alert" class="error-message">{{ historyError }}</div>
    <p v-if="node" class="muted">{{ node.name }} · {{ node.archived_at ? 'В архиве' : node.online ? 'В сети' : 'Нет связи' }} · Последняя связь {{ formatDateTime(node.last_seen_at) }}</p>
    <div v-if="nodeError" role="status" class="error-message">Сведения о компьютере могут быть устаревшими. {{ nodeError }}</div>
    <div v-if="job.attempts.length" class="attempt-selector">
      <Select :model-value="selectedAttempt" :options="job.attempts" option-label="number" option-value="id" placeholder="Последняя попытка" show-clear @update:model-value="selectAttempt" />
      <small v-if="lastUpdate">Обновлено {{ formatTime(lastUpdate) }}</small>
    </div>
    <nav class="tabs" aria-label="Данные расчёта">
      <template v-for="item in tabs" :key="item.id">
        <RouterLink v-if="attemptId || item.id === 'input'" :to="{ query: { ...route.query, tab: item.id } }"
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
    <ProgressView v-else-if="tab === 'progress'" :progress="progress" :samples="samples" :truncated="samplesTruncated" />
    <OutputView v-else-if="tab === 'output'" :stdout="stdout" :stderr="stderr" />
    <AttemptFiles v-else-if="tab === 'files' && attemptId" :key="`files-${attemptId}`"
      :attempt-id="attemptId" :entries="attemptResults" heading="Результаты" />
  </template>
</template>
