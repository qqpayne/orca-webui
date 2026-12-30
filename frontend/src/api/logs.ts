import { api } from './client'

export type LogChannel = 'stdout' | 'stderr'

export interface LogRange { start: number; end: number; complete: boolean }
export interface LogSlice extends LogRange { text: string; highlight?: { start: number; end: number } }

export const emptyLog: LogSlice = { start: 0, end: 0, complete: true, text: '' }

export function parseLogLine(value: unknown): number | null {
  if (typeof value !== 'string' || !/^\d+$/.test(value)) return null
  const line = Number(value)
  return Number.isSafeInteger(line) && line > 0 ? line : null
}

export async function getLogPage(attemptId: string, channel: LogChannel, offset: number,
  limit: number, signal: AbortSignal, options: { tail?: boolean; line?: number } = {}) {
  const query = new URLSearchParams({ offset: String(offset), limit_bytes: String(limit) })
  if (options.tail) query.set('tail', 'true')
  if (options.line !== undefined) query.set('line', String(options.line))
  const result = await api<{
    data_base64: string; next_offset: number; committed_offset: number; final: boolean; line_offset?: number
  }>(
    `/attempts/${attemptId}/logs/${channel}?${query}`, { signal })
  const binary = atob(result.data_base64)
  const bytes = new Uint8Array(binary.length)
  for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index)
  return { bytes, end: result.next_offset, committed: result.committed_offset, sealed: result.final,
    final: result.final && result.next_offset === result.committed_offset, lineOffset: result.line_offset }
}

export function decodeLogSlice(bytes: Uint8Array, end: number, complete: boolean, lineOffset?: number): LogSlice {
  const start = end - bytes.length
  let skip = 0
  // A byte range can start inside a UTF-8 character. The preceding range will include it in full.
  if (start > 0) {
    while (skip < bytes.length && (bytes[skip] & 0xc0) === 0x80) skip++
  }
  const decoder = new TextDecoder('utf-8', { ignoreBOM: start > 0 })
  const text = decoder.decode(bytes.subarray(skip), { stream: !complete })
  const slice: LogSlice = { start: start + skip, end, complete, text }
  if (lineOffset !== undefined && lineOffset >= slice.start && lineOffset < end) {
    const from = new TextDecoder('utf-8', { ignoreBOM: start > 0 }).decode(bytes.subarray(skip, lineOffset - start)).length
    const newline = text.indexOf('\n', from)
    const to = newline === -1 ? text.length : newline
    slice.highlight = { start: from, end: text[to - 1] === '\r' ? to - 1 : to }
  }
  return slice
}

export function decodeLogWindow(bytes: Uint8Array, end: number, committed: number, sealed: boolean,
  lineOffset?: number): LogSlice {
  if (end === committed) return decodeLogSlice(bytes, end, sealed, lineOffset)
  // Use the final byte as lookahead and leave any character that crosses this cut for the next page.
  let cut = bytes.length - 1
  const boundary = Math.max(1, cut - 3)
  while (cut > boundary && (bytes[cut] & 0xc0) === 0x80) cut--
  return decodeLogSlice(bytes.subarray(0, cut), end - (bytes.length - cut), true, lineOffset)
}
