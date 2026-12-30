<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { init, use, type ECharts } from 'echarts/core'
import { BarChart, LineChart } from 'echarts/charts'
import { DataZoomComponent, GridComponent, TooltipComponent, LegendComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import type { ProgressChartData } from '../api/progress'
import { formatScientific } from '../formatScientific'
import { vibrationalSpectrum } from '../vibrationalSpectrum'
import { colors } from '../theme'

use([BarChart, LineChart, DataZoomComponent, GridComponent, TooltipComponent, LegendComponent, MarkLineComponent, CanvasRenderer])
const props = defineProps<{ group: ProgressChartData }>()
const spectrum = computed(() => vibrationalSpectrum(props.group))
const showRaw = ref(true)
const showSmoothed = ref(true)
const chartHost = ref<HTMLDivElement>()
const axisStyle = {
  axisLabel: { color: colors.text.muted },
  nameTextStyle: { color: colors.text.muted },
  axisLine: { lineStyle: { color: colors.border.control } },
  splitLine: { lineStyle: { color: colors.border.subtle } },
}
let chart: ECharts | null = null
let observer: ResizeObserver | null = null
function redraw() {
  const group = props.group
  if (spectrum.value) {
    chart?.setOption({
      ...spectrum.value.options,
      legend: {
        show: false,
        selected: { raw: !spectrum.value.measured || showRaw.value, smoothed: showSmoothed.value },
      },
    }, { replaceMerge: ['series'] })
    return
  }
  const tolerance = group.tolerance
  const hasTolerance = tolerance != null || group.series.some(series => series.name === 'Допуск')
  // The reference line does not contribute to the automatic axis extent.
  const toleranceExtent = tolerance == null ? {} : {
    min: ({ min, max }: { min: number; max: number }) =>
      tolerance <= min && tolerance < max ? tolerance - (max - tolerance) * 0.05 : undefined,
    max: ({ min, max }: { min: number; max: number }) =>
      tolerance >= max && tolerance > min ? tolerance + (tolerance - min) * 0.05 : undefined,
  }
  chart?.setOption({
    animation: false,
    color: [colors.accent.base, colors.info.base, colors.warning.base, colors.danger.base, colors.text.muted, colors.success.base],
    tooltip: {
      trigger: 'axis', backgroundColor: colors.surface.base, borderColor: colors.border.base, textStyle: { color: colors.text.base },
      valueFormatter: hasTolerance ? (value: unknown) => typeof value === 'number' ? value.toExponential() : String(value ?? '') : undefined,
    },
    legend: { type: 'scroll', top: 0, textStyle: { color: colors.text.secondary } },
    grid: { left: 80, right: 22, top: 48, bottom: 48 },
    xAxis: { ...axisStyle, type: 'value', name: group.x_label, nameLocation: 'middle', nameGap: 28 },
    yAxis: {
      ...axisStyle, ...toleranceExtent, type: 'value', name: group.unit, scale: true,
      axisLabel: { ...axisStyle.axisLabel, formatter: hasTolerance ? formatScientific : undefined },
    },
    series: group.series.map((series, index) => ({
      name: series.name, type: group.bars ? 'bar' : 'line', symbolSize: 5,
      encode: hasTolerance ? { x: 0, y: 1, tooltip: 1 } : undefined,
      data: group.bars ? series.data.map(value => ({ value, itemStyle: { color: value[1] < 0 ? colors.danger.base : colors.accent.base } })) : series.data,
      markLine: index === 0 && tolerance != null ? {
        data: [{ yAxis: tolerance }],
        precision: -1,
        symbol: 'none',
        silent: true,
        lineStyle: { type: 'dashed', color: colors.warning.base },
        label: { position: 'insideEndTop', formatter: `Допуск ${tolerance.toExponential()}`, color: colors.warning.base },
      } : undefined,
    })),
  }, { notMerge: true })
}
onMounted(() => {
  if (chartHost.value) {
    chart = init(chartHost.value)
    observer = new ResizeObserver(() => chart?.resize())
    observer.observe(chartHost.value)
    redraw()
  }
})
watch([() => props.group, showRaw, showSmoothed], redraw, { deep: true })
onBeforeUnmount(() => { observer?.disconnect(); chart?.dispose() })
</script>
<template>
  <h3>{{ group.title }}</h3>
  <template v-if="spectrum">
    <ul v-if="spectrum.imaginary.length" class="imaginary" aria-label="Мнимые моды">
      <li v-for="mode in spectrum.imaginary" :key="mode.number">
        Мнимая мода №{{ mode.number }} · {{ mode.frequency.toFixed(2) }} см⁻¹
      </li>
    </ul>
    <p v-if="!spectrum.hasLines" class="muted">Нет положительных частот.</p>
    <template v-else>
      <div v-if="spectrum.measured" class="spectrum-controls" role="group" aria-label="Отображение спектра">
        <label><input v-model="showRaw" type="checkbox">Исходные линии</label>
        <label><input v-model="showSmoothed" type="checkbox">Сглаженная кривая</label>
      </div>
      <p class="muted">{{ spectrum.note }}</p>
    </template>
  </template>
  <div v-show="spectrum?.hasLines !== false" ref="chartHost" class="chart" />
</template>

<style scoped>
.spectrum-controls { display: flex; flex-wrap: wrap; gap: .5rem 1.25rem; }
.spectrum-controls label { display: flex; align-items: center; gap: .4rem; cursor: pointer; }
.spectrum-controls input { margin: 0; cursor: pointer; accent-color: var(--p-orca-accent-base); }
.spectrum-controls label:first-child input { accent-color: var(--p-orca-warning-base); }
.imaginary { display: flex; flex-wrap: wrap; gap: .5rem; list-style: none; padding: 0; }
.imaginary li {
  background: var(--p-orca-warning-soft);
  color: var(--p-orca-warning-base);
  padding: .4rem .7rem;
  border-radius: 6px;
  font-variant-numeric: tabular-nums;
}
</style>
