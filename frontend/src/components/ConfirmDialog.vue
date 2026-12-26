<script setup lang="ts">
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'

defineProps<{ visible: boolean; header: string; text: string; submitLabel: string; danger?: boolean; busy: boolean; error: string }>()
const emit = defineEmits<{ 'update:visible': [value: boolean]; submit: [] }>()
</script>

<template>
  <Dialog :visible="visible" modal :header="header" :closable="!busy" :close-on-escape="!busy"
    :style="{ width: 'min(92vw, 480px)' }" :pt="{ header: { style: 'padding: 12px 20px 4px' } }"
    @update:visible="value => emit('update:visible', value)">
    <form class="field-form dialog-form" @submit.prevent="emit('submit')">
      <p>{{ text }}</p>
      <p v-if="error" role="alert" class="error-message">{{ error }}</p>
      <div class="dialog-actions">
        <Button label="Отмена" severity="secondary" :disabled="busy" autofocus @click="emit('update:visible', false)" />
        <Button type="submit" :label="submitLabel" :severity="danger ? 'danger' : undefined" :loading="busy" />
      </div>
    </form>
  </Dialog>
</template>

<style scoped>
.dialog-form { gap: 12px; }
.dialog-form p { margin: 0; }
.dialog-form button { margin-top: 0; }
.dialog-actions { display: flex; align-items: center; gap: 8px; }
</style>
