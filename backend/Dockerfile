# syntax=podman/podman-docker:3.4
# Compatible with both docker and podman build
#
# Layer order matters: the dependency manifest and pip install run before any
# source is copied, so a code-only change reuses the pip layer. Keep the RUN/COPY
# instructions below textually stable — editing them invalidates that cache and
# forces a full multi-GB dependency reinstall. The .dockerignore at the context
# root keeps node_modules/.git/host volumes out of the context.
# Vite 8 requires Node 20.19+ (it imports `styleText` from `node:util`). The
# stage was pinned to node:18, so the bundle could not be built at all and every
# rebuild failed here rather than in the application.
FROM node:22-slim as frontend
WORKDIR /frontend
COPY ./frontend/package*.json ./
RUN npm install
COPY ./frontend .
RUN npm run build

FROM python:3.11-slim as backend
WORKDIR /app

# OCR for scanned PDFs. These are OS packages, not Python ones: there is no
# pure-Python way to read an image-only PDF, and a discovered scan with no text
# layer would otherwise enter the registry as an empty document. poppler-utils
# renders pages, tesseract reads them. ~90 MB, paid once in this layer.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-eng poppler-utils ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY ./backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY ./backend /app
COPY --from=frontend /frontend/dist /app/frontend_dist
# Master input-source registry. Baked in so the image is self-contained; the
# quadlet mounts the host copy over /app/registry so edits are picked up without
# a rebuild.
COPY ./registry /app/registry
# Authored artefacts used by the Knowledge Base Builder: the UNHCR ontology and
# the six knowledge-card templates. They are inputs to the demo/seed path, so the
# image must carry them alongside the code.
COPY ./docs /app/docs
RUN pip install gunicorn[uvloop]

# Tell FastAPI where to find the frontend static files
ENV FRONTEND_BUILD_DIR=/app/frontend_dist

# The gunicorn timeout is a *worker* timeout: a request that has not produced a
# response within it gets its worker killed, and the client sees a 502 with
# nothing in the application log. 60s was far too low — a 5 GB upload was killed
# at 120s in deployment and surfaced as "use of closed network connection" in the
# proxy. Long operations run as jobs, but the transfer itself still happens on
# the request, so this must accommodate a slow upload.
CMD ["gunicorn", "app.main:app", "--bind", "0.0.0.0:8000", "--worker-class", "uvicorn.workers.UvicornWorker", "--workers", "4", "--timeout", "1800"]
