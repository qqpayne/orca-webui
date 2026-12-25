import { api } from './client'

export interface Page<T> {
  items: T[]
  next_cursor: string | null
}
export interface Project {
  id: string
  name: string
  description: string | null
  job_count: number
  parent_id?: string | null
  relative_path?: string | null
  revision?: number
  archived?: boolean
  virtual?: boolean
}
interface ContentsEntity {
  id: string
  name: string
  relative_path?: string
  revision: number
  source: 'filesystem' | 'legacy'
}
export interface FolderRow extends ContentsEntity { kind: 'project'; virtual: boolean; job_count: number; subproject_count: number }
export type ProjectPathItem = Pick<FolderRow, 'id' | 'name' | 'virtual' | 'source'>
export interface JobRow extends ContentsEntity { kind: 'job'; state: string; updated_at: string }
export interface FileRow { kind: 'file'; name: string; relative_path: string }
export type ContentsRow = FolderRow | JobRow | FileRow
export interface FolderContents extends Page<ContentsRow> {
  archived: boolean
  folder: FolderRow | null
  ancestors: FolderRow[]
  has_children: boolean
}
export { computers, type Computer } from './computers'
export interface DependencyItem { source_job_id: string; source_path: string; target_path: string }
export interface Dependency extends Omit<DependencyItem, 'source_job_id'> { id: string; source_job_id: string | null; source_job_uuid: string; source_job_label: string; canonical_target_path: string }
export interface BlockReason { source_job_id: string; source_path: string; code: string; message: string }
export interface Provenance { source_job_uuid: string; source_attempt_uuid: string; source_path: string; source_digest: string }
export interface FileEntry { id: string; relative_path: string; size_bytes: number; sha256: string; kind: string; provenance?: Provenance }
export interface Transfer { transfer_id: string; client_transfer_id: string; relative_path: string; size_bytes: number
  sha256: string; committed_offset: number; state: string; published_revision: number | null
  expected_revision?: number | null; filesystem?: boolean }
export interface InputInfo { revision: number; main_input_path: string | null; frozen: boolean
  uploaded_entries: FileEntry[]; prepared_entries: FileEntry[] | null; pending_transfers: Transfer[]; dependencies: Dependency[] }
export interface Attempt {
  id: string; number: number; job_id: string; state: string; computer_id: string; orca_version: string | null; stop_pending: boolean
  started_at: string | null; finalized_at: string | null; technical_status: string | null
  resources: { nprocs: number | null; memory_budget_mib: number | null; maxcore_mib: number | null }
}
export interface FinalMetric { kind: string; value: number; unit: string | null; stage: string }
export interface Job {
  id: string; title: string; project_id: string | null; project_name: string; state: string
  relative_path?: string | null; archived?: boolean; storage_reason?: string | null
  revision: number; computer_id: string | null; main_input_path: string | null; latest_attempt_id: string | null
  author: { id: string; username: string } | null; created_at: string; updated_at: string; attempts: Attempt[]
  queue_position: number | null; stop_pending: boolean; archived_at: string | null; dependencies: Dependency[]; block_reason: BlockReason | null
  final_metrics: FinalMetric[]; termination_reason: string | null; finalized_at: string | null; started_at: string | null; process_finished_at: string | null; elapsed_seconds: number | null
}
export interface JobDetail extends Job {
  project_path: ProjectPathItem[]
}
const statusLabels: Record<string, string> = {
  draft: 'Черновик', queued: 'В очереди', waiting_dependency: 'Ожидание зависимостей', blocked: 'Заблокирован',
  reserved: 'Назначен', preparing: 'Подготовка', launch_authorized: 'Разрешён запуск', running: 'Выполняется',
  transferring_results: 'Передача результатов', uploading: 'Передача результатов', succeeded: 'Завершён',
  failed: 'Ошибка', interrupted: 'Прерван', cancelled: 'Отменён',
}
export function statusLabel(state: string) { return statusLabels[state] ?? state }
export function bytesLabel(bytes: number) {
  if (bytes < 1024) return `${bytes} Б`
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} КиБ`
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} МиБ`
  return `${(bytes / 1024 ** 3).toFixed(1)} ГиБ`
}
export function body(method: string, data: unknown): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }
}
export const projects = (parameters = new URLSearchParams(), signal?: AbortSignal) => api<Page<Project>>('/projects?' + parameters, { signal })
export const projectContents = (parameters: URLSearchParams, signal: AbortSignal) =>
  api<FolderContents>('/projects/contents?' + parameters, { signal })
