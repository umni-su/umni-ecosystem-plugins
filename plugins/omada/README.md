# TP-Link Omada Plugin (UMNI Ecosystem)

Интеграция контроллера TP-Link Omada через **Omada Open API (Organization Level)**
для UMNI Server. Плагин работает по HTTP API контроллера: сканирует принятые
устройства (точки доступа, коммутаторы, шлюзы), опрашивает показатели и
управляет устройствами (кнопка поиска `Locate`, перезагрузка).

## Как это работает

- **Сканирование** (`POST /api/plugins/{plugin_id}/scan`): получает список сайтов
  организации и принятые устройства (`GET /sites/{siteId}/devices`), при
  включённом `include_clients` — также активных клиентов сети
  (`GET /sites/{siteId}/clients`). В реестр UMNI устройство попадает с
  `external_id` = MAC в формате `AA-BB-CC-DD-EE-FF`; клиенты — с
  `external_id` = `client:<siteId>:<MAC>`. К имени из Omada добавляется
  короткий суффикс MAC (`Office AP (DDEEFF)`), чтобы имена в БД UMNI были
  уникальными.
- **Опрос** — фоновый поток плагина:
  - базовые данные всех зарегистрированных устройств берутся из списка
    устройств сайта (статус, CPU, память, uptime, модель, прошивка, IP);
  - детальные данные AP (`GET /aps/{apMac}` и `GET /aps/{apMac}/radios`) —
    раз в `detail_poll_interval` секунд: CPU/память/uptime, mesh-uplink
    (RSSI, SNR, имя родительской AP), по каждому диапазону (2.4/5/5-2/6 ГГц) —
    канал, мощность TX, макс. скорость, загрузка TX/RX/интерференция/busy;
  - при `include_clients` — список клиентов сайта: сенсоры каждого
    зарегистрированного клиента (уровень сигнала, RSSI, SNR, SSID, AP,
    диапазон, канал, режим Wi-Fi, скорости, IP, uptime, подключение) и
    агрегаты для AP (число клиентов, средний сигнал, средний и худший RSSI);
  - `online`/`offline` берутся из статуса контроллера (`statusCategory`/
    `detailStatus`). Промежуточные состояния (обновление, перезагрузка,
    конфигурирование) и grace-период после команды Reboot не переводят
    устройство в offline. Пропавшее из списка устройство уходит в offline
    после `missing_after` подряд пропусков. Ошибка API/сети статусы не меняет.
- **Команды**:
  - `Locate` — штатная кнопка в карточке устройства вызывает `locate()`:
    плагин отправляет `locateEnable=true`, а через `locate_seconds` (или при
    повторном нажатии) — `locateEnable=false`.
  - `Reboot` — записываемый сенсор-переключатель `control_reboot` («Reboot»)
    в списке сенсоров устройства. При включении плагин вызывает
    `POST /sites/{siteId}/devices/{deviceMac}/reboot`, сразу возвращает
    переключатель в `false` и включает grace-период на время перезагрузки.

## Настройка контроллера

1. В контроллере Omada откройте **Settings → Platform Integration → Open API**
   (в MSP/Global view) и создайте Credential/Application.
   - **API Key (контроллер 6.4+)** — рекомендуется: статический ключ `AK-...`,
     заголовок `Authorization: Bearer AK-...`.
   - **Client mode (контроллер 6.3+)** — Client ID + Client Secret; плагин сам
     получает access token (`POST /openapi/authorize/token`) и обновляет его.
   - Authorization Code для серверной интеграции не используется.
2. Выдайте Credential права (названия зависят от версии контроллера):
   - **Site Devices Page View Only** (6.4) / **Site Device Manager View Only**
     (6.3) — список устройств, AP info, радио;
   - **Site Devices Page Modify** (6.4) / **Site Device Manager Modify**
     (6.3) — `Locate` и `Reboot`;
   - **Site Clients Page View Only** (6.4) / **Site Clients Manager View Only**
     (6.3) — если включён `include_clients`.
3. Скопируйте из окна Credential (кнопка View):
   - **Interface Access Address** — это `base_url` (локально обычно
     `https://<ip>:8043`, для облака — региональный
     `https://<region>-omada-northbound.tplinkcloud.com`);
   - **Omada ID** — это `omadac_id`;
   - **Client ID / Client Secret** или **API Key** — в зависимости от режима.

## Конфигурация

| Поле | По умолчанию | Описание |
|---|---|---|
| `base_url` | — | Адрес Open API контроллера («Interface Access Address») |
| `omadac_id` | — | Omada ID организации |
| `auth_mode` | `client_credentials` | `client_credentials` (6.3+) или `api_key` (6.4+) |
| `client_id` | — | Client ID для режима Client Credentials |
| `client_secret` | — | Client Secret (sensitive) |
| `api_key` | — | API Key `AK-...` (sensitive) |
| `verify_tls` | `false` | Проверять TLS-сертификат (для локального контроллера обычно `false`) |
| `sites` | пусто | ID или имена сайтов через запятую; пусто — все сайты |
| `poll_interval` | `60` | Интервал опроса статусов и базовых сенсоров, сек |
| `detail_poll_interval` | `300` | Интервал опроса AP overview + radios, сек (`0` — отключить) |
| `include_clients` | `false` | Сканировать/опрашивать клиентов как устройства и считать агрегаты для AP |
| `locate_seconds` | `30` | Через сколько секунд гасить `Locate` |
| `missing_after` | `3` | Сколько подряд пропусков опроса до `offline` |
| `request_timeout` | `10` | Таймаут одного HTTP-запроса, сек |

