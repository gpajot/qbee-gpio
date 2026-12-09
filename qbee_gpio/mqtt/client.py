import asyncio
import contextlib
import functools
import logging
from collections.abc import Awaitable, Callable, Collection, Coroutine
from typing import Any, Concatenate, ParamSpec, TypeAlias, TypeVar

import aiomqtt
from concurrent_tasks import BackgroundTask

from qbee_gpio.mqtt.config import MQTTConfig

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

RobustFunc: TypeAlias = Callable[Concatenate["MQTTClient", P], Coroutine[Any, Any, R]]
Callback: TypeAlias = Callable[[str, str], Awaitable]


def _robust(
    error_message: str,
) -> Callable[[RobustFunc[P, R]], RobustFunc[P, R | None]]:
    def _outer(func: RobustFunc[P, R]) -> RobustFunc[P, R | None]:
        @functools.wraps(func)
        async def _inner(self, *args: P.args, **kwargs: P.kwargs) -> R | None:
            if self._closed:
                raise RuntimeError("client is closed")
            while True:
                if self._closed:
                    return None
                await self._connected.wait()
                try:
                    return await func(self, *args, **kwargs)
                except aiomqtt.MqttError as e:
                    logger.warning("%s: %s, reconnecting", error_message, e)
                    await self._reconnect()

        return _inner

    return _outer


class MQTTClient(contextlib.AsyncExitStack):
    def __init__(
        self,
        config: MQTTConfig,
    ):
        super().__init__()
        self._client = (
            aiomqtt.Client(
                hostname=config.hostname,
                port=config.port,
                username=config.username,
                password=config.password,
                identifier="qbee",
                timeout=config.timeout,
                keepalive=config.keepalive,
            )
            if config.hostname
            else None
        )
        self._connect_task = BackgroundTask(self._connect)
        self._receive_task = BackgroundTask(self._receive_messages)
        self._connected = asyncio.Event()
        self._closed = True
        self._backoff = config.backoff
        self._callbacks: dict[str, Callback] = {}

    async def __aenter__(self):
        if self._client:
            self._closed = False
            await self.enter_async_context(self._connect_task)
            await self.enter_async_context(self._receive_task)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await super().__aexit__(exc_type, exc_val, exc_tb)
        if self._connected.is_set():
            assert self._client
            self._connected.clear()
            with contextlib.suppress(aiomqtt.MqttError):
                await self._client.__aexit__(exc_type, exc_val, exc_tb)
        self._closed = True

    async def _connect(self) -> None:
        assert self._client
        with self._backoff:
            while True:
                await self._backoff.wait()
                try:
                    await self._client.__aenter__()
                    break
                except Exception as e:
                    logger.warning("could not connect, retrying...", exc_info=e)
        self._connected.set()
        logger.info("connected to mqtt")
        for topic in self._callbacks:
            await self._subscribe(topic)

    async def _reconnect(self) -> None:
        assert self._client
        if not self._closed and self._connected.is_set():
            self._connected.clear()
            with contextlib.suppress(aiomqtt.MqttError):
                await self._client.__aexit__(None, None, None)
            await self._connect_task.create()

    async def subscribe(self, topics: Collection[str], callback: Callback) -> None:
        if not self._client:
            return
        for topic in topics:
            self._callbacks[topic] = callback
            await self._subscribe(topic)

    @_robust("error subscribing to topic")
    async def _subscribe(self, topic: str) -> None:
        assert self._client
        await self._client.subscribe(topic)
        logger.debug("subscribed to %s", topic)

    @_robust("error receiving messages")
    async def _receive_messages(self) -> None:
        assert self._client
        async for message in self._client.messages:
            if callback := self._callbacks.get(message.topic.value):
                try:
                    await callback(
                        message.topic.value,
                        message.payload.decode(),
                    )
                except Exception as e:
                    logger.error(
                        "error processing message from topic %s: %s",
                        message.topic.value,
                        message.payload,
                        exc_info=e,
                    )
            else:
                logger.warning(
                    "no callbacks registered for topic %s", message.topic.value
                )
