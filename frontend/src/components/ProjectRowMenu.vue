<script setup lang="ts">
import { ref, useId } from 'vue'
import Button from 'primevue/button'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'

defineProps<{ name: string; items: MenuItem[]; disabled: boolean }>()
const menu = ref<InstanceType<typeof Menu>>()
const expanded = ref(false)
const menuId = useId()
</script>

<template>
  <template v-if="items.length">
    <Button text :aria-label="`Действия: ${name}`" :aria-controls="expanded ? menuId : undefined" aria-haspopup="menu"
      :aria-expanded="expanded" :disabled="disabled" class="project-menu-trigger" @click="menu?.toggle($event)">
      <span aria-hidden="true">⋯</span>
    </Button>
    <Menu :id="menuId" ref="menu" :model="items" popup @show="expanded = true" @hide="expanded = false" />
  </template>
</template>

<style scoped>
.project-menu-trigger { width: 44px; min-height: 44px; font-size: 1.2rem; }
</style>
