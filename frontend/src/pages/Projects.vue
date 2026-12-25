<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Archive, ChevronRight, FileText, FlaskConical, FolderClosed, FolderOpen } from '@lucide/vue'
import Button from 'primevue/button'
import DataView from 'primevue/dataview'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Textarea from 'primevue/textarea'
import type { MenuItem } from 'primevue/menuitem'
import {
  archiveJob, archiveProject, createJob, createProject, deleteJob, deleteProject, patchDraft, projectContents,
  projectFileUrl, statusLabel, type ContentsRow, type FolderContents, type FolderRow, type Job, type JobRow,
} from '../api/jobs'
import { ApiError, errorMessage } from '../api/client'
import { projectJobRoute, projectPlace, projectRoute, type ProjectPlace } from '../router'
import AttachmentDownload from '../components/AttachmentDownload.vue'
import ProjectRowMenu from '../components/ProjectRowMenu.vue'
import TreeDownload from '../components/TreeDownload.vue'

const route = useRoute()
const router = useRouter()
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
const createdRow = ref<FolderRow | JobRow | null>(null)
const visibleRows = computed(() => {
  const items = page.value?.items ?? []
  const created = createdRow.value
  if (!created) return loading.value || readError.value ? [] : items
  const matchesCreated = (item: ContentsRow) => item.kind !== 'file' && item.id === created.id
  if (loading.value || readError.value) return [created]
  return [items.find(matchesCreated) ?? created, ...items.filter(item => !matchesCreated(item))]
})
const rootLabel = computed(() => place.value.archived ? 'Архив' : 'Проекты')
const rootRoute = computed(() => projectRoute({ archived: place.value.archived }))
const folderPath = computed(() => {
  const contents = page.value
  return contents?.folder ? [...contents.ancestors, contents.folder] : knownPaths.get(currentPlace.value) ?? []
})
const breadcrumbs = computed(() => {
  const here = place.value
  return [
    { key: 'root', label: rootLabel.value, route: rootRoute.value },
    ...folderPath.value.map(folder => ({
      key: folder.id,
      label: folder.name,
      route: folder.id === here.folder ? null : projectRoute({ ...here, folder: folder.id }),
    })),
  ]
})

type CreateForm = { kind: 'project' | 'job'; folder?: FolderRow }
type EditForm = { kind: 'rename'; item: JobRow } | { kind: 'delete'; item: FolderRow | JobRow }
const createForm = ref<CreateForm | null>(null)
const editForm = ref<EditForm | null>(null)
const name = ref('')
const description = ref('')
const formError = ref('')
const busy = ref(false)
const actionFolder = computed(() => page.value?.folder ?? (loading.value ? folderPath.value.at(-1) : undefined))
const creationDisabled = computed(() => busy.value || Boolean(place.value.folder && !page.value?.folder))
const canCreateProject = computed(() => !place.value.archived &&
  (!place.value.folder || actionFolder.value?.source === 'filesystem'))
const canCreateJob = computed(() => !place.value.archived && actionFolder.value && !actionFolder.value.virtual)
const areaLabel = computed(() => place.value.archived ? 'Архив' : 'Рабочие')
const rowTypes = { project: 'Проект', job: 'Расчёт', file: 'Файл' }
const rowIcons = { project: FolderClosed, job: FlaskConical, file: FileText }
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
  createdRow.value = null
  clearTimeout(searchTimer)
  controller?.abort()
  resetPagination()
  loading.value = true
  readError.value = ''
  searchTimer = setTimeout(refresh, 250)
}

function nextPage() {
  if (loading.value || !nextCursor.value) return
  createdRow.value = null
  previous.value.push(cursor.value)
  cursor.value = nextCursor.value
  void refresh()
}

function previousPage() {
  if (loading.value || !previous.value.length) return
  createdRow.value = null
  cursor.value = previous.value.pop() ?? null
  void refresh()
}

function rowKey(item: ContentsRow) { return item.kind === 'file' ? `file:${item.relative_path}` : item.id }

