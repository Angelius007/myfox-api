"""Regression tests for the parallel MyFox refresh and security cache."""
import asyncio
import time
from types import MethodType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import custom_components.myfox as integration

from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.myfox.api import MyFoxEntryDataApi, MyFoxOptionsDataApi
from custom_components.myfox.api.myfoxapi import MyFoxApiClient
from custom_components.myfox.api.myfoxapi_exception import (
    InvalidTokenMyFoxException, MyFoxException, RetryMyFoxException,
)
from custom_components.myfox.api.const import (
    KEY_TOKEN, KEY_ACCESS_TOKEN, KEY_REFRESH_TOKEN, KEY_EXPIRE_IN, KEY_EXPIRE_AT, KEY_SITE_ID,
)
from custom_components.myfox.api.myfoxapi_camera import MyFoxApiCameraClient
from custom_components.myfox.api.myfoxapi_temperature import MyFoxApiTemperatureClient
from custom_components.myfox.api.myfoxapi_light import MyFoxApiLightClient
from custom_components.myfox.api.myfoxapi_security import MyFoxApiSecurityClient
from custom_components.myfox.coordinator.myfox_coordinator import MyFoxCoordinator
from custom_components.myfox.devices.site import MyFoxSite


def make_info():
    return MyFoxEntryDataApi(
        access_token="old", refresh_token="refresh",
        expires_time=time.time() + 3600, expires_in=3600,
        site=MyFoxSite(1234), options=MyFoxOptionsDataApi(cache_security_time=0),
    )


def make_coordinator(*clients):
    coordinator = SimpleNamespace(
        name="MyFox test", myfoxApiClients={client.client_key: client for client in clients},
        async_contexts=lambda: ["1234|status", "1234|syncStatus", "5678|value"],
        update_entry=AsyncMock(), data={}, last_params=None, _manual_updates=None,
        async_update_listeners=MagicMock(),
    )
    coordinator._async_refresh_clients = MethodType(MyFoxCoordinator._async_refresh_clients, coordinator)
    coordinator._async_update_data = MethodType(MyFoxCoordinator._async_update_data, coordinator)
    coordinator.addToParams = MethodType(MyFoxCoordinator.addToParams, coordinator)
    coordinator._get_client_params = MethodType(MyFoxCoordinator._get_client_params, coordinator)
    coordinator._publish_params = MethodType(MyFoxCoordinator._publish_params, coordinator)
    coordinator.fire_update = MethodType(MyFoxCoordinator.fire_update, coordinator)
    coordinator.async_set_updated_data = MagicMock(
        side_effect=lambda data: setattr(coordinator, "data", data)
    )
    return coordinator


