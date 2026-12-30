# Third-party software

OpenRipper's source is licensed under [MIT](LICENSE). Its license does not
relicense bundled or separately installed dependencies.

- **[UVRIP](https://github.com/redharp/uvrip)** is MIT licensed. The Docker
  image and Windows desktop package keep its license, third-party notices and
  Rust dependency licenses in the same directory as the CLI.
- **Geist** is redistributed under the
  [SIL Open Font License 1.1](src/openripper/static/Geist-LICENSE.txt).
- **Python dependencies** are listed in `pyproject.toml`. Their licenses and
  notices remain with their upstream distributions.
- **Windows desktop packaging** uses pywebview (BSD-3-Clause) and PyInstaller
  (GPL with a bootloader exception permitting application distribution).
  Microsoft Edge WebView2 Runtime is a separately installed system dependency.
  The Windows package bundles Python and its dependencies; see its `licenses`
  folder for dependency metadata and available license texts.
- **Container components**, including Python, Debian packages and
  PostgreSQL, remain governed by their respective upstream licenses.
- **FFmpeg** is invoked as a separate executable for output checks and
  thumbnails. The Docker image installs Debian's FFmpeg package.
  Windows users can supply their own installation.
- **Impeccable** is optional developer tooling. Local skill installations and
  binaries are excluded from this repository and release packages.

OpenRipper does not include movies, disc images, decryption keys or drive
firmware images. Redistributors must review the terms of every component they package.