function rowActions(item: FolderRow | JobRow): MenuItem[] {
  if (item.kind === 'project' ? item.virtual || item.source === 'legacy'
    : !terminalStates.includes(item.state) && !(item.source === 'filesystem' && item.state === 'draft')) return []

  const actions: MenuItem[] = [{
    label: place.value.archived ? 'Вернуть из архива' : 'Архивировать',
    command: () => {
      const destination = !place.value.archived
      void writeRow<unknown>(item, () => item.kind === 'project' ? archiveProject(item, destination) : archiveJob(item, destination),
        () => forgetCreated(item))
    },
  }]
  if (item.kind === 'job' && item.source === 'filesystem' && item.state === 'draft' && !place.value.archived) {
    actions.push({ label: 'Переименовать', command: () => openEdit({ kind: 'rename', item }) })
  }
  actions.push({ label: 'Удалить', command: () => openEdit({ kind: 'delete', item }) })
  return actions
}

function itemPath(item: FolderRow | JobRow) {
  if (item.relative_path) return item.relative_path
  const folder = page.value?.folder
  return folder ? `${folder.relative_path ?? folder.name}/${item.name}` : item.name
}

function forgetCreated(item: FolderRow | JobRow) {
  if (createdRow.value?.id === item.id) createdRow.value = null
}

function jobRow(job: Job, folder: FolderRow): JobRow {
  return { kind: 'job', id: job.id, name: job.title, relative_path: job.relative_path ?? undefined,
    revision: job.revision, state: job.state, source: folder.source }
}

async function writeRow<T>(item: FolderRow | JobRow, write: () => Promise<T>, applied: (result: T) => void) {
  if (busy.value) return
  const placeAtStart = currentPlace.value
  const path = itemPath(item)
  const errorTarget = editForm.value ? formError : actionError
  busy.value = true
  errorTarget.value = ''
  try {
    const result = await write()
    if (currentPlace.value === placeAtStart) {
      applied(result)
      resetPagination()
      await refresh()
    }
  } catch (cause) {
    if (currentPlace.value === placeAtStart) {
      const message = errorMessage(cause)
      errorTarget.value = cause instanceof ApiError && cause.body.details?.relative_path ? message : `${path} · ${message}`
    }
  } finally {
    busy.value = false
  }
}

function openCreate(kind: 'project' | 'job') {
  if (creationDisabled.value) return
  formError.value = ''
  name.value = ''
  description.value = ''
  createForm.value = { kind, folder: page.value?.folder ?? undefined }
}

function openEdit(form: EditForm) {
  formError.value = ''
  name.value = form.item.name
  editForm.value = form
}

function saveEdit() {
  const form = editForm.value
  if (!form) return
  const { item } = form
  if (form.kind === 'delete') {
    void writeRow(item, () => item.kind === 'project' ? deleteProject(item) : deleteJob(item), () => {
      forgetCreated(item)
      editForm.value = null
    })
  } else {
    const title = name.value.trim()
    if (!title || title === item.name) return
    void writeRow(item, () => patchDraft(item.id, item.revision, { title }), job => {
      if (createdRow.value?.id === job.id && page.value?.folder) createdRow.value = jobRow(job, page.value.folder)
      editForm.value = null
    })
  }
}

async function saveCreation() {
  const form = createForm.value
  if (!form || busy.value) return
  const placeAtStart = currentPlace.value
  const title = name.value.trim()
  if (!title) return
  busy.value = true
  formError.value = ''
  try {
    const { folder } = form
    if (form.kind === 'job' && folder) {
      const created = await createJob(folder.id, title)
      if (currentPlace.value !== placeAtStart) return
      createdRow.value = jobRow(created, folder)
    } else if (form.kind === 'project') {
      const created = await createProject(title, description.value, folder?.id)
      if (currentPlace.value !== placeAtStart) return
      const row: FolderRow = { kind: 'project', id: created.id, name: created.name, source: 'filesystem',
        virtual: false, relative_path: created.relative_path ?? undefined, revision: created.revision ?? 0 }
      knownPaths.set(placeKey({ ...place.value, folder: row.id }), [...folderPath.value, row])
      createdRow.value = row
    }
    search.value = ''
    createForm.value = null
    resetPagination()
    await refresh()
  } catch (cause) {
    if (currentPlace.value === placeAtStart) formError.value = errorMessage(cause)
  } finally {
    busy.value = false
  }
}

