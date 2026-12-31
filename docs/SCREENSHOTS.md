# OpenRipper screenshots

These Chromium captures show the running app. The [three-drive demo](../README.md#try-it-without-a-drive)
uses original artwork, fictional titles and simulated transfers. The UVRIP test screen
comes from a local Docker build running the public UVRIP executable.

## Rip queue

Select any drive to follow its progress. Other drives keep working.
Select the large disc or **Details** to inspect the current title and output path.

![Afterlight in focus with two other Blu-rays in the queue](screenshots/rip-queue.jpg)

[Northbound in focus](screenshots/rip-queue-dark.png) · [Light appearance](screenshots/rip-queue-light.jpg) · [Phone layout](screenshots/rip-queue-mobile.png)

## Choose titles in the queue

The drive list shows each disc and its controls. When a scan needs
your input, the title picker opens in the queue. Select **Later** to keep your
draft in this tab while you work on another disc.

These simulated discs paused in **Preview every disc**. Switching back to
**Auto-rip** leaves those decisions in your hands.

![Choosing a feature while three drives are visible](screenshots/inline-review.png)

[Review on a phone](screenshots/inline-phone.png)

## History and Activity

Search the latest 50 jobs by title, disc, folder or outcome.

![History organized by day](screenshots/history.png)

Pause the feed to inspect a warning while the queue keeps running. Events
come from active jobs and the eight most recent jobs in History.

![Activity timeline with searchable events](screenshots/activity.png)

## Discard without publishing

Select reviews to clear and check their staging folders. Temporary files
stay on disk unless you explicitly choose to delete them.

![Select reviews to discard](screenshots/discard.png)

## Update and test UVRIP

**Test UVRIP** asks the configured executable to scan a simulated disc. The
result confirms OpenRipper can read its responses. You can also
[upload a verified executable](UVRIP-PACKAGING.md#upload-an-executable)
and switch back to the default engine from the same screen.

![UVRIP reported three titles from its test disc](screenshots/uvrip.png)

## Queue settings

Find a setting by name or folder. Set independent limits for ripping and
encoding. Disabling automatic starts leaves running jobs alone.

![Queue automation settings](screenshots/settings.jpg)

## Sonarr and Radarr

Connect existing libraries for imports and naming.

![Sonarr and Radarr connection settings](screenshots/integrations.jpg)

[Back to README](../README.md)
