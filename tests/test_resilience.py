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
        update_entry=AsyncMock(),
    )
    coordinator._async_refresh_clients = MethodType(MyFoxCoordinator._async_refresh_clients, coordinator)
    coordinator._async_update_data = MethodType(MyFoxCoordinator._async_update_data, coordinator)
    coordinator.addToParams = MethodType(MyFoxCoordinator.addToParams, coordinator)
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
