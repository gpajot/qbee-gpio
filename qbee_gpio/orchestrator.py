import contextlib
import logging.config
from contextlib import AsyncExitStack
from dataclasses import dataclass

from qbee_gpio.config import QbeeConfig
from qbee_gpio.events import (
    Event,
    InotifyEvents,
    MQTTEvents,
    Playing,
    Song,
    Source,
    UDPEventsServer,
)
from qbee_gpio.mqtt import MQTTClient
from qbee_gpio.power import Power

logger = logging.getLogger(__name__)


@dataclass
class Session:
    source: Source
    song: Song | None = None
    playing: Playing | None = None


class QbeeOrchestrator(AsyncExitStack):
    """Orchestrate power, sound, song information and display.

    This will process two main events:
    - sound activity
    - song information display

    When activity is detected, everything is turned on and what is playing is displayed.
    When activity stops, a standby timer starts to turn off if no activity is detected in the meantime.
    """

    def __init__(self, config: QbeeConfig):
        super().__init__()
        self._mqtt_client = MQTTClient(config.mqtt)
        self._udp_events = UDPEventsServer(config.udp, self._process)
        self._mqtt_events = MQTTEvents(
            config.events_mqtt, self._mqtt_client, self._process
        )
        self._inotify_events = InotifyEvents(config.inotify, self._process)
        self._power = Power(config.power) if config.power else None
        self._display = config.display.get_display()

        self._session: Session | None = None

    async def __aenter__(self):
        if self._power:
            await self.enter_async_context(self._power)
        if self._display:
            await self._display.init()
            await self._display.stop()
            self.push_async_callback(self._display.stop)
        await self.enter_async_context(self._mqtt_client)
        await self.enter_async_context(self._udp_events)
        await self.enter_async_context(self._mqtt_events)
        await self.enter_async_context(self._inotify_events)
        return self

    async def _process(self, event: Event) -> None:
        if not self._session or self._session.source != event.source:
            self._session = Session(event.source)
        match event.data:
            case Playing():
                if event.data != self._session.playing:
                    logger.debug("start playing" if event.data else "stop playing")
                    self._session.playing = event.data
                    if self._display:
                        if event.data:
                            await self._display.init()
                            if self._session.song:
                                await self._display.display_now_playing(
                                    self._session.song
                                )
                        else:
                            await self._display.stop()
                    if self._power:
                        await self._power.process_playing(event.data)
            case Song():
                if event.data != self._session.song:
                    logger.debug("now playing: %r", event.data)
                    self._session.song = event.data
                    if self._display:
                        # Display might not be initialized yet, song will be displayed
                        # when start playing event is received.
                        with contextlib.suppress(RuntimeError):
                            await self._display.display_now_playing(event.data)
