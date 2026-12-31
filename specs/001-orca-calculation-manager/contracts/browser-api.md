# Browser API and UI contract — /api/v1

[Data model](../data-model.md) · [Specification](../spec.md) · [Agent API](agent-api.md)

HTTP JSON, except raw chunk/file endpoints. FastAPI Pydantic DTOs generate OpenAPI. The Vue SPA and API use the same origin. The server is authoritative for queues, revisions, permissions and lifecycle. Pagination uses limit (default 50, max 200) and cursor, response {items, next_cursor}. IDs are UUID strings, UTC ISO 8601 timestamps, sizes/offsets in bytes, SHA-256 lowercase hex. Enums are defined in the data model. Errors have {code, message, details?}, 400 invalid input, 401 authentication, 403 authorization/CSRF/unsafe path, 404 missing resource, 409 conflict/stale revision/illegal transition, 413 configured size limit, 422 validation, 503 temporarily unavailable. On 409 return current revisions/state where authorized. All responses exclude credentials and internal filesystem paths.

## Session and project navigation

Cookie session_id (HttpOnly, Secure on HTTPS, SameSite=Lax, Path=/). Mutations use X-CSRF-Token from session response and verified configured public origin (Caddy HTTPS), login also verifies Origin and accepts JSON. Browser client uses same-origin credentials. Unauthenticated routes are session login and health/UI assets, data endpoints need a session.

| Method / path | Request | Success |
| --- | --- | --- |
| POST /session | {username, password}, Origin | 200 {user: {id, username}, csrf_token, expires_at}, Set-Cookie |
| GET /session | cookie | 200 same user/csrf info; 401 if expired |
| DELETE /session | CSRF | 204, session revoked and cookie cleared |
| GET /projects | search?, cursor/limit | 200 paginated {id, name, description, job_count} |
| POST /projects | {name, description?} | 201 project |
| GET /projects/{id} | — | 200 project detail |
| GET /dashboard | — | 200 {active_jobs, counts: {waiting, blocked, completed}, latest_results, computers} |
| GET /computers | — | 200 [{id, name, active, online, last_seen_at, orca_version, configured_cores, configured_memory_mib, cpu_pct, ram_used_bytes, ram_total_bytes, disk_free_bytes, disk_total_bytes, queue_paused, queue_revision, reconciliation_required, reconciliation_reason?, health_message?, observed_at?, active_job, queue_link}] |
| GET /computers/{id} | — | 200 computer detail with queue link |

## Jobs and input drafts

JobSummary {id, title, project_id, project_name, author, created_at, state, revision, computer_id, queue_position, archived_at, latest_attempt_id, block_reason?}. block_reason has source_job_id, source_path, reason code and human-readable details. JobDetail adds main_input_path, dependency list, manifests, stop_pending, attempt summaries, elapsed/status timestamps and final metrics. Job list supports search by name, project filter, state filter and views all / queue / active / completed / archived. Default main list omits archived jobs.

| Method / path | Request | Success |
| --- | --- | --- |
| GET /jobs | project_id?, search?, state?, view?, computer_id?, sort?, cursor/limit | 200 paginated JobSummary |
| POST /jobs | {project_id, title} | 201 draft JobDetail, revision, input manifest ID |
| GET /jobs/{id} | — | 200 JobDetail |
| PATCH /jobs/{id}/draft | {revision, title?, computer_id?, main_input_path?} | 200 current JobDetail, only draft |
| PUT /jobs/{id}/dependencies | {revision, items: [{source_job_id, source_path, target_path}]} | 200 JobDetail, validates full set and acyclicity |
| GET /jobs/{id}/input | — | 200 {revision, main_input_path, frozen, uploaded_entries, prepared_entries?, dependencies, pending_transfers}; entries {id, kind, relative_path, size_bytes, sha256, provenance?} |
| POST /jobs/{id}/input/transfers | {client_transfer_id, revision, relative_path, size_bytes, sha256} | 201/200 {transfer_id, committed_offset, state}; idempotent same metadata |
| GET /jobs/{id}/input/transfers/{transfer_id} | — | 200 {transfer_id, client_transfer_id, relative_path, size_bytes, sha256, committed_offset, expected_revision, state, published_revision?} |
| PUT /jobs/{id}/input/transfers/{transfer_id}/chunks | raw body and chunk headers below | 200 {committed_offset} |
| POST /jobs/{id}/input/transfers/{transfer_id}/complete | {revision} | 200 {entry, revision}, atomically publishes new or replaced input |
| DELETE /jobs/{id}/input/transfers/{transfer_id} | {revision, confirm: true} | 200 {revision, state: abandoned}; only unpublished draft transfer, repeated abandon idempotent, 409 if published or stale revision |
| DELETE /jobs/{id}/input/files/{entry_id} | {revision} | 200 {revision}; draft only |
| GET /jobs/{id}/input/files/{entry_id} | file | 200 streaming download, content length and hash |
| POST /jobs/{id}/submit | {revision, computer_id} | 200 JobDetail, freezes input and dependencies, enqueues |

