"""Where readings come from.

`HttpJson` reads a real sensor that answers with JSON on the local network, as many air and weather sensors do.
`Simulated` is for trying things out. Its adverts say "simulated", so invented data cannot be listed as real.
"""
import json
import random
import urllib.request


def as_text(value, decimals: int) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"expected a number from the sensor, got {value!r}")
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("the sensor sent no usable number")
    return f"{value:.{decimals}f}"


class HttpJson:
    simulated = False

    def __init__(self, url: str, kind: str, fields: dict[str, str], decimals: int = 1, timeout: float = 10):
        """fields: our name -> where the number is in the sensor's answer, e.g. {"pm2_5": "data.pm25"}"""
        self.url, self.kind, self.fields, self.decimals, self.timeout = url, kind, fields, decimals, timeout

    def read(self) -> dict[str, str]:
        with urllib.request.urlopen(self.url, timeout=self.timeout) as answer:
            data = json.loads(answer.read(1_000_000))
        values = {}
        for name, where in self.fields.items():
            found = data
            for part in where.split("."):
                if not isinstance(found, dict) or part not in found:
                    raise ValueError(f"the sensor's answer has no {where}")
                found = found[part]
            values[name] = as_text(found, self.decimals)
        return values


class Simulated:
    simulated = True
    kind = "temperature_humidity"

    def read(self) -> dict[str, str]:
        return {"temperature_c": as_text(random.uniform(15, 30), 1), "humidity_pct": as_text(random.uniform(40, 70), 1)}
