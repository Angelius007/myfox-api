import asyncio
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.util.hass_dict import HassEntryKey


from homeassistant.components.application_credentials import (
    ClientCredential, ApplicationCredentialsStorageCollection, DOMAIN as DOMAIN_CREDENTIAL
)
from .api.myfoxapi_exception import (MyFoxException)

from .api.const import (
    KEY_CLIENT_ID,
    KEY_CLIENT_SECRET,
    KEY_MYFOX_USER,
    KEY_MYFOX_PSWD,
    KEY_TOKEN,
    KEY_ACCESS_TOKEN,
    KEY_REFRESH_TOKEN,
    KEY_EXPIRE_IN,
    KEY_EXPIRE_AT,
    KEY_EXPIRE_TIME,
    KEY_SITE_ID,
    KEY_CACHE_EXPIRE_IN,
    KEY_AUTH_IMPLEMENTATION,
    CACHE_EXPIRE_IN,
    POOLING_INTERVAL_DEF,
    KEY_POOLING_INTERVAL,
    KEY_CACHE_CAMERA,
    CACHE_CAMERA,
    KEY_CACHE_SECURITY,
    CACHE_SECURITY,
    KEY_USE_CODE_ALARM,
    KEY_AUTHORIZED_CODE_ALARM,
    KEY_NB_RETRY_DEFAULT,
    KEY_NB_RETRY_CAMERA,
    KEY_DELAY_BETWEEN_RETRY
)
from .api import (
    MyFoxEntryDataApi,
    MyFoxOptionsDataApi
)
from .api.myfoxapi import (
    MyFoxApiClient
)

from .api.myfoxapi_camera import (MyFoxApiCameraClient)
from .api.myfoxapi_light import (MyFoxApiLightClient)
from .api.myfoxapi_security import (MyFoxApiSecurityClient)
from .api.myfoxapi_scenario import (MyFoxApiSecenarioClient)
from .api.myfoxapi_state import (MyFoxApiStateClient)
from .api.myfoxapi_state_alerte import (MyFoxApiAlerteStateClient)
from .api.myfoxapi_temperature import (MyFoxApiTemperatureClient)
from .api.myfoxapi_gate import (MyFoxApiGateClient)
from .api.myfoxapi_module import (MyFoxApiModuleClient)
from .api.myfoxapi_shutter import (MyFoxApiShutterClient)
from .api.myfoxapi_socket import (MyFoxApiSocketClient)
from .api.myfoxapi_group_electric import (MyFoxApiGroupElectricClient)
from .api.myfoxapi_group_shutter import (MyFoxApiGroupShutterClient)
from .api.myfoxapi_heater import (MyFoxApiHeaterClient)
from .api.myfoxapi_thermo import (MyFoxApThermoClient)
from .coordinator.myfox_coordinator import (MyFoxCoordinator)
from .api.myfoxapi_exception import (InvalidTokenMyFoxException)

from .const import (DOMAIN_MYFOX, CONFIG_VERSION)

_LOGGER = logging.getLogger(__name__)
MYFOX_KEY: HassEntryKey["MyFoxCoordinator"] = HassEntryKey(DOMAIN_MYFOX)

_PLATFORMS = {
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SCENE,
    Platform.CAMERA,
    Platform.ALARM_CONTROL_PANEL
}


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Migrate old entry."""
    old_version = config_entry.version
    if old_version < CONFIG_VERSION :
        """ Action en cas d'ancienne version detectee """
        new_data = {**config_entry.data}
        new_options = {**config_entry.options}
        if old_version < 2 :
            """ Migration token dans le bloc token """
            if KEY_TOKEN not in new_data :
                new_data[KEY_TOKEN] = {
                    KEY_ACCESS_TOKEN  : new_data.pop(KEY_ACCESS_TOKEN, ""),
                    KEY_REFRESH_TOKEN : new_data.pop(KEY_REFRESH_TOKEN, ""),
                    KEY_EXPIRE_IN     : new_data.pop(KEY_EXPIRE_IN, ""),
                    KEY_EXPIRE_AT     : new_data.pop(KEY_EXPIRE_TIME, ""),
                    "token_type"      : "Bearer",
                }
            # suppression anciennes clefs
            new_data.pop(KEY_ACCESS_TOKEN, "")
            new_data.pop(KEY_REFRESH_TOKEN, "")
            new_data.pop(KEY_EXPIRE_IN, "")
            new_data.pop(KEY_EXPIRE_TIME, "")
            new_data.pop(KEY_CLIENT_ID, "")
            new_data.pop(KEY_CLIENT_SECRET, "")
            new_data.pop(KEY_MYFOX_USER, "")
            new_data.pop(KEY_MYFOX_PSWD, "")

        hass.config_entries.async_update_entry(config_entry, data=new_data, options=new_options, version=CONFIG_VERSION)
        _LOGGER.info("Migration from version %s to version %s successful", old_version, CONFIG_VERSION)
    return True


