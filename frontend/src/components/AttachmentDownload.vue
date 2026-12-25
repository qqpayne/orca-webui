<script setup lang="ts">
import { ref, useId } from 'vue'
import { errorWithContext, type ErrorBody } from '../api/client'

const props = defineProps<{ url: string; fallback: string }>()
const emit = defineEmits<{ error: [message: string] }>()
const target = `attachment-${useId()}`
const frame = ref<HTMLIFrameElement>()

function readError() {
  const document = frame.value?.contentDocument
  if (!document || document.URL === 'about:blank') return
  try {
    const body = JSON.parse(document.body.textContent ?? '') as ErrorBody
    emit('error', typeof body.message === 'string' ? errorWithContext(body) : props.fallback)
  } catch {
    emit('error', props.fallback)
  }
}
</script>

<template>
  <a :href="url" :target="target" class="table-link" @click="emit('error', '')"><slot /></a>
  <iframe :name="target" ref="frame" title="Скачивание файла" hidden @load="readError" />
</template>
