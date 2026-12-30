import { computed, onBeforeUnmount, ref, shallowRef, watch, type Ref } from 'vue'
import { api, errorMessage } from '../api/client'
import type { Attempt, FileEntry } from '../api/jobs'
import { getProgress, type Progress } from '../api/progress'

export interface Check { key: string; required: boolean; status: string; evidence: { message?: string } | null }
export interface AttemptDetail extends Attempt { checks: Check[]; elapsed_seconds: number | null; last_update: string }
export interface AttemptFileInfo { prepared_input_entries: FileEntry[]; result_entries: FileEntry[]; executed_input_entry: FileEntry | null }

export type AttemptTab = 'summary' | 'input' | 'progress' | 'output' | 'files'

const livePollDelay = 2000

export function useAttemptPolling(attemptId: Ref<string | null>, tab: Ref<AttemptTab>) {
  const detail = ref<AttemptDetail | null>(null)
  const files = ref<AttemptFileInfo | null>(null)
  const progress = shallowRef<Progress | null>(null)
  const progressNode = ref<string | null>(null)
  const loadedProgressNode = ref<string | null>()
  const progressBlockLoading = computed(() => loadedProgressNode.value !== progressNode.value)
  const stdout = ref(''), stderr = ref('')
  const error = ref('')
  const lastUpdate = ref<Date | null>(null)
  let controller: AbortController | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let generation = 0
  const offsets = { stdout: 0, stderr: 0 }
  let decoders = { stdout: new TextDecoder(), stderr: new TextDecoder() }

  function stop() {
    generation++
    controller?.abort()
    if (timer) clearTimeout(timer)
  }

  watch([attemptId, tab, progressNode], ([id, currentTab, nodeId], previous) => {
    stop()
    if (id !== previous[0]) {
      detail.value = null; files.value = null; progress.value = null
      loadedProgressNode.value = undefined
      stdout.value = ''; stderr.value = ''; lastUpdate.value = null
      offsets.stdout = 0; offsets.stderr = 0
      decoders = { stdout: new TextDecoder(), stderr: new TextDecoder() }
      if (nodeId !== null) {
        progressNode.value = null
        return
      }
    }
    error.value = ''
    if (!id || (currentTab === 'progress' && progress.value?.final && !progressBlockLoading.value)) return
    const current = generation
    const currentAttempt = id
    const base = `/attempts/${id}`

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
          case 'progress': {
            const snapshot = await getProgress(currentAttempt, nodeId, signal)
            if (current !== generation) return
            progress.value = snapshot
            loadedProgressNode.value = nodeId
            if (snapshot.final) delay = null
            break
          }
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
  return { detail, files, progress, progressNode, progressBlockLoading, stdout, stderr, error, lastUpdate }
}
