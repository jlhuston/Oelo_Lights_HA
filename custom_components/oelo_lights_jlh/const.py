"""Constants for the Oelo Lights integration."""

# Integration domain. It must match the folder name under custom_components/
# and "domain" in manifest.json. The "_jlh" suffix keeps this fork separate
# from the upstream "oelo_lights" integration, so both can be installed at
# once. It also prefixes this integration's storage file
# (.storage/oelo_lights_jlh_entity_data_<entry_id>). Changing it makes HA treat
# the integration as a new one: existing config entries must be re-added.
DOMAIN = "oelo_lights_jlh"

# Title given to each new config entry. HA shows it on the Devices & Services
# card, and it becomes the device name (light.py uses entry.title in
# DeviceInfo). With has_entity_name, entity IDs are generated from it as
# light.oelo_lights_jlh_zone_<N>. The "JLH" suffix tells this fork apart from the upstream
# Cinegration integration. Changing it doesn't rename existing entries; they
# keep the title they were created with until renamed in the HA UI.
# Keep this in sync with "name" in manifest.json and hacs.json.
INTEGRATION_TITLE = "Oelo Lights JLH"
