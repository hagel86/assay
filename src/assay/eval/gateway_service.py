"""What the gateway's container is told and keeps: the config, and its one session (EV14b).

The gateway runs as a container on the trial's network (option B), so that a credentialed
trial runs on any Docker host. Nothing in here is HTTP: the control endpoint in
``gateway_serve`` stands in front of this, and the harness reaches it through ``docker exec``.
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from assay.eval.gateway import Gateway, GatewayConfig, GatewayError, GatewaySession
from assay.eval.types import CredentialSpec, UpstreamSpec

CONFIG_ENV = "ASSAY_GATEWAY_CONFIG"

# Every key of the config, and of each part of it. A key that is not one of these is
# refused, so nothing unasked-for, and no value of a token, rides in on the environment.
_KEYS = frozenset({"proxy_port", "control_port", "upstream", "credential"})
_UPSTREAM_KEYS = frozenset({"credential", "base_url", "paths", "extra_headers"})
_CREDENTIAL_KEYS = frozenset(
    {"name", "env_var", "hosts", "source_env", "shape", "placeholder_prefix"}
)
# Every key of the call that opens a session. The token is read from the variable the
# config named, so a call cannot point it at another one.
_OPEN_KEYS = frozenset({"host", "allowed_models", "token_budget", "token"})


@dataclass(frozen=True)
class ServeConfig:
    """What the container is told before it runs. No value in it is a secret."""

    proxy_port: int
    control_port: int
    upstream: UpstreamSpec
    credential: CredentialSpec
    max_body_bytes: int = 1_048_576
    upstream_timeout_seconds: float = 600.0

    def gateway_config(self, host: str) -> GatewayConfig:
        """The proxy's own config, for the address the session is opened on."""
        return GatewayConfig(
            credential=self.credential,
            upstream=self.upstream,
            host=host,
            port=self.proxy_port,
            max_body_bytes=self.max_body_bytes,
            upstream_timeout_seconds=self.upstream_timeout_seconds,
        )


class Refused(Exception):
    """A call that will not be passed on. ``status`` is what the control endpoint answers."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _object(raw: object, where: str, keys: frozenset[str]) -> dict[str, Any]:
    """A mapping as a JSON object with exactly the keys named: no other, none missing."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a JSON object")
    unknown = sorted(str(key) for key in raw if key not in keys)
    if unknown:
        raise ValueError(f"{where} has keys that are not known: {', '.join(unknown)}")
    missing = sorted(keys - set(raw))
    if missing:
        raise ValueError(f"{where} lacks: {', '.join(missing)}")
    return {str(key): value for key, value in raw.items()}


def _port(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 65535:
        raise ValueError(f"{where} must be a port, 0 to 65535")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where} must be text, and not empty")
    return value


