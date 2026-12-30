<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import Button from 'primevue/button'
import InputText from 'primevue/inputtext'
import { ApiError, errorMessage } from '../api/client'
import { decodeLogSlice, decodeLogWindow, getLogPage, parseLogLine, type LogChannel, type LogRange, type LogSlice } from '../api/logs'

const props = defineProps<{ attemptId: string; stdout: LogSlice; stderr: LogSlice; line?: number | null; lineChannel?: LogChannel }>()
const emit = defineEmits<{ jump: [line: number, channel: LogChannel]; clearLine: [] }>()
const channels = ['stdout', 'stderr'] as const
const historyPageSize = 256 * 1024
const maxVisiblePages = 4
const scrollThreshold = 24
type Direction = 'older' | 'newer'

const channel = ref<LogChannel>('stdout')
const lineInput = ref('')
const lineInputError = ref('')
const pane = ref<HTMLPreElement | null>(null)
const history = shallowRef<LogSlice[] | null>(null)
const log = computed(() => props[channel.value])
const visiblePages = computed(() => history.value ?? [log.value])
const deferredPages: LogRange[] = []
let historyEnd: { offset: number; sealed: boolean } | null = null
let targetOffset: number | undefined
const loading = ref(false)
const logError = shallowRef<{ message: string; retry?: () => void } | null>(null)
let request: AbortController | null = null

function scrollToEnd() {
  if (pane.value && history.value === null) pane.value.scrollTop = pane.value.scrollHeight
}

function onScroll() {
  const element = pane.value
  if (!element) return
  const fromBottom = element.scrollHeight - element.clientHeight - element.scrollTop
  // Freeze the visible tail while the live buffer continues to rotate.
  if (history.value === null && fromBottom > 2) history.value = [log.value]
  if (loading.value || logError.value) return
  if (element.scrollTop <= scrollThreshold && visiblePages.value[0].start > 0) void loadHistory('older')
  else if (fromBottom <= scrollThreshold) void loadHistory('newer')
}

async function loadHistory(direction: Direction) {
  if (!pane.value || request) return
  const element = pane.value
  const older = direction === 'older'
  const anchor = older ? visiblePages.value[0] : visiblePages.value.at(-1)!
  const forward = older || deferredPages.length ? null : historyEnd
  const range = older
    ? { start: Math.max(0, anchor.start - historyPageSize), end: anchor.start, complete: true }
    : deferredPages.at(-1) ?? (forward && { start: anchor.end,
      end: Math.min(anchor.end + historyPageSize + 1, forward.offset), complete: forward.sealed })
  if (!range || range.start >= range.end) return

  history.value ??= [log.value]
  const current = startRequest()
  const retry = () => void loadHistory(direction)
  try {
    const { bytes, end } = await getLogPage(props.attemptId, channel.value, range.start,
      range.end - range.start, current.signal)
    if (current.signal.aborted) return
    if (end !== range.end || bytes.length !== range.end - range.start) {
      logError.value = { message: 'Запрошенный фрагмент лога недоступен.', retry }
      return
    }
    const page = forward ? decodeLogWindow(bytes, end, forward.offset, forward.sealed, targetOffset)
      : decodeLogSlice(bytes, end, range.complete, targetOffset)
    const marker = element.querySelector(`[data-log-start="${anchor.start}"]`)
    const markerTop = marker?.getBoundingClientRect().top
    if (older) {
      const pages = [page, ...visiblePages.value]
      if (pages.length > maxVisiblePages) {
        const { start, end, complete } = pages.pop()!
        deferredPages.push({ start, end, complete })
      }
      history.value = pages
    } else {
      deferredPages.pop()
      history.value = [...visiblePages.value, page].slice(-maxVisiblePages)
    }
    await nextTick()
    if (!current.signal.aborted && marker && markerTop !== undefined) {
      element.scrollTop += marker.getBoundingClientRect().top - markerTop
    }
  } catch (cause) {
    if (!current.signal.aborted) logError.value = { message: errorMessage(cause), retry }
  } finally {
    finishRequest(current)
  }
}

function startRequest() {
  request?.abort()
  request = new AbortController()
  loading.value = true
  logError.value = null
  return request
}

function finishRequest(current: AbortController) {
  if (request !== current) return
  request = null
  loading.value = false
}

