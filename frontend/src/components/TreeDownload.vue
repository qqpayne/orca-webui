<script setup lang="ts">
import { treeDownloadUrl } from '../api/jobs'
import AttachmentDownload from './AttachmentDownload.vue'

defineProps<{ kind: 'projects' | 'jobs', id: string }>()
const emit = defineEmits<{ error: [message: string] }>()
</script>

<template>
  <AttachmentDownload :url="treeDownloadUrl(kind, id)" fallback="Не удалось скачать ZIP." @error="emit('error', $event)">
    <slot />
  </AttachmentDownload>
</template>
