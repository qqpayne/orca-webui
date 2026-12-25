<script setup lang="ts">
import { ChevronRight } from '@lucide/vue'
import type { RouteLocationRaw } from 'vue-router'

defineProps<{
  label: string
  items: { key: string; label: string; route: RouteLocationRaw | null }[]
}>()
</script>

<template>
  <header class="page-header breadcrumb-heading">
    <nav v-if="items.length > 1" :aria-label="label" class="breadcrumbs">
      <ol>
        <li v-for="(item, index) in items" :key="item.key">
          <ChevronRight v-if="index > 0" :size="16" aria-hidden="true" />
          <RouterLink v-if="item.route" :to="item.route" aria-current-value="false">{{ item.label }}</RouterLink>
          <h1 v-else aria-current="location">{{ item.label }}</h1>
        </li>
      </ol>
    </nav>
    <h1 v-else-if="items[0]">
      <RouterLink v-if="items[0].route" :to="items[0].route" class="table-link" aria-current-value="false">{{ items[0].label }}</RouterLink>
      <template v-else>{{ items[0].label }}</template>
    </h1>
    <div v-if="$slots.actions" class="breadcrumb-actions"><slot name="actions" /></div>
  </header>
</template>

<style scoped>
.breadcrumb-heading { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 12px; min-height: 2.5rem; }
.breadcrumb-heading h1 { overflow-wrap: anywhere; }
.breadcrumb-actions { display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 8px; min-height: 2.5rem; }
@media (max-width: 800px) {
  .breadcrumb-heading { grid-template-columns: minmax(0, 1fr); }
  .breadcrumb-actions { justify-content: flex-start; }
}
.breadcrumbs ol { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 8px; margin: 0; padding: 0; list-style: none; }
.breadcrumbs li { display: flex; align-items: baseline; gap: 8px; min-width: 0; max-width: 100%; }
.breadcrumbs svg { flex: none; color: var(--p-orca-text-subtle); }
.breadcrumbs a { color: var(--p-orca-text-secondary); font-size: 1.05rem; font-weight: 600; overflow-wrap: anywhere; }
.breadcrumbs a:hover { color: var(--p-orca-accent-base); text-decoration: underline; }
</style>