async function loadLine(line: number) {
  const current = startRequest()
  try {
    const { bytes, end, committed, sealed, lineOffset } = await getLogPage(
      props.attemptId, channel.value, 0, 65536, current.signal, { line })
    if (current.signal.aborted) return
    if (lineOffset === undefined) {
      logError.value = { message: 'Не удалось найти строку лога.' }
      return
    }
    targetOffset = lineOffset
    historyEnd = { offset: committed, sealed }
    deferredPages.length = 0
    history.value = [decodeLogWindow(bytes, end, committed, sealed, lineOffset)]
    await nextTick()
    const element = pane.value
    const mark = element?.querySelector('mark')
    if (!current.signal.aborted && element && mark) {
      element.scrollTop += mark.getBoundingClientRect().top - element.getBoundingClientRect().top - element.clientHeight / 2
    }
  } catch (cause) {
    if (current.signal.aborted) return
    const missing = cause instanceof ApiError && cause.body.code === 'log_line_not_found'
    logError.value = { message: missing ? `Строка ${line} отсутствует в загруженном логе.` : errorMessage(cause),
      retry: () => void loadLine(line) }
  } finally {
    finishRequest(current)
  }
}

function submitLine() {
  const line = parseLogLine(lineInput.value.trim())
  if (line === null) {
    lineInputError.value = 'Введите целый номер строки, начиная с 1.'
  } else if (line === props.line && channel.value === (props.lineChannel ?? 'stdout')) {
    void loadLine(line)
  } else {
    emit('jump', line, channel.value)
  }
}

function resume() {
  request?.abort()
  request = null
  loading.value = false
  logError.value = null
  lineInputError.value = ''
  deferredPages.length = 0
  historyEnd = null
  targetOffset = undefined
  history.value = null
}

function togglePause() {
  if (history.value === null) history.value = [log.value]
  else {
    resume()
    emit('clearLine')
  }
}

function selectChannel(nextChannel: LogChannel) {
  if (channel.value === nextChannel) return
  channel.value = nextChannel
  resume()
  emit('clearLine')
}

onMounted(scrollToEnd)
onBeforeUnmount(() => request?.abort())
watch([channel, log, history], scrollToEnd, { flush: 'post' })
watch([() => props.line, () => props.lineChannel], ([line, targetChannel], [previousLine]) => {
  if (line) {
    const nextChannel = targetChannel ?? 'stdout'
    if (channel.value !== nextChannel) {
      channel.value = nextChannel
      resume()
    }
    lineInput.value = String(line)
    void loadLine(line)
  } else if (previousLine) {
    lineInput.value = ''
    resume()
  }
}, { immediate: true })
</script>

<template>
  <section class="panel">
    <div class="page-heading">
      <h2>Лог расчёта</h2>
      <div class="button-group">
        <Button v-for="item in channels" :key="item" :label="item" size="small"
          :severity="channel === item ? 'primary' : 'secondary'" :aria-pressed="channel === item"
          @click="selectChannel(item)" />
        <Button class="log-pause" :label="history === null ? 'Пауза' : 'К последним строкам'"
          size="small" severity="secondary" @click="togglePause" />
      </div>
    </div>
    <form class="log-line-form" @submit.prevent="submitLine">
      <label for="log-line">Номер строки</label>
      <InputText id="log-line" v-model="lineInput" inputmode="numeric" size="small" :invalid="!!lineInputError"
        :aria-describedby="lineInputError ? 'log-line-error' : undefined" @input="lineInputError = ''" />
      <Button type="submit" label="Перейти" size="small" severity="secondary" />
      <small v-if="lineInputError" id="log-line-error" role="alert">{{ lineInputError }}</small>
    </form>
    <pre ref="pane" class="log-output live-log" role="region" :aria-label="`Лог ${channel}`" tabindex="0"
      :aria-busy="loading" @scroll.passive="onScroll"><template v-if="visiblePages.some(page => page.text)"><span
      v-for="page in visiblePages" :key="page.start" :data-log-start="page.start">{{ page.highlight
        ? page.text.slice(0, page.highlight.start) : page.text }}<template v-if="page.highlight"><mark>{{
          page.text.slice(page.highlight.start, page.highlight.end) }}</mark>{{ page.text.slice(page.highlight.end)
        }}</template></span></template><template
      v-else>Ожидание вывода…</template></pre>
    <div v-if="logError" class="error-message" role="status">
      {{ logError.message }}
      <Button v-if="logError.retry" label="Повторить загрузку" size="small" severity="secondary" @click="logError.retry()" />
    </div>
  </section>
</template>

<style scoped>
.live-log { height: clamp(260px, 55vh, 520px); overflow-anchor: none; }
.log-pause { min-inline-size: 11rem; }
.log-line-form { display: flex; align-items: center; flex-wrap: wrap; gap: .5rem; }
.log-line-form input { width: 9rem; }
.live-log mark { background: var(--p-orca-accent-soft); color: var(--p-orca-accent-hover); }
.live-log mark:empty::before { content: ' '; }
</style>
