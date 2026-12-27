import { onBeforeUnmount, ref, shallowRef, watch, type Ref } from 'vue'
import { api, errorMessage } from '../api/client'
import type { Attempt, FileEntry } from '../api/jobs'

export interface Check { key: string; required: boolean; status: string; evidence: { message?: string } | null }
export interface AttemptDetail extends Attempt { checks: Check[]; elapsed_seconds: number | null; last_update: string }
export interface Sample { cursor: number; kind: string; stage: string; iteration: number | null; point: number | null; value: number; unit: string | null }
export interface AttemptFileInfo { prepared_input_entries: FileEntry[]; result_entries: FileEntry[]; executed_input_entry: FileEntry | null }
export interface Progress {
  samples: Sample[]; next_cursor: number; current_stage: string | null; iteration: number | null
  elapsed_seconds: number | null; checks: Check[]; last_update: string; final: boolean
  completed_points: number | null; total_points: number | null
}

export type AttemptTab = 'summary' | 'input' | 'progress' | 'output' | 'files'

const pageSize = 1000
const livePollDelay = 2000
const sampleLimit = 50_000

export function useAttemptPolling(attemptId: Ref<string | null>, tab: Ref<AttemptTab>) {
  const detail = ref<AttemptDetail | null>(null)
  const files = ref<AttemptFileInfo | null>(null)
  const progress = ref<Progress | null>(null)
  const samples = shallowRef<Sample[]>([])
  const samplesTruncated = ref(false)
  const stdout = ref(''), stderr = ref('')
  const error = ref('')
  const lastUpdate = ref<Date | null>(null)
  let controller: AbortController | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let generation = 0
  let cursor = 0
  let progressComplete = false
  const offsets = { stdout: 0, stderr: 0 }
  let decoders = { stdout: new TextDecoder(), stderr: new TextDecoder() }

  function stop() {
    generation++
    controller?.abort()
    if (timer) clearTimeout(timer)
  }

  watch([attemptId, tab], ([id, currentTab], previous) => {
    stop()
    if (id !== previous[0]) {
      detail.value = null; files.value = null; progress.value = null
      samples.value = []; samplesTruncated.value = false; stdout.value = ''; stderr.value = ''; lastUpdate.value = null
      cursor = 0
      progressComplete = false
      offsets.stdout = 0; offsets.stderr = 0
      decoders = { stdout: new TextDecoder(), stderr: new TextDecoder() }
    }
    error.value = ''
    if (!id || (currentTab === 'progress' && progressComplete)) return
    const current = generation
    const base = `/attempts/${id}`

    async function loadProgress(signal: AbortSignal): Promise<number | null> {
      let nextCursor = cursor
      const incoming: Sample[] = []
      try {
        for (let page = 0; page < 5; page++) {
          const snapshot = await api<Progress>(base + `/progress?limit=${pageSize}&after_cursor=${nextCursor}`, { signal })
          if (current !== generation) return null
          progress.value = snapshot
          incoming.push(...snapshot.samples.filter(sample => sample.cursor > nextCursor))
          const hasMore = snapshot.samples.length === pageSize && snapshot.next_cursor > nextCursor
          nextCursor = Math.max(nextCursor, snapshot.next_cursor)
          if (!hasMore) {
            progressComplete = snapshot.final
            return progressComplete ? null : livePollDelay
          }
        }
        // Yield to the UI between batches while the browser catches up.
        return 0
      } finally {
        if (current === generation && incoming.length) {
          const combined = [...samples.value, ...incoming]
          samplesTruncated.value ||= combined.length > sampleLimit
          samples.value = combined.slice(-sampleLimit)
          cursor = nextCursor
        }
      }
    }

    async function loadOutput(signal: AbortSignal) {
      for (const channel of ['stdout', 'stderr'] as const) {
        const result = await api<{ data_base64: string; next_offset: number; committed_offset: number; final: boolean }>(
          base + `/logs/${channel}?offset=${offsets[channel]}`, { signal })
        if (current !== generation) return
        const bytes = Uint8Array.from(atob(result.data_base64), char => char.charCodeAt(0))
        const target = channel === 'stdout' ? stdout : stderr
        target.value += decoders[channel].decode(bytes, { stream: !(result.final && result.next_offset === result.committed_offset) })
        // Bound the visible tail; the full original remains downloadable.
        if (target.value.length > 1024 * 1024) target.value = target.value.slice(-1024 * 1024)
        offsets[channel] = result.next_offset
      }
    }

    async function load() {
      controller = new AbortController()
      const signal = controller.signal
      let delay: number | null = livePollDelay
      try {
        switch (currentTab) {
          case 'summary': {
            const info = await api<AttemptDetail>(base, { signal })
            if (current === generation) detail.value = info
            break
          }
          case 'input':
          case 'files': {
            const info = await api<AttemptFileInfo>(base + '/files', { signal })
            if (current === generation) files.value = info
            break
          }
          case 'progress':
            delay = await loadProgress(signal)
            break
          case 'output':
            await loadOutput(signal)
            break
        }
        if (current !== generation) return
        error.value = ''
        lastUpdate.value = new Date()
      } catch (cause) { if (!signal.aborted && current === generation) error.value = errorMessage(cause) }
      finally { if (current === generation && delay !== null) timer = setTimeout(load, delay) }
    }
    void load()
  }, { immediate: true })
  onBeforeUnmount(stop)
  return { detail, files, progress, samples, samplesTruncated, stdout, stderr, error, lastUpdate }
}
