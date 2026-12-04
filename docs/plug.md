# Smart-plug power and cost

p3d shows the printer's smart-plug power, energy and cost on the dashboard (Live tab) and stores kWh and cost per print.
Your home-automation system **pushes** readings to p3d; p3d never polls it and needs no token.

## Endpoint

`POST /api/plug` (JSON). Accepted only from localhost and the IPs in `cancel_from` / `control_from` (same as the other control POSTs).
All fields are optional (number or `null`):

```json
{"on": true, "power_w": 112.4, "voltage_v": 230.1, "current_a": 0.49, "energy_kwh": 41.372,
 "today_kwh": 0.82, "month_kwh": 9.4, "price_per_kwh": 0.30, "auto_off": true, "source": "home-assistant"}
```

`power_w` must be 0-3000. `energy_kwh` is the plug's running total (it must only go up). Wrong types or out-of-range values return 400.
`GET /api/plug` returns the latest reading, `stale` (nothing for 3 min), the current print's kWh/cost and 6 h of samples.
`/api/state` also carries a small `plug` block.

## Config

```toml
price_per_kwh = 0.30   # used when a push has no price; 0 = no $ shown
control_from = ["192.0.2.10"]   # the automation host
```

**Power on at start:** with the printer off, Start next / Retry raises `plug.power_request` in `/api/state` (max 3 min); the automation host turns the plug on (HA: a rest binary_sensor on that field + an automation, see the Rambo package), p3d waits up to 2 min for the USB port, then starts. p3d still needs no token.

Per-print kWh and cost are saved in the print log (`kwh`, `cost` columns; older rows stay blank). The meter is read at job start and end
(reading must be under 5 min old); if the start was missed, the samples between start and end are used. Samples are kept 48 h in the state dir.

## Home Assistant example

```yaml
rest_command:
  p3d_plug:
    url: "http://P3D_HOST:8765/api/plug"
    method: POST
    content_type: "application/json"
    payload: >
      {"on": {{ is_state('switch.printer_plug','on') | lower }},
       "power_w": {{ states('sensor.printer_plug_power') | float(none) | tojson }},
       "energy_kwh": {{ states('sensor.printer_plug_energy') | float(none) | tojson }},
       "today_kwh": {{ states('sensor.printer_plug_energy_today') | float(none) | tojson }},
       "source": "home-assistant"}

automation:
  - alias: Push printer plug to p3d
    trigger:
      - platform: time_pattern
        seconds: "/30"
    action:
      - service: rest_command.p3d_plug
```