export const projectFileUrl = (name: string, folder?: string, archived = false) => {
  const parameters = new URLSearchParams({ name })
  if (folder) parameters.set('parent_id', folder)
  if (archived) parameters.set('archived', 'true')
  return '/api/v1/projects/file?' + parameters
}
export async function allProjects(): Promise<Project[]> {
  const rows: Project[] = []
  const pending: (string | null)[] = [null]
  while (pending.length) {
    const parent = pending.pop()
    let cursor: string | null = null
    do {
      const query = new URLSearchParams({ limit: '200' })
      if (parent) query.set('parent_id', parent)
      if (cursor) query.set('cursor', cursor)
      const result = await projects(query)
      rows.push(...result.items)
      pending.push(...result.items.filter(project => project.relative_path).map(project => project.id))
      cursor = result.next_cursor
    } while (cursor)
  }
  return rows
}
export const jobs = (parameters = new URLSearchParams(), signal?: AbortSignal) => api<Page<Job>>('/jobs?' + parameters, { signal })
export const getJob = (id: string, signal?: AbortSignal) => api<JobDetail>(`/jobs/${id}`, { signal })
export const getInput = (id: string) => api<InputInfo>(`/jobs/${id}/input`)
export const createProject = (name: string, description: string, parent_id?: string) =>
  api<Project>('/projects', body('POST', { name, description, parent_id }))
export const renameProject = (project: FolderRow, name: string) =>
  api<Project>(`/projects/${project.id}`, body('PATCH', { revision: project.revision, name }))
export const createJob = (project_id: string, title: string) => api<Job>('/jobs', body('POST', { project_id, title }))
export const patchDraft = (id: string, revision: number, values: Partial<Pick<Job, 'title'|'computer_id'|'main_input_path'>>) =>
  api<Job>(`/jobs/${id}/draft`, body('PATCH', { revision, ...values }))
export const submitJob = (id: string, revision: number, computer_id: string) => api<Job>(`/jobs/${id}/submit`, body('POST', { revision, computer_id }))
export const inputFileUrl = (id: string, entry: string) => `/api/v1/jobs/${id}/input/files/${entry}`

export const inputPathUrl = (id: string, path: string) => `/api/v1/jobs/${id}/input/files?relative_path=${encodeURIComponent(path)}`
export const moveInputFile = (id: string, relative_path: string, new_relative_path: string, revision: number) =>
  api<{ relative_path: string; revision: number }>(`/jobs/${id}/input/files`, body('PATCH', { relative_path, new_relative_path, revision }))
export const deleteInputFile = (id: string, path: string, revision: number) =>
  api<{ revision: number }>(`/jobs/${id}/input/files?relative_path=${encodeURIComponent(path)}`, body('DELETE', { revision }))
export const archiveProject = (project: Pick<Project, 'id' | 'revision'>, archived: boolean) =>
  api<Project>(`/projects/${project.id}/archive`, body('POST', { revision: project.revision, archived }))
export const deleteProject = (project: Pick<Project, 'id' | 'revision'>) =>
  api<void>(`/projects/${project.id}`, body('DELETE', { revision: project.revision, confirm: true }))
export const treeDownloadUrl = (kind: 'jobs' | 'projects', id: string) => `/api/v1/${kind}/${id}/download`

export const retryJob = (job: Job) => api<Job>(`/jobs/${job.id}/retry`, body('POST', { revision: job.revision }))

export const replaceDependencies = (id: string, revision: number, items: DependencyItem[]) => api<Job>(`/jobs/${id}/dependencies`, body('PUT', { revision, items }))

export const archiveJob = (job: Pick<Job, 'id' | 'revision'>, archived: boolean) =>
  api<Job>(`/jobs/${job.id}/archive`, body('POST', { revision: job.revision, archived }))
export const deleteJob = (job: Pick<Job, 'id' | 'revision'>) =>
  api<void>(`/jobs/${job.id}`, body('DELETE', { revision: job.revision, confirm: true }))
