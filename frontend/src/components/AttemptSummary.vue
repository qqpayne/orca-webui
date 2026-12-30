<script setup lang="ts">
import { statusLabel, type Job } from '../api/jobs'
import type { AttemptDetail } from '../composables/useAttemptPolling'
import { formatDateTime } from '../dateTime'

defineProps<{ job: Job; attempt: AttemptDetail | null }>()

const checkLabels: Record<string, string> = {
  technical: 'Техническое завершение', error_markers: 'Маркеры ошибок', scf: 'Сходимость SCF',
  optimization: 'Оптимизация', neb: 'Сходимость NEB', scan: 'Сканирование (SCAN)',
  applicability: 'Применимость', frequency: 'Частоты',
}
const checkStatuses: Record<string, string> = { pass: 'Пройдено', fail: 'Ошибка', not_run: 'Не выполнено' }
</script>

<template>
  <section class="panel summary-panel">
    <h2>Состояние расчёта</h2>
    <dl class="details-grid">
      <div><dt>Статус</dt><dd>{{ statusLabel(job.state) }}</dd></div>
      <div><dt>Автор</dt><dd>{{ job.author?.username ?? '—' }}</dd></div>
      <div><dt>Создан</dt><dd>{{ formatDateTime(job.created_at) }}</dd></div>
      <template v-if="attempt">
        <div><dt>Попытка</dt><dd>№ {{ attempt.number }} · {{ statusLabel(attempt.state) }}</dd></div>
        <div><dt>ORCA</dt><dd>{{ attempt.orca_version ?? 'Не определена' }}</dd></div>
        <div><dt>Ядра / maxcore</dt><dd>{{ attempt.resources.nprocs ?? '—' }} / {{ attempt.resources.maxcore_mib ?? '—' }} МиБ</dd></div>
        <div><dt>Технический исход</dt><dd>{{ attempt.technical_status ? statusLabel(attempt.technical_status) : 'Ожидается' }}</dd></div>
      </template>
    </dl>
  </section>
  <section v-if="attempt?.checks.length" class="panel">
    <h2>Проверки результата</h2>
    <div v-for="check in attempt.checks" :key="check.key" class="check-row">
      <strong>{{ checkLabels[check.key] ?? check.key }}</strong><span :class="['status', check.status === 'fail' ? 'failed' : '']">{{ checkStatuses[check.status] ?? check.status }}</span>
      <span>{{ check.evidence?.message }}</span>
    </div>
  </section>
</template>
