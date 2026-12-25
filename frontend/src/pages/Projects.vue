<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Textarea from 'primevue/textarea'
import { archiveProject, createProject, deleteProject, projects, type Project } from '../api/jobs'
import { errorMessage } from '../api/client'
import TreeDownload from '../components/TreeDownload.vue'

const rows = ref<Project[]>([])
const creating = ref(false)
const archived = ref(false)
const name = ref('')
const description = ref('')
const error = ref('')
const busy = ref(false)
const search = ref(''), nextCursor = ref<string | null>(null), cursor = ref<string | null>(null)
const previous = ref<(string | null)[]>([])
const ancestors = ref<Project[]>([])
const parent = computed(() => ancestors.value.at(-1))
let searchTimer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined

async function refresh() {
  clearTimeout(searchTimer)
  controller?.abort()
  const current = new AbortController()
  controller = current
  try {
    const query = new URLSearchParams({ limit: '25' })
    if (parent.value) query.set('parent_id', parent.value.id)
    if (archived.value) query.set('archived', 'true')
    if (search.value) query.set('search', search.value)
    if (cursor.value) query.set('cursor', cursor.value)
    const result = await projects(query, current.signal)
    if (current.signal.aborted) return
    rows.value = result.items; nextCursor.value = result.next_cursor; error.value = ''
  }
  catch (cause) { if (!current.signal.aborted) error.value = errorMessage(cause) }
}
function resetPagination() {
  cursor.value = null
  nextCursor.value = null
  previous.value = []
}
function openProject(project: Project) {
  ancestors.value.push(project)
  search.value = ''
  resetPagination()
  void refresh()
}
function openAncestor(depth: number) {
  ancestors.value = ancestors.value.slice(0, depth)
  search.value = ''
  resetPagination()
  void refresh()
}
function switchArea(value: boolean) {
  archived.value = value
  openAncestor(0)
}
async function archive(project: Project) {
  busy.value = true
  try { await archiveProject(project, !archived.value); await refresh() }
  catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
async function remove(project: Project) {
  if (!confirm(`Удалить ${project.relative_path} со всеми расчётами, файлами и подпроектами?`)) return
  busy.value = true
  try { await deleteProject(project); await refresh() }
  catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
function updateSearch(value: string | undefined) {
  search.value = value ?? ''
  clearTimeout(searchTimer)
  controller?.abort()
  resetPagination()
  searchTimer = setTimeout(refresh, 250)
}
function nextPage() { if (nextCursor.value) { previous.value.push(cursor.value); cursor.value = nextCursor.value; void refresh() } }
function prevPage() { if (previous.value.length) { cursor.value = previous.value.pop() ?? null; void refresh() } }
async function save() {
  busy.value = true
  error.value = ''
  try {
    const created = await createProject(name.value, description.value, parent.value?.id)
    creating.value = false
    name.value = ''; description.value = ''; search.value = created.name
    resetPagination()
    await refresh()
  } catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
onMounted(refresh)
onBeforeUnmount(() => {
  clearTimeout(searchTimer)
  controller?.abort()
})
</script>

<template>
  <header class="page-header page-heading">
    <h1>Проекты</h1>
    <Button v-if="!archived" label="Создать проект" @click="creating = true" />
  </header>
  <nav aria-label="Область проектов">
    <Button label="Рабочие" text :disabled="!archived" @click="switchArea(false)" />
    <Button label="Архив" text :disabled="archived" @click="switchArea(true)" />
  </nav>
  <nav v-if="parent" aria-label="Путь проекта">
    <Button label="Все проекты" text @click="openAncestor(0)" />
    <Button v-for="(project, index) in ancestors" :key="project.id" :label="project.name" text
      :disabled="index === ancestors.length - 1" @click="openAncestor(index + 1)" />
  </nav>
  <div class="search-form" style="margin-bottom: 16px">
    <InputText :model-value="search" @update:model-value="updateSearch" aria-label="Поиск проекта" placeholder="Поиск проекта" />
  </div>
  <div v-if="error" role="alert" class="error-message">{{ error }}</div>
  <div v-if="!rows.length" class="empty-state">{{ search ? 'Проекты не найдены.' : 'Создайте проект для организации расчётов.' }}</div>
  <div v-else class="project-grid">
    <article v-for="project in rows" :key="project.id" class="panel project-card">
      <RouterLink :to="{ path: '/jobs', query: { project: project.id, view: archived ? 'archived' : undefined } }"><h2>{{ project.name }}</h2></RouterLink>
      <p v-if="project.description">{{ project.description }}</p>
      <span class="muted">{{ project.job_count }} расчётов</span>
      <Button v-if="project.relative_path" label="Подпроекты" :aria-label="'Подпроекты ' + project.name" text @click="openProject(project)" />
      <template v-if="project.relative_path">
        <TreeDownload kind="projects" :id="project.id" @error="error = $event">Скачать</TreeDownload>
        <Button v-if="!project.virtual" :label="archived ? 'Вернуть' : 'Архивировать'" text :disabled="busy" @click="archive(project)" />
        <Button v-if="!project.virtual" label="Удалить" severity="danger" text :disabled="busy" @click="remove(project)" />
      </template>
    </article>
  </div>
  <div v-if="nextCursor || previous.length" class="page-heading"><Button label="Назад" severity="secondary" :disabled="!previous.length" @click="prevPage" /><span class="muted">Страница {{ previous.length + 1 }}</span><Button label="Далее" :disabled="!nextCursor" severity="secondary" @click="nextPage" /></div>
  <Dialog v-model:visible="creating" header="Новый проект" modal :style="{ width: 'min(92vw, 440px)' }">
    <form class="field-form" @submit.prevent="save">
      <label for="project-name">Название проекта</label>
      <InputText id="project-name" v-model="name" required />
      <label for="project-description">Описание</label>
      <Textarea id="project-description" v-model="description" rows="3" />
      <Button type="submit" label="Сохранить" :loading="busy" />
    </form>
  </Dialog>
</template>
