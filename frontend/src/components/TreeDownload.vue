<script setup lang="ts">
import { ref, useId } from 'vue'
import { treeDownloadUrl } from '../api/jobs'

defineProps<{ kind: 'projects' | 'jobs', id: string }>()
const emit = defineEmits<{ error: [message: string] }>()
const target = `tree-download-${useId()}`
const frame = ref<HTMLIFrameElement>()

function readError() {
  const document = frame.value?.contentDocument
  if (!document || document.URL === 'about:blank') return
  const fallback = 'Не удалось скачать ZIP.'
  try {
    const body = JSON.parse(document.body.textContent ?? '')
    emit('error', typeof body.message === 'string' ? body.message : fallback)
  } catch {
    emit('error', fallback)
  }
}
</script>

<template>
  <a :href="treeDownloadUrl(kind, id)" :target="target" class="table-link" @click="emit('error', '')"><slot /></a>
  <iframe :name="target" ref="frame" title="Выгрузка ZIP" hidden @load="readError" />
</template>