`client_secret` и `api_key` — sensitive-поля: в БД backend они хранятся в
зашифрованном виде (Fernet), в лог и в ответы API плагин их не пишет.

## Сенсоры

**Устройства Omada (AP / switch / gateway):**

- `cpu_util` — загрузка CPU, %; `mem_util` — загрузка памяти, %;
  `uptime` — время работы, сек (у AP приоритет у `uptimeLong` из overview);
- только у AP с беспроводным uplink: `mesh_rssi` (dBm), `mesh_snr` (дБ),
  `mesh_uplink` (имя родительской AP);
- только у AP, по каждому присутствующему диапазону (`radio_2g_*`,
  `radio_5g_*`, `radio_5g2_*`, `radio_6g_*`): канал, ширина канала, мощность TX (dBm),
  макс. скорость TX (Mbit/s), загрузка TX/RX/интерференция/busy (%);
- при `include_clients` у AP: `clients_count`, `clients_signal_avg` (%),
  `clients_rssi_avg` и `clients_rssi_min` (dBm);
- `control_reboot` — writable-переключатель `SWITCH` для команды перезагрузки.

Сенсоры, которых больше нет в ответе API (пропал радио-диапазон, AP стал
проводным, у клиента пропали Wi-Fi-поля), автоматически удаляются.

**Клиенты (при `include_clients`):**

- `network_connection` (Wireless/Wired), `network_ip`, `network_uptime`;
- беспроводные: `signal_level` (%), `signal_rssi` (dBm), `signal_snr` (дБ),
  `network_ssid`, `network_ap`, `network_band`, `network_channel`,
  `network_wifi_mode`, `network_rx_rate` / `network_tx_rate` (Mbit/s);
- проводные: `network_device` (коммутатор/шлюз), `network_port`,
  `network_vlan`.

Метаданные устройства (`meta`) обновляются из API: `site_id`, `site_name`,
`omada_type`, `is_ap`, `model`, `firmware`, `ip`, `mac`, `sn`, `tag_name`,
uplink-поля; для клиентов — `ssid`, `ap_mac`, `ap_name`, `vendor`, `host_name`
и т.п. Для устройств с IP создаётся сетевой интерфейс (`lan` / `wifi`).

## Ограничения

- Нужна версия Omada Controller 6.3.0+ (Open API Organization Level).
- Один плагин — одна организация (один `omadac_id`); для нескольких
  контроллеров ставьте несколько экземпляров плагина с разными конфигами.
- Список устройств/сайтов запрашивается с пагинацией; запросы ограничены
  ~8 запросами/сек (лимит Omada — 10 запросов/сек на организацию).
  При ошибке `-7132` плагин делает паузу и повторяет запрос.
- Проводное управление портами и PoE-коммутаторами, клиентские команды
  (block/reconnect), webhook-события и история 5-минутной статистики в
  v0.1.0 не реализованы.
- Перезагрузка использует writable-сенсор `Reboot` (отдельной нативной
  кнопки reboot в SDK/UI пока нет); `Locate` использует штатный метод
  плагина и кнопку `Locate` в карточке устройства.

## Диагностика

- **`Omada controller URL is not configured` / `Omada ID is not configured`** —
  заполните `base_url` и `omadac_id` из окна Credential.
- **`Invalid Omada Client ID or Client Secret`** — неверные Client ID/Secret
  или выбран не тот режим авторизации.
- **`Omada API key is invalid or expired`** — API Key отозван/истёк или
  Credential отключён в контроллере.
- **`The Omada Credential has insufficient permissions`** — добавьте права
  View Only (и Modify для locate/reboot, Clients View для клиентов).
- **`Cannot connect to Omada controller: ...`** — проверьте адрес/порт,
  доступность контроллера и `verify_tls` (для самоподписанного сертификата
  должно быть `false`).
- **`Omada rate limit exceeded, try again later`** — превышен лимит запросов;
  плагин повторит попытку на следующем цикле, можно увеличить интервалы.
- **Пустой список при скане** — проверьте, что у Credential есть права на
  сайты и устройства, а фильтр `sites` не исключает нужные сайты.

## Разработка и тесты

Плагин не имеет внешних зависимостей (только стандартная библиотека и
`umni_plugin_sdk`). Для локальной проверки скопируйте `plugins/omada` в
`umni-ecosystem-backend/plugins/custom/omada` (dev-копия, gitignored).

Тесты запускаются из корня репозитория (нужен `.venv` backend с установленным
SDK):

```powershell
..\umni-ecosystem-backend\.venv\Scripts\python.exe -m unittest discover -s plugins/omada/tests -v
```

После изменения строк `_()` обновите переводы из каталога плагина:

```powershell
pybabel extract -o l10n/templates/messages.pot .
pybabel update -i l10n/templates/messages.pot -d l10n -D messages
pybabel compile -d l10n -D messages
```
