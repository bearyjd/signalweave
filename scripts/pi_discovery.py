"""Opt-in Avahi discovery for a preconfigured SignalWeave MQTT endpoint. Does not connect or enroll."""
from __future__ import annotations

import argparse
import re
import subprocess

SERVICE = "_signalweave._tcp"
INSTANCE = "SignalWeave"
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local", re.ASCII)


def advertised(lines, expected, port):
    if not HOST.fullmatch(expected) or not 1 <= port <= 65535:
        raise ValueError("expected a single .local host and TLS port")
    for line in lines:
        fields = line.split(";")
        if len(fields) != 10 or fields[0] != "=" or fields[2] not in ("IPv4", "IPv6"):
            continue
        if fields[3:6] != [INSTANCE, SERVICE, "local"]:
            continue
        if fields[6].lower() == expected and fields[8] == str(port) and fields[9] == '"version=1"':
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["publish", "check"])
    parser.add_argument("--broker", help="preapproved broker name for check")
    parser.add_argument("--port", type=int, default=8883)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        if args.action == "publish":
            if args.broker:
                parser.error("publish uses the server's local Avahi name")
            subprocess.run(["avahi-publish-service", INSTANCE, SERVICE, str(args.port), "version=1"], check=True)
        else:
            if not HOST.fullmatch(args.broker or ""):
                parser.error("supply the preapproved lowercase broker.local name")
            result = subprocess.run(["avahi-browse", "--parsable", "--resolve", "--terminate", SERVICE],
                                    capture_output=True, check=True, timeout=10, text=True)
            if not advertised(result.stdout.splitlines(), args.broker, args.port):
                parser.exit(1, "No matching announcement. Check the manual broker address.\n")
            print("Matching announcement only. Verify the broker with the administrator's CA and TLS name.")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        parser.exit(1, "Avahi unavailable. Use the manual broker address.\n")


if __name__ == "__main__":
    main()
