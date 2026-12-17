# UMNI Ecosystem Plugins

Официальный репозиторий плагинов UMNI Ecosystem.

## Структура

```text
plugins/<plugin_id>/
  plugin.json          # манифест плагина
  <plugin_id>_plugin.py
  classes/ models/ ... # код плагина
  requirements.txt     # опционально
  logo.png             # опционально
  l10n/                # опционально
index.json             # каталог для магазина (обновляется CI)
scripts/release_plugin.py
```

## Разработка плагина

1. Установить SDK в окружение разработки плагина:

   ```bash
   pip install -e ../umni-ecosystem-backend/sdk
   ```

2. Разместить плагин в `plugins/custom/<plugin_id>` backend для локальной проверки
   (папка `plugins/custom` в `.gitignore` backend):

   ```bash
   git clone <this repo> ../umni-ecosystem-plugins
   # скопировать или слинковать plugins/<id> в ../umni-ecosystem-backend/plugins/custom/<id>
   ```

   Плагин должен быть пакетом: используйте относительные импорты внутри плагина
   (`from .classes.module import ...`). Импортировать внутренности backend
   (`classes.*`, `entities.*`, `database.*`) нельзя — плагин работает в отдельном
   процессе и общается с backend только через `umni_plugin_sdk`.

3. Формат `plugin.json`:

   ```json
   {
     "schema": 1,
     "id": "tuya",
     "display_name": "Tuya",
     "version": "1.0.0",
     "description": "Tuya integration",
     "author": "Mikhail Sazanov",
     "url": "https://example.org",
     "entrypoint": "tuya_plugin.py:TuyaPlugin",
     "api_version": 1,
     "requirements": "requirements.txt",
     "tags": ["integration"],
     "icon": "logo.png"
   }
   ```

   `id` — только `[a-z][a-z0-9_]*`, `api_version` должен совпадать с версией SDK,
   `entrypoint` — `file.py:ClassName`.

4. Класс плагина наследуется от `umni_plugin_sdk.BasePlugin`:

   ```python
   from umni_plugin_sdk import BasePlugin, BasePluginConfig, SensorDTO

   class MyConfig(BasePluginConfig):
       interval: int = 60

   class MyPlugin(BasePlugin):
       config_class = MyConfig

       def execute(self, data=None):
           while self._is_running:
               ...

       def set_sensor_value(self, sensor: SensorDTO, value) -> bool:
           return False
   ```

   Доступные возможности SDK: конфиг с UI-схемой (pydantic), логи, переводы,
   `self.client` для работы с устройствами, сенсорами, метаданными, online/offline,
   шифрованием секретов.

## Релиз

Версия берётся из `plugin.json`. Тег формата `<plugin_id>-v<version>`, например:

```bash
git tag tuya-v1.0.0
git push origin tuya-v1.0.0
```

GitHub Actions:
1. собирает `dist/<plugin_id>-<version>.zip` (без tests, `.venv`, `__pycache__`),
2. публикует ZIP в GitHub Release,
3. обновляет `index.json` с sha256 и ссылкой на скачивание.

Локально проверить сборку:

```bash
python scripts/release_plugin.py tuya
```

`index.json` — статический каталог для backend (`PLUGIN_CATALOG_URL`):
`https://raw.githubusercontent.com/umni-su/umni-ecosystem-plugins/main/index.json`.
