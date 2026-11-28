"""Constants for the Oelo Lights integration."""

DOMAIN = "oelo_lights"

# Title given to each new config entry. HA shows it on the Devices & Services
# card, and it becomes the device name (light.py uses entry.title in
# DeviceInfo). The "JLH" suffix tells this fork apart from the upstream
# Cinegration integration. Changing it doesn't rename existing entries; they
# keep the title they were created with until renamed in the HA UI.
# Keep this in sync with "name" in manifest.json and hacs.json.
INTEGRATION_TITLE = "Oelo Lights JLH"
