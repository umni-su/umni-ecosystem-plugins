# Copyright (C) 2025 Mikhail Sazanov
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
import datetime
import time
from typing import Any, Dict

from umni_plugin_sdk import BasePlugin, DeviceDTO, Logger, SensorDTO


class SimpleTimerPlugin(BasePlugin):
    """Пример плагина на UMNI Plugin SDK."""

    def execute(self, data: Dict[str, Any] = None) -> Any:
        while self._is_running:
            Logger.debug(f"Simple timer: {datetime.datetime.now()}")
            time.sleep(5)
        return None

    def on_stop(self):
        super().on_stop()
        Logger.info(f"Plugin {self.name} stopped")

    def set_sensor_value(self, sensor: SensorDTO, value: Any) -> bool:
        return False