`sort=created_desc` and `sort=created_asc` order by creation time with a job ID tie-breaker. The jobs table starts with the newest jobs. API callers that omit `sort` keep the existing order by job ID. Pass `next_cursor` back as received with the same sort and filters.

The `state` filter accepts one job state or a comma-separated list of job states. A job must match one of those states and the selected `view`.

Canonical relative_path stored from root; reject absolute paths, drive prefixes, NUL, backslashes and traversal outside root. folder upload preserves selected root and nested paths, per-file transfer. User can edit selected .inp as text in CodeMirror, saves use a new transfer for same path with current revision. A successful upload complete changes revision once. Duplicate completion receipt for same transfer returns original published revision even after newer edits; refresh draft before the next mutation. Conflicting revision preserves prior file and staged upload and permits explicit revalidation/retry after user conflict resolution. Draft mutations are guarded by Job revision, a concurrent submit prevents late file publication. Input response lists pending_transfers (receiving or complete without published_revision) with the same metadata as the transfer status. After reopening a draft, reselect the identical file (size and SHA-256 match), reuse transfer_id and continue at committed_offset. A complete unpublished transfer can be published after explicit revision revalidation. User may explicitly abandon with confirmation. Abandon revokes further chunks/complete and safely removes staging data; published input entries remain unaffected. Job revision and transfer row coordinate create/abandon/complete/submit. Submit requires valid references and no pending transfer. If another user published the file first, abandon returns 409 and refreshes draft. Main .inp is one selected existing regular file. target_path accepted relative to its parent, normalized inside job directory. Source and target may refer to jobs across projects. 422 details identify relevant file reference, missing dependency, cycle, conflicting target or invalid path.

### Chunk transfer (shared with agent)

PUT sends Content-Type: application/octet-stream, Upload-Offset (int64), Content-Length, X-Chunk-SHA256. Default chunk cap 4 MiB, configurable. Server verifies length/hash and ownership, durably appends to expected prefix. Retried already committed bytes must match content exactly; response returns current committed_offset. Gaps/overlap conflicts return 409 {code, details: {committed_offset}}. Partial body not acknowledged. Complete checks full size/hash, finalizes idempotently. A lost response is recovered by GET transfer or same request. Files are fetched by entry ID/authorized scope, never direct server filesystem paths; content disposition attachment except safe bounded text read. Authenticated UI can preview text by bounded chunks, including raw log.

## Queues, lifecycle, archive

Queue response {computer_id, queue_revision, paused, active_attempt?, waiting: [JobSummary ordered by queue_position]}. Active states and blocking reasons are independent of membership in the ordered waiting list. Operations use a shared transaction lock. Response reflects committed state, conflicts show latest revisions.

| Method / path | Request | Success |
| --- | --- | --- |
| GET /computers/{id}/queue | — | 200 Queue |
| PUT /computers/{id}/queue/order | {queue_revision, job_ids: [uuid]} (exact permutation of waiting IDs) | 200 Queue |
| PUT /computers/{id}/queue/pause | {queue_revision, paused} | 200 Queue |
| POST /jobs/{id}/move | {revision, from_queue_revision, to_queue_revision, computer_id, position?} | 200 {job, from_queue, to_queue}; expecting waiting state |
| POST /jobs/{id}/cancel | {revision} | 200 cancelled waiting Job or active Job with stop_pending=true |
| POST /jobs/{id}/retry | {revision} | 200 Job (failed, interrupted, or cancelled; current selected computer; new attempt when reserved) |
| POST /jobs/{id}/archive | {revision, archived: true/false} | 200 Job, terminal states |
| DELETE /jobs/{id} | {revision, confirm: true} | 204 if terminal and no unfinished/noncancelled dependent; 409 with blocking IDs otherwise |

