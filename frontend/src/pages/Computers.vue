<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import Button from 'primevue/button'
import Card from 'primevue/card'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import ProgressBar from 'primevue/progressbar'
import { archiveComputer, computers, issueEnrollment, type Computer } from '../api/computers'
import { bytesLabel, statusLabel } from '../api/jobs'
import { ApiError, errorMessage, session } from '../api/client'
import { formatDateTime, formatRelative, useNow } from '../dateTime'

const rows = ref<Computer[]>([])
const showArchived = ref(false)
const visibleRows = computed(() => rows.value.filter(node => Boolean(node.archived_at) === showArchived.value))
const error = ref('')
const lastUpdate = ref<Date | null>(null)
const now = useNow()
const archiveTarget = ref<Computer | null>(null)
const archiveBusy = ref(false)
const archiveError = ref('')
const enrollmentOpen = ref(false)
const enrollmentName = ref('')
const enrollment = ref<Awaited<ReturnType<typeof issueEnrollment>> | null>(null)
const enrollmentBusy = ref(false)
const enrollmentError = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined
let mounted = true

async function refresh() {
  const current = new AbortController()
  controller = current
  try {
    const result = await computers(current.signal, { includeArchived: true })
    if (current.signal.aborted) return
    rows.value = result
    lastUpdate.value = new Date()
    error.value = ''
  } catch (cause) {
    if (!current.signal.aborted) error.value = errorMessage(cause)
  } finally {
    if (mounted) timer = setTimeout(refresh, 5000)
  }
}
onMounted(refresh)
onBeforeUnmount(() => { mounted = false; controller?.abort(); clearTimeout(timer) })

const bytes = (value: number | null) => value === null ? '—' : bytesLabel(value)
const percent = (used: number | null, total: number | null) => used !== null && total ? Math.round(100 * used / total) : null

async function createEnrollment() {
  enrollmentBusy.value = true
  enrollmentError.value = ''
  try {
    enrollment.value = await issueEnrollment(enrollmentName.value.trim())
  } catch (cause) {
    enrollmentError.value = cause instanceof ApiError && cause.body.code === 'computer_name_exists'
      ? 'Узел с таким именем уже существует.' : errorMessage(cause)
  } finally {
    enrollmentBusy.value = false
  }
}

function resetEnrollment() {
  enrollmentName.value = ''
  enrollment.value = null
  enrollmentError.value = ''
}

function confirmArchive(node: Computer) {
  archiveError.value = ''
  archiveTarget.value = node
}

async function archive() {
  if (!archiveTarget.value || archiveBusy.value) return
  archiveBusy.value = true
  archiveError.value = ''
  try {
    const archived = await archiveComputer(archiveTarget.value.id)
    controller?.abort()
    rows.value = rows.value.map(node => node.id === archived.id ? archived : node)
    archiveTarget.value = null
  } catch (cause) {
    const code = cause instanceof ApiError ? cause.body.code : ''
    if (code === 'computer_has_active_attempt') {
      archiveError.value = 'Дождитесь завершения активной попытки и передачи результатов.'
    } else if (code === 'computer_has_waiting_jobs') {
      archiveError.value = 'Перенесите или отмените ожидающие расчёты в очереди этого компьютера.'
    } else if (code === 'computer_archive_forbidden') {
      archiveError.value = 'Для архивирования нужно право управления агентами.'
    } else {
      archiveError.value = errorMessage(cause)
    }
  } finally {
    archiveBusy.value = false
  }
}
</script>

