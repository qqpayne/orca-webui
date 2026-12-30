import { api } from './client'

export interface ProgressNode {
  id: string
  label: string
  open: boolean
  children: ProgressNode[]
}

export interface ProgressChartData {
  id: string
  title: string
  unit: string
  x_label: string
  bars: boolean
  spectrum?: { imaginary: number[]; intensities: Record<number, number> } | null
  series: { name: string; data: [number, number][] }[]
  tolerance?: number | null
}

export interface ProgressBlock {
  id: string
  label: string
  start_line: number
  end_line: number | null
  facts: Record<string, string | number>
  criteria?: { label: string; unit: string; value: number; tolerance: number; converged: boolean }[]
  charts: ProgressChartData[]
  checks: { code: string; status: 'pass' | 'fail' | 'unknown'; message: string }[]
}

export interface Progress {
  tree: ProgressNode | null
  active_node_id: string | null
  block: ProgressBlock | null
  elapsed_seconds: number | null
  last_update: string
  final: boolean
}

export function getProgress(attemptId: string, nodeId: string | null, signal: AbortSignal) {
  const query = nodeId === null ? '' : '?' + new URLSearchParams({ node_id: nodeId })
  return api<Progress>(`/attempts/${attemptId}/progress${query}`, { signal })
}