def getClientCredential(hass: HomeAssistant, entry: ConfigEntry) -> ClientCredential :
    if KEY_AUTH_IMPLEMENTATION in entry.data :
        auth_implementation = entry.data[KEY_AUTH_IMPLEMENTATION]
        if DOMAIN_CREDENTIAL in hass.data :
            application_credential: ApplicationCredentialsStorageCollection = hass.data[DOMAIN_CREDENTIAL]
            credentials = application_credential.async_client_credentials(DOMAIN_MYFOX)
            if auth_implementation in credentials :
                credential: ClientCredential = credentials[auth_implementation]
                client_name = credential.name
                _LOGGER.debug("Credential selectionne %s", str(client_name))
                return credential
    return None


def updateMyFoxOptions(entry: ConfigEntry) -> MyFoxOptionsDataApi :
    options = MyFoxOptionsDataApi()
    # frequence de pooling du coordinator
    if KEY_POOLING_INTERVAL in entry.options :
        options.pooling_frequency = entry.options[KEY_POOLING_INTERVAL]
    else :
        options.pooling_frequency = POOLING_INTERVAL_DEF
    # cache global par defaut
    if KEY_CACHE_EXPIRE_IN in entry.options :
        options.cache_time = entry.options[KEY_CACHE_EXPIRE_IN]
    else :
        options.cache_time = CACHE_EXPIRE_IN
    # cache specifique de la camera
    if KEY_CACHE_CAMERA in entry.options :
        options.cache_camera_time = entry.options[KEY_CACHE_CAMERA]
    else :
        options.cache_camera_time = CACHE_CAMERA
    # cache specifique de la securite
    if KEY_CACHE_SECURITY in entry.options :
        options.cache_security_time = entry.options[KEY_CACHE_SECURITY]
    else :
        options.cache_security_time = CACHE_SECURITY
    # nb tentative en cas d'echec d'appel d'api (par defaut)
    if KEY_NB_RETRY_DEFAULT in entry.options :
        options.nb_retry_default = entry.options[KEY_NB_RETRY_DEFAULT]
    else :
        options.nb_retry_default = 5
    # nb tentative en cas d'echec d'appel d'api (camera)
    if KEY_NB_RETRY_CAMERA in entry.options :
        options.nb_retry_camera = entry.options[KEY_NB_RETRY_CAMERA]
    else :
        options.nb_retry_camera = 2
    # delai en secondes entre deux essais
    if KEY_DELAY_BETWEEN_RETRY in entry.options :
        options.delay_between_retry = entry.options[KEY_DELAY_BETWEEN_RETRY]
    else :
        options.delay_between_retry = 30
    # utilisation ou non d'un code de securite pour l'alarme
    if KEY_USE_CODE_ALARM in entry.options :
        options.use_code_alarm = entry.options[KEY_USE_CODE_ALARM]
    else :
        options.use_code_alarm = False
    # liste des codes possibles pour l'alarme
    if KEY_AUTHORIZED_CODE_ALARM in entry.options :
        options.secure_codes = entry.options[KEY_AUTHORIZED_CODE_ALARM]
    else :
        options.secure_codes = ""

    return options


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    if DOMAIN_MYFOX not in hass.data:
        hass.data.setdefault(MYFOX_KEY, {})

    client_id = None
    if KEY_CLIENT_ID in entry.data :
        client_id = entry.data[KEY_CLIENT_ID]
    client_secret = None
    if KEY_CLIENT_SECRET in entry.data :
        client_secret = entry.data[KEY_CLIENT_SECRET]

    credential: ClientCredential = getClientCredential(hass, entry)
    if credential :
        client_id = credential.client_id
        client_secret = credential.client_secret

    myfox_info = MyFoxEntryDataApi(client_id=client_id,
                                   client_secret=client_secret,
                                   access_token=entry.data[KEY_TOKEN][KEY_ACCESS_TOKEN],
                                   refresh_token=entry.data[KEY_TOKEN][KEY_REFRESH_TOKEN],
                                   expires_in=entry.data[KEY_TOKEN][KEY_EXPIRE_IN],
                                   expires_time=entry.data[KEY_TOKEN][KEY_EXPIRE_AT])
    if myfox_info.expires_time > 0 :
        _LOGGER.info("-> Tokens à jour jusqu'a %s", str(time.ctime(myfox_info.expires_time)))

    myfox_info.options = updateMyFoxOptions(entry)

    info_site = None
    coordinator = MyFoxCoordinator(hass, myfox_info.options, entry)
    hass.data.setdefault(MYFOX_KEY, {})[entry.entry_id] = coordinator
    try:
        myfox_client = MyFoxApiClient(myfox_info)
        coordinator.add_client(myfox_client)

        info_site = await myfox_client.getInfoSite(entry.data[KEY_SITE_ID])
        _LOGGER.debug("Chargement du site %s", str(info_site))
    except InvalidTokenMyFoxException as err:
        # Raising ConfigEntryAuthFailed will cancel future updates
        # and start a config flow with SOURCE_REAUTH (async_step_reauth)
        raise ConfigEntryAuthFailed from err
    except MyFoxException as exception:
        _LOGGER.error(exception)
        raise ConfigEntryNotReady("Service temporairement indisponible")

    retour = True

    if info_site :
        """Recherche des devices."""
        clients = [MyFoxApiSecurityClient(myfox_info)]
        if info_site.gateCount > 0 :
            clients.append(MyFoxApiGateClient(myfox_info))
        if info_site.shutterCount > 0 :
            clients.extend([MyFoxApiShutterClient(myfox_info), MyFoxApiGroupShutterClient(myfox_info)])
        if info_site.socketCount > 0 :
            clients.extend([MyFoxApiSocketClient(myfox_info), MyFoxApiGroupElectricClient(myfox_info)])
        if info_site.moduleCount > 0 :
            clients.append(MyFoxApiModuleClient(myfox_info))
        if info_site.heaterCount > 0 :
            clients.extend([MyFoxApiHeaterClient(myfox_info), MyFoxApThermoClient(myfox_info)])
        if info_site.scenarioCount > 0 :
            clients.append(MyFoxApiSecenarioClient(myfox_info))
        if info_site.deviceStateCount > 0 :
            clients.append(MyFoxApiStateClient(myfox_info))
        if info_site.deviceLightCount > 0 :
            clients.append(MyFoxApiLightClient(myfox_info))
        if info_site.deviceDetectorCount > 0 :
            clients.append(MyFoxApiAlerteStateClient(myfox_info))
        if info_site.deviceTemperatureCount > 0 :
            clients.append(MyFoxApiTemperatureClient(myfox_info))
        if info_site.cameraCount > 0 :
            clients.append(MyFoxApiCameraClient(myfox_info))

        # Lancer les appels indépendants, puis enregistrer les clients dans l'ordre initial.
        results = await asyncio.gather(
            *(client.getList() for client in clients),
            return_exceptions=True,
        )
        for client, result in zip(clients, results):
            if isinstance(result, InvalidTokenMyFoxException):
                raise ConfigEntryAuthFailed from result
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                _LOGGER.error("%s : Impossible de charger le client %s", str(result), client.__class__)
                retour = False
            else:
                retour &= addClientToCoordinator(hass, entry, client, result)

        if not retour:
            raise ConfigEntryNotReady("Service partiellement chargé")

        # prepa coordinator
        await coordinator.async_config_entry_first_refresh()

        new_data = {**entry.data}

        hass.config_entries.async_update_entry(entry, data=new_data, options=entry.options)
        await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(update_listener))

        _LOGGER.info(f"Chargement de l'intégration MyFox terminé")

        return retour
    else :
        _LOGGER.warning("Pas de site trouve pour l'identifiant %s", entry.data[KEY_SITE_ID])
        raise ConfigEntryNotReady("Service temporairement indisponible")


