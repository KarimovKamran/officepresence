# OfficePresence

Клиент-серверное приложение для учёта времени, которое сотрудники физически проводят
в офисе. Клиенты — Windows (рабочие станции), сервер — **CentOS 10** (Linux).

Третья итерация: вместо еженедельной автоматической выгрузки на SMB-папку теперь есть
**веб-дашборд** — страница "кто сейчас в офисе" и страница отчётов, где отчёт за любой
период формируется и скачивается сразу по кнопке. Автоматической записи на SMB больше
нет вообще.

## Как это работает

1. **Клиент** (`client/client_agent.py`, Windows) каждые `interval_minutes` минут
   узнаёт, кто сейчас интерактивно залогинен на машине (через Terminal Services API,
   `pywin32`/`win32ts` — не через обычный "текущий пользователь", потому что клиент
   обычно работает как служба под LocalSystem, а не под учёткой сотрудника), и
   отправляет один UDP-пакет `{host, user, domain, ts}` на сервер.
2. Отправка — **fire-and-forget**: клиенту всё равно, дошёл пакет или нет. Именно в
   этом и есть механизм определения "в офисе / не в офисе" — сервер разворачивается
   **внутри офисной сети**, без проброса порта наружу и без NAT. Если ноутбук
   сотрудника сейчас дома — пакет просто никуда не доходит, и это нормально, не ошибка.
3. **Сервер-слушатель** (`server/listener_service.py`, CentOS) слушает UDP-порт и
   пишет каждый валидный пакет в локальную SQLite-базу.
4. **Веб-дашборд** (`server/webapp.py`, тот же CentOS, отдельный процесс через
   gunicorn) читает ту же базу и показывает:
   - `/` — кто сейчас в офисе (последний пакет пришёл недавно) и сколько часов набрал
     сегодня каждый пользователь;
   - `/reports` — форма "с какого по какой день" → кнопка "Сформировать и скачать",
     отдаёт `.xlsx` сразу в браузер, плюс список ранее сформированных отчётов для
     повторного скачивания.

Отчёт также можно собрать из командной строки (`server/report_cli.py`) — то же самое,
но без браузера, например для разового экспорта по SSH.

## Как считаются часы и периоды

Прямого события "пришёл/ушёл" нет — есть только "удары пульса" каждые
`interval_minutes` минут. Присутствие восстанавливается так: подряд идущие пакеты от
одного пользователя считаются одним непрерывным периодом, пока разрыв между ними не
превышает `pause_threshold_minutes` (по умолчанию 15 минут — с запасом на один
пропущенный пакет). Как только разрыв больше — это перерыв, начинается новый период.
Конец периода = время последнего пакета + один интервал (человек продолжал бы слать
пакеты каждые 5 минут, а раз следующий не пришёл — ушёл где-то в течение следующих 5
минут).

Отчёт (`.xlsx`) содержит три листа: "Итоги" (часы по дням + сумма за период), "Периоды"
(с какого по какое время шла работа и где были перерывы) и "Все события" (сырой лог для
аудита). Дашборд использует ту же самую логику подсчёта для "часов сегодня", так что
цифры в реальном времени и в отчёте никогда не разойдутся.

## Структура репозитория

```
common/packet.py         — формат UDP-пакета + опциональная HMAC-подпись
client/                  — Windows-клиент (без изменений с прошлой версии)
  client_agent.py
  wts_sessions.py
  config.json
server/                  — CentOS
  listener_service.py     — приём UDP-пакетов → SQLite (systemd-служба №1)
  webapp.py                — Flask-приложение: дашборд + отчёты
  wsgi.py                   — точка входа для gunicorn (systemd-служба №2)
  hash_password.py          — генерация admin_password_hash для config.json
  udp_listener.py
  report.py                 — периоды/паузы + сборка .xlsx (openpyxl)
  report_cli.py              — отчёт по запросу из консоли
  db.py                       — SQLite: хранение и выборка событий
  settings.py                  — загрузка config.json
  templates/, static/           — HTML/CSS дашборда
  config.json
deploy/
  install-client.ps1, uninstall-client.ps1, build-client.ps1   — Windows-клиент
  gpo/
    Deploy-OfficePresenceClient.ps1   — обёртка для GPO computer startup script
  centos/
    install.sh, uninstall.sh
    officepresence-listener.service, officepresence-web.service
requirements-server.txt   — для CentOS (Flask, gunicorn, openpyxl)
requirements-client.txt   — для Windows (pywin32)
```

## Настройка `server/config.json`

