<script setup lang="ts">
import Button from 'primevue/button'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'

const name = defineModel<string>({ required: true })
defineProps<{ visible: boolean; busy: boolean; error: string; submitDisabled: boolean }>()
const emit = defineEmits<{ 'update:visible': [value: boolean]; submit: [] }>()
</script>

<template>
  <Dialog :visible="visible" modal header="Переименовать" :closable="!busy" :close-on-escape="!busy"
    :style="{ width: 'min(92vw, 480px)' }" :pt="{ header: { style: 'padding: 12px 20px 4px' } }"
    @update:visible="value => emit('update:visible', value)">
    <form class="field-form dialog-form" @submit.prevent="emit('submit')">
      <InputText id="rename-name" v-model="name" required maxlength="256" autofocus aria-label="Новое имя" />
      <p v-if="error" role="alert" class="error-message">{{ error }}</p>
      <div class="dialog-actions">
        <Button label="Отмена" severity="secondary" :disabled="busy" @click="emit('update:visible', false)" />
        <Button type="submit" label="Сохранить" :loading="busy" :disabled="submitDisabled" />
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
