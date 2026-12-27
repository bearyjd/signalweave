"""Where a sweep listens, by region (ADR-0047). Public allocation facts only; receive-only.

The mobile spans are the device-to-network (uplink) halves of the bands that public networks were listed as using,
collected on 2026-12-27 from the Wikipedia tables of LTE networks and of 3GPP frequency bands, which volunteers keep:
a starting point, not a complete or official list. The short-range spans follow CEPT ERC Recommendation 70-03 for
Europe and each country's own rules or summaries of them elsewhere. Wide time-shared bands (38, 40, 41, 42, 43, 48 and
5G n77 to n79) are left out: they would make one pass several times as long. Also not listened to: satellite uplinks,
315 MHz and Japan's 426 MHz, 1.2, 5 and 5.8 GHz, ultra-wideband and everything else outside these spans.
"""
from __future__ import annotations

import math

# MHz
_SPANS = {
    "mobile_600": (663.0, 698.0), "mobile_700": (698.0, 748.0), "mobile_750": (777.0, 798.0),
    "mobile_800": (814.0, 849.0), "mobile_850": (832.0, 862.0), "mobile_900": (880.0, 915.0),
    "mobile_1400": (1427.9, 1462.9), "mobile_1700": (1710.0, 1785.0), "mobile_1900": (1850.0, 1915.0),
    "mobile_2100": (1920.0, 1980.0), "mobile_2300": (2305.0, 2315.0), "mobile_2600": (2500.0, 2570.0),
    "short_433": (433.05, 434.79), "short_868": (863.0, 870.0), "short_902": (902.0, 928.0),
    "short_915": (915.0, 930.0), "short_2400": (2400.0, 2483.5),
}

# what a region's sweep listens on; a region may hear more than one of its countries uses
PLANS: dict[str, tuple[str, ...]] = {
    "americas": ("mobile_600", "mobile_700", "mobile_750", "mobile_800", "mobile_1700", "mobile_1900", "mobile_2300",
                 "mobile_2600", "short_433", "short_902", "short_2400"),
    "europe": ("mobile_700", "mobile_850", "mobile_900", "mobile_1700", "mobile_2100", "mobile_2600",
               "short_433", "short_868", "short_915", "short_2400"),
    "pacific": ("mobile_700", "mobile_800", "mobile_900", "mobile_1700", "mobile_2100", "mobile_2600",
                "short_433", "short_868", "short_902", "short_2400"),
    "japan": ("mobile_700", "mobile_800", "mobile_900", "mobile_1400", "mobile_1700", "mobile_2100",
              "short_433", "short_915", "short_2400"),
    "india": ("mobile_700", "mobile_800", "mobile_900", "mobile_1700", "mobile_2100",
              "short_433", "short_868", "short_2400"),
}

_EUROPE = ("AT Austria|BE Belgium|BG Bulgaria|HR Croatia|CY Cyprus|CZ Czechia|DK Denmark|EE Estonia|FI Finland|"
           "FR France|DE Germany|GR Greece|HU Hungary|IS Iceland|IE Ireland|IT Italy|LV Latvia|LI Liechtenstein|"
           "LT Lithuania|LU Luxembourg|MT Malta|NL Netherlands|NO Norway|PL Poland|PT Portugal|RO Romania|SK Slovakia|"
           "SI Slovenia|ES Spain|SE Sweden|CH Switzerland|GB United Kingdom|ZA South Africa")

COUNTRIES: dict[str, tuple[str, str]] = {  # code: (name, plan)
    "US": ("United States", "americas"), "CA": ("Canada", "americas"), "MX": ("Mexico", "americas"),
    "AU": ("Australia", "pacific"), "NZ": ("New Zealand", "pacific"), "BR": ("Brazil", "pacific"),
    "KR": ("South Korea", "pacific"), "JP": ("Japan", "japan"), "IN": ("India", "india"),
    **{entry[:2]: (entry[3:], "europe") for entry in _EUROPE.split("|")},
}

SWEEP_RATE = 10e6      # how much a radio takes at once, at most
_STEP = 0.75           # of it from one slice to the next, so that the soft edges overlap


def sweep_bands(region: object) -> list[dict]:
    """The bands of a sweep in a country (two-letter code) or a plan. `slices`: where a radio tunes for it, before
    the sweep moves them (spectrum.py)."""
    plan = COUNTRIES[region][1] if isinstance(region, str) and region in COUNTRIES else region
    if not isinstance(plan, str) or plan not in PLANS:
        raise ValueError("sweep.region: not a country or region that is covered yet")
    bands = []
    for name in PLANS[plan]:
        low, high = (mhz * 1e6 for mhz in _SPANS[name])
        rate = min(SWEEP_RATE, max(2e6, high - low))
        count = 1 if high - low <= rate else math.ceil((high - low) / (rate * _STEP))
        centers = [low + (high - low) * (i + 0.5) / count for i in range(count)]
        band = {"name": name, "center_hz": (low + high) / 2, "sample_rate": rate}
        bands.append({**band, "slices": centers})
    return bands
