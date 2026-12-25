"""Languages of the names and of the dialogs."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from homeassistant.components.frontend.storage import async_user_store
from homeassistant.components.http.const import KEY_HASS_USER
from homeassistant.const import CONF_LANGUAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import current_request
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN

LANGUAGE_AUTO: Final = "auto"
# In the order in which they are offered
LANGUAGES: Final = (LANGUAGE_AUTO, "de", "en")


def _chosen(options: Mapping[str, Any]) -> str | None:
    """Return the chosen language, none if it follows Home Assistant."""
    language: str = options.get(CONF_LANGUAGE, LANGUAGE_AUTO)
    return None if language == LANGUAGE_AUTO else language


def names_language(hass: HomeAssistant, options: Mapping[str, Any]) -> str:
    """Return the language of sensors, devices and notifications."""
    return _chosen(options) or hass.config.language


async def async_chosen_texts(
    hass: HomeAssistant, options: Mapping[str, Any]
) -> dict[str, str]:
    """Return the names in the chosen language.

    There are none if they follow Home Assistant, which translates them itself.
    """
    if not (language := _chosen(options)):
        return {}
    return {
        **await async_get_translations(hass, language, "device", {DOMAIN}),
        **await async_get_translations(hass, language, "entity", {DOMAIN}),
    }


async def async_dialog_language(hass: HomeAssistant) -> str:
    """Return the language in which the user sees the dialogs.

    The frontend translates the fixed texts. It uses the language in the profile of
    the user, or else the one of the browser. Names in the dialogs have to match.
    """
    if not (request := current_request.get()):
        return hass.config.language
    if user := request.get(KEY_HASS_USER):
        profile = (await async_user_store(hass, user.id)).data.get(CONF_LANGUAGE)
        if profile and profile.get(CONF_LANGUAGE):
            return str(profile[CONF_LANGUAGE])
    browser = request.headers.get("Accept-Language", "").split(",")[0].split(";")[0]
    return browser.strip() or hass.config.language
