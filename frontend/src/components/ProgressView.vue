<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink, type RouteLocationRaw } from 'vue-router'
import Button from 'primevue/button'
import Tree, { type TreeExpandedKeys } from 'primevue/tree'
import type { TreeNode } from 'primevue/treenode'
import type { Progress, ProgressNode } from '../api/progress'
import { formatDuration, formatRelative, useNow } from '../dateTime'
import { formatScientific } from '../formatScientific'
import ProgressChart from './ProgressChart.vue'

const props = defineProps<{ progress: Progress | null; loadingBlock: boolean; logRoute?: (line: number) => RouteLocationRaw }>()
const nodeId = defineModel<string | null>('nodeId', { required: true })
const now = useNow()
const expanded = ref<TreeExpandedKeys>({})
const treeScroll = ref<HTMLElement>()
const focusId = computed(() => props.loadingBlock ? nodeId.value : props.progress?.block?.id ?? null)
const selection = computed(() => focusId.value ? { [focusId.value]: true } : {})
const block = computed(() => props.loadingBlock ? null : props.progress?.block)

function asTreeNode(node: ProgressNode): TreeNode {
  return { key: node.id, label: node.label, children: node.children.map(asTreeNode) }
}

const tree = computed(() => props.progress?.tree ? [asTreeNode(props.progress.tree)] : [])

function ancestorKeys(node: ProgressNode, id: string): string[] | null {
  if (node.id === id) return []
  for (const child of node.children) {
    const ancestors = ancestorKeys(child, id)
    if (ancestors) return [node.id, ...ancestors]
  }
  return null
}

watch(focusId, id => {
  if (!id || !props.progress?.tree) return
  const path = ancestorKeys(props.progress.tree, id)
  if (path) expanded.value = { ...expanded.value, ...Object.fromEntries(path.map(key => [key, true])) }
}, { immediate: true })

watch(focusId, () => {
  if (nodeId.value || !treeScroll.value) return
  const pane = treeScroll.value
  const selected = pane.querySelector('[aria-selected="true"] > .p-tree-node-content')
  if (!selected) return
  const bounds = pane.getBoundingClientRect(), row = selected.getBoundingClientRect()
  if (row.bottom > bounds.bottom) pane.scrollTop += row.bottom - bounds.bottom
  if (row.top < bounds.top) pane.scrollTop += row.top - bounds.top
}, { flush: 'post' })

const checkStatus = { pass: 'Пройдено', fail: 'Ошибка', unknown: 'Ожидание данных' }
</script>

