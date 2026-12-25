<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import Breadcrumb from 'primevue/breadcrumb'
import Button from 'primevue/button'
import DataView from 'primevue/dataview'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Textarea from 'primevue/textarea'
import type { MenuItem } from 'primevue/menuitem'
import {
  archiveJob, archiveProject, createProject, deleteProject, projectContents, projectFileUrl, statusLabel,
  type ContentsRow, type FolderContents, type FolderRow, type JobRow,
} from '../api/jobs'
import { ApiError, errorMessage } from '../api/client'
import { projectJobRoute, projectPlace, projectRoute, type ProjectPlace } from '../router'
import AttachmentDownload from '../components/AttachmentDownload.vue'
import ProjectRowMenu from '../components/ProjectRowMenu.vue'
import TreeDownload from '../components/TreeDownload.vue'

const route = useRoute()
const place = computed(() => projectPlace(route.query))
function placeKey(value: ProjectPlace) { return `${value.archived}:${value.folder ?? ''}` }
const currentPlace = computed(() => placeKey(place.value))
const knownPaths = new Map<string, FolderRow[]>()
const page = ref<FolderContents | null>(null)
const loading = ref(false)
const readError = ref('')
const actionError = ref('')
const search = ref('')
const cursor = ref<string | null>(null)
const previous = ref<(string | null)[]>([])
const nextCursor = computed(() => page.value?.next_cursor)
const rootLabel = computed(() => place.value.archived ? 'Архив' : 'Все проекты')
const rootRoute = computed(() => projectRoute({ archived: place.value.archived }))
const breadcrumbs = computed(() => {
  const here = place.value
  const chain = page.value?.folder ? [...page.value.ancestors, page.value.folder] : knownPaths.get(currentPlace.value) ?? []
  return [
    { label: rootLabel.value, route: here.folder ? rootRoute.value : null },
    ...chain.map(folder => ({
      label: folder.name,
      route: folder.id === here.folder ? null : projectRoute({ ...here, folder: folder.id }),
    })),
  ]
})

const creating = ref(false)
const name = ref('')
const description = ref('')
const busy = ref(false)
const canCreateProject = computed(() => !place.value.archived &&
  (!place.value.folder || page.value?.folder?.source === 'filesystem'))
const rowTypes = { project: 'Проект', job: 'Расчёт', file: 'Файл' }
const rowIcons = { project: '📁', job: '⚗', file: '📄' }
const terminalStates = ['succeeded', 'failed', 'interrupted', 'cancelled']
let searchTimer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined

