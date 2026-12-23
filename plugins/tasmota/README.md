# Tasmota Plugin (UMNI Ecosystem)

Интеграция устройств с прошивкой Tasmota через штатный HTTP JSON API.
MQTT не используется, сторонних зависимостей нет.

## Как работает

- Сканирование: параллельные HTTP-запросы `Status 0` по адресам указанных подсетей
  (по умолчанию — `/24` default-route интерфейса; дополнительные подсети
  перечисляются в `scan_subnets`). Устройство определяется по
  `StatusNET.Mac`, в `external_id` сохраняется MAC.
- Опрос: фоновый поток раз в `poll_interval` секунд запрашивает
  `GET http://<ip>:<port>/cm?cmnd=Status%200` и обновляет сенсоры и `meta`.
- Управление: `GET /cm?cmnd=<команда>`:
  - реле: `Power` / `Power1..N` → `SWITCH`;
  - свет: `Dimmer` → `BRIGHTNESS`, `White` → `BRIGHTNESS`,
    `HSBColor`/`Color`/`Channel` → `COLOR_HEX`, `CT` → `COLOR_TEMP`;
  - телеметрия `StatusSNS` (`Temperature`, `Humidity`, `Pressure`,
    `Illuminance`, `CO2`, `Battery`, `ENERGY`, датчики и т.д.) — read-only сенсоры.

Online/offline выставляется по результатам HTTP-опроса: после `offline_after`
неудачных попыток подряд устройство переводится в offline.

## Установка

1. Установить плагин из репозитория плагинов или скопировать
   `plugins/tasmota` в `plugins/custom/tasmota` backend.
2. Активировать плагин и при необходимости задать конфигурацию:
   - `scan_subnets` — например `192.168.1.0/24` (обязательно, если backend в
     Docker bridge или нужна другая подсеть);
   - `web_username` / `web_password` — если в Tasmota задан `WebPassword`;
   - `poll_interval`, `offline_after`, `request_timeout`.
3. Запустить сканирование: `POST /api/plugins/{plugin_id}/scan`.
4. Зарегистрировать выбранные устройства: `POST /api/plugins/{plugin_id}/devices`
   с `{"external_id": "<MAC>"}`.

## Ограничения

- Только IPv4 и HTTP (порт по умолчанию 80, меняется через `scan_ports`).
- Один набор учётных данных Tasmota на все устройства.
- Zigbee/BLE-устройства за шлюзом Tasmota отдельными устройствами не создаются —
  доступны только поля, которые шлюз отдаёт в `StatusSNS`.
- Опрос периодический (не push); события появляются после очередного `poll_interval`.
- Для сканирования из Docker bridge требуется указать реальную LAN-подсеть в
  `scan_subnets` и убедиться, что контейнер имеет сетевой доступ к устройствам.
