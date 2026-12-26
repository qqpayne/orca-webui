<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
import Card from 'primevue/card'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import { dashboard, type Dashboard } from '../api/dashboard'
import { bytesLabel, statusLabel } from '../api/jobs'
import { errorMessage } from '../api/client'
import { formatRelative, useNow } from '../dateTime'

const data = ref<Dashboard | null>(null), error = ref(''), lastUpdate = ref<Date | null>(null)
const now = useNow()
let timer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined
let stopped = false
async function refresh() {
  controller = new AbortController()
  try { data.value = await dashboard(controller.signal); lastUpdate.value = new Date(); error.value = '' }
  catch (cause) { if (!controller.signal.aborted) error.value = errorMessage(cause) }
  finally { if (!stopped) timer = setTimeout(refresh, 5000) }
}
onMounted(refresh)
onBeforeUnmount(() => { stopped = true; controller?.abort(); clearTimeout(timer) })
</script>
<template>
  <header class="page-header page-heading"><h1>Обзор</h1><span v-if="lastUpdate" class="muted">Обновлено {{ formatRelative(lastUpdate, now) }}</span></header>
  <p v-if="error" role="alert" class="error-message">{{ error }} Данные могут быть устаревшими.</p>
  <template v-if="data">
    <div class="stats-grid">
      <RouterLink class="panel stat" to="/jobs?view=active"><span>Активные</span><strong>{{ data.active_jobs.length }}</strong></RouterLink>
      <RouterLink class="panel stat" to="/jobs?view=queue"><span>Ожидают</span><strong>{{ data.counts.waiting }}</strong></RouterLink>
      <RouterLink class="panel stat" to="/jobs?view=queue&state=blocked"><span>Заблокированы</span><strong>{{ data.counts.blocked }}</strong></RouterLink>
      <RouterLink class="panel stat" to="/jobs?view=completed"><span>Завершены</span><strong>{{ data.counts.completed }}</strong></RouterLink>
    </div>
    <section class="panel"><h2>Активные расчёты</h2>
      <DataTable :value="data.active_jobs" data-key="id"><template #empty>Нет активных расчётов.</template>
        <Column header="Название"><template #body="{ data: job }"><RouterLink class="table-link" :to="`/jobs/${job.id}`">{{ job.title }}</RouterLink></template></Column>
        <Column field="project_name" header="Проект" />
        <Column header="Статус"><template #body="{ data: job }"><span class="status" :data-state="job.state">{{ statusLabel(job.state) }}</span></template></Column>
        <Column header="Компьютер"><template #body="{ data: job }"><RouterLink class="table-link" :to="`/jobs/queue?computer=${job.computer_id}`">{{ data!.computers.find(node => node.id === job.computer_id)?.name ?? '—' }}</RouterLink></template></Column>
      </DataTable>
    </section>
    <section class="panel"><div class="page-heading"><h2>Компьютеры</h2><RouterLink class="table-link" to="/computers">Все компьютеры</RouterLink></div>
      <div class="computer-grid">
        <Card v-for="node in data.computers" :key="node.id"><template #title>{{ node.name }}</template><template #content>
          <span class="status" :data-state="node.online ? 'succeeded' : ''">{{ node.online ? 'В сети' : 'Не в сети' }}</span>
          <p>CPU (все логические процессоры) {{ node.cpu_pct === null ? '—' : `${node.cpu_pct.toFixed(1)}%` }} · RAM {{ node.ram_used_bytes === null ? '—' : bytesLabel(node.ram_used_bytes) }}</p>
          <p v-if="node.active_job"><RouterLink class="table-link" :to="`/jobs/${node.active_job.id}`">{{ node.active_job.title }}</RouterLink></p>
          <RouterLink class="table-link" :to="node.queue_link">Очередь</RouterLink>
        </template></Card>
      </div>
    </section>
    <section class="panel"><h2>Последние результаты</h2>
      <DataTable :value="data.latest_results" data-key="id"><template #empty>Нет завершённых расчётов.</template>
        <Column header="Название"><template #body="{ data: job }"><RouterLink class="table-link" :to="`/jobs/${job.id}`">{{ job.title }}</RouterLink></template></Column>
        <Column field="project_name" header="Проект" />
        <Column header="Статус"><template #body="{ data: job }"><span class="status" :data-state="job.state">{{ statusLabel(job.state) }}</span></template></Column>
        <Column header="Энергия"><template #body="{ data: job }">{{ job.final_metrics.find((metric: { kind: string }) => metric.kind === 'final_energy')?.value ?? '—' }}</template></Column>
      </DataTable>
    </section>
  </template>
</template>
<style scoped>
.stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 14px; }
.stat { display: grid; gap: 10px; }.stat strong { font-size: 2rem; }.stat span { color: var(--p-orca-text-subtle); }
.computer-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
</style>
