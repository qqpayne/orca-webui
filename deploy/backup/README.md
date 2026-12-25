# Резервное копирование и восстановление

Управляющий сервер должен иметь Docker Compose, Python 3 и независимое защищённое хранилище резервных копий. Снимок содержит дерево `files/`, дамп PostgreSQL `db.dump`, архив TLS-данных Caddy, конфигурацию с секретами, настройки Compose и сведения об образах. `capture_id` идентифицирует снимок, `volume_id` связывает дерево с базой, а `inventory.json` содержит пути каталогов и контрольные суммы файлов. Доступ к снимкам предоставляется только администраторам. Агенты продолжают локальное исполнение во время остановки приложения, затем возобновляют передачу.

## Настройка и запуск

Создайте `/etc/orca-webui/backup.env` с правами `0600`, например:

```dotenv
ORCA_BACKUP_DIR=/mnt/independent-storage/orca-webui
ORCA_BACKUP_RPO_HOURS=24
COMPOSE_PROJECT_NAME=orca
COMPOSE_ENV_FILES=/opt/orca-webui/.env
```

Укажите фактический проект, env-файл и независимое хранилище. Переносите готовые снимки на зеркало целиком, со скрытыми файлами и пустыми каталогами. Остановите внешние записи в дерево, включая входящую синхронизацию, на время копирования. Вручную выполните из каталога проекта с соответствующим окружением:

```bash
./deploy/backup/backup.sh
./deploy/backup/backup.sh --status
```

Для ежедневного запуска установите `orca-webui-backup.service` и `.timer` в `/etc/systemd/system/`, при необходимости измените абсолютный путь в service. Запустите `systemctl daemon-reload` и `systemctl enable --now orca-webui-backup.timer`. Таймер использует `OnCalendar=daily` и `Persistent=true`. Ручной запуск через `systemctl start orca-webui-backup.service` использует ту же блокировку, конфигурацию и проверку. Для другого расписания задайте systemd override таймера и согласуйте RPO. `backup.sh --status` показывает последний результат, возраст снимка и возвращает ненулевой код при отсутствии успешного снимка, ошибке текущего запуска или превышении RPO. Проверка выполняется после остановки app; при ошибке app запускается обратно и предыдущая проверенная копия сохраняется. Одновременный второй запуск отклоняется.

## Восстановление после сбоя

Подготовьте отдельный Compose-проект с пустой базой, пустым каталогом в `ORCA_FILES_DIR` и новым томом Caddy. Сохраните UUID тома из снимка. Если старые тома доступны, сохраните их отдельно. В `.env` задайте рабочий адрес и параметры базы из выбранного снимка. Для сборки возьмите версию приложения, соответствующую снимку. Выполните из корня проекта, подставив путь из `ORCA_CONFIG`, если он задан в `.env`:

```bash
snapshot=/mnt/independent-storage/orca-webui/snapshot-EXAMPLE
(cd "$snapshot" && sha256sum -c SHA256SUMS)
python3 deploy/backup/inventory.py verify "$snapshot"
install -m 600 "$snapshot/config.toml" deploy/config.toml
docker compose build app migrate
docker compose up -d --wait db
docker compose exec -T db sh -c 'pg_restore --single-transaction --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$snapshot/db.dump"
export ORCA_FILES_DIR=/absolute/path/to/empty/restore-files
mkdir -p "$ORCA_FILES_DIR"
cp -a "$snapshot/files/." "$ORCA_FILES_DIR/"
docker compose run --rm --no-deps -T --entrypoint tar proxy -C /data -xf - < "$snapshot/tls.tar"
docker compose run --rm --no-deps -T migrate
docker compose run --rm --no-deps -T --entrypoint python app -m orca_server.files.verify
```

Остановитесь при первой ошибке. Держите рабочие агенты отключёнными до сверки идентичности, резервирований и подтверждений доставки по [Agent API](../../specs/001-orca-calculation-manager/contracts/agent-api.md#operator-reconciliation-administrative-cli).

После успешной проверки запустите `docker compose up -d --wait app proxy`. Проверьте вход в WebUI, список попыток и доступность их файлов. При физической утрате носителя восстановление ограничено последним успешным снимком и локальными файлами агентов.

## Чтение файловой копии

Каталоги `files/projects/` и `files/archive/` доступны для обычного чтения без сервера. Файлы `.orca-job.json` и `.orca-attempt.json` содержат UUID, статусы и историю. Для репликации используйте отправку проверенных снимков на зеркало и храните хотя бы одну предыдущую версию отдельно.
