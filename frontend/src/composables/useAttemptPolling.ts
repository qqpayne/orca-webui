import { computed, onBeforeUnmount, ref, shallowRef, watch, type Ref } from 'vue'
import { api, errorMessage } from '../api/client'
import type { Attempt, FileEntry } from '../api/jobs'
import { decodeLogSlice, emptyLog, getLogPage } from '../api/logs'
import { getProgress, type Progress } from '../api/progress'

export interface Check { key: string; required: boolean; status: string; evidence: { message?: string } | null }
export interface AttemptDetail extends Attempt { checks: Check[]; elapsed_seconds: number | null; last_update: string }
export interface AttemptFileInfo { prepared_input_entries: FileEntry[]; result_entries: FileEntry[]; executed_input_entry: FileEntry | null }

export type AttemptTab = 'summary' | 'input' | 'progress' | 'output' | 'files'

const livePollDelay = 2000
const logWindowSize = 1024 * 1024

function outputCursor() {
  return { offset: 0, bytes: new Uint8Array(0), final: false }
}

export function useAttemptPolling(attemptId: Ref<string | null>, tab: Ref<AttemptTab>) {
  const detail = ref<AttemptDetail | null>(null)
  const files = ref<AttemptFileInfo | null>(null)
  const progress = shallowRef<Progress | null>(null)
  const progressNode = ref<string | null>(null)
  const loadedProgressNode = ref<string | null>()
  const progressBlockLoading = computed(() => loadedProgressNode.value !== progressNode.value)
  const stdout = shallowRef(emptyLog), stderr = shallowRef(emptyLog)
  const error = ref('')
  const lastUpdate = ref<Date | null>(null)
  let controller: AbortController | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let generation = 0
  let output = { stdout: outputCursor(), stderr: outputCursor() }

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
      stdout.value = emptyLog; stderr.value = emptyLog; lastUpdate.value = null
      output = { stdout: outputCursor(), stderr: outputCursor() }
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
        const cursor = output[channel]
        if (cursor.final) continue
        const { bytes, end, final } = await getLogPage(currentAttempt, channel, cursor.offset, logWindowSize, signal, { tail: true })
        if (current !== generation) return
        const start = end - bytes.length
        const contiguous = start === cursor.offset
        if (!bytes.length && contiguous && !final) continue

        const retain = contiguous ? Math.min(cursor.bytes.length, logWindowSize - bytes.length) : 0
        const buffer = new Uint8Array(retain + bytes.length)
        if (retain) buffer.set(cursor.bytes.subarray(-retain))
        buffer.set(bytes, retain)
        cursor.bytes = buffer
        cursor.offset = end
        cursor.final = final
        const target = channel === 'stdout' ? stdout : stderr
        target.value = decodeLogSlice(buffer, end, final)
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
            if (output.stdout.final && output.stderr.final) delay = null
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
