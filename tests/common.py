"""Test helpers of Home Assistant, from the package that is installed.

The official package starts with Home Assistant 2026.11. The oldest supported
version is tested with its predecessor.
"""

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_mqtt_message,
        async_fire_time_changed,
    )
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
        do_adhoc_statistics,
    )
    from pytest_homeassistant.typing import MqttMockHAClient
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_mqtt_message,
        async_fire_time_changed,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
        do_adhoc_statistics,
    )
    from pytest_homeassistant_custom_component.typing import MqttMockHAClient

__all__ = [
    "MockConfigEntry",
    "MqttMockHAClient",
    "async_fire_mqtt_message",
    "async_fire_time_changed",
    "async_wait_recording_done",
    "do_adhoc_statistics",
]
