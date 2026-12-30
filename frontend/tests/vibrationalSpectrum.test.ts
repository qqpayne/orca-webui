import { expect, test } from 'vitest'
import type { ProgressChartData } from '../src/api/progress'
import { vibrationalSpectrum } from '../src/vibrationalSpectrum'

const chart: ProgressChartData = {
  id: 'frequencies', title: 'Колебательные частоты', unit: 'cm⁻¹', x_label: 'Мода', bars: true,
  series: [{ name: 'Частота', data: [[0, 0], [6, -80], [7, -10], [8, 950], [9, 950.01]] }],
}

test('plots positive wavenumbers on a descending axis and lists every imaginary mode', () => {
  const spectrum = vibrationalSpectrum({
    ...chart, spectrum: { imaginary: [6, 7], intensities: { 8: 0, 9: 21.5 } },
  })!
  expect(spectrum.imaginary.map(m => [m.number, m.frequency])).toEqual([[6, -80], [7, -10]])
  expect(spectrum.options.xAxis.inverse).toBe(true)
  expect(spectrum.options.yAxis.name).toBe('ИК-интенсивность, км/моль')
  expect(spectrum.options.yAxis.inverse).toBe(true)
  expect(spectrum.options.series).toMatchObject([
    { name: 'smoothed', type: 'line' }, { name: 'raw', type: 'bar' },
  ])
  expect(spectrum.options.series[1].data).toMatchObject([
    { value: [950, 0] }, { value: [950.01, 21.5] },
  ])
  expect(spectrum.options.tooltip.formatter({ dataIndex: 1 })).toContain('№9 · 950.01 см⁻¹')
})

test('shows only line positions until ORCA reports intensities', () => {
  const spectrum = vibrationalSpectrum(chart)!
  expect(spectrum.options.yAxis.show).toBe(false)
  expect(spectrum.note).toContain('ИК-интенсивности недоступны')
  expect(spectrum.options.series[0].data).toMatchObject([{ value: [950, 1] }, { value: [950.01, 1] }])
})

test('adds overlapping Gaussian bands without rescaling ORCA intensities', () => {
  const spectrum = vibrationalSpectrum({
    ...chart, series: [{ name: 'Частота', data: [[6, 100], [7, 100], [8, 300]] }],
    spectrum: { imaginary: [], intensities: { 6: 5, 7: 5, 8: 235 } },
  })!
  const curve = spectrum.options.series[0].data
  expect(curve[0]).toEqual([0, 0])
  expect(curve[100]).toEqual([100, 10])
  expect(curve[110]).toEqual([110, expect.closeTo(5)])
  expect(curve[300]).toEqual([300, 235])
})

test('zero and missing intensities leave a flat baseline', () => {
  const spectrum = vibrationalSpectrum({
    ...chart, spectrum: { imaginary: [6, 7], intensities: { 8: 0 } },
  })!
  expect(spectrum.options.series[0].data[950]).toEqual([950, 0])
  expect(spectrum.note).toContain('Серым')
})
