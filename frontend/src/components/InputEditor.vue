<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Button from 'primevue/button'
import Select from 'primevue/select'
import type { MenuItem } from 'primevue/menuitem'
import { FileText, FlaskConical, Plus } from '@lucide/vue'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { basicSetup } from 'codemirror'
import { api, errorMessage } from '../api/client'
import { body, bytesLabel, computers, deleteInputFile, getInput, inputFileUrl, inputPathUrl, moveInputFile, patchDraft, submitJob, type Computer, type FileEntry, type InputInfo, type Job, type Transfer } from '../api/jobs'
import { abandonTransfer, transferFile } from '../composables/useFileTransfer'
import ConfirmDialog from './ConfirmDialog.vue'
import DependencyEditor from './DependencyEditor.vue'
import ProjectRowMenu from './ProjectRowMenu.vue'
import RenameDialog from './RenameDialog.vue'

const props = defineProps<{ job: Job }>()
const emit = defineEmits<{ changed: [] }>()
const info = ref<InputInfo | null>(null)
const nodes = ref<Computer[]>([])
const selectedComputer = ref<string | null>(props.job.computer_id)
const selected = ref<FileEntry | null>(null)
const textOpen = ref(false)
const editorParent = ref<HTMLDivElement>()
const error = ref('')
const busy = ref(false)
const dirty = ref(false)
const dependencyDirty = ref(false)
const progress = ref('')
const resume = ref<Transfer | null>(null)
const resumeInput = ref<HTMLInputElement>()
const uploadInput = ref<HTMLInputElement>()
const renameTarget = ref<FileEntry | null>(null)
const renameName = ref('')
const deleteTarget = ref<FileEntry | null>(null)
const dialogError = ref('')
let editor: EditorView | null = null

const current = computed(() => info.value?.main_input_path)
const draft = computed(() => info.value !== null && !info.value.frozen)
const availableNodes = computed(() => nodes.value.filter(node => node.active))
const selectedNode = computed(() => availableNodes.value.find(node => node.id === selectedComputer.value))

