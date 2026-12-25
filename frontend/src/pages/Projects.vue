<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Archive, FileText, FlaskConical, FolderClosed, FolderOpen } from '@lucide/vue'
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import Select from 'primevue/select'
import Textarea from 'primevue/textarea'
import type { MenuItem } from 'primevue/menuitem'
import {
  archiveJob, archiveProject, createJob, createProject, deleteJob, deleteProject, patchDraft, projectContents,
  projectFileUrl, renameProject, statusLabel, type ContentsRow, type FolderContents, type FolderRow, type Job, type JobRow, type ProjectPathItem,
} from '../api/jobs'
import { ApiError, errorMessage } from '../api/client'
import { formatDateTime } from '../dateTime'
import { projectJobRoute, projectPlace, projectRoute, type ProjectPlace } from '../router'
import AttachmentDownload from '../components/AttachmentDownload.vue'
import BreadcrumbHeading from '../components/BreadcrumbHeading.vue'
import ProjectRowMenu from '../components/ProjectRowMenu.vue'
import TreeDownload from '../components/TreeDownload.vue'

const route = useRoute()
const router = useRouter()
const place = computed(() => projectPlace(route.query))
function placeKey(value: ProjectPlace) { return `${value.archived}:${value.folder ?? ''}` }
const currentPlace = computed(() => placeKey(place.value))
const knownPaths = new Map<string, ProjectPathItem[]>()
const page = ref<FolderContents | null>(null)
const loading = ref(false)
const readError = ref('')
const actionError = ref('')
const search = ref('')
const searchLabel = computed(() => place.value.folder ? 'Поиск в этом проекте' : 'Поиск по имени')
type JobSort = 'updated_desc' | 'updated_asc'
const jobSortOptions: { value: JobSort; label: string }[] = [
  { value: 'updated_desc', label: 'Сначала новые' },
  { value: 'updated_asc', label: 'Сначала старые' },
]
const jobSort = ref<JobSort>('updated_desc')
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
  if (created.kind === 'job' && items.some(item => item.kind === 'job')) return items
  return [items.find(matchesCreated) ?? created, ...items.filter(item => !matchesCreated(item))]
})
const folderPath = computed(() => {
  const contents = page.value
  return contents?.folder ? [...contents.ancestors, contents.folder] : knownPaths.get(currentPlace.value) ?? []
})
const breadcrumbs = computed(() => {
  const here = place.value
  if (here.folder && loading.value && !folderPath.value.length) return []
  return [
    { key: 'root', label: here.archived ? 'Архив' : 'Проекты', route: here.folder ? projectRoute({ archived: here.archived }) : null },
    ...folderPath.value.map(folder => ({
      key: folder.id,
      label: folder.name,
      route: folder.id === here.folder ? null : projectRoute({ ...here, folder: folder.id }),
    })),
  ]
})

type CreateForm = { kind: 'project' | 'job'; folder?: FolderRow }
type EditForm = { kind: 'rename' | 'delete' | 'archive'; item: FolderRow | JobRow }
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
const editHeading = computed(() => {
  const form = editForm.value
  if (!form) return ''
  const project = form.item.kind === 'project'
  switch (form.kind) {
    case 'rename': return project ? 'Переименовать папку' : 'Переименовать черновик'
    case 'delete': return project ? 'Удалить проект окончательно?' : 'Удалить расчёт окончательно?'
    case 'archive': return project ? 'Архивировать проект?' : 'Архивировать расчёт?'
  }
})
const editPath = computed(() => {
  const form = editForm.value
  if (!form) return ''
  const { kind, item } = form
  return kind === 'archive' || (kind === 'rename' && item.kind === 'project')
    ? displayItemPath(item) : `${areaLabel.value} / ${itemPath(item)}`
})
const rowTypes = { project: 'Проект', job: 'Расчёт', file: 'Файл' }
const rowIcons = { project: FolderClosed, job: FlaskConical, file: FileText }
const pluralRules = new Intl.PluralRules('ru-RU')
const terminalStates = ['succeeded', 'failed', 'interrupted', 'cancelled']
let searchTimer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined

function rememberPath(chain: ProjectPathItem[], here: ProjectPlace) {
  chain.forEach((folder, index) => knownPaths.set(placeKey({ ...here, folder: folder.id }), chain.slice(0, index + 1)))
}

