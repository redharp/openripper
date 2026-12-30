# OpenRipper screenshots

These Chromium captures show the running app. The [three-drive demo](../README.md#try-it-without-a-drive)
uses original artwork, fictional titles and simulated transfers. The settings
screens come from a local Docker build running the public UVRIP executable.

## Rip queue

Select a second film to follow its progress. Both drives keep working.
Select the large disc or **Details** to inspect the current title and output path.

![Afterlight in focus with two other Blu-rays in the queue](screenshots/rip-queue.jpg)

[Northbound in focus](screenshots/rip-queue-dark.png) · [Light appearance](screenshots/rip-queue-light.jpg) · [Phone layout](screenshots/rip-queue-mobile.png)

## Before inserting a disc

The metallic disc also appears when artwork is unavailable. **Drives** opens
hardware details, tray controls and destination storage.

![A connected drive awaiting a Blu-ray](screenshots/ready.png)

## Discard without publishing

Select reviews to clear and check their staging folders. Temporary files
stay on disk unless you explicitly choose to delete them.

![Select reviews to discard](screenshots/discard.png)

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
