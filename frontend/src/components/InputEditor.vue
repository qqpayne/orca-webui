<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Button from 'primevue/button'
import Select from 'primevue/select'
import Tree from 'primevue/tree'
import type { TreeNode } from 'primevue/treenode'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { basicSetup } from 'codemirror'
import { api, errorMessage } from '../api/client'
import { body, bytesLabel, computers, deleteInputFile, getInput, inputFileUrl, inputPathUrl, moveInputFile, patchDraft, submitJob, type Computer, type FileEntry, type InputInfo, type Job, type Transfer } from '../api/jobs'
import { abandonTransfer, transferFile } from '../composables/useFileTransfer'
import DependencyEditor from './DependencyEditor.vue'

const props = defineProps<{ job: Job }>()
const emit = defineEmits<{ changed: [] }>()
const info = ref<InputInfo | null>(null)
const nodes = ref<Computer[]>([])
const selectedComputer = ref<string | null>(props.job.computer_id)
const selected = ref<FileEntry | null>(null)
const editorParent = ref<HTMLDivElement>()
const error = ref('')
const busy = ref(false)
const dirty = ref(false)
const dependencyDirty = ref(false)
const progress = ref('')
const resume = ref<Transfer | null>(null)
const resumeInput = ref<HTMLInputElement>()
let editor: EditorView | null = null

const tree = computed(() => {
  const roots: TreeNode[] = []
  for (const entry of info.value?.uploaded_entries ?? []) {
    const parts = entry.relative_path.split('/')
    let list = roots
    let key = ''
    parts.forEach((part, index) => {
      key += '/' + part
      let node = list.find(item => item.key === key)
      if (!node) {
        node = { key, label: part, children: [], icon: index === parts.length - 1 ? undefined : 'folder' }
        list.push(node)
      }
      if (index === parts.length - 1) node.data = entry
      else list = node.children!
    })
  }
  return roots
})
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
  selected.value = entry; dirty.value = false
  editor?.destroy(); editor = null
  if (!entry.relative_path.toLowerCase().endsWith('.inp')) return
  try {
    const response = await fetch(fileUrl(entry), { credentials: 'same-origin' })
    if (!response.ok) throw new Error('Не удалось открыть файл')
    if (entry.size_bytes > 4 * 1024 * 1024) throw new Error('Файл превышает допустимый размер текстового редактора')
    const text = await response.text()
    await nextTick()
    if (!editorParent.value) return
    editor = new EditorView({ parent: editorParent.value, state: EditorState.create({
      doc: text, extensions: [basicSetup, EditorView.lineWrapping, EditorState.readOnly.of(!draft.value),
        EditorView.updateListener.of(update => { if (update.docChanged) dirty.value = true })],
    }) })
  } catch (cause) { error.value = errorMessage(cause) }
}
function selectNode(node: TreeNode) { if (node.data) void open(node.data as FileEntry) }
async function uploadFiles(event: Event, folder = false) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (!files.length || !info.value) return
  await work(async () => {
    for (const file of files) {
      const path = folder ? file.webkitRelativePath : file.name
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
async function mainInput() {
  if (!selected.value || !info.value) return
  await work(async () => { await patchDraft(props.job.id, info.value!.revision, { main_input_path: selected.value!.relative_path }) })
}
async function setComputer() {
  if (!info.value) return
  await work(async () => { await patchDraft(props.job.id, info.value!.revision, { computer_id: selectedComputer.value }) })
}
async function remove(entry: FileEntry) {
  if (!info.value || !confirm(`Удалить ${entry.relative_path} из черновика?`)) return
  await work(async () => {
    if (props.job.relative_path) await deleteInputFile(props.job.id, entry.relative_path, info.value!.revision)
    else await api(`/jobs/${props.job.id}/input/files/${entry.id}`, body('DELETE', { revision: info.value!.revision }))
    if (selected.value?.id === entry.id) { editor?.destroy(); editor = null; selected.value = null; dirty.value = false }
  })
}
async function moveSelected() {
  const entry = selected.value
  if (!entry || !info.value || dirty.value) return
  const path = window.prompt('Новый относительный путь входного файла', entry.relative_path)?.trim()
  if (!path || path === entry.relative_path) return
  await work(async () => {
    await moveInputFile(props.job.id, entry.relative_path, path, info.value!.revision)
    await refresh()
    const moved = info.value?.uploaded_entries.find(item => item.relative_path === path)
    if (moved) await open(moved)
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
    <div v-if="draft" class="panel input-actions">
      <div class="field-form">
        <label for="job-computer">Компьютер</label>
        <Select input-id="job-computer" v-model="selectedComputer" :options="availableNodes" option-label="name" option-value="id" placeholder="Выберите компьютер" :disabled="busy" @change="setComputer" />
      </div>
      <div><span class="muted">Основной входной файл</span><p>{{ current || 'Не выбран' }}</p></div>
      <Button label="Поставить в очередь" :disabled="busy || !current || !selectedNode || dirty || dependencyDirty || !!info.pending_transfers.length" @click="submit" />
    </div>
    <div v-if="draft" class="panel file-controls">
      <label class="file-button">Загрузить файлы<input type="file" multiple :disabled="busy" @change="uploadFiles($event)" /></label>
      <label class="file-button">Загрузить папку<input type="file" webkitdirectory multiple :disabled="busy" @change="uploadFiles($event, true)" /></label>
      <span v-if="progress" role="status">{{ progress }}</span>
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
    <div class="editor-layout">
      <section class="panel tree-panel">
        <h2>Входные файлы</h2>
        <Tree :value="tree" selection-mode="single" @node-select="selectNode" />
      </section>
      <section class="panel editor-panel">
        <template v-if="selected">
          <div class="editor-toolbar">
            <strong>{{ selected.relative_path }}</strong>
            <a class="table-link" :href="fileUrl(selected)" download>Скачать</a>
            <Button v-if="draft && selected.relative_path.toLowerCase().endsWith('.inp')" label="Основной .inp" size="small" severity="secondary" :disabled="busy" @click="mainInput" />
            <Button v-if="draft && dirty" label="Сохранить изменения" size="small" :disabled="busy" @click="save" />
            <Button v-if="draft && job.relative_path" label="Изменить путь" size="small" text :disabled="busy || dirty" @click="moveSelected" />
            <Button v-if="draft" label="Удалить" size="small" severity="danger" text :disabled="busy" @click="remove(selected)" />
          </div>
          <div v-if="selected.relative_path.toLowerCase().endsWith('.inp')" ref="editorParent" class="editor-host" />
          <div v-else class="empty-state">{{ bytesLabel(selected.size_bytes) }} · SHA-256 {{ selected.sha256 }}</div>
        </template>
        <div v-else class="empty-state">Выберите входной файл для просмотра.</div>
      </section>
    </div>
  </div>
</template>