<template>
  <section class="panel">
    <div class="progress-heading">
      <h2>Результаты</h2>
      <div v-if="progress" class="muted">
        <span v-if="progress.elapsed_seconds !== null">Прошло {{ formatDuration(progress.elapsed_seconds) }} · </span>
        Обновлено {{ formatRelative(progress.last_update, now) }}
      </div>
    </div>
    <p v-if="!tree.length" class="muted">
      {{ progress?.final ? 'В выводе ORCA нет распознанных блоков.' : 'Ожидание вывода ORCA.' }}
    </p>
    <div v-else class="progress-layout">
      <div class="progress-navigation">
        <div class="progress-tree-heading">
          <h3>Дерево расчёта</h3>
          <Button v-if="nodeId && !progress?.final" label="К текущему блоку" size="small" text
            @click="nodeId = null" />
        </div>
        <div ref="treeScroll" class="progress-tree-scroll">
          <Tree v-model:expanded-keys="expanded" :value="tree" :selection-keys="selection"
            selection-mode="single" :meta-key-selection="false" aria-label="Дерево расчёта"
            :pt="{ nodeToggleButton: { 'aria-label': 'Развернуть или свернуть' } }"
            @node-select="nodeId = $event.key" @node-unselect="nodeId = $event.key">
            <template #default="{ node }">
              <span>{{ node.label }}</span>
              <small v-if="node.key === progress?.active_node_id" class="muted"> · Текущий</small>
            </template>
          </Tree>
        </div>
      </div>
      <div v-if="block" :key="block.id" class="progress-block">
        <h3>{{ block.label }}</h3>
        <p class="muted">
          Строки вывода
          <template v-if="logRoute"><RouterLink :to="logRoute(block.start_line)">{{ block.start_line }}</RouterLink><template
            v-if="block.end_line && block.end_line !== block.start_line">–<RouterLink
              :to="logRoute(block.end_line)">{{ block.end_line }}</RouterLink></template><template
            v-else-if="!block.end_line"> и далее</template></template>
          <template v-else>{{ block.start_line }}{{ block.end_line ? '–' + block.end_line : ' и далее' }}</template>
        </p>
        <dl v-if="Object.keys(block.facts).length" class="details-grid">
          <div v-for="(value, label) in block.facts" :key="label">
            <dt>{{ label }}</dt><dd>{{ value }}</dd>
          </div>
        </dl>
        <div v-if="block.criteria?.length" class="criteria-scroll">
          <table class="criteria-table">
            <thead>
              <tr>
                <th scope="col">Критерий сходимости</th>
                <th scope="col" class="criterion-number">Значение</th>
                <th scope="col" class="criterion-number">Допуск</th>
                <th scope="col" class="criterion-status">В допуске</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="criterion in block.criteria" :key="criterion.label">
                <th scope="row">
                  {{ criterion.label }} <small class="criterion-unit">{{ criterion.unit }}</small>
                </th>
                <td class="criterion-number" :title="criterion.value.toExponential()">{{ formatScientific(criterion.value) }}</td>
                <td class="criterion-number" :title="criterion.tolerance.toExponential()">{{ formatScientific(criterion.tolerance) }}</td>
                <td class="criterion-status">
                  <span class="status" :data-state="criterion.converged ? 'succeeded' : 'failed'">
                    {{ criterion.converged ? 'Да' : 'Нет' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <ProgressChart v-for="chart in block.charts" :key="chart.id" :group="chart" />
        <div v-for="(check, index) in block.checks" :key="index" class="check-row">
          <span>{{ check.message }}</span>
          <span class="status" :data-state="check.status === 'fail' ? 'failed' : check.status === 'pass' ? 'succeeded' : ''">
            {{ checkStatus[check.status] }}
          </span>
        </div>
      </div>
      <p v-else-if="loadingBlock" role="status" class="muted">Загрузка блока…</p>
    </div>
  </section>
</template>

<style scoped>
.progress-heading, .progress-tree-heading { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .5rem; }
.progress-layout { display: grid; grid-template-columns: minmax(16rem, 23rem) minmax(0, 1fr); gap: 1.5rem; }
.progress-navigation, .progress-block { min-width: 0; }
.progress-block a { color: var(--p-orca-accent-base); text-decoration: underline; }
.progress-tree-scroll { max-height: 65vh; overflow: auto; }
.progress-tree-scroll :deep(.p-tree) { padding: 0; min-width: max-content; }
.criteria-scroll { overflow-x: auto; }
.criteria-table { width: 100%; border-collapse: collapse; font-size: .875rem; }
.criteria-table caption { text-align: left; font-weight: 600; padding-bottom: .4rem; }
.criteria-table th, .criteria-table td { text-align: left; padding: .4rem .35rem; border-bottom: 1px solid var(--p-orca-border-subtle); }
.criteria-table thead th, .criterion-unit { color: var(--p-orca-text-muted); font-weight: 500; }
.criteria-table th.criterion-number, .criteria-table td.criterion-number { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.criteria-table th.criterion-status, .criteria-table td.criterion-status { text-align: center; }
.criterion-status .status { padding: .15rem .45rem; }
.criterion-unit { white-space: nowrap; }
.progress-block .check-row { display: flex; flex-wrap: wrap; align-items: center; gap: .75rem; }
@media (max-width: 760px) {
  .progress-layout { grid-template-columns: minmax(0, 1fr); }
  .progress-tree-scroll { max-height: 35vh; }
}
@media (max-width: 420px) {
  .criteria-table { font-size: .8rem; }
  .criteria-table th, .criteria-table td { padding-inline: .2rem; }
}
</style>
