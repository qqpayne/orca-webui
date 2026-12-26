<script setup lang="ts">
import { computed } from 'vue'
import ProgressBar from 'primevue/progressbar'
import type { Progress, Sample } from '../composables/useAttemptPolling'
import { progressCharts } from '../composables/progressSeries'
import { formatRelative, useNow } from '../dateTime'
import ProgressChart from './ProgressChart.vue'
const props = defineProps<{ progress: Progress | null; samples: Sample[]; truncated?: boolean }>()
const now = useNow()
const charts = computed(() => progressCharts(props.samples))
const percent = computed(() => props.progress?.total_points && props.progress.completed_points !== null
  ? Math.min(100, Math.round(100 * props.progress.completed_points / props.progress.total_points)) : null)
</script>
<template>
  <section class="panel">
    <h2>Прогресс</h2>
    <dl class="details-grid">
      <div><dt>Стадия</dt><dd>{{ progress?.current_stage ?? 'Ожидание данных' }}</dd></div>
      <div><dt>Итерация</dt><dd>{{ progress?.iteration ?? '—' }}</dd></div>
      <div><dt>Прошло</dt><dd>{{ progress?.elapsed_seconds == null ? '—' : Math.floor(progress.elapsed_seconds) + ' с' }}</dd></div>
      <div v-if="progress?.completed_points !== null && progress?.completed_points !== undefined"><dt>Точки SCAN</dt><dd>{{ progress.completed_points }} / {{ progress.total_points ?? '—' }}</dd></div>
      <div v-if="progress?.last_update"><dt>Данные получены</dt><dd>{{ formatRelative(progress.last_update, now) }}</dd></div>
    </dl>
    <ProgressBar v-if="percent !== null" :value="percent" />
    <p v-if="truncated" class="muted">Показаны последние 50 000 показателей.</p>
    <ProgressChart v-for="group in charts" :key="group.id" :group="group" />
  </section>
  <section v-if="progress?.checks.length" class="panel">
    <h2>Проверки результата</h2>
    <div v-for="check in progress.checks" :key="check.key" class="check-row">
      <strong>{{ check.key }}</strong><span class="status" :data-state="check.status === 'fail' ? 'failed' : check.status === 'pass' ? 'succeeded' : ''">{{ check.status }}</span>
      <span>{{ check.required ? 'Обязательная' : 'Информационная' }} · {{ check.evidence?.message }}</span>
    </div>
  </section>
</template>
