<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import Button from 'primevue/button'
import Select from 'primevue/select'
import InputText from 'primevue/inputtext'
import { jobs, replaceDependencies, type DependencyItem, type InputInfo, type Job } from '../api/jobs'
import { errorMessage } from '../api/client'

const props = defineProps<{ job: Job; info: InputInfo; disabled: boolean }>()
const emit = defineEmits<{ changed: []; dirty: [value: boolean] }>()
const rows = ref<DependencyItem[]>([])
const options = ref<{ id: string; label: string }[]>([])
const dirty = ref(false), busy = ref(false), error = ref('')
watch(dirty, value => emit('dirty', value))
watch(() => props.info.dependencies, items => {
  if (!dirty.value) rows.value = items.map(item => ({ source_job_id: item.source_job_id ?? item.source_job_uuid, source_path: item.source_path, target_path: item.target_path }))
}, { immediate: true })
onMounted(async () => {
  if (props.info.frozen) return
  try {
    let cursor: string | null = null
    do {
      const query = new URLSearchParams({ limit: '200' })
      if (cursor) query.set('cursor', cursor)
      const result = await jobs(query)
      options.value.push(...result.items.filter(job => job.id !== props.job.id).map(job => ({ id: job.id, label: `${job.project_name} / ${job.title}` })))
      cursor = result.next_cursor
    } while (cursor)
    for (const item of props.info.dependencies) {
      if (item.source_job_id && !options.value.some(option => option.id === item.source_job_id)) {
        options.value.push({ id: item.source_job_id, label: item.source_job_label })
      }
    }
  } catch (cause) { error.value = errorMessage(cause) }
})
function add() { rows.value.push({ source_job_id: '', source_path: '', target_path: '' }); dirty.value = true }
function remove(index: number) { rows.value.splice(index, 1); dirty.value = true }
async function save() {
  busy.value = true; error.value = ''
  try {
    await replaceDependencies(props.job.id, props.info.revision, rows.value)
    dirty.value = false; emit('changed')
  } catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
</script>
<template>
  <section class="panel">
    <div class="page-heading"><h2>Зависимости</h2><Button v-if="!info.frozen" label="Добавить зависимость" severity="secondary" :disabled="disabled || busy || !info.main_input_path" @click="add" /></div>
    <div v-if="error" role="alert" class="error-message">{{ error }}</div>
    <p v-if="!info.frozen && !info.main_input_path" class="muted">Выберите основной .inp перед назначением зависимостей.</p>
    <template v-if="info.frozen">
      <p v-if="!info.dependencies.length" class="muted">Нет зависимостей.</p>
      <div v-for="item in info.dependencies" :key="item.id" class="file-row">
        <RouterLink v-if="item.source_job_id" class="table-link" :to="`/jobs/${item.source_job_id}`">{{ item.source_job_label }}</RouterLink>
        <span v-else>{{ item.source_job_label }}</span><span>{{ item.source_path }} → {{ item.canonical_target_path }}</span>
      </div>
    </template>
    <template v-else>
      <p v-if="rows.length" id="dependency-target-help" class="muted">
        Укажите только имя файла: результат будет сохранён под этим именем в папке расчёта рядом с основным .inp.
      </p>
      <div v-for="(item, index) in rows" :key="index" class="dependency-row">
        <div class="field-form"><label :for="`source-${index}`">Исходный расчёт</label><Select :input-id="`source-${index}`" v-model="item.source_job_id" :options="options" option-label="label" option-value="id" filter placeholder="Выберите расчёт" aria-label="Исходный расчёт" :disabled="disabled || busy" @change="dirty = true" /></div>
        <div class="field-form">
          <label :for="`source-path-${index}`">Файл из результатов исходного расчёта</label>
          <InputText :id="`source-path-${index}`" v-model="item.source_path" placeholder="results/geometry.xyz" :disabled="disabled || busy" @input="dirty = true" />
        </div>
        <div class="field-form">
          <label :for="`target-path-${index}`">Имя файла в текущем расчёте</label>
          <InputText :id="`target-path-${index}`" v-model="item.target_path" placeholder="start.xyz" aria-describedby="dependency-target-help" :disabled="disabled || busy" @input="dirty = true" />
        </div>
        <Button label="Убрать" severity="danger" text :disabled="disabled || busy" @click="remove(index)" />
      </div>
      <Button v-if="dirty" label="Сохранить зависимости" :loading="busy" :disabled="disabled || rows.some(item => !item.source_job_id || !item.source_path.trim() || !item.target_path.trim() || item.target_path.includes('/') || item.target_path.includes('\\'))" @click="save" />
    </template>
  </section>
</template>
<style scoped>
.dependency-row { display: grid; grid-template-columns: minmax(150px, 2fr) minmax(120px, 1fr) minmax(120px,1fr) auto; align-items: end; gap: 12px; margin: 14px 0; }
@media (max-width: 850px) { .dependency-row { grid-template-columns: 1fr; } }
</style>