Repeated stop/cancel accepted idempotently when the same operation already applies to the same attempt/outcome; stale or incompatible mutation returns 409. Pausing prevents new assignments, active attempt unaffected. Move retains original and prepared manifests. Retry starts from frozen prepared input and creates next numbered attempt on assignment. Archive is reversible. Delete is explicitly confirmed in UI, checks graph even if hidden dependency exists.

## Attempts, files, output and progress

AttemptSummary {id, number, job_id, computer_id, state, accepted_at, started_at, process_finished_at, finalized_at, orca_version, resources: {nprocs, memory_budget_mib, maxcore_mib}, technical_status, stop_pending}. ResultCheck {key, required, status, evidence, checked_at}. FileEntry {id, kind, relative_path, size_bytes, sha256, provenance?}; provenance {source_job_uuid, source_attempt_uuid, source_path, source_digest}.

| Method / path | Request | Success |
| --- | --- | --- |
| GET /jobs/{id}/attempts | cursor/limit | 200 paginated attempt summaries |
| GET /attempts/{id} | — | 200 summary + checks, provenance, elapsed, last_update, final metrics |
| GET /attempts/{id}/files | — | 200 {prepared_input_entries, result_entries, executed_input_entry?} |
| GET /attempts/{id}/files/{entry_id} | — | 200 streamed authorized file, Content-Length, X-File-SHA256 |
| GET /attempts/{id}/files/{entry_id}/text | offset?, limit_bytes? | 200 {text, next_offset, eof, encoding}; bounded UTF-8 decoding with explicit replacement when invalid |
| GET /attempts/{id}/logs/{channel} | offset?, limit_bytes? | 200 {data_base64, next_offset, committed_offset, final}; raw original bytes decoded incrementally for display, cursor advances by bytes |
| GET /attempts/{id}/progress | node_id? | 200 {tree, active_node_id, block, elapsed_seconds, last_update, final} |

Log reads use the committed prefix. Clients can request a bounded tail by starting at an offset computed from the committed size. The result manifest contains entries for complete downloadable logs. The UI labels partial files available before finalization.

The progress tree mirrors the nodes, IDs and order from `orca-parse`. Each tree node contains `id`, `label`, `open` and `children`. The response includes facts, charts, checks and source line numbers for the selected block. Without a matching `node_id`, the response selects the current block or, if none is open, the latest stage. Progress updates use complete committed stdout lines until the log is sealed.

All attempt and file reads verify job ownership of the entry and use the common user permissions.

## UI routes and interaction contract

| Route | PrimeVue components / behavior | Source requirements |
| --- | --- | --- |
| /login | Login form, clear credential errors | FR-002–003 |
| / | Dashboard cards, active jobs, counts, latest results, computers | FR-042 |
| /jobs | Project selector + create, Job/DataTable, search/filter, all/queue/active/completed/archived views | FR-007–008, FR-043 |
| /jobs/queue?computer=... | Group per computer, row reorder, pause/resume, move/cancel/stop, conflict refresh | FR-018–021, FR-043 |
| /jobs/{id}?tab=summary&attempt=... | Summary, Input (Tree and CodeMirror), Progress (ECharts), Output (escaped log), Files (Tree and download) tabs, selected attempt retained | FR-009–017, FR-035–044 |
| /computers | Computer list/card, online and last seen, resource metrics, active assignment and queue link | FR-006, FR-045 |

Active job poll ~2 s, summary/computers ~5 s (configurable), sequential requests per component and cancelled on route changes. Show stale/last update state on error, refresh after mutation. A dirty text editor is never silently overwritten by background state, explicit save with revision and conflict message. DataTable queue edits submit intended order/version; concurrent users get refreshed authoritative order. Dialog for deletion/stop and any destructive change, reveal blocking reason and all attempt history. No progress percentage for unknown total. UI displays only data received in supported fields; no synthesized chemistry data.

## Deployment interface

GET /health/live reports process liveness. GET /health/ready verifies DB/schema and ability to access configured file root, 503 when unready, no secrets. Caddy serves HTTPS for browser and agent. UI assets/index GET served for known client routes, API errors remain structured JSON. Vite dev proxy forwards /api to backend.
