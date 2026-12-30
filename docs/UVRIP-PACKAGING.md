# UVRIP packaging

Docker, desktop and CI use [the same installer](../scripts/install_uvrip.py).
It downloads the Linux x64 or Windows x64 archive from
[UVRIP v0.1.0](https://github.com/redharp/uvrip/releases/tag/v0.1.0), compares
it against a SHA-256 digest stored in the repository, then installs the CLI with
its upstream license and dependency notices. Downloads happen at build time.
OpenRipper never downloads an engine when you insert a disc.

The Linux release needs glibc. The Docker image uses Debian and adds
`/opt/uvrip` to `PATH`. The Windows desktop package places
`uvrip\uvrip.exe` beside the application. Move the entire application folder
together. Python wheels and source archives contain no engine executable.

## Check the installation

Run this command on the server, with a path to the executable if necessary.

```sh
uvrip scan --device mock:// --mock-titles 2 --json
```

For Docker use `docker compose exec openripper uvrip scan --device mock:// --mock-titles 2 --json`.
The last line should contain a version-1 result with two titles. This checks
the real executable and the JSON interface without accessing a drive. The
dashboard's simulation mode runs independently of the CLI.

For a source checkout, use `python scripts/install_uvrip.py build/uvrip`.
Set `OPENRIPPER_ENGINE_COMMAND` to the absolute path to that executable on the
server. Supply only the filename and path, without command arguments. In a
container this must be a path inside the image or a mounted volume.

## Upgrade the pin

Review both archives and [their published checksums](https://github.com/redharp/uvrip/releases/download/v0.1.0/SHA256SUMS).
Update the version and both digests in the installer together. Check for
changes to the archive layouts, bundled notices and protocol. Run the adapter
tests with `OPENRIPPER_ENGINE_BIN` pointing to the new executable, then build
both the Docker image and the Windows desktop package. The installer runs a
two-title scan as part of each build.
