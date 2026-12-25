# Specification Quality Checklist: Файловое хранение проектов и расчётов ORCA

**Purpose** — Проверить полноту спецификации перед планированием.

**Created** — 2026-12-25

**Feature** — [Спецификация файлового хранения](../spec.md)

## Content Quality

- [x] No implementation details (languages, frameworks, APIs)
- [x] Focused on user value and business needs
- [x] Written for non-technical stakeholders
- [x] All mandatory sections completed

## Requirement Completeness

- [x] No [NEEDS CLARIFICATION] markers remain
- [x] Requirements are testable and unambiguous
- [x] Success criteria are measurable
- [x] Success criteria are technology-agnostic (no implementation details)
- [x] All acceptance scenarios are defined
- [x] Edge cases are identified
- [x] Scope is clearly bounded
- [x] Dependencies and assumptions identified

## Feature Readiness

- [x] All functional requirements have clear acceptance criteria
- [x] User scenarios cover primary flows
- [x] Feature meets measurable outcomes defined in Success Criteria
- [x] No implementation details leak into specification

## Notes

- История 1 проверяет хранение и распознавание проектов, расчётов и попыток, а также отображение текущей очереди и сведений о компьютерах завершённых попыток (FR-001–FR-005, SC-001).
- История 2 и граничные случаи покрывают изменение путей только в черновике, защиту зафиксированных входов и файлов попыток, удаление и конфликты (FR-006–FR-008, FR-011, SC-003). Архивирование целого проекта, отдельного расчёта и скачивание покрыты в истории 3 (FR-008–FR-011, SC-002 и SC-003).
- Истории 1 и 2 покрывают служебный файл, продолжение загрузки после переименования, копирование зависимых файлов и восстановление файлов и базы (FR-001, FR-012–FR-014, SC-004–SC-005).
- Сценарии 1.1 и 1.8–1.10 проверяют общий список содержимого, переходы по пути, возврат из карточки, скачивание файла, создание подпроекта, фильтр и восстановление навигации после ошибки. Сценарий 3.8 проверяет тот же способ навигации в архиве и различение одноимённых ветвей (FR-003, FR-009, SC-006).
- История 4 проверяет создание расчёта в открытом проекте, операции из списка, работу с входами и попытками в карточке и поиск в отдельной таблице (FR-015, SC-007). Контроль с одноимёнными проектами проверяет привязку операций к выбранному пути.
