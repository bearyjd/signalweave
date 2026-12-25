# Dependency licences

Read from installed package metadata on 2026-12-11. Not legal advice; the project licence is
AGPL-3.0-or-later (ADR-0006, accepted 2026-12-12).

| Python package | Declared licence | Used for |
|---|---|---|
| jsonschema, jsonschema-specifications, referencing, attrs, rpds-py | MIT | schema validation |
| paho-mqtt | EPL-2.0 OR BSD-3-Clause | MQTT (take the BSD-3-Clause option) |
| fastapi, pydantic, pydantic-core, annotated-doc, annotated-types, anyio, h11, typing-inspection | MIT | API |
| starlette, uvicorn, click, idna | BSD-3-Clause | API |
| typing-extensions | PSF-2.0 | API |
| numpy | BSD-3-Clause (with 0BSD, MIT, Zlib, CC0-1.0 parts) | camera, SDR (optional) |
| onnxruntime, flatbuffers, protobuf, packaging, opentelemetry-api | MIT, Apache-2.0 or BSD | detector (optional) |
| opencv-python-headless | Apache-2.0, **bundles FFmpeg and other libraries** (`cv2/LICENSE-3RD-PARTY.txt`) | camera (optional) |

All declared licences are permissive and generally combinable into an AGPL-3.0 work.

## To resolve before distributing images or binaries
- The OpenCV wheel redistributes FFmpeg: its licence terms travel with any image that includes the
  camera extras. Read the bundled notices for the exact version.
- The container base is Debian, which includes GPL components; publishing an image carries their
  source-offer obligations.
- Mosquitto (EPL-2.0 OR EDL-1.0) and Prometheus (Apache-2.0) are run as unmodified upstream images,
  not redistributed by this project.
- System packages used on bare metal (SoapySDR modules, libbladeRF, gpsd) are not reviewed here;
  headline licences are in EXISTING-PROJECTS.md.
- The detector model comes from an Apache-2.0 repository; its training data terms are not reviewed. A bundle for Pis without internet
  has the repository's `LICENSE` beside it (`model/LICENSE`). The wheels in it carry their own texts.
