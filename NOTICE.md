# Third-party notices

This repository is an unofficial fork of DLSS Anything and includes modified source derived from it.

## DLSS Anything

- Project: <https://github.com/zabusa2007/dlss-anything>
- License: MIT
- Copyright: Copyright (c) 2026 DLSS 5 Stream contributors

The original MIT license is retained in [LICENSE](LICENSE).

This repository's changes (including the Bilibili adapter, the local bridge changes, and the
Chromium/Edge adaptations) are released under the same MIT License. The repository is not
affiliated with the upstream maintainers.

## Not included

The repository does **not** include:

- NVIDIA's DLSS 5 model, `nvngx_dlssnr.dll`, or any other NVIDIA neural runtime;
- the DLSS 5 Video Player package or its neural runtime;
- the DLSS Anything Companion App runtime (Python, FFmpeg, yt-dlp, and installers);
- the DLSS Anything browser extension packaged by the upstream project.

The full DLSS 5 Video Player is a separate MIT-licensed project:
<https://github.com/2600th/dlss5-video-player>. Its releases are required for real DLSS 5
rendering. NVIDIA's model and runtime cannot be redistributed by this repository; users must
obtain them from the upstream releases and comply with their licenses.

## Trademarks

DLSS, NVIDIA, GeForce, and RTX are trademarks of NVIDIA Corporation. YouTube is a trademark of
Google LLC. Plex is a trademark of Plex, Inc. Bilibili is a trademark/service mark of its owner.
Microsoft and Edge are trademarks of Microsoft Corporation. Other names are used only to identify
the software and are not intended to imply endorsement.

## Verified environment

The source in this repository was tested on Windows with Microsoft Edge, an RTX 5060 Laptop, the
DLSS Anything Companion v0.1.4, and the full DLSS 5 Video Player v0.28.2 package. The upstream
components retain their own licenses and are not part of this repository.

