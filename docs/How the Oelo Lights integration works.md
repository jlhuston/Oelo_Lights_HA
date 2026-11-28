# How the Oelo Lights integration works

This document explains the internals of the `oelo_lights_jlh` Home Assistant customintegration, with extra detail on the lighting-pattern system since that is thepart most likely to be changed.

---

## 1. File map


| File                                                       | Role                                                                                                                                                               |
|------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `custom_components/oelo_lights_jlh/__init__.py`                | Integration entry point. Forwards the config entry to the `light` platform on setup, and unloads it on removal.                                                    |
| `custom_components/oelo_lights_jlh/config_flow.py`             | UI setup wizard. Asks for the controller IP, validates it by calling `GET /getController`, and supports a "Reconfigure" flow to change the IP later.               |
| `custom_components/oelo_lights_jlh/light.py`                   | **All runtime logic.** A polling coordinator, six `OeloLight` entities (one per zone), command building, brightness scaling, debouncing and state persistence.     |
| `custom_components/oelo_lights_jlh/patterns.py`                | **The pattern catalogue.** A single dict `pattern_commands` mapping a display name to a controller URL template. This is what shows up as the "Effect" list in HA. |
| `custom_components/oelo_lights_jlh/const.py`                   | `DOMAIN = "oelo_lights_jlh"`.                                                                                                                                          |
| `custom_components/oelo_lights_jlh/translations/en.json`       | UI strings for the config flow (titles, error messages).                                                                                                           |
| `custom_components/oelo_lights_jlh/manifest.json`, `hacs.json` | HA / HACS metadata. No external Python requirements.                                                                                                               |
| `.github/workflows/main.yml`                               | CI: runs `hassfest` and the HACS validator on push, PR and nightly. There are no unit tests.                                                                       |


---

## 2. The Oelo controller API (as used here)

The controller is a local HTTP device with no authentication. The integrationuses just two endpoints:


| Endpoint                                          | Used for                              | Response                                                                                                                           |
|---------------------------------------------------|---------------------------------------|------------------------------------------------------------------------------------------------------------------------------------|
| `GET http://<ip>/getController`             | Setup validation and status polling   | JSON **list** of zone objects. The code only reads `num` (zone number 1–6) and `pattern` (string, `"off"` when the zone is off). |
| `GET http://<ip>/setPattern?<params>` | Every command: on, off, color, effect | Plain text. The code expects `"Command Received"` but treats any HTTP 2xx as success.                                              |


`setPattern` query parameters:


| Param                 | Meaning                                                    | Values seen in this repo                                                                                                                              |
|-----------------------|------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------|
| `patternType`         | Animation style                                            | `stationary`, `twinkle`, `march`, `river`, `split`, `takeover`, `fade`, `streak`, `sprinkle`, `chase`, `bolt`, plus `custom` (solid colour) and `off` |
| `num_zones` / `zones` | Which zone(s) to drive                                     | Always `num_zones=1` and `zones=<this entity's zone>`                                                                                           |
| `num_colors`          | How many RGB triples are in `colors`                       | 1–14                                                                                                                                                |
| `colors`              | Flat comma-separated list `r,g,b,r,g,b,...` (0–255 each) | Length must be `num_colors × 3`                                                                                                                      |
| `direction`           | Animation direction                                        | `R` in all patterns, `F` for custom/off                                                                                                               |
| `speed`               | Animation speed                                            | 1–20 in patterns, `0` for solid                                                                                                                     |
| `gap`                 | Spacing between colour groups                              | `0` (only `1` in "Fresh Cut Grass")                                                                                                                   |
| `other`, `pause`      | Reserved / pause                                           | Always `0`                                                                                                                                            |


>
> These meanings are inferred from usage. The repo has no formal API spec. The
> manifest points to `https://web.api.cindev.com/oelo/docs/integration.pdf`.
>

---

## 3. Startup flow