async function refresh() {
  clearTimeout(searchTimer)
  controller?.abort()
  const request = new AbortController()
  controller = request
  const here = place.value
  loading.value = true
  readError.value = ''
  try {
    const query = new URLSearchParams({ limit: '25', sort: jobSort.value })
    if (here.folder) query.set('parent_id', here.folder)
    if (here.archived) query.set('archived', 'true')
    if (search.value) query.set('search', search.value)
    if (cursor.value) query.set('cursor', cursor.value)
    const result = await projectContents(query, request.signal)
    if (request.signal.aborted) return
    page.value = result
    const chain = result.folder ? [...result.ancestors, result.folder] : []
    rememberPath(chain, here)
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

function updateJobSort(value: JobSort) {
  jobSort.value = value
  createdRow.value = null
  resetPagination()
  void refresh()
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

function formatCount(count: number, one: string, few: string, many: string) {
  const form = pluralRules.select(count)
  return `${count} ${form === 'one' ? one : form === 'few' ? few : many}`
}

function rowActions(item: FolderRow | JobRow): MenuItem[] {
  if (item.kind === 'project' ? item.virtual || item.source === 'legacy'
    : !terminalStates.includes(item.state) && !(item.source === 'filesystem' && item.state === 'draft')) return []

  const actions: MenuItem[] = [{
    label: place.value.archived ? 'Вернуть из архива' : 'Архивировать',
    command: () => {
      if (place.value.archived) setArchived(item, false)
      else openEdit({ kind: 'archive', item })
    },
  }]
  if (!place.value.archived && (item.kind === 'project' || item.state === 'draft')) {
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

function displayItemPath(item: FolderRow | JobRow) {
  return itemPath(item).replaceAll('/', ' / ')
}

function forgetCreated(item: FolderRow | JobRow) {
  if (createdRow.value?.id === item.id) createdRow.value = null
}

function jobRow(job: Job, folder: FolderRow): JobRow {
  return { kind: 'job', id: job.id, name: job.title, relative_path: job.relative_path ?? undefined,
    revision: job.revision, state: job.state, updated_at: job.updated_at, source: folder.source }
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

function setArchived(item: FolderRow | JobRow, archived: boolean) {
  void writeRow<unknown>(item, () => item.kind === 'project' ? archiveProject(item, archived) : archiveJob(item, archived), () => {
    forgetCreated(item)
    if (archived) editForm.value = null
  })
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
  if (form.kind === 'archive') {
    setArchived(item, true)
    return
  }
  if (form.kind === 'delete') {
    void writeRow(item, () => item.kind === 'project' ? deleteProject(item) : deleteJob(item), () => {
      forgetCreated(item)
      editForm.value = null
    })
  } else {
    const title = name.value.trim()
    if (!title || title === item.name) return
    if (item.kind === 'project') {
      void writeRow(item, () => renameProject(item, title), project => {
        for (const [key, chain] of knownPaths) {
          if (chain.some(folder => folder.id === item.id)) {
            knownPaths.set(key, chain.map(folder => folder.id === item.id ? { ...folder, name: project.name } : folder))
          }
        }
        forgetCreated(item)
        editForm.value = null
      })
    } else {
      void writeRow(item, () => patchDraft(item.id, item.revision, { title }), job => {
        if (createdRow.value?.id === job.id && page.value?.folder) createdRow.value = jobRow(job, page.value.folder)
        editForm.value = null
      })
    }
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
      createdRow.value = jobSort.value === 'updated_desc' ? jobRow(created, folder) : null
    } else if (form.kind === 'project') {
      const created = await createProject(title, description.value, folder?.id)
      if (currentPlace.value !== placeAtStart) return
      const row: FolderRow = { kind: 'project', id: created.id, name: created.name, source: 'filesystem',
        virtual: false, relative_path: created.relative_path ?? undefined, revision: created.revision ?? 0,
        job_count: created.job_count, subproject_count: 0 }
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
  if (route.meta.projectPath) rememberPath(route.meta.projectPath, place.value)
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
  <BreadcrumbHeading label="Путь проекта" :items="breadcrumbs">
    <template v-if="!place.archived" #actions>
      <Button v-if="canCreateProject" :label="place.folder ? 'Создать подпроект' : 'Создать проект'"
        :variant="place.folder ? 'outlined' : undefined" :disabled="creationDisabled" @click="openCreate('project')" />
      <Button v-if="canCreateJob" label="Создать расчёт" :disabled="creationDisabled" @click="openCreate('job')" />
    </template>
  </BreadcrumbHeading>

  <nav aria-label="Область проектов" class="project-areas">
    <button type="button" class="nav-item" :aria-pressed="!place.archived" @click="router.push(projectRoute({ archived: false }))">
      <FolderOpen :size="18" /> Рабочие
    </button>
    <button type="button" class="nav-item" :aria-pressed="place.archived" @click="router.push(projectRoute({ archived: true }))">
      <Archive :size="18" /> Архив
    </button>
  </nav>
  <div class="project-filters">
    <InputText :model-value="search" @update:model-value="updateSearch" :aria-label="searchLabel" :placeholder="searchLabel" />
    <Select :model-value="jobSort" :options="jobSortOptions" option-label="label" option-value="value"
      aria-label="Сортировка расчётов по обновлению" @update:model-value="updateJobSort" />
  </div>
  <div v-if="actionError" role="alert" class="error-message">{{ actionError }}</div>
  <p v-if="loading" role="status" class="project-state">Загружается содержимое папки…</p>
  <div v-else-if="readError" role="alert" class="error-message project-read-error">
    <p>{{ readError }}</p>
    <Button label="Повторить" severity="secondary" @click="refresh" />
  </div>
  <p v-else-if="!visibleRows.length" class="project-state">{{ page?.has_children ? 'Совпадений нет.' : 'Папка пуста.' }}</p>
  <ul v-if="visibleRows.length" class="project-list">
    <li v-for="item in visibleRows" :key="rowKey(item)" class="project-row">
      <span class="project-icon" :data-kind="item.kind" aria-hidden="true">
        <component :is="rowIcons[item.kind]" :size="18" />
      </span>
      <div class="project-item">
        <RouterLink v-if="item.kind === 'project'" :to="projectRoute({ ...place, folder: item.id })"
          class="table-link" aria-current-value="false">{{ item.name }}</RouterLink>
        <RouterLink v-else-if="item.kind === 'job'" :to="projectJobRoute(item.id, place)" class="table-link">{{ item.name }}</RouterLink>
        <AttachmentDownload v-else :url="projectFileUrl(item.name, place.folder, place.archived)"
          fallback="Не удалось скачать файл." @error="actionError = $event">{{ item.name }}</AttachmentDownload>
        <div class="muted">
          {{ rowTypes[item.kind] }}<template v-if="item.kind === 'job'"> · {{ statusLabel(item.state) }} · Обновлено
            <time :datetime="item.updated_at">{{ formatDateTime(item.updated_at) }}</time>
          </template>
          <template v-else-if="item.kind === 'project'"> · {{ formatCount(item.job_count, 'расчёт', 'расчёта', 'расчётов') }} · {{ formatCount(item.subproject_count, 'подпроект', 'подпроекта', 'подпроектов') }}</template>
        </div>
      </div>
      <div v-if="item.kind !== 'file'" class="project-actions">
        <TreeDownload v-if="item.source === 'filesystem'" :kind="item.kind === 'project' ? 'projects' : 'jobs'"
          :id="item.id" @error="actionError = $event">Скачать</TreeDownload>
        <ProjectRowMenu :name="item.name" :disabled="busy" :items="rowActions(item)" />
      </div>
    </li>
  </ul>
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
  <Dialog :visible="editForm !== null" @update:visible="visible => { if (!visible) editForm = null }" :header="editHeading"
    modal :closable="!busy" :close-on-escape="!busy" :style="{ width: 'min(92vw, 480px)' }">
    <form v-if="editForm" class="field-form" @submit.prevent="saveEdit">
      <p class="project-form-path">{{ editPath }}</p>
      <template v-if="editForm.kind === 'rename'">
        <label for="rename-name">{{ editForm.item.kind === 'project' ? 'Новое имя папки' : 'Новое название расчёта' }}</label>
        <InputText id="rename-name" v-model="name" required maxlength="256" autofocus />
      </template>
      <template v-else-if="editForm.kind === 'delete'">
        <p v-if="editForm.item.kind === 'project'">Будут удалены проект, все вложенные проекты, расчёты и файлы.</p>
        <p v-else>Будут удалены расчёт, все попытки и файлы расчёта.</p>
      </template>
      <p v-else-if="editForm.item.kind === 'project'">Проект и всё его содержимое будут перемещены в архив.</p>
      <p v-if="formError" role="alert" class="error-message">{{ formError }}</p>
      <div class="project-actions">
        <Button label="Отмена" severity="secondary" :disabled="busy" :autofocus="editForm.kind === 'archive'" @click="editForm = null" />
        <Button v-if="editForm.kind === 'rename'" type="submit" label="Сохранить" :loading="busy"
          :disabled="!name.trim() || name.trim() === editForm.item.name" />
        <Button v-else-if="editForm.kind === 'archive'" type="submit" label="Архивировать" :loading="busy" />
        <Button v-else type="submit" label="Удалить окончательно" severity="danger" :loading="busy" />
      </div>
    </form>
  </Dialog>
</template>

<style scoped>
.project-areas {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  width: fit-content;
  margin-bottom: 16px;
  padding: 4px;
  border: 1px solid var(--p-orca-border-base);
  border-radius: 10px;
  background: var(--p-orca-surface-base);
}
.project-filters { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
.project-filters > * { max-width: 100%; }
.project-list, .project-state {
  margin: 0;
  border: 1px solid var(--p-orca-border-base);
  border-radius: 10px;
  background: var(--p-orca-surface-base);
}
.project-list { padding: 0; list-style: none; }
.project-state { color: var(--p-orca-text-muted); }
.project-state, .project-row { padding: 12px 16px; }
.project-row { display: flex; align-items: center; gap: 12px; }
.project-row + .project-row { border-top: 1px solid var(--p-orca-border-subtle); }
.project-icon { display: grid; place-items: center; flex: none; width: 28px; height: 28px; border-radius: 7px; color: var(--p-orca-text-muted); background: var(--p-orca-surface-soft); }
.project-icon[data-kind="project"] { color: var(--p-orca-warning-base); background: var(--p-orca-warning-soft); }
.project-icon[data-kind="job"] { color: var(--p-orca-accent-base); background: var(--p-orca-accent-soft); }
.project-item { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.project-item :deep(a) { display: block; padding-block: 4px; }
.project-actions { display: flex; align-items: center; gap: 8px; }
.project-pages { margin-top: 16px; }
.project-read-error p { margin-top: 0; overflow-wrap: anywhere; }
.project-form-path { margin: 0; color: var(--p-orca-text-secondary); overflow-wrap: anywhere; }
</style>
