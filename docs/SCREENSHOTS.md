# OpenRipper screenshots

These browser captures show the dashboard in Chromium. The queue uses fictional
titles and simulated transfers. The settings screens come from a local Docker
build running the public UVRIP executable without a physical drive.

## Rip queue

Monitor two transfers while a third disc waits for a slot. The write indicator
uses observed progress. The destination meters show how much space is in use.

![Two active rips and one waiting disc](screenshots/rip-queue.jpg)

[Dark appearance](screenshots/rip-queue-dark.png) · [Phone layout](screenshots/rip-queue-mobile.png)

## Check UVRIP

**Test UVRIP** asks the configured executable to scan a simulated disc. The
result confirms OpenRipper can read its responses.

![UVRIP reported three titles from its test disc](screenshots/uvrip.png)

## Queue settings

Set independent limits for ripping and encoding. Disabling automatic starts
leaves running jobs alone.

![Queue automation settings](screenshots/settings.jpg)

## Sonarr and Radarr

Connect existing libraries for imports and naming.

![Sonarr and Radarr connection settings](screenshots/integrations.jpg)

[Back to README](../README.md)
