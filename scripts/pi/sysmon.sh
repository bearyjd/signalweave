#!/usr/bin/env bash
# Pi-side sampler for the overnight run: one CSV line every INTERVAL seconds until killed. Read-only.
#   sysmon.sh <output.csv> [interval seconds]
# throttled is the raw `vcgencmd get_throttled` value: bits 0-3 are "now" (under-voltage, frequency cap, throttled,
# soft temperature limit), bits 16-19 are "has happened since boot".
out=${1:?output file}
interval=${2:-10}
echo "epoch,temp_c,throttled,arm_hz,ext5v_v,load1" > "$out"
while true; do
  t=$(vcgencmd measure_temp | sed -E 's/[^0-9.]//g')
  th=$(vcgencmd get_throttled | cut -d= -f2)
  hz=$(vcgencmd measure_clock arm | cut -d= -f2)
  v=$(vcgencmd pmic_read_adc EXT5V_V | sed -E 's/.*=([0-9.]+)V.*/\1/')
  l=$(cut -d' ' -f1 /proc/loadavg)
  echo "$(date +%s),$t,$th,$hz,$v,$l" >> "$out"
  sleep "$interval"
done