| Ключ | Назначение |
|---|---|
| `udp_port` | Порт, который слушает `listener_service.py` |
| `interval_minutes` | Должен совпадать с клиентами |
| `pause_threshold_minutes` | Разрыв между пакетами, начиная с которого это перерыв (по умолчанию 15) |
| `shared_secret` | Должен совпадать с клиентами, если там задан (см. "Безопасность") |
| `timezone` | IANA-имя часового пояса для дней/времени в отчёте и на дашборде (по умолчанию `Europe/Moscow`) |
| `online_threshold_minutes` | Насколько свежим должен быть последний пакет, чтобы дашборд считал пользователя "в офисе сейчас" (по умолчанию 10 = 2× интервала) |
| `database_path` | Путь к SQLite-файлу |
| `log_file` | Журнал `listener_service.py` |
| `local_output_folder` | Куда сохраняются сформированные отчёты (и дашбордом, и CLI) |
| `excluded_host_patterns` | Список имён компьютеров (можно с `*`/`?`, регистр не важен), которые нужно исключить из отчётов и со страницы присутствия — по умолчанию `["WS-RDP*", "WS-EX*"]` |
| `web_host` / `web_port` | Только для информации/справки — реальный адрес и порт задаются в `officepresence-web.service` (gunicorn `--bind`), см. ниже |
| `web_secret_key` | Секрет Flask-сессии. Сгенерировать: `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `admin_username` | Логин для входа на дашборд |
| `admin_password_hash` | Хеш пароля. Сгенерировать: `python -m server.hash_password` |

Без заполненных `web_secret_key` и `admin_password_hash` веб-приложение отказывается
стартовать (явная ошибка при запуске, а не тихий проход с паролём по умолчанию).

### Исключение терминальных/общих компьютеров (`excluded_host_patterns`)

Компьютеры вроде терминального сервера (RDP) или Exchange-сервера часто разделяются
между многими сотрудниками — вход туда по RDP не означает, что человек физически в
офисе, и учитывать такие сессии как "присутствие" было бы неверно.

`excluded_host_patterns` — список glob-паттернов (`*` — любая подстрока, `?` — один
символ), которые сравниваются с именем компьютера без учёта регистра. По умолчанию:

```json
"excluded_host_patterns": ["WS-RDP*", "WS-EX*"]
```

Это исключает `WS-RDP01`, `ws-rdp-07`, `WS-EX02` и т. п. из:

- страницы "кто сейчас в офисе" (дашборд, `/`);
- любого сформированного отчёта (`.xlsx`, через дашборд или `report_cli.py`).

Важно: исключение работает только на уровне чтения — сырые пакеты с этих компьютеров
по-прежнему сохраняются в базе как есть (`insert()` их не трогает), просто не
показываются в отчётах и на дашборде. Если позже понадобится включить компьютер
обратно, достаточно убрать/сузить паттерн в `config.json` и перезапустить
`officepresence-web.service` (и `officepresence-listener.service`, если меняли — хотя
для листенера это поле не используется) — вся уже накопленная история сразу же
станет видна, ничего пересчитывать не нужно.

### Клиент — `client/config.json`

Не изменился: `server_host` (адрес сервера CentOS), `server_port`, `interval_minutes`,
`shared_secret`, `log_file`.

## Развёртывание на CentOS 10

```bash
# на сервере, из корня репозитория
sudo TRUSTED_SUBNET=10.10.0.0/16 WEB_ALLOWED_SUBNET=10.10.1.0/24 ./deploy/centos/install.sh
```

Скрипт (`deploy/centos/install.sh`):
1. копирует код в `/opt/officepresence` (если запущен не оттуда);
2. создаёт системного пользователя `officepresence` (без входа в систему);
3. создаёт `/var/lib/officepresence` (база + отчёты) и `/var/log/officepresence`;
4. ставит venv и `requirements-server.txt`;
5. устанавливает и запускает systemd-службу `officepresence-listener`;
6. открывает в firewalld UDP `5140` только с `TRUSTED_SUBNET` и TCP `8080` только с
   `WEB_ALLOWED_SUBNET`;
7. если `web_secret_key`/`admin_password_hash` ещё не заполнены — **не** запускает
   `officepresence-web`, а печатает, что именно нужно заполнить.

После первого запуска:

```bash
cd /opt/officepresence
python3 -c "import secrets; print(secrets.token_hex(32))"   # -> web_secret_key
venv/bin/python -m server.hash_password                     # -> admin_password_hash
# оба значения вписать в server/config.json, затем:
sudo systemctl enable --now officepresence-web.service
```

Дашборд будет на `http://<адрес-сервера>:8080/`.