def addClientToCoordinator(hass: HomeAssistant, entry: ConfigEntry, client: MyFoxApiClient, liste_capteurs: list) :
    """ Configuration des devices après récupération de la liste """
    _LOGGER.debug("-> Get devices")
    try :
        for capteur in liste_capteurs :
            _LOGGER.debug("Configuration device " + str(capteur))
            deviceId = 0
            scenarioId = 0
            label = ""
            modelId = 0
            modelLabel = ""
            typeLabel = ""
            enabled = ""
            if "deviceId" in capteur :
                deviceId = capteur["deviceId"]
            elif "groupId" in capteur :
                deviceId = capteur["groupId"]
            if "scenarioId" in capteur :
                scenarioId = capteur["scenarioId"]
            if "label" in capteur :
                label = capteur["label"]
            if "modelId" in capteur :
                modelId = capteur["modelId"]
            if "modelLabel" in capteur :
                modelLabel = capteur["modelLabel"]
            elif "type" in capteur :
                modelLabel = capteur["type"]
            if "typeLabel" in capteur :
                typeLabel = capteur["typeLabel"]
            if "enabled" in capteur :
                enabled = capteur["enabled"]

            if deviceId > 0 :
                client.configure_device(deviceId, label, modelId, modelLabel)
            if scenarioId > 0 :
                client.configure_scene(scenarioId, label, typeLabel, enabled)

        if liste_capteurs.__len__() > 0 :
            coordinator: MyFoxCoordinator = hass.data.setdefault(MYFOX_KEY, {})[entry.entry_id]
            coordinator.add_client(client)

        return True

    except MyFoxException as exception:
        _LOGGER.error("%s : Imposslble de charger le client %s", str(exception), client.__class__)
        return False
    except Exception as exception:
        _LOGGER.error("%s : Imposslble de charger le client %s", str(exception), client.__class__)
        return False


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    if not await hass.config_entries.async_unload_platforms(entry, _PLATFORMS):
        return False

    coordinator: MyFoxCoordinator = hass.data.setdefault(MYFOX_KEY, {}).pop(entry.entry_id)
    for (type, hassclient) in coordinator.myfoxApiClients.items() :
        client: MyFoxApiClient = hassclient
        client.stop()
    coordinator.stop()
    return True