```
HA starts / entry added  
  └─ __init__.async_setup_entry  
       └─ forwards to light.async_setup_entry  
            ├─ create OeloDataUpdateCoordinator(ip)       (polls /getController every 30 s)  
            ├─ await first refresh                         (setup fails/retries if controller unreachable)  
            ├─ load Store  ".storage/oelo_lights_jlh_entity_data_<entry_id>"  
            ├─ hass.data[DOMAIN][entry_id] = {coordinator, store, stored_entity_data}  
            └─ create OeloLight for zones 1..6             (zone count is hard-coded)  
                 └─ async_added_to_hass  
                      ├─ subscribe to coordinator updates  
                      └─ restore last on/off, brightness, effect, rgb from HA's RestoreEntity
```

Each zone becomes `light.<device>_zone_N`. Unique ID: `<entry_id>_zone_<N>`. All six share one device.

---

## 4. Reading state (polling)

`OeloDataUpdateCoordinator._async_update_data` fetches `/getController` every 30 seconds.That single request covers all six zones. For each entity, `_handle_coordinator_update`:

1. If the poll failed, it marks the entity **unavailable**.
2. It finds the dict with `num == zone`. If the zone or its `pattern` key is missing, it marks the entity unavailable.
3. It sets **on/off only**: `on = (pattern != "off")`. When the zone goes off, it clears the remembered effect.


**Important limitation:** only on/off is read back from the controller.Colour, brightness and the active effect shown in HA are what *HA last sent*,not what the controller reports. If someone changes the pattern from the Oeloapp, HA keeps showing the old effect name while the zone stays on.

---

## 5. Sending commands

### 5.1 `async_turn_on(**kwargs)` decision tree

Exactly one branch runs, in this priority order:

1. **`effect` given (not `None`)** → look the name up in `pattern_commands` and build the URL from that template (see §6). The reported `rgb_color` becomes the pattern's **first** colour. An unknown effect name logs an error and does nothing. Any `rgb_color` in the same call is **ignored**. A scene recall sends `effect`, `rgb_color` and `brightness` together, and while a pattern is active `rgb_color` is only its first colour. If the colour were checked first, recalling a pattern scene would set a solid colour instead.
2. **`rgb_color` given (no effect)** → build a `patternType=custom` solid-colour URL with 1 colour. This clears the effect.
3. **Turning on from off, or only `brightness` given** → replay something, in this
order:
1. the remembered effect (`_intended_effect`), rebuilt from `pattern_commands`;
2. otherwise the **last successful command** (LSC) URL saved in the Store;
3. otherwise solid white.

- **Already on, no arguments** → nothing is sent.


After building the URL it:

- updates internal state **optimistically**: on, brightness, rgb, effect, then writes HA state immediately;
- saves the LSC to the Store if it changed;
- sends the URL through the debouncer (§5.3). Success marks the entity available. Failure marks it unavailable.

### 5.2 Brightness

The controller has no brightness parameter. Brightness is emulated by**scaling every value in `colors` by `brightness / 255`** before sending(`_adjust_colors_in_url`; inline for solid colours). The LSC is stored**unscaled**, so brightness can be re-applied later without losing colour.

Consequence for patterns: a pattern's colours are "100% brightness" values.Dim colours in a pattern (e.g. `0,28,2` in *Pumpkin Patch*) get dimmer still at low brightness.

### 5.3 Debouncing (`_buffered_send_request` / `_debounce_and_send`)

Each entity has its own 1-second debounce (`_debounce_interval = 1.0`):

- Each new command cancels any pending, unsent command for that zone.
- After 1 s with no newer command, the latest URL is sent once (10 s timeout).
- Earlier callers get `CancelledError`. This is caught, and their optimistic state remains.

So dragging a brightness slider sends one request rather than dozens. It alsomeans **every command reaches the controller about 1 s after it is issued**.

### 5.4 `async_turn_off`

This sets state to off optimistically, then sends `patternType=off&colors=0,0,0`through the same debouncer. If HA already thinks the zone is off, it does nothing.

---

## 6. The pattern system (`patterns.py`)

### 6.1 Format

```python
pattern_commands = {  
"<Category>: <Pattern Name>": "setPattern?patternType=<type>&num_zones=1&zones={zone}"  
"&num_colors=<N>&colors=r,g,b,r,g,b,...,&direction=R"  
"&speed=<s>&gap=<g>&other=0&pause=0",  
...  
}
```