watch(currentPlace, () => {
  createForm.value = null
  editForm.value = null
  createdRow.value = null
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
  <header class="page-header project-heading">
    <nav v-if="breadcrumbs.length > 1" aria-label="Путь проекта" class="project-breadcrumb">
      <ol>
        <li v-for="(item, index) in breadcrumbs" :key="item.key">
          <ChevronRight v-if="index > 0" :size="16" />
          <RouterLink v-if="item.route" :to="item.route" aria-current-value="false">{{ item.label }}</RouterLink>
          <h1 v-else aria-current="location">{{ item.label }}</h1>
        </li>
      </ol>
    </nav>
    <h1 v-else>
      <RouterLink v-if="place.folder" :to="rootRoute" class="table-link" aria-current-value="false">{{ rootLabel }}</RouterLink>
      <template v-else>{{ rootLabel }}</template>
    </h1>
    <div v-if="!place.archived" class="project-actions">
      <Button v-if="canCreateProject" :label="place.folder ? 'Создать подпроект' : 'Создать проект'"
        :variant="place.folder ? 'outlined' : undefined" :disabled="creationDisabled" @click="openCreate('project')" />
      <Button v-if="canCreateJob" label="Создать расчёт" :disabled="creationDisabled" @click="openCreate('job')" />
    </div>
  </header>

  <nav aria-label="Область проектов" class="project-areas">
    <button type="button" class="nav-item" :aria-pressed="!place.archived" @click="router.push(projectRoute({ archived: false }))">
      <FolderOpen :size="18" /> Рабочие
    </button>
    <button type="button" class="nav-item" :aria-pressed="place.archived" @click="router.push(projectRoute({ archived: true }))">
      <Archive :size="18" /> Архив
    </button>
  </nav>
  <div class="project-search">
    <InputText :model-value="search" @update:model-value="updateSearch" aria-label="Поиск по имени" placeholder="Поиск по имени" />
  </div>
  <div v-if="actionError" role="alert" class="error-message">{{ actionError }}</div>
  <p v-if="loading" role="status" class="empty-state">Загружается содержимое папки…</p>
  <div v-else-if="readError" role="alert" class="error-message project-read-error">
    <p>{{ readError }}</p>
    <Button label="Повторить" severity="secondary" @click="refresh" />
  </div>
  <p v-else-if="!visibleRows.length" class="empty-state">{{ page?.has_children ? 'Совпадений нет.' : 'Папка пуста.' }}</p>
  <DataView v-if="visibleRows.length" :value="visibleRows" layout="list">
    <template #list="{ items }">
      <ul class="project-list">
        <li v-for="item in items as ContentsRow[]" :key="rowKey(item)" class="project-row">
          <span class="project-icon" :data-kind="item.kind" aria-hidden="true">
            <component :is="rowIcons[item.kind]" :size="18" />
          </span>
          <div class="project-item">
            <RouterLink v-if="item.kind === 'project'" :to="projectRoute({ ...place, folder: item.id })"
              class="table-link" aria-current-value="false">{{ item.name }}</RouterLink>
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

  <Dialog :visible="createForm !== null" @update:visible="visible => { if (!visible) createForm = null }"
    :header="createForm?.kind === 'job' ? 'Новый расчёт' : createForm?.folder ? 'Новый подпроект' : 'Новый проект'"
    modal :closable="!busy" :close-on-escape="!busy" :style="{ width: 'min(92vw, 440px)' }">
    <form v-if="createForm" class="field-form" @submit.prevent="saveCreation">
      <p v-if="createForm.folder" class="project-form-path">{{ createForm.folder.relative_path ?? createForm.folder.name }}</p>
      <template v-if="createForm.kind === 'job'">
        <label for="job-title">Название расчёта</label>
        <InputText id="job-title" v-model="name" required maxlength="256" autofocus />
      </template>
      <template v-else>
        <label for="project-name">Название проекта</label>
        <InputText id="project-name" v-model="name" required maxlength="256" autofocus />
        <label for="project-description">Описание</label>
        <Textarea id="project-description" v-model="description" rows="3" />
      </template>
      <p v-if="formError" role="alert" class="error-message">{{ formError }}</p>
      <Button type="submit" label="Сохранить" :loading="busy" :disabled="!name.trim()" />
    </form>
  </Dialog>
  <Dialog :visible="editForm !== null" @update:visible="visible => { if (!visible) editForm = null }"
    :header="editForm?.kind === 'rename' ? 'Переименовать черновик' : editForm?.item.kind === 'project'
      ? 'Удалить проект окончательно?' : 'Удалить расчёт окончательно?'"
    modal :closable="!busy" :close-on-escape="!busy" :style="{ width: 'min(92vw, 480px)' }">
    <form v-if="editForm" class="field-form" @submit.prevent="saveEdit">
      <p class="project-form-path">{{ areaLabel }} / {{ itemPath(editForm.item) }}</p>
      <template v-if="editForm.kind === 'rename'">
        <label for="rename-job">Новое название расчёта</label>
        <InputText id="rename-job" v-model="name" required maxlength="256" autofocus />
      </template>
      <p v-else-if="editForm.item.kind === 'project'">Будут удалены проект, все вложенные проекты, расчёты и файлы.</p>
      <p v-else>Будут удалены расчёт, все попытки и файлы расчёта.</p>
      <p v-if="formError" role="alert" class="error-message">{{ formError }}</p>
      <div class="project-actions">
        <Button label="Отмена" severity="secondary" :disabled="busy" @click="editForm = null" />
        <Button v-if="editForm.kind === 'rename'" type="submit" label="Сохранить" :loading="busy"
          :disabled="!name.trim() || name.trim() === editForm.item.name" />
        <Button v-else type="submit" label="Удалить окончательно" severity="danger" :loading="busy" />
      </div>
    </form>
  </Dialog>
</template>

<style scoped>
.project-heading { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 12px; min-height: 2.5rem; }
.project-heading h1 { overflow-wrap: anywhere; }
.project-heading .project-actions {
  --p-button-primary-background: #176e68;
  --p-button-primary-border-color: var(--p-button-primary-background);
  --p-button-primary-hover-background: #145e58;
  --p-button-primary-hover-border-color: var(--p-button-primary-hover-background);
  --p-button-primary-active-background: #104d48;
  --p-button-primary-active-border-color: var(--p-button-primary-active-background);
  --p-button-primary-focus-ring-color: var(--p-button-primary-background);
  --p-button-outlined-primary-color: var(--p-button-primary-hover-background);
  --p-button-outlined-primary-border-color: var(--p-button-primary-background);
  --p-button-outlined-primary-hover-background: #e1f2ef;
  --p-button-outlined-primary-active-background: #cde9e5;
  justify-content: flex-end;
  flex-wrap: wrap;
  min-height: 2.5rem;
}
@media (max-width: 800px) {
  .project-heading { grid-template-columns: minmax(0, 1fr); }
  .project-heading .project-actions { justify-content: flex-start; }
}
.project-breadcrumb ol { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 8px; margin: 0; padding: 0; list-style: none; }
.project-breadcrumb li { display: flex; align-items: baseline; gap: 8px; min-width: 0; max-width: 100%; }
.project-breadcrumb svg { flex: none; color: #647981; }
.project-breadcrumb a { color: #40565d; font-size: 1.05rem; font-weight: 600; overflow-wrap: anywhere; }
.project-breadcrumb a:hover { color: #176e68; text-decoration: underline; }
.project-areas {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  width: fit-content;
  margin-bottom: 16px;
  padding: 4px;
  border: 1px solid #dbe2e5;
  border-radius: 10px;
  background: #fff;
}
.project-search { margin-bottom: 16px; }
.project-search input { max-width: 100%; }
.project-list { margin: 0; padding: 0; list-style: none; border: 1px solid #dbe2e5; border-radius: 10px; background: white; }
.project-row { display: flex; align-items: center; gap: 12px; padding: 12px 16px; }
.project-row + .project-row { border-top: 1px solid #e8edef; }
.project-icon { display: grid; place-items: center; flex: none; width: 28px; height: 28px; border-radius: 7px; color: #536874; background: #eef2f4; }
.project-icon[data-kind="project"] { color: #8c5a14; background: #fff1da; }
.project-icon[data-kind="job"] { color: #176e68; background: #e1f2ef; }
.project-item { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.project-item :deep(a) { display: block; padding-block: 4px; }
.project-actions { display: flex; align-items: center; gap: 8px; }
.project-pages { margin-top: 16px; }
.project-read-error p { margin-top: 0; overflow-wrap: anywhere; }
.project-form-path { margin: 0; color: #40565d; overflow-wrap: anywhere; }
</style>