async def update_listener(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    _LOGGER.debug("-> Mise à jour Entite")
    coordinator: MyFoxCoordinator = hass.data.setdefault(MYFOX_KEY, {})[config_entry.entry_id]
    new_data = {**config_entry.data}

    credential: ClientCredential = getClientCredential(hass, config_entry)
    if credential and coordinator :
        myfox_info: MyFoxEntryDataApi = coordinator.getMyFoxInfo()
        myfox_info.client_id = credential.client_id
        myfox_info.client_secret = credential.client_secret

        # mise a jour des options
        myfox_info.options = updateMyFoxOptions(config_entry)

        # Si le token de conf est plus lointain, on ecrase le token client,sinon, on reprend le token client dans la conf
        expires_time: float = config_entry.data[KEY_TOKEN][KEY_EXPIRE_AT]
        if expires_time > myfox_info.expires_time :
            myfox_info.access_token = config_entry.data[KEY_TOKEN][KEY_ACCESS_TOKEN]
            myfox_info.refresh_token = config_entry.data[KEY_TOKEN][KEY_REFRESH_TOKEN]
            myfox_info.expires_in = config_entry.data[KEY_TOKEN][KEY_EXPIRE_IN]
            myfox_info.expires_time = config_entry.data[KEY_TOKEN][KEY_EXPIRE_AT]
        else :
            # Mise a jour des confs
            new_data[KEY_TOKEN][KEY_ACCESS_TOKEN] = myfox_info.access_token
            new_data[KEY_TOKEN][KEY_REFRESH_TOKEN] = myfox_info.refresh_token
            new_data[KEY_TOKEN][KEY_EXPIRE_IN] = myfox_info.expires_in
            new_data[KEY_TOKEN][KEY_EXPIRE_AT] = myfox_info.expires_time

        coordinator.updateMyfoxinfo(myfox_info)
        coordinator.updateTokens(new_data[KEY_TOKEN])
        _LOGGER.debug("-> Tokens à jour jusqu'a %s", str(time.ctime(myfox_info.expires_time)))

        hass.config_entries.async_update_entry(config_entry, data=new_data, options=config_entry.options)

        # si mise a jour du coordinator, on relance le chargement
        if (coordinator.options.pooling_frequency != myfox_info.options.pooling_frequency
                or coordinator.options.use_code_alarm != myfox_info.options.use_code_alarm):
            _LOGGER.info("-> Rechargement Entite suite à modification de parametrage")
            hass.config_entries.async_schedule_reload(config_entry.entry_id)

    else :
        _LOGGER.info("-> Rechargement Entite")
        hass.config_entries.async_schedule_reload(config_entry.entry_id)