<template>
  <header class="page-header page-heading">
    <h1>{{ showArchived ? 'Архив компьютеров' : 'Компьютеры' }}</h1>
    <span v-if="lastUpdate" class="muted">Обновлено {{ formatRelative(lastUpdate, now) }}</span>
    <Button :label="showArchived ? 'К списку компьютеров' : 'Архив'" severity="secondary" @click="showArchived = !showArchived" />
    <Button v-if="!showArchived && session?.user.can_enroll_agents" label="Добавить узел" @click="enrollmentOpen = true" />
  </header>
  <Dialog v-model:visible="enrollmentOpen" modal header="Добавить узел" :closable="!enrollmentBusy"
          :close-on-escape="!enrollmentBusy" @hide="resetEnrollment">
    <form v-if="!enrollment" class="enrollment-form" @submit.prevent="createEnrollment">
      <label for="enrollment-name">Имя узла</label>
      <InputText id="enrollment-name" v-model="enrollmentName" required maxlength="128" autofocus />
      <p v-if="enrollmentError" class="error-message" role="alert">{{ enrollmentError }}</p>
      <Button type="submit" label="Создать код" :loading="enrollmentBusy" :disabled="!enrollmentName.trim()" />
    </form>
    <div v-else class="enrollment-form">
      <p>На вычислительном узле запустите <code>sudo ./setup agent</code> и введите этот код.</p>
      <label for="enrollment-code">Одноразовый код</label>
      <InputText id="enrollment-code" :model-value="enrollment.code" readonly />
      <span class="muted">Действует до {{ formatDateTime(enrollment.expires_at) }}</span>
      <Button label="Готово" @click="enrollmentOpen = false" />
    </div>
  </Dialog>
  <Dialog :visible="archiveTarget !== null" modal header="Архивировать компьютер?" :closable="!archiveBusy"
          :close-on-escape="!archiveBusy" @update:visible="visible => { if (!visible) archiveTarget = null }">
    <p>Компьютер «{{ archiveTarget?.name }}» переместится в архив. Доступ агента будет отозван, история расчётов сохранится.</p>
    <p>Для повторного подключения потребуется регистрация под новым именем.</p>
    <p v-if="archiveError" class="error-message" role="alert">{{ archiveError }}</p>
    <template #footer>
      <Button label="Отмена" severity="secondary" :disabled="archiveBusy" @click="archiveTarget = null" />
      <Button label="Архивировать" severity="danger" :loading="archiveBusy" @click="archive" />
    </template>
  </Dialog>
  <div v-if="error" role="alert" class="error-message">{{ error }} Данные могут быть устаревшими.</div>
  <div v-if="lastUpdate && !visibleRows.length" class="empty-state">{{ showArchived ? 'Архив пуст.' : 'Список компьютеров пуст.' }}</div>
  <div class="computer-grid">
    <Card v-for="node in visibleRows" :key="node.id">
      <template #title>
        <div class="page-heading">
          <h2>{{ node.name }}</h2>
          <span v-if="!node.archived_at" class="status" :data-state="node.online ? 'succeeded' : ''">{{ !node.active ? 'Отключён' : node.online ? 'В сети' : 'Не в сети' }}</span>
        </div>
      </template>
      <template #content>
        <template v-if="node.archived_at">
          <p class="muted">Архивирован {{ formatRelative(node.archived_at, now) }}</p>
          <RouterLink class="table-link" :to="{ path: '/jobs', query: { computer: node.id } }">Расчёты</RouterLink>
        </template>
        <template v-else>
          <p v-if="node.reconciliation_required" class="error-message">Требуется сверка: {{ node.reconciliation_reason }}</p>
          <p v-if="node.health_message" class="error-message">{{ node.health_message }}</p>
          <dl class="details-grid">
            <div><dt>ORCA</dt><dd>{{ node.orca_version ?? '—' }}</dd></div>
            <div><dt>Выделено</dt><dd>{{ node.configured_cores ?? '—' }} ядер · {{ node.configured_memory_mib === null ? '—' : `${node.configured_memory_mib} МиБ` }}</dd></div>
            <div><dt>Последняя связь</dt><dd>{{ formatRelative(node.last_seen_at, now) }}</dd></div>
            <div><dt>Замер ресурсов</dt><dd>{{ formatRelative(node.observed_at, now) }}</dd></div>
          </dl>
          <div class="resource">
            <span>CPU (все логические процессоры)</span><strong>{{ node.cpu_pct === null ? '—' : `${node.cpu_pct.toFixed(1)}%` }}</strong>
            <ProgressBar v-if="node.cpu_pct !== null" :value="node.cpu_pct" :show-value="false" />
          </div>
          <div class="resource">
            <span>RAM</span><strong>{{ bytes(node.ram_used_bytes) }} / {{ bytes(node.ram_total_bytes) }}</strong>
            <ProgressBar v-if="percent(node.ram_used_bytes, node.ram_total_bytes) !== null" :value="percent(node.ram_used_bytes, node.ram_total_bytes)!" :show-value="false" />
          </div>
          <div class="resource">
            <span>Диск</span><strong>{{ bytes(node.disk_free_bytes) }} свободно из {{ bytes(node.disk_total_bytes) }}</strong>
            <ProgressBar v-if="percent(node.disk_free_bytes, node.disk_total_bytes) !== null" :value="100 - percent(node.disk_free_bytes, node.disk_total_bytes)!" :show-value="false" />
          </div>
          <p v-if="node.active_job">Активный расчёт <RouterLink class="table-link" :to="`/jobs/${node.active_job.id}`">{{ node.active_job.title }}</RouterLink> · {{ statusLabel(node.active_job.state) }}</p>
          <p v-else class="muted">Нет активного расчёта</p>
          <div class="page-heading">
            <span><RouterLink class="table-link" :to="node.queue_link">Очередь</RouterLink><span v-if="node.queue_paused" class="muted"> · Приостановлена</span></span>
            <Button v-if="session?.user.can_enroll_agents" label="Архивировать" severity="secondary" outlined @click="confirmArchive(node)" />
          </div>
        </template>
      </template>
    </Card>
  </div>
</template>

<style scoped>
.enrollment-form { display: grid; gap: .75rem; }
.computer-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 16px; }
h2 { margin: 0; font-size: 1.15rem; overflow-wrap: anywhere; }
.resource { display: grid; grid-template-columns: auto 1fr; gap: 8px; margin: 16px 0; font-size: .875rem; }
.resource strong { text-align: right; font-weight: 600; }
.resource :deep(.p-progressbar) { grid-column: 1 / -1; height: 8px; }
</style>