class TestResilience(IsolatedAsyncioTestCase):
    async def test_security_cache_survives_failure_and_recovers(self):
        client = MyFoxApiSecurityClient(make_info())
        client.getSecurity = AsyncMock(side_effect=[
            {"status": 4, "statusLabel": "armed"},
            RetryMyFoxException(500, "server down"),
            {"status": None},
            {"status": 1, "statusLabel": "disarmed"},
        ])

        await client.getList()
        assert client.security_sync_status == "synchronized"
        previous_time = client.security_time
        for _ in range(2):
            with self.assertRaises(MyFoxException):
                await client.getList()
            assert client.security[0]["status"] == 4
            assert client.security_time == previous_time
            assert client.security_sync_status == "stale"

        await client.getList()
        assert client.security[0]["status"] == 1
        assert client.security_sync_status == "synchronized"

    async def test_parallel_refresh_waits_and_keeps_security_state(self):
        info = make_info()
        security = MyFoxApiSecurityClient(info)
        security.getSecurity = AsyncMock(return_value={"status": 4, "statusLabel": "armed"})
        await security.getList()
        light = MyFoxApiLightClient(info)
        security_started = asyncio.Event()
        light_started = asyncio.Event()
        release = asyncio.Event()

        async def security_failure():
            security_started.set()
            await release.wait()
            raise RetryMyFoxException(500, "server down")

        async def light_success():
            light_started.set()
            await release.wait()
            light.ligth = [{"deviceId": 5678, "value": 21}]
            return light.ligth

        security.getSecurity = security_failure
        light.getList = light_success
        coordinator = make_coordinator(security, light)
        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(asyncio.gather(security_started.wait(), light_started.wait()), 1)
            assert not refresh.done()
        finally:
            release.set()
            params = await refresh

        assert params["1234|status"] == 4
        assert params["1234|syncStatus"] == "stale"
        assert params["5678|value"] == 21

    async def test_auth_failure_is_not_hidden(self):
        info = make_info()
        security = MyFoxApiSecurityClient(info)
        security.getSecurity = AsyncMock(side_effect=InvalidTokenMyFoxException(401, "invalid"))
        light = MyFoxApiLightClient(info)
        light.getList = AsyncMock(return_value=[])
        coordinator = make_coordinator(security, light)
        with self.assertRaises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()
        light.getList.assert_awaited_once()

    async def test_concurrent_token_refresh_only_once(self):
        info = make_info()
        info.expires_time = 0
        clients = [MyFoxApiClient(info) for _ in range(5)]

        async def token_response(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {"access_token": "new", "refresh_token": "new-refresh", "expires_in": 3600}

        post = AsyncMock(side_effect=token_response)
        for client in clients:
            client.callMyFoxApiPost = post

        assert await asyncio.gather(*(client.getToken() for client in clients)) == ["new"] * 5
        post.assert_awaited_once()

    async def test_concurrent_http_requests_are_limited(self):
        info = make_info()
        active = 0
        peak = 0

        class Response:
            async def __aenter__(self):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                return self

            async def __aexit__(self, *args):
                nonlocal active
                active -= 1

        async def get_response(*args):
            await asyncio.sleep(0.01)
            return {"status": "OK"}

        session = SimpleNamespace(get=lambda *args, **kwargs: Response())
        clients = [MyFoxApiClient(info) for _ in range(10)]
        for client in clients:
            client._get_response = get_response

        results = await asyncio.gather(*(client.callMyFoxApi_(session, "test", method="GET") for client in clients))
        assert results == [{"status": "OK"}] * 10
        assert peak == 4
        assert active == 0

    async def test_setup_loads_clients_concurrently_and_registers_in_order(self):
        site = MyFoxSite(1234, shutterCount=1, heaterCount=1, deviceLightCount=1)
        entry = SimpleNamespace(
            entry_id="test", options={}, add_update_listener=MagicMock(), async_on_unload=MagicMock(),
            data={KEY_SITE_ID: 1234, KEY_TOKEN: {
                KEY_ACCESS_TOKEN: "old", KEY_REFRESH_TOKEN: "refresh",
                KEY_EXPIRE_IN: 3600, KEY_EXPIRE_AT: time.time() + 3600,
            }},
        )
        hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(
            async_update_entry=MagicMock(), async_forward_entry_setups=AsyncMock(),
        ))
        started = set()
        all_started = asyncio.Event()
        expected = ["security", "shutter", "group_shutter", "heater", "thermo", "light"]

        async def get_list(client):
            started.add(client.client_key)
            if len(started) == len(expected):
                all_started.set()
            await all_started.wait()
            return []

        coordinator = MagicMock()
        coordinator.async_config_entry_first_refresh = AsyncMock()
        with patch.object(integration, "MyFoxCoordinator", return_value=coordinator), \
                patch.object(MyFoxApiClient, "getInfoSite", new=AsyncMock(return_value=site)), \
                patch.object(integration, "addClientToCoordinator", return_value=True) as register, \
                patch.object(integration.MyFoxApiSecurityClient, "getList", get_list), \
                patch.object(integration.MyFoxApiShutterClient, "getList", get_list), \
                patch.object(integration.MyFoxApiGroupShutterClient, "getList", get_list), \
                patch.object(integration.MyFoxApiHeaterClient, "getList", get_list), \
                patch.object(integration.MyFoxApThermoClient, "getList", get_list), \
                patch.object(integration.MyFoxApiLightClient, "getList", get_list):
            assert await asyncio.wait_for(integration.async_setup_entry(hass, entry), 1)
            assert started == set(expected)
            assert [call.args[2].client_key for call in register.call_args_list] == expected
            coordinator.async_config_entry_first_refresh.assert_awaited_once()

    async def test_security_command_invalidates_in_flight_state(self):
        client = MyFoxApiSecurityClient(make_info())
        client.getSecurity = AsyncMock(return_value={"status": 1, "statusLabel": "disarmed"})
        await client.getList()
        started = asyncio.Event()
        release = asyncio.Event()

        async def old_response():
            started.set()
            await release.wait()
            return {"status": 1, "statusLabel": "disarmed"}

        client.getSecurity = old_response
        client.callMyFoxApiPost = AsyncMock(return_value={"payload": {"request": "OK"}})
        refresh = asyncio.create_task(client.getList())
        await started.wait()
        try:
            assert await client.setSecurity("armed")
        finally:
            release.set()
            await refresh
        assert client.security_time == 0
        assert client.security_sync_status == "stale"
        client.getSecurity = AsyncMock(return_value={"status": 4, "statusLabel": "armed"})
        await client.getList()
        assert client.security[0]["status"] == 4
        assert client.security_sync_status == "synchronized"

    async def test_alarm_and_light_published_before_slow_camera(self):
        info = make_info()
        security = MyFoxApiSecurityClient(info)
        security.getSecurity = AsyncMock(return_value={"status": 4, "statusLabel": "armed"})
        await security.getList()
        security.getSecurity = AsyncMock(return_value={"status": 1, "statusLabel": "disarmed"})
        light = MyFoxApiLightClient(info)
        light.ligth = [{"deviceId": 5678, "value": 20}]
        camera = MyFoxApiCameraClient(info)
        release = asyncio.Event()
        published = asyncio.Event()
        snapshots = []

        async def light_success():
            light.ligth = [{"deviceId": 5678, "value": 21}]
            return light.ligth

        async def camera_failure():
            await release.wait()
            raise RetryMyFoxException(500, "server down")

        light.getList = light_success
        camera.getList = camera_failure
        coordinator = make_coordinator(security, light, camera)
        coordinator.data = {"1234|status": 4, "1234|syncStatus": "synchronized", "5678|value": 20}

        def notify():
            snapshots.append(dict(coordinator.data))
            if coordinator.data["1234|status"] == 1 and coordinator.data["5678|value"] == 21:
                published.set()

        coordinator.async_update_listeners.side_effect = notify
        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(published.wait(), 1)
            assert not refresh.done()
            assert snapshots[0] == {
                "1234|status": 1, "1234|syncStatus": "synchronized", "5678|value": 20,
            }
            coordinator.async_set_updated_data.assert_not_called()
        finally:
            release.set()
            params = await refresh

        assert params["1234|status"] == 1
        assert params["5678|value"] == 21
        assert coordinator.last_params == params
        assert coordinator.async_update_listeners.call_count == 2

    async def test_manual_alarm_update_after_security_result_is_not_replayed(self):
        info = make_info()
        security = MyFoxApiSecurityClient(info)
        security.getSecurity = AsyncMock(return_value={"status": 1, "statusLabel": "disarmed"})
        camera = MyFoxApiCameraClient(info)
        release = asyncio.Event()
        published = asyncio.Event()

        async def camera_wait():
            await release.wait()
            return []

        camera.getList = camera_wait
        coordinator = make_coordinator(security, camera)
        coordinator.data = {"1234|status": 4, "5678|value": 20}
        coordinator.async_update_listeners.side_effect = published.set

        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(published.wait(), 1)
            assert coordinator.data["1234|status"] == 1
            assert not refresh.done()
            coordinator.fire_update("1234|status", "1234", "status", 40, "stale")
            assert coordinator.data["1234|status"] == 40
            assert coordinator.data["5678|value"] == 20
            coordinator.async_set_updated_data.assert_not_called()
        finally:
            release.set()
            params = await refresh

        assert params["1234|status"] == 40
        assert params["1234|syncStatus"] == "stale"
        assert coordinator._manual_updates is None

    async def test_manual_alarm_update_is_not_overwritten_by_pending_security_call(self):
        info = make_info()
        security = MyFoxApiSecurityClient(info)
        security.getSecurity = AsyncMock(return_value={"status": 4, "statusLabel": "armed"})
        await security.getList()
        started = asyncio.Event()
        release = asyncio.Event()

        async def pending_response():
            started.set()
            await release.wait()
            return {"status": 4, "statusLabel": "armed"}

        security.getSecurity = pending_response
        coordinator = make_coordinator(security)
        coordinator.data = {"1234|status": 4, "1234|syncStatus": "synchronized", "5678|value": 20}
        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(started.wait(), 1)
            coordinator.fire_update("1234|status", "1234", "status", 10)
            assert coordinator.data["1234|status"] == 10
        finally:
            release.set()
            params = await refresh

        assert params["1234|status"] == 10
        # The next cycle may confirm the command.
        security.getSecurity = AsyncMock(return_value={"status": 1, "statusLabel": "disarmed"})
        params = await coordinator._async_update_data()
        assert params["1234|status"] == 1

    async def test_shared_key_preserves_client_priority(self):
        info = make_info()
        light = MyFoxApiLightClient(info)
        temperature = MyFoxApiTemperatureClient(info)
        light.ligth = [{"deviceId": 5678, "value": 19}]
        temperature.temperature = [{"deviceId": 5678, "value": 20}]
        light_finished = asyncio.Event()
        release = asyncio.Event()

        async def light_success():
            light.ligth = [{"deviceId": 5678, "value": 21}]
            light_finished.set()
            return light.ligth

        async def temperature_success():
            await release.wait()
            temperature.temperature = [{"deviceId": 5678, "value": 22}]
            return temperature.temperature

        light.getList = light_success
        temperature.getList = temperature_success
        coordinator = make_coordinator(light, temperature)
        coordinator.data = {"5678|value": 20}
        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(light_finished.wait(), 1)
            assert not refresh.done()
            assert coordinator.data["5678|value"] == 20
            coordinator.async_update_listeners.assert_not_called()
        finally:
            release.set()
            params = await refresh

        assert params["5678|value"] == 22
        coordinator.async_update_listeners.assert_called_once()

    async def test_startup_aggregates_without_intermediate_notification(self):
        security = MyFoxApiSecurityClient(make_info())
        security.getSecurity = AsyncMock(return_value={"status": 4, "statusLabel": "armed"})
        await security.getList()
        coordinator = make_coordinator(security)
        coordinator.async_contexts = lambda: []
        params = await coordinator._async_update_data()
        assert params["1234|status"] == 4
        assert params["1234|syncStatus"] == "synchronized"
        coordinator.async_update_listeners.assert_not_called()

    async def test_manual_update_outside_cycle_merges_snapshot(self):
        coordinator = make_coordinator()
        coordinator.data = {"1234|status": 4, "5678|value": 20}
        coordinator.fire_update("1234|status", "1234", "status", 10)
        coordinator.async_set_updated_data.assert_called_once_with({
            "1234|status": 10, "5678|value": 20,
        })

    async def test_cancelled_refresh_cleans_up_children(self):
        camera = MyFoxApiCameraClient(make_info())
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def pending_call():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        camera.getList = pending_call
        coordinator = make_coordinator(camera)
        refresh = asyncio.create_task(coordinator._async_update_data())
        await asyncio.wait_for(started.wait(), 1)
        refresh.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await refresh
        assert cancelled.is_set()
        assert coordinator._manual_updates is None

    async def test_security_failure_publishes_stale_before_slow_camera(self):
        info = make_info()
        security = MyFoxApiSecurityClient(info)
        security.getSecurity = AsyncMock(return_value={"status": 4, "statusLabel": "armed"})
        await security.getList()
        security.getSecurity = AsyncMock(side_effect=RetryMyFoxException(500, "server down"))
        camera = MyFoxApiCameraClient(info)
        release = asyncio.Event()
        published = asyncio.Event()

        async def camera_wait():
            await release.wait()
            return []

        camera.getList = camera_wait
        coordinator = make_coordinator(security, camera)
        coordinator.data = {"1234|status": 4, "1234|syncStatus": "synchronized", "5678|value": 20}
        coordinator.async_update_listeners.side_effect = published.set
        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(published.wait(), 1)
            assert not refresh.done()
            assert coordinator.data == {
                "1234|status": 4, "1234|syncStatus": "stale", "5678|value": 20,
            }
        finally:
            release.set()
            params = await refresh
        assert params["1234|status"] == 4
        assert params["1234|syncStatus"] == "stale"

    async def test_shared_key_fast_priority_client_is_not_overwritten(self):
        info = make_info()
        light = MyFoxApiLightClient(info)
        temperature = MyFoxApiTemperatureClient(info)
        light.ligth = [{"deviceId": 5678, "value": 19}]
        temperature.temperature = [{"deviceId": 5678, "value": 20}]
        release = asyncio.Event()
        published = asyncio.Event()

        async def light_wait():
            await release.wait()
            light.ligth = [{"deviceId": 5678, "value": 21}]
            return light.ligth

        async def temperature_success():
            temperature.temperature = [{"deviceId": 5678, "value": 22}]
            return temperature.temperature

        light.getList = light_wait
        temperature.getList = temperature_success
        coordinator = make_coordinator(light, temperature)
        coordinator.data = {"5678|value": 20}
        coordinator.async_update_listeners.side_effect = published.set
        refresh = asyncio.create_task(coordinator._async_update_data())
        try:
            await asyncio.wait_for(published.wait(), 1)
            assert not refresh.done()
            assert coordinator.data["5678|value"] == 22
        finally:
            release.set()
            params = await refresh
        assert params["5678|value"] == 22
        coordinator.async_update_listeners.assert_called_once()
