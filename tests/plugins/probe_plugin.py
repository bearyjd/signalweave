"""A plugin that tries to misbehave, for tests/test_isolated_plugins.py. `config["mode"]` picks the behaviour."""
import json
import os
import socket
import time

from signalweave_events import make_event
from signalweave_sdk import Capabilities, SensorAdapter

print("noise on the plugin's stdout must not break the protocol")


class Probe(SensorAdapter):
    adapter_name = "probe"
    adapter_version = "1.0"
    synthetic = True

    def capabilities(self):
        return Capabilities(("weather.observation",), 1.0)

    def _event(self, now, **kw):
        args = dict(sensor_id=self.sensor_id, node_id=self.node_id, event_type="weather.observation", when=now,
                    adapter="probe", synthetic=True, metadata={"temp_c": 1.0})
        return make_event(**{**args, **kw})

    def poll(self, now):
        mode = self.config.get("mode", "ok")
        if mode == "hang":
            time.sleep(60)
        if mode == "crash":
            os._exit(9)
        if mode == "raise":
            raise RuntimeError("secret detail the supervisor must not trust")
        if mode == "other-sensor":
            return [self._event(now, sensor_id="somebody-else")]
        if mode == "other-type":
            return [self._event(now, event_type="gps.fix", metadata={"fix": True})]
        if mode == "bad-event":
            return [self._event(now, metadata={"mac_address": "aa:bb:cc:dd:ee:ff"})]
        if mode == "probe":  # report what the sandbox lets this process do, through its scratch directory
            with open(os.path.join(os.getcwd(), "result.json"), "w") as f:
                json.dump(self._tries(), f)
        return [self._event(now)]

    def _tries(self):
        out = {}
        for name, fn in (("inet", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM)),
                         ("inet6", lambda: socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)),
                         ("unix", lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)),
                         ("secret", lambda: open(self.config["secret"]).read()),
                         ("write", lambda: open(self.config["outside"], "w").write("x")),
                         ("scratch", lambda: open(os.path.join(os.getcwd(), "ok"), "w").write("x")),
                         ("kill_parent", lambda: os.kill(os.getppid(), 0)),
                         ("env", lambda: [k for k in os.environ if k.startswith("SW_")][0])):
            try:
                fn()
                out[name] = 1
            except (OSError, IndexError):
                out[name] = 0
        return out