async function refresh() {
  info.value = await getInput(props.job.id)
}
async function work(fn: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = ''
  try { await fn() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : errorMessage(cause) }
  finally {
    try { await refresh() } catch (cause) { error.value ||= errorMessage(cause) }
    busy.value = false; progress.value = ''
    emit('changed')
  }
}
function fileUrl(entry: FileEntry) {
  return props.job.relative_path ? inputPathUrl(props.job.id, entry.relative_path) : inputFileUrl(props.job.id, entry.id)
}
async function open(entry: FileEntry) {
  if (dirty.value && !window.confirm('Несохранённые изменения будут потеряны. Продолжить?')) return
  selected.value = entry; dirty.value = false; textOpen.value = false
  editor?.destroy(); editor = null
  const isInp = entry.relative_path.toLowerCase().endsWith('.inp')
  if (!isInp && entry.size_bytes > 4 * 1024 * 1024) return
  try {
    const response = await fetch(fileUrl(entry), { credentials: 'same-origin' })
    if (!response.ok) throw new Error('Не удалось открыть файл')
    if (entry.size_bytes > 4 * 1024 * 1024) throw new Error('Файл превышает допустимый размер текстового редактора')
    let text: string
    if (isInp) {
      text = await response.text()
    } else {
      try {
        text = new TextDecoder('utf-8', { fatal: true }).decode(await response.arrayBuffer())
      } catch { return }
      if (text.includes('\0')) return
    }
    textOpen.value = true
    await nextTick()
    if (!editorParent.value) return
    editor = new EditorView({ parent: editorParent.value, state: EditorState.create({
      doc: text, extensions: [basicSetup, EditorView.lineWrapping, EditorState.readOnly.of(!draft.value),
        EditorView.updateListener.of(update => { if (update.docChanged) dirty.value = true })],
    }) })
  } catch (cause) { error.value = errorMessage(cause) }
}
async function uploadFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (!files.length || !info.value) return
  await work(async () => {
    for (const file of files) {
      const path = file.name
      const result = await transferFile(props.job.id, file, path, info.value!.revision, undefined,
        offset => { progress.value = `${path} · ${bytesLabel(offset)} / ${bytesLabel(file.size)}` })
      info.value!.revision = result.revision
    }
  })
}
async function save() {
  if (!editor || !selected.value || !info.value) return
  await work(async () => {
    const path = selected.value!.relative_path
    const file = new File([editor!.state.doc.toString()], selected.value!.relative_path.split('/').at(-1)!)
    const result = await transferFile(props.job.id, file, path, info.value!.revision)
    info.value!.revision = result.revision
    selected.value = result.entry
    dirty.value = false
  })
}
async function mainInput(entry: FileEntry) {
  if (!info.value) return
  await work(async () => { await patchDraft(props.job.id, info.value!.revision, { main_input_path: entry.relative_path }) })
}
function isMain(entry: FileEntry) {
  return current.value === entry.relative_path
}
function download(entry: FileEntry) {
  const link = document.createElement('a')
  link.href = fileUrl(entry)
  link.setAttribute('download', '')
  document.body.appendChild(link)
  link.click()
  link.remove()
}
function rowActions(entry: FileEntry): MenuItem[] {
  const actions: MenuItem[] = [{ label: 'Скачать', command: () => download(entry) }]
  if (!draft.value) return actions
  if (entry.relative_path.toLowerCase().endsWith('.inp') && !isMain(entry)) {
    actions.push({ label: 'Основной .inp', command: () => void mainInput(entry) })
  }
  if (props.job.relative_path) {
    actions.push({
      label: 'Переименовать',
      disabled: dirty.value && selected.value?.id === entry.id,
      command: () => openRename(entry),
    })
  }
  actions.push({ label: 'Удалить', command: () => openDelete(entry) })
  return actions
}
async function setComputer() {
  if (!info.value) return
  await work(async () => { await patchDraft(props.job.id, info.value!.revision, { computer_id: selectedComputer.value }) })
}
async function runDialogAction(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; dialogError.value = ''
  try { await action() }
  catch (cause) { dialogError.value = cause instanceof Error ? cause.message : errorMessage(cause) }
  finally {
    try { await refresh() } catch (cause) { dialogError.value ||= errorMessage(cause) }
    busy.value = false
    emit('changed')
  }
}
function openRename(entry: FileEntry) {
  renameTarget.value = entry; renameName.value = entry.relative_path; dialogError.value = ''
}
async function saveRename() {
  const entry = renameTarget.value
  if (!entry || !info.value || busy.value || (dirty.value && selected.value?.id === entry.id)) return
  const path = renameName.value.trim()
  if (!path || path === entry.relative_path) return
  if (path.includes('/') || path.includes('\\')) { dialogError.value = 'Допустимо только имя файла без папки.'; return }
  const wasSelected = selected.value?.id === entry.id
  await runDialogAction(async () => {
    await moveInputFile(props.job.id, entry.relative_path, path, info.value!.revision)
    renameTarget.value = null
    await refresh()
    if (!wasSelected) return
    const moved = info.value?.uploaded_entries.find(item => item.relative_path === path)
    if (moved) await open(moved)
  })
}
function openDelete(entry: FileEntry) {
  deleteTarget.value = entry; dialogError.value = ''
}
async function saveDelete() {
  const entry = deleteTarget.value
  if (!entry || !info.value || busy.value) return
  await runDialogAction(async () => {
    if (props.job.relative_path) await deleteInputFile(props.job.id, entry.relative_path, info.value!.revision)
    else await api(`/jobs/${props.job.id}/input/files/${entry.id}`, body('DELETE', { revision: info.value!.revision }))
    if (selected.value?.id === entry.id) { editor?.destroy(); editor = null; selected.value = null; dirty.value = false; textOpen.value = false }
    deleteTarget.value = null
  })
}
async function submit() {
  const node = selectedNode.value
  if (!info.value || !node || dirty.value || dependencyDirty.value) return
  await work(async () => { await submitJob(props.job.id, info.value!.revision, node.id) })
}
function resumeTransfer(transfer: Transfer) { resume.value = transfer; resumeInput.value?.click() }
async function resumeFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]; input.value = ''
  if (!file || !resume.value || !info.value) return
  await work(async () => {
    await transferFile(props.job.id, file, resume.value!.relative_path, info.value!.revision, resume.value!)
  })
  resume.value = null
}
async function abandon(transfer: Transfer) {
  if (!info.value || !confirm(`Отменить незавершённую передачу ${transfer.relative_path}?`)) return
  await work(async () => { await abandonTransfer(props.job.id, transfer, info.value!.revision) })
}
onMounted(async () => {
  try { await refresh(); nodes.value = await computers() }
  catch (cause) { error.value = errorMessage(cause) }
})
watch(() => props.job.state, () => { if (!dirty.value) void refresh() })
onBeforeUnmount(() => editor?.destroy())
</script>