- **Key** = the text shown in HA's effect dropdown, and the value used in`light.turn_on` with `effect: "..."`. The `Category: Name` prefix is just a namingconvention. HA shows them in **dict insertion order**.
- **Value** = a relative URL template. It has no scheme or host. The host is filled in at runtime.
- There are currently 65 patterns: 23 stationary, 13 twinkle, 6 march, 6 river,4 split, 4 takeover, 3 fade, 2 streak, 2 sprinkle, 1 chase, 1 bolt. All have`num_colors` consistent with their `colors` list.

### 6.2 How a template becomes a request (`_get_base_effect_url`)

1. It parses the template's query string.
2. It **overwrites** `zones` with the entity's zone number and forces `num_zones=1`.The `{zone}` placeholder is never string-formatted. It is replaced at this step, so it is cosmetic.
3. It rebuilds the URL as `http://<controller ip>/setPattern?...`.
4. `_adjust_colors_in_url` then scales colours for brightness. It drops non-numericentries, which removes the trailing comma in `colors=...,` that every template has.Values are URL-encoded, so commas go out as `%2C`.


### 6.3 Rules when adding or editing a pattern

- `num_colors` **must equal** the number of RGB triples in `colors`. `_adjust_colors_in_url`only warns if the count isn't a multiple of 3. It doesn't check `num_colors`.
- The **first colour** becomes the `rgb_color` HA reports while the effect is active.Put the most representative colour first.
- Pattern names must be unique (dict keys). **Renaming or removing** a pattern breaksautomations and scenes that reference the old name. A zone whose restored effect nolonger exists falls back to replaying the saved LSC URL.
- Repeating a colour (e.g. `255,0,0` three times) is how existing patterns control therelative width of colour bands in stationary, march and similar types.
- Values must be 0–255 integers.
- The integration only reads patterns at import time, so **restart HA** after editing `patterns.py`.

### 6.4 Known quirk: effect name recovered from LSC

When turning on with no remembered effect, the code replays the stored LSC URL.To display an effect name, it picks the **first** pattern in `pattern_commands`whose `patternType` matches. Any `stationary` LSC therefore shows as*"American Liberty: Standing with Red White and Blue"*. The lights themselves arecorrect, because the exact stored URL is sent. Only the label in HA is wrong.

---

## 7. Persistence across restarts

Two mechanisms work together:


| What                                                    | Where                                                                                   | Used for                                                                                                  |
|---------------------------------------------------------|-----------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------|
| on/off, brightness, effect, rgb                         | HA's `RestoreEntity` (last state attributes)                                            | Restoring UI state and which effect to replay                                                             |
| Last successful command URL (unscaled colours) per zone | `.storage/oelo_lights_jlh_entity_data_<entry_id>`, keys `zone_<N>_last_command` | Replaying the exact last command on "turn on" when no effect is remembered (e.g. last was a solid colour) |


The first poll after startup corrects on/off to match the controller.

---

## 8. Config flow

- **User step:** checks the IP format with `ipaddress`, calls `/getController`, and requiresa JSON list in the response. The unique ID is the IP, so the same controller can't be added twice.The entry title is always "Oelo Lights".
- **Reconfigure step:** validates the new IP, rejects an IP already used by another entry,then updates the entry and reloads it.

---

## 9. Other observations (not blocking pattern work)

- `light.py` defines its own `async_unload_entry`. HA never calls it, because platforms don'tget that hook, so `hass.data[DOMAIN][entry_id]` isn't cleaned up on unload. The real unload isin `__init__.py`, which uses the older `async_forward_entry_unload`. The newer API is`async_unload_platforms`.
- The coordinator listener's unsubscribe callback isn't kept, so it isn't removed when an entity is removed.
- `manifest.json` declares `iot_class: local_push`, but the integration polls, so `local_polling` is accurate.
- The `except ImportError` fallback at the top of `light.py` exists to run outside HA. Its"Solid White" template uses a different format (`http://{ip}/...`) from `patterns.py`.
- The zone count (6) and the poll interval (30 s) are hard-coded.

 
