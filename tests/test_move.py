"""A new move must not be stopped by the one it replaces."""

import asyncio
import importlib
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

COMPONENT = Path(__file__).parent.parent / "custom_components" / "r2d2"


class _Coordinator:
    def __init__(self, hass, *args, **kwargs):
        self.hass = hass

    def async_set_updated_data(self, data):
        self.data = data


def _load_coordinator():
    """Import coordinator.py without Home Assistant or Bluetooth installed."""
    names = [
        "bleak",
        "bleak_retry_connector",
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.bluetooth",
        "homeassistant.config_entries",
        "homeassistant.core",
        "homeassistant.helpers",
        "homeassistant.helpers.update_coordinator",
    ]
    for name in names:
        sys.modules.setdefault(name, MagicMock())
    sys.modules["homeassistant.helpers.update_coordinator"].DataUpdateCoordinator = _Coordinator
    package = types.ModuleType("r2d2")
    package.__path__ = [str(COMPONENT)]
    sys.modules["r2d2"] = package
    return importlib.import_module("r2d2.coordinator")


module = _load_coordinator()


class _Client:
    is_connected = True

    def __init__(self):
        self.sent = []

    async def send(self, packet):
        self.sent.append(packet)
        await asyncio.sleep(0.01)

    async def disconnect(self):
        self.is_connected = False


async def _coordinator():
    loop = asyncio.get_running_loop()
    loop.set_task_factory(asyncio.eager_task_factory)  # as Home Assistant does
    hass = MagicMock()
    hass.async_create_task = loop.create_task
    entry = MagicMock()
    entry.data = {module.CONF_MAC: "AA:BB:CC:DD:EE:FF"}
    coordinator = module.R2D2Coordinator(hass, entry)
    coordinator._client = _Client()
    return coordinator


def _moving(packet):
    """Whether a packet drives either motor."""
    stopped = module.build_packet(mt1=module.MOTOR_STOP, sp1=0, mt2=module.MOTOR_STOP, sp2=0)
    return packet != stopped


def test_second_move_keeps_running():
    async def run():
        coordinator = await _coordinator()
        await coordinator.do_move("forward", 5)
        await asyncio.sleep(0.05)
        await coordinator.do_move("left", 5)
        await asyncio.sleep(0.05)
        assert _moving(coordinator._client.sent[-1]), "second move was stopped"
        assert coordinator._move_task is not None, "second move can no longer be cancelled"
        await coordinator.do_stop()
        await asyncio.sleep(0.05)
        assert not _moving(coordinator._client.sent[-1])

    asyncio.run(run())


def test_move_stops_when_time_is_up():
    async def run():
        coordinator = await _coordinator()
        await coordinator.do_move("forward", 0.05)
        await asyncio.sleep(0.2)
        assert not _moving(coordinator._client.sent[-1])

    asyncio.run(run())


def test_disconnect_stops_a_move():
    async def run():
        coordinator = await _coordinator()
        await coordinator.do_move("forward", 5)
        await asyncio.sleep(0.05)
        await coordinator.async_disconnect()
        assert not _moving(coordinator._client.sent[-1])

    asyncio.run(run())


def test_other_commands_do_not_stop_a_move():
    """Every packet sets the motors, so a sound or LED change has to repeat them."""

    async def run():
        coordinator = await _coordinator()
        await coordinator.do_move("forward", 5)
        await asyncio.sleep(0.05)
        motors = coordinator._client.sent[-1][3:7]
        await coordinator.do_play_sound("r2d2_good")
        await coordinator.do_set_head("left")
        await coordinator.do_set_leds(blue=3)
        assert [packet[3:7] for packet in coordinator._client.sent] == [motors] * 5
        await coordinator.do_stop()
        await coordinator.do_set_leds(blue=0)
        assert coordinator._client.sent[-1][3:7] == bytes(4), "moved again after stopping"

    asyncio.run(run())


class _BleakClient:
    """A Bluetooth link that can drop, or fail to send."""

    def __init__(self, address, disconnected_callback=None, **kwargs):
        self.is_connected = False
        self.broken = False
        self._lost = disconnected_callback

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def write_gatt_char(self, *args, **kwargs):
        if self.broken:
            raise OSError("out of range")

    def drop(self):
        self.is_connected = False
        if self._lost:
            self._lost(self)


async def _connected_coordinator(monkeypatch):
    monkeypatch.setattr(sys.modules["r2d2.client"], "BleakClient", _BleakClient)
    module.bluetooth.async_ble_device_from_address = lambda *args: None
    hass = MagicMock()
    hass.async_create_task = asyncio.get_running_loop().create_task
    entry = MagicMock()
    entry.data = {module.CONF_MAC: "AA:BB:CC:DD:EE:FF"}
    coordinator = module.R2D2Coordinator(hass, entry)
    await coordinator.async_connect()
    assert coordinator.data == {"connected": True}
    return coordinator


def test_lost_connection_is_shown(monkeypatch):
    async def run():
        coordinator = await _connected_coordinator(monkeypatch)
        coordinator._client._client.drop()
        assert coordinator.data == {"connected": False}

    asyncio.run(run())


def test_failed_send_closes_the_link(monkeypatch):
    async def run():
        coordinator = await _connected_coordinator(monkeypatch)
        link = coordinator._client._client
        link.broken = True
        await coordinator.do_stop()
        assert coordinator.data == {"connected": False}
        assert not link.is_connected, "the Bluetooth link was left open"

    asyncio.run(run())
