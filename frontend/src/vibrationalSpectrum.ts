import type { ProgressChartData } from './api/progress'
import { colors } from './theme'

const fwhm = 20 // cm⁻¹

function broadenedIntensities(modes: { frequency: number; intensity?: number }[], end: number) {
  const steps = Math.min(16000, Math.ceil(end))
  const step = end / steps
  const bands = new Float64Array(steps + 1)
  const sigma = fwhm / Math.sqrt(8 * Math.log(2))
  for (const { frequency, intensity } of modes) {
    if (!intensity || intensity < 0) continue
    const start = Math.max(0, Math.ceil((frequency - 5 * sigma) / step))
    const stop = Math.min(steps, Math.floor((frequency + 5 * sigma) / step))
    for (let i = start; i <= stop; i++) {
      const distance = (i * step - frequency) / sigma
      bands[i] += intensity * Math.exp(-0.5 * distance * distance)
    }
  }
  return Array.from(bands, (value, i) => [i * step, value])
}

export function vibrationalSpectrum(group: ProgressChartData) {
  if (group.id !== 'frequencies') return null
  const imaginary = new Set(group.spectrum?.imaginary)
  const modes = group.series[0].data.map(([number, frequency]) => ({
    number, frequency, intensity: group.spectrum?.intensities[number],
    imaginary: imaginary.has(number) || frequency < 0,
  }))
  const real = modes.filter(mode => !mode.imaginary && mode.frequency > 0)
  const measured = real.some(mode => mode.intensity != null)
  const missing = real.some(mode => mode.intensity == null)
  const maxFrequency = real.reduce((max, mode) => Math.max(max, mode.frequency), 0)

  const end = Math.ceil(maxFrequency + Math.max(3 * fwhm, maxFrequency * 0.04))
  const data = real.map(({ frequency, intensity }) => ({
    value: [frequency, intensity ?? (measured ? 0 : 1)],
    itemStyle: { color: measured && intensity == null ? colors.border.strong : colors.warning.base },
  }))

  return {
    imaginary: modes.filter(mode => mode.imaginary),
    measured,
    hasLines: real.length > 0,
    note: !measured ? 'ИК-интенсивности недоступны. Линии показывают только положение мод.'
      : `Гауссово уширение (FWHM ${fwhm} см⁻¹)`
        + (missing ? ' · Серым отмечены моды без ИК-интенсивности' : ''),
    options: {
      animation: false,
      grid: { left: measured ? 58 : 22, right: 26, top: 42, bottom: 88 },
      xAxis: {
        type: 'value', inverse: true, min: 0, max: end,
        name: 'Волновое число, см⁻¹', nameLocation: 'middle', nameGap: 30,
        nameTextStyle: { color: colors.text.secondary },
        axisLabel: { formatter: String, hideOverlap: true, showMaxLabel: false, color: colors.text.muted },
        axisLine: { lineStyle: { color: colors.border.control } },
        splitLine: { show: false },
      },
      yAxis: {
        type: 'value', inverse: true, min: 0, show: measured,
        axisLine: { onZero: false, lineStyle: { color: colors.border.control } },
        name: 'ИК-интенсивность, км/моль', nameLocation: 'start', nameTextStyle: { color: colors.text.secondary, align: 'left' },
        axisLabel: { color: colors.text.muted },
        splitLine: { lineStyle: { color: colors.border.subtle } },
      },
      dataZoom: [{ type: 'slider', xAxisIndex: 0, height: 20, bottom: 6,
        showDataShadow: false, brushSelect: false, fillerColor: colors.accent.soft,
        borderColor: colors.border.base, handleStyle: { borderColor: colors.accent.base } }],
      tooltip: {
        trigger: 'item', confine: true,
        formatter: ({ dataIndex }: { dataIndex: number }) => {
          const { number, frequency, intensity } = real[dataIndex]
          return `Мода №${number} · ${frequency.toFixed(2)} см⁻¹`
            + (intensity == null ? '' : `<br/>ИК-интенсивность ${intensity} км/моль`)
        },
      },
      series: [
        ...(measured ? [{
          name: 'smoothed',
          type: 'line', showSymbol: false, silent: true, data: broadenedIntensities(real, end),
          lineStyle: { color: colors.accent.base, width: 2 },
        }] : []),
        {
          name: 'raw', type: 'bar', barWidth: 2, barMinHeight: 3, z: 3,
          encode: { x: 0, y: 1 }, data,
        },
      ],
    },
  }
}
