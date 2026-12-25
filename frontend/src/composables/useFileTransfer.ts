import { sha256 } from '@noble/hashes/sha2.js'
import { bytesToHex } from '@noble/hashes/utils.js'
import { api } from '../api/client'
import { body, type FileEntry, type Transfer } from '../api/jobs'

const CHUNK = 4 * 1024 * 1024

async function hashFile(file: File) {
  const hash = sha256.create()
  for (let offset = 0; offset < file.size; offset += CHUNK) {
    hash.update(new Uint8Array(await file.slice(offset, offset + CHUNK).arrayBuffer()))
  }
  return bytesToHex(hash.digest())
}

export async function transferFile(jobId: string, file: File, relativePath: string, revision: number,
                                   pending?: Transfer, onProgress?: (offset: number) => void) {
  const digest = await hashFile(file)
  const base = `/jobs/${jobId}/input/transfers`
  if (pending && (pending.sha256 !== digest || pending.size_bytes !== file.size || pending.relative_path !== relativePath)) {
    throw new Error('Выберите исходный файл с совпадающим размером и SHA-256.')
  }
  let transfer = pending
    ? await api<Transfer>(`${base}/${pending.transfer_id}`)
    : await api<Transfer>(base, body('POST', {
      client_transfer_id: crypto.randomUUID(), revision, relative_path: relativePath, size_bytes: file.size, sha256: digest,
    }))
  const url = `${base}/${transfer.transfer_id}`
  let offset = transfer.committed_offset
  onProgress?.(offset)
  while (offset < file.size) {
    const bytes = new Uint8Array(await file.slice(offset, offset + CHUNK).arrayBuffer())
    const result = await api<{ committed_offset: number }>(url + '/chunks', {
      method: 'PUT', headers: { 'Content-Type': 'application/octet-stream', 'Upload-Offset': String(offset),
        'X-Chunk-SHA256': bytesToHex(sha256(bytes)) },
      body: bytes,
    })
    offset = result.committed_offset
    onProgress?.(offset)
  }
  return api<{ entry: FileEntry; revision: number }>(url + '/complete', body('POST', { revision: transfer.filesystem ? transfer.expected_revision : revision }))
}

export function abandonTransfer(jobId: string, transfer: Transfer, revision: number) {
  return api<{ revision: number; state: string }>(`/jobs/${jobId}/input/transfers/${transfer.transfer_id}`, body('DELETE', { revision, confirm: true }))
}