def _any_text(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{where} must be text")
    return value


def _texts(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    return tuple(_text(item, where) for item in value)


def _pairs(value: object, where: str) -> tuple[tuple[str, str], ...]:
    """A list of ``[name, value]`` lists: the static headers the upstream is given."""
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of [name, value] pairs")
    pairs: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            raise ValueError(f"{where} must be a list of [name, value] pairs")
        pairs.append((_text(item[0], where), _any_text(item[1], where)))
    return tuple(pairs)


def parse_config(raw: object) -> ServeConfig:
    """The config as sent, checked: every key known and present, every value of its kind."""
    try:
        top = _object(raw, "the config", _KEYS)
        upstream = _object(top["upstream"], "the upstream", _UPSTREAM_KEYS)
        credential = _object(top["credential"], "the credential", _CREDENTIAL_KEYS)
        source_env = credential["source_env"]
        if source_env is not None:
            _text(source_env, "credential.source_env")
        return ServeConfig(
            proxy_port=_port(top["proxy_port"], "proxy_port"),
            control_port=_port(top["control_port"], "control_port"),
            upstream=UpstreamSpec(
                credential=_text(upstream["credential"], "the upstream's credential"),
                base_url=_text(upstream["base_url"], "the upstream's base_url"),
                paths=_texts(upstream["paths"], "the upstream's paths"),
                extra_headers=_pairs(upstream["extra_headers"], "the upstream's extra_headers"),
            ),
            credential=CredentialSpec(
                name=_text(credential["name"], "the credential's name"),
                env_var=_text(credential["env_var"], "the credential's env_var"),
                hosts=_texts(credential["hosts"], "the credential's hosts"),
                source_env=source_env,
                shape=_text(credential["shape"], "the credential's shape"),
                placeholder_prefix=_any_text(
                    credential["placeholder_prefix"], "the credential's placeholder_prefix"
                ),
            ),
        )
    except ValueError as error:
        raise GatewayError(str(error)) from None


def config_from_environ(environ: Mapping[str, str]) -> ServeConfig:
    """The config out of ``ASSAY_GATEWAY_CONFIG``, which must be there and must be JSON."""
    raw = environ.get(CONFIG_ENV, "")
    if not raw:
        raise GatewayError(f"environment variable {CONFIG_ENV} is not set")
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise GatewayError(f"{CONFIG_ENV} is not JSON") from None
    return parse_config(parsed)


def _state_of(session: GatewaySession) -> dict[str, Any]:
    """What is read back of a session: its signal, its usage and its refusals. No secret.

    A refusal the gateway made is said one by one for the first of them only; the answer
    to a control call is capped, and a trial can be refused a thousand times over. Every
    one is counted, under what it was.
    """
    tokens = session.usage.tokens
    return {
        "open": True,
        "provider_signal": session.provider_signal,
        "usage": {
            "input_tokens": tokens.input_tokens,
            "output_tokens": tokens.output_tokens,
            "cache_creation_tokens": tokens.cache_creation_tokens,
            "cache_read_tokens": tokens.cache_read_tokens,
            "unknown": session.usage.unknown,
        },
        "denials": [
            {"time": denial.time.isoformat(), "status": denial.status, "reason": denial.reason}
            for denial in session.denials
        ],
        "denials_counted": [
            {"status": status, "reason": reason, "count": count}
            for status, reason, count in session.denials_counted
        ],
    }


class GatewayService:
    """What the control endpoint has behind it: no session, then one, then none."""

    def __init__(
        self,
        config: ServeConfig,
        *,
        gateway_factory: Callable[[GatewayConfig], Gateway] = Gateway,
    ) -> None:
        self.config = config
        self._gateway_factory = gateway_factory
        self._gateway: Gateway | None = None
        self._lock = threading.Lock()

    @property
    def gateway(self) -> Gateway | None:
        return self._gateway

    def state(self) -> dict[str, Any]:
        with self._lock:
            gateway = self._gateway
            session = gateway.session if gateway is not None else None
            return {"open": False} if session is None else _state_of(session)

    def open(self, body: object) -> dict[str, Any]:
        """Start the proxy where the call says and open the trial's session on it.

        ``body`` is the call's JSON, whatever it turned out to be. A call that cannot be
        followed leaves nothing behind: a proxy that was started and could not be opened
        is stopped again before the refusal goes back.
        """
        with self._lock:
            if self._gateway is not None:
                raise Refused(409, "a session is already open: this gateway serves one trial")
            try:
                call = _object(body, "the call", _OPEN_KEYS)
                host = _text(call["host"], "host")
                models = _texts(call["allowed_models"], "allowed_models")
                budget = call["token_budget"]
                if budget is not None and (
                    isinstance(budget, bool) or not isinstance(budget, int) or budget < 0
                ):
                    raise ValueError("token_budget must be a count of tokens, or null")
                token = _any_text(call["token"], "token")
            except ValueError as error:
                raise Refused(400, str(error)) from None
            # The token goes under the variable the config named, and nowhere else. The
            # proxy reads it from there, or says it is not there, naming the variable.
            name = self.config.credential.source_env
            environ = {} if name is None else {name: token}
            gateway: Gateway | None = None
            try:
                gateway = self._gateway_factory(self.config.gateway_config(host))
                gateway.open_session(allowed_models=models, token_budget=budget, environ=environ)
            except BaseException:
                if gateway is not None:
                    with contextlib.suppress(BaseException):
                        gateway.close()
                raise
            self._gateway = gateway
            session = gateway.session
            assert session is not None
            return {"base_url": gateway.base_url, "placeholder": session.placeholder}

    def close(self) -> None:
        """Stop the proxy and end the session: its placeholder works for nothing after this."""
        with self._lock:
            gateway, self._gateway = self._gateway, None
        if gateway is not None:
            gateway.close()