`TRUSTED_SUBNET` — офисная (и, если нужно, VPN) сеть, из которой Windows-клиенты шлют
heartbeat. `WEB_ALLOWED_SUBNET` — кому разрешено открывать сам дашборд (обычно уже
сеть/VPN самого IT-отдела, а не всех сотрудников). Скрипт идемпотентен — можно
перезапускать после обновления кода (`git pull` / повторный `rsync` в `/opt/officepresence`,
затем `sudo ./deploy/centos/install.sh` снова).

Изменить порт веб-дашборда: поменять `--bind` в
`/etc/systemd/system/officepresence-web.service`, `web_port` в `config.json` (для
справки) и правило firewalld, затем `systemctl daemon-reload && systemctl restart
officepresence-web`.

Логи: `journalctl -u officepresence-listener -f` и `journalctl -u officepresence-web -f`,
плюс файл из `log_file` для слушателя.

**SELinux** (CentOS по умолчанию в enforcing): обычный systemd-сервис на непривилегированных
портах (5140, 8080) обычно не требует отдельной политики. Если служба не поднимается —
смотрите `journalctl -u <service>` и `ausearch -m avc -ts recent`.

### Клиент — на каждой рабочей станции Windows

Без изменений: `deploy/install-client.ps1` (через NSSM) или сборка `.exe` через
`deploy/build-client.ps1` и раскатка через GPO/SCCM. См. `client/config.json` —
`server_host` должен указывать на новый CentOS-сервер. Подробный пошаговый разбор
сборки и раскатки через GPO — в следующем разделе.

## Массовое развёртывание клиента через GPO

Три шага: один раз собрать `.exe`, один раз положить пакет туда, откуда его увидят все
компьютеры домена, и один раз создать GPO с компьютерным startup-скриптом, который сам
себя ставит и обновляет.

### 1. Собрать `OfficePresenceClient.exe`

Только на Windows-машине (сборка использует `pywin32`, поэтому не на самом CentOS-сервере) —
подойдёт ваш обычный админский ПК или отдельная build-VM с Python 3.11+:

```powershell
cd OfficePresencePy
pip install -r requirements-client.txt
pip install pyinstaller

# сначала пропишите реальные значения в client\config.json:
#   server_host      -> адрес/имя CentOS-сервера
#   interval_minutes  -> 5 (или как договорились)
#   shared_secret      -> если используете подпись пакетов, тот же секрет, что в server\config.json

.\deploy\build-client.ps1
```

На выходе — `dist\OfficePresenceClient.exe`.

### 2. Собрать пакет для раздачи

В одну папку кладём: `OfficePresenceClient.exe`, отредактированный `client\config.json`,
`deploy\install-client.ps1` и `nssm.exe` (скачайте один раз с https://nssm.cc/download —
в песочнице, где собирался этот проект, скачать его для вас было нельзя из-за сетевых
ограничений, так что этот шаг только на вашей стороне).

### 3. Разместить пакет там, где его достанут все компьютеры домена

Проще всего — прямо в SYSVOL, он и так реплицируется на все контроллеры домена и
доступен любому компьютеру домена без дополнительных прав на шару:

```
\\wsp.local\SYSVOL\wsp.local\scripts\OfficePresenceClient\
    OfficePresenceClient.exe
    config.json
    install-client.ps1
    nssm.exe
```

(Альтернатива — обычная файловая шара с правом чтения для "Domain Computers", если не
хочется класть это в SYSVOL.)

### 4. Скрипт-обёртка для GPO

`deploy/gpo/Deploy-OfficePresenceClient.ps1` — уже готов: копирует пакет из SYSVOL
локально на компьютер (`C:\Program Files\OfficePresence\Client`) и запускает
`install-client.ps1`. Идемпотентен: на каждой следующей загрузке проверяет версию по
метке `.deployed-version` и, если ничего не изменилось, сразу выходит — не создаёт
лишней нагрузки при обычной загрузке компьютера. Когда пересобираете клиент заново
(новый `.exe` или конфиг), увеличьте `$PackageVersion` в начале скрипта — и все машины
подтянут обновление на следующей перезагрузке.

Перед использованием поправьте в скрипте `$SourceRoot` под свой путь из шага 3.

### 5. Создать сам GPO