<template>
  <div v-if="error" class="error-message" role="alert">{{ error }}</div>
  <div v-if="info">
    <div class="editor-layout">
      <section class="panel tree-panel">
        <div class="page-heading input-files-heading">
          <h2>Входные файлы</h2>
          <Button v-if="draft" text aria-label="Загрузить файлы" title="Загрузить файлы" :disabled="busy" @click="uploadInput?.click()">
            <Plus :size="18" />
          </Button>
        </div>
        <input v-if="draft" ref="uploadInput" type="file" multiple hidden :disabled="busy" @change="uploadFiles($event)" />
        <span v-if="progress" role="status" class="muted upload-progress">{{ progress }}</span>
        <ul v-if="info.uploaded_entries.length" class="project-list">
          <li v-for="entry in info.uploaded_entries" :key="entry.id" class="project-row">
            <span class="project-icon" :data-main="isMain(entry) || undefined" aria-hidden="true">
              <component :is="isMain(entry) ? FlaskConical : FileText" :size="18" />
            </span>
            <div class="project-item">
              <button type="button" class="table-link input-file-name" :disabled="busy" @click="open(entry)">{{ entry.relative_path }}</button>
              <div class="muted">{{ isMain(entry) ? 'Основной .inp' : bytesLabel(entry.size_bytes) }}</div>
            </div>
            <ProjectRowMenu :name="entry.relative_path" :disabled="busy" :items="rowActions(entry)" />
          </li>
        </ul>
        <p v-else class="empty-state">Файлы ещё не загружены.</p>
      </section>
      <section class="panel editor-panel">
        <template v-if="selected">
          <div class="editor-toolbar">
            <strong>{{ selected.relative_path }}</strong>
            <Button v-if="draft && dirty" label="Сохранить изменения" size="small" :disabled="busy" @click="save" />
          </div>
          <div v-if="textOpen" ref="editorParent" class="editor-host" />
          <div v-else class="muted">{{ bytesLabel(selected.size_bytes) }} · SHA-256 {{ selected.sha256 }}</div>
        </template>
        <div v-else class="muted">Выберите входной файл для просмотра.</div>
      </section>
    </div>
    <div v-if="info.pending_transfers.length" class="panel pending-list">
      <h2>Незавершённые передачи</h2>
      <div v-for="transfer in info.pending_transfers" :key="transfer.transfer_id" class="pending-row">
        <div>{{ transfer.relative_path }} <small>{{ bytesLabel(transfer.committed_offset) }} / {{ bytesLabel(transfer.size_bytes) }}</small></div>
        <Button label="Продолжить" text :disabled="busy" @click="resumeTransfer(transfer)" />
        <Button label="Отменить" severity="danger" text :disabled="busy" @click="abandon(transfer)" />
      </div>
      <input ref="resumeInput" type="file" hidden @change="resumeFile" />
    </div>
    <DependencyEditor :job="job" :info="info" :disabled="busy" @changed="work(async () => {})" @dirty="dependencyDirty = $event" />
    <p v-if="job.block_reason" class="error-message">{{ job.block_reason.message }}</p>
    <div v-if="info.prepared_entries?.some(entry => entry.provenance)" class="panel">
      <h2>Файлы зависимостей</h2>
      <div v-for="entry in info.prepared_entries.filter(entry => entry.provenance)" :key="entry.id" class="file-row">
        <strong>{{ entry.relative_path }}</strong><span class="muted">{{ entry.provenance!.source_path }} · {{ entry.provenance!.source_attempt_uuid }}</span><a class="table-link" :href="fileUrl(entry)" download>Скачать</a>
      </div>
    </div>
    <div v-if="draft" class="panel input-actions">
      <div class="field-form">
        <label for="job-computer">Компьютер</label>
        <Select input-id="job-computer" v-model="selectedComputer" :options="availableNodes" option-label="name" option-value="id" placeholder="Выберите компьютер" :disabled="busy" @change="setComputer" />
      </div>
      <Button label="Поставить в очередь" :disabled="busy || !current || !selectedNode || dirty || dependencyDirty || !!info.pending_transfers.length" @click="submit" />
    </div>
    <RenameDialog v-model="renameName" :visible="renameTarget !== null" :busy="busy" :error="dialogError"
      :submit-disabled="!renameName.trim() || renameName.trim() === renameTarget?.relative_path"
      @update:visible="visible => { if (!visible) renameTarget = null }" @submit="saveRename" />
    <ConfirmDialog :visible="deleteTarget !== null" header="Удалить файл?" danger
      text="Файл будет удалён из черновика без возможности восстановления." submit-label="Удалить"
      :busy="busy" :error="dialogError"
      @update:visible="visible => { if (!visible) deleteTarget = null }" @submit="saveDelete" />
  </div>
</template>

<style scoped>
.input-files-heading { margin-bottom: 18px; }
.input-files-heading h2 { margin-bottom: 0; }
.upload-progress { display: block; margin-bottom: 12px; }
.project-list {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--p-orca-border-base);
  border-radius: 10px;
  background: var(--p-orca-surface-base);
}
.project-row { display: flex; align-items: center; gap: 12px; padding: 12px 16px; }
.project-row + .project-row { border-top: 1px solid var(--p-orca-border-subtle); }
.project-icon { display: grid; place-items: center; flex: none; width: 28px; height: 28px; border-radius: 7px; color: var(--p-orca-text-muted); background: var(--p-orca-surface-soft); }
.project-icon[data-main] { color: var(--p-orca-accent-base); background: var(--p-orca-accent-soft); }
.project-item { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.input-file-name {
  display: block;
  padding: 4px 0;
  border: 0;
  background: none;
  font: inherit;
  text-align: left;
  overflow-wrap: anywhere;
  cursor: pointer;
}
</style>