async function refresh() {
  clearTimeout(searchTimer)
  controller?.abort()
  const request = new AbortController()
  controller = request
  const here = place.value
  loading.value = true
  readError.value = ''
  try {
    const query = new URLSearchParams({ limit: '25' })
    if (here.folder) query.set('parent_id', here.folder)
    if (here.archived) query.set('archived', 'true')
    if (search.value) query.set('search', search.value)
    if (cursor.value) query.set('cursor', cursor.value)
    const result = await projectContents(query, request.signal)
    if (request.signal.aborted) return
    page.value = result
    const chain = result.folder ? [...result.ancestors, result.folder] : []
    if (here.folder) knownPaths.set(placeKey(here), chain)
    chain.forEach((folder, index) => knownPaths.set(placeKey({ ...here, folder: folder.id }), chain.slice(0, index + 1)))
    for (const item of result.items) {
      if (item.kind === 'project') knownPaths.set(placeKey({ ...here, folder: item.id }), [...chain, item])
    }
  } catch (cause) {
    if (!request.signal.aborted) readError.value = errorMessage(cause)
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}

function resetPagination() {
  cursor.value = null
  previous.value = []
}

function updateSearch(value: string | undefined) {
  search.value = value ?? ''
  clearTimeout(searchTimer)
  controller?.abort()
  resetPagination()
  loading.value = true
  readError.value = ''
  searchTimer = setTimeout(refresh, 250)
}

function nextPage() {
  if (loading.value || !nextCursor.value) return
  previous.value.push(cursor.value)
  cursor.value = nextCursor.value
  void refresh()
}

function previousPage() {
  if (loading.value || !previous.value.length) return
  cursor.value = previous.value.pop() ?? null
  void refresh()
}

function rowKey(item: ContentsRow) { return item.kind === 'file' ? item.relative_path : item.id }

function rowActions(item: FolderRow | JobRow): MenuItem[] {
  if (item.kind === 'project' ? item.virtual || item.source === 'legacy'
    : !terminalStates.includes(item.state) && !(item.source === 'filesystem' && item.state === 'draft')) return []

  const actions: MenuItem[] = [{
    label: place.value.archived ? 'Вернуть из архива' : 'Архивировать',
    command: () => {
      const destination = !place.value.archived
      void writeRow(item, () => item.kind === 'project' ? archiveProject(item, destination) : archiveJob(item, destination))
    },
  }]
  if (item.kind === 'project') actions.push({ label: 'Удалить', command: () => removeProject(item) })
  return actions
}

async function writeRow(item: FolderRow | JobRow, write: () => Promise<unknown>) {
  const placeAtStart = currentPlace.value
  busy.value = true
  actionError.value = ''
  try {
    await write()
    if (currentPlace.value === placeAtStart) {
      resetPagination()
      await refresh()
    }
  } catch (cause) {
    if (currentPlace.value === placeAtStart) {
      const path = item.relative_path ?? breadcrumbs.value.map(crumb => crumb.label).concat(item.name).join('/')
      const message = errorMessage(cause)
      actionError.value = cause instanceof ApiError && cause.body.details?.relative_path ? message : `${path} · ${message}`
    }
  } finally {
    busy.value = false
  }
}

function removeProject(project: FolderRow) {
  if (confirm(`Удалить ${project.relative_path} со всеми расчётами, файлами и подпроектами?`)) {
    void writeRow(project, () => deleteProject(project))
  }
}

async function save() {
  const placeAtStart = currentPlace.value
  const folder = place.value.folder
  busy.value = true
  actionError.value = ''
  try {
    const created = await createProject(name.value, description.value, folder)
    if (currentPlace.value !== placeAtStart) return
    creating.value = false
    name.value = ''
    description.value = ''
    search.value = created.name
    resetPagination()
    await refresh()
  } catch (cause) {
    if (currentPlace.value === placeAtStart) actionError.value = errorMessage(cause)
  } finally {
    busy.value = false
  }
}

watch(currentPlace, () => {
  creating.value = false
  page.value = null
  search.value = ''
  actionError.value = ''
  resetPagination()
  void refresh()
}, { immediate: true })
onBeforeUnmount(() => {
  clearTimeout(searchTimer)
  controller?.abort()
})
</script>

<template>
  <header class="page-header page-heading">
    <h1>Проекты</h1>
    <Button v-if="canCreateProject" :label="place.folder ? 'Создать подпроект' : 'Создать проект'"
      @click="creating = true; actionError = ''" />
  </header>

  <nav aria-label="Область проектов" class="button-group">
    <RouterLink :to="projectRoute({ archived: false })" class="table-link" :aria-current="!place.archived ? 'true' : undefined">Рабочие</RouterLink>
    <RouterLink :to="projectRoute({ archived: true })" class="table-link" :aria-current="place.archived ? 'true' : undefined">Архив</RouterLink>
  </nav>
  <Breadcrumb :model="breadcrumbs" aria-label="Путь проекта" class="project-breadcrumb">
    <template #item="{ item }">
      <RouterLink v-if="item.route" :to="item.route" class="table-link">{{ item.label }}</RouterLink>
      <span v-else aria-current="location">{{ item.label }}</span>
    </template>
  </Breadcrumb>

  <div class="project-search">
    <InputText :model-value="search" @update:model-value="updateSearch" aria-label="Поиск по имени" placeholder="Поиск по имени" />
  </div>
  <div v-if="actionError && !creating" role="alert" class="error-message">{{ actionError }}</div>
  <p v-if="loading" role="status" class="empty-state">Загружается содержимое папки…</p>
  <div v-else-if="readError" role="alert" class="error-message project-read-error">
    <p>{{ readError }}</p>
    <Button label="Повторить" severity="secondary" @click="refresh" />
  </div>
  <p v-else-if="!page?.items.length" class="empty-state">{{ page?.has_children ? 'Совпадений нет.' : 'Папка пуста.' }}</p>
  <DataView v-else :value="page.items" layout="list">
    <template #list="{ items }">
      <ul class="project-list">
        <li v-for="item in items as ContentsRow[]" :key="rowKey(item)" class="project-row">
          <span class="project-icon" aria-hidden="true">{{ rowIcons[item.kind] }}</span>
          <div class="project-item">
            <RouterLink v-if="item.kind === 'project'" :to="projectRoute({ ...place, folder: item.id })"
              class="table-link">{{ item.name }}</RouterLink>
            <RouterLink v-else-if="item.kind === 'job'" :to="projectJobRoute(item.id, place)" class="table-link">{{ item.name }}</RouterLink>
            <AttachmentDownload v-else :url="projectFileUrl(item.name, place.folder, place.archived)"
              fallback="Не удалось скачать файл." @error="actionError = $event">{{ item.name }}</AttachmentDownload>
            <div class="muted">{{ rowTypes[item.kind] }}<template v-if="item.kind === 'job'"> · {{ statusLabel(item.state) }}</template></div>
          </div>
          <div v-if="item.kind !== 'file'" class="project-actions">
            <TreeDownload v-if="item.source === 'filesystem'" :kind="item.kind === 'project' ? 'projects' : 'jobs'"
              :id="item.id" @error="actionError = $event">Скачать</TreeDownload>
            <ProjectRowMenu :name="item.name" :disabled="busy" :items="rowActions(item)" />
          </div>
        </li>
      </ul>
    </template>
  </DataView>
  <nav v-if="nextCursor || previous.length" aria-label="Страницы папки" class="page-heading project-pages">
    <Button label="Назад" severity="secondary" :disabled="loading || !previous.length" @click="previousPage" />
    <span class="muted">Страница {{ previous.length + 1 }}</span>
    <Button label="Далее" severity="secondary" :disabled="loading || !nextCursor" @click="nextPage" />
  </nav>

  <Dialog v-model:visible="creating" :header="place.folder ? 'Новый подпроект' : 'Новый проект'" modal :style="{ width: 'min(92vw, 440px)' }">
    <form class="field-form" @submit.prevent="save">
      <label for="project-name">Название проекта</label>
      <InputText id="project-name" v-model="name" required />
      <label for="project-description">Описание</label>
      <Textarea id="project-description" v-model="description" rows="3" />
      <p v-if="actionError" role="alert" class="error-message">{{ actionError }}</p>
      <Button type="submit" label="Сохранить" :loading="busy" />
    </form>
  </Dialog>
</template>

<style scoped>
.project-breadcrumb { margin-bottom: 16px; padding-inline: 0; overflow: visible; }
.project-breadcrumb :deep(ol) { flex-wrap: wrap; white-space: normal; overflow-wrap: anywhere; }
.project-breadcrumb :deep(li) { min-width: 0; }
.project-search { margin-bottom: 16px; }
.project-search input { max-width: 100%; }
.project-list { margin: 0; padding: 0; list-style: none; border: 1px solid #dbe2e5; border-radius: 10px; background: white; }
.project-row { display: flex; align-items: center; gap: 12px; padding: 12px 16px; }
.project-row + .project-row { border-top: 1px solid #e8edef; }
.project-icon { flex: none; font-size: 1.2rem; width: 24px; text-align: center; }
.project-item { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.project-item :deep(a) { display: block; padding-block: 4px; }
.project-actions { display: flex; align-items: center; gap: 8px; }
.project-pages { margin-top: 16px; }
.project-read-error p { margin-top: 0; overflow-wrap: anywhere; }
</style>