1. `gpmc.msc` → правой кнопкой на нужном OU с компьютерами → *Create a GPO in this domain, and Link it here* → назвать, например, "Deploy - OfficePresence Client".
2. Edit → **Computer Configuration → Policies → Windows Settings → Scripts (Startup/Shutdown) → Startup**.
3. Вкладка **PowerShell Scripts** → *Add* → указать путь к `Deploy-OfficePresenceClient.ps1` (можно выбрать файл из своей шары — GPO сам скопирует его в
   `SYSVOL\<домен>\Policies\{GUID}\Machine\Scripts\Startup\`).
4. Это компьютерный (не пользовательский) скрипт — выполняется под SYSTEM ещё до входа
   пользователя, поэтому прав на установку службы через NSSM хватает без доп. настроек.
5. Если в домене нигде раньше не разрешали выполнение PowerShell-скриптов, проверьте
   политику **Computer Configuration → Administrative Templates → Windows Components →
   Windows PowerShell → Turn on Script Execution** (поставить "Allow all scripts" или
   "Allow local scripts and remote signed scripts") — иначе скрипт может тихо не
   запуститься.
6. Сначала привяжите GPO не ко всему OU, а к тестовой группе безопасности (Security
   Filtering) с одним-двумя пилотными компьютерами. Убедившись, что всё работает,
   расширяйте на весь OU.

### 6. Проверка

На пилотной машине (или `gpupdate /force` + перезагрузка, поскольку это computer startup script, применяется на загрузке):

```powershell
Get-Service OfficePresenceClient
Get-Content 'C:\ProgramData\OfficePresence\logs\gpo-deploy.log' -Tail 20
Get-Content 'C:\ProgramData\OfficePresence\logs\client-service-stdout.log' -Tail 20
```

Служба должна быть `Running`, а в логе клиента — периодические записи об отправке
heartbeat (либо об ошибке отправки, если компьютер в этот момент не в офисной сети —
это нормально, см. раздел "Безопасность и ограничения").

## Отчёт по запросу

- **Через браузер**: `/reports` → выбрать период (или пресет "Сегодня" / "Эта неделя" /
  "Последние 7 дней" / "Последние 30 дней") → "Сформировать и скачать".
- **Из консоли** (на самом сервере, для скриптов/cron):
  ```bash
  cd /opt/officepresence
  venv/bin/python -m server.report_cli --from 2026-09-01 --to 2026-09-08
  venv/bin/python -m server.report_cli --days 30 --output-dir /tmp/out
  ```

Оба способа читают ту же самую живую базу (SQLite в режиме WAL позволяет читать во
время записи), поэтому останавливать `officepresence-listener` для этого не нужно.

## Безопасность и ограничения (важно прочитать)

- **Дашборд закрыт логином** (один администраторский аккаунт, пароль хранится только
  как хеш). Для чего-то серьёзнее — вынести за корпоративный SSO/reverse-proxy с TLS
  (nginx перед gunicorn), особенно если WEB_ALLOWED_SUBNET шире, чем хотелось бы.
  Из коробки соединение — обычный HTTP; на масштаб одной юрфирмы во внутренней сети
  это часто приемлемо, но если требуется HTTPS — добавьте nginx/Caddy как
  reverse-proxy перед gunicorn (не входит в этот комплект).
- **UDP не аутентифицирован по своей природе.** Любая машина в той же сети может
  прислать пакет с произвольным именем пользователя/компьютера. `shared_secret`
  добавляет HMAC-подпись поверх пакета — защита от случайного/примитивного спуфинга,
  не от целенаправленного обхода (секрет лежит в конфиге клиента открытым текстом).
- Модель "доступность сервера = присутствие в офисе" работает, только если сервер
  физически недостижим извне офисной сети/VPN (тот же UDP-порт, что и раньше, просто
  теперь на Linux-машине).
- Часы — оценка по плотности heartbeat'ов, а не точный тайминг прихода/ухода.
- Автоматической отправки куда-либо (в SMB или иначе) больше нет — отчёт нужно
  запросить (через дашборд или CLI). Если нужен регулярный архив — это можно добавить
  как cron-задачу, вызывающую `report_cli.py` (на Linux это тривиально), но по
  умолчанию не настроено.

## Возможные доработки на будущее

- cron-задача на CentOS, кладущая копию отчёта в архивную папку раз в неделю/месяц
  (без SMB — просто локально или, если понадобится, через `smbclient`/`cifs-utils`).
- HTTPS через nginx/Caddy перед gunicorn.
- Более тонкая ролевая модель на дашборде (сейчас один общий администраторский логин).
