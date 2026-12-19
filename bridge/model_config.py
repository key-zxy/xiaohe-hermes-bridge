"""Select a chat-completions route without changing the owner profile or exposing its tools."""
import ipaddress
import os
from urllib.parse import urlsplit, urlunsplit

from settings import SettingsError, stage
from xiaohe_native_live import ManagedSpeaker


_LOCAL_KEY = "no-key-required"
_RESERVED = frozenset({
    "XIAOHE_PHONE_PAIRING_KEY", "XIAOHE_PHONE_TOKEN", "XIAOHE_PHONE_CONTROL_KEY",
    "LX04_TOKEN", "LX04_CONTROL_KEY", "HERMES_GATEWAY_TOKEN", "HERMES_API_TOKEN",
    "HERMES_BROWSER_TOKEN", "HERMES_GATEWAY_TICKET", "HERMES_TICKET",
})


def _endpoint(url):
    if (not isinstance(url, str) or len(url) > 2048
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "\\?#" for c in url)):
        raise SettingsError("Use an HTTPS or loopback HTTP API base URL without credentials, query, or fragment")
    try:
        value = urlsplit(url)
        hostname, port = value.hostname, value.port
    except ValueError:
        raise SettingsError("Invalid model API base URL") from None
    if (value.scheme not in ("http", "https") or not hostname or value.username is not None
            or value.password is not None or port == 0 or "%" in value.netloc or value.netloc.endswith(":")):
        raise SettingsError("Invalid model API base URL")
    loopback = hostname in {"localhost", "localhost."}
    if not loopback:
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            pass
    if value.scheme == "http":
        if not loopback:
            raise SettingsError("Plain HTTP model endpoints are allowed on loopback only")
        if hostname in {"localhost", "localhost."}:
            # Avoid routing cleartext authorization through host-mapping or DNS overrides.
            authority = "127.0.0.1" + (f":{port}" if port is not None else "")
            url = urlunsplit(("http", authority, value.path, "", ""))
    return url.rstrip("/"), loopback


def _identifier(value, label):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 512
            or any(ord(c) < 32 or ord(c) == 127 or 0xd800 <= ord(c) <= 0xdfff for c in value)):
        raise SettingsError(f"Invalid model.{label}")
    return value.strip()


def validate_model_config(model):
    """Validate the route configuration without reading a credential or importing Hermes resolution."""
    value = stage({} if model is None else model, "model")
    mode = value["backend"]
    if mode != "inherit":
        value["model"] = _identifier(value["model"], "model")
    if mode == "openai":
        value["base_url"], local = _endpoint(value["base_url"])
        key_env = value.get("api_key_env")
        if key_env in _RESERVED or (key_env and key_env.startswith(("HERMES_GATEWAY_", "HERMES_WEBAPP_"))):
            raise SettingsError("Use a dedicated model API key, not a bridge or gateway credential")
        if not key_env and not local:
            raise SettingsError("Remote model endpoints require model.api_key_env")
    if mode == "hermes":
        provider = _identifier(value["provider"], "provider")
        if provider.lower() in {"auto", "custom"}:
            raise SettingsError("Select a named Hermes provider, not auto or unnamed custom")
        value["provider"] = provider
    return value


def _credential(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or any(ord(c) < 33 or ord(c) > 126 for c in value)):
        raise SettingsError("Model credentials must be a non-empty API token")
    if value.startswith("xh1_"):
        raise SettingsError("The phone pairing key is not a model API token")
    return value


def _provider_id(value):
    return value.strip().lower().replace(" ", "-") if isinstance(value, str) else ""


def _matches_provider(requested, route):
    wanted, actual = _provider_id(requested), _provider_id(route.get("provider"))
    if actual == wanted or actual.startswith("custom:") and actual[7:] == wanted:
        return True
    if actual != "custom":
        return False
    # The official resolver tags fallback routes too, so an echoed requested_provider is
    # not sufficient. Named custom resolutions carry source=custom_provider:<name> or a
    # credential pool key. Both are distinct from the anonymous OpenRouter/custom fallback.
    identity = wanted.removeprefix("custom:")
    source = _provider_id(route.get("source"))
    echoed = _provider_id(route.get("requested_provider"))
    if source.startswith("custom_provider:") and source.removeprefix("custom_provider:"):
        reported = source.removeprefix("custom_provider:").removeprefix("custom:")
        return reported == identity or echoed.removeprefix("custom:") == identity
    return bool(echoed and echoed.removeprefix("custom:") == identity and source == "pool:custom:" + identity)


def _resolve(requested, target_model):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    return resolve_runtime_provider(requested=requested, target_model=target_model)


class ConfiguredSpeaker(ManagedSpeaker):
    """Only the model route changes. Session, gateway and tool catalog stay isolated and tool-free."""

    def __init__(self, root, source_home, *, model=None, environ=None):
        super().__init__(root, None, source_home, tool_less=True)
        self._model_cfg = validate_model_config(model)
        self._model_env = os.environ if environ is None else environ

    def _model(self):
        cfg = self._model_cfg
        if cfg["backend"] == "inherit":
            # Keep an already configured owner's route (including legacy local transports).
            # Resolver exceptions can include endpoint/credential details; never pass them on.
            try:
                model, endpoint, key = super()._model()
                return model, endpoint, _credential(key)
            except Exception:
                raise SettingsError("The current Hermes profile has no compatible chat-completions route") from None

        model = cfg["model"]
        if cfg["backend"] == "openai":
            env_name = cfg.get("api_key_env")
            key = _credential(self._model_env.get(env_name)) if env_name else _LOCAL_KEY
            return model, cfg["base_url"], key

        # ManagedSpeaker runs this in asyncio.to_thread, which keeps the caller's Hermes profile context.
        # Use Hermes' native resolver, not its fallback chain, and never export its gateway transport.
        try:
            route = _resolve(cfg["provider"], model)
        except Exception:
            raise SettingsError("Could not resolve the selected Hermes model provider") from None
        if (not isinstance(route, dict) or not _matches_provider(cfg["provider"], route)
                or route.get("api_mode") != "chat_completions" or route.get("model") not in (None, "", model)):
            raise SettingsError("The selected Hermes provider must resolve to the requested chat-completions model")
        if route.get("extra_headers") or route.get("request_overrides"):
            raise SettingsError("This Hermes provider requires request options the isolated bridge does not forward")
        endpoint, local = _endpoint(route.get("base_url"))
        key = _credential(route.get("api_key"))
        if key == _LOCAL_KEY and not local:
            raise SettingsError("The selected Hermes provider has no usable API key")
        return model, endpoint, key
