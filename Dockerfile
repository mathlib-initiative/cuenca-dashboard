# Cuenca dashboard image. The application uses only the Python standard library.
#
# The base image is pinned by digest: the official python:3.12-slim image
# (Python 3.12.16 on Debian 13). Update the digest deliberately and record it
# in the release notes.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

FROM ${PYTHON_IMAGE} AS build
WORKDIR /source
COPY scripts/build-release scripts/build-release
COPY src/cuenca_dashboard src/cuenca_dashboard
RUN python -I scripts/build-release --output /release \
    && cp /release/cuenca-dashboard-*.pyz /release/cuenca-dashboard.pyz

FROM ${PYTHON_IMAGE}
COPY --from=build /release/cuenca-dashboard.pyz /opt/cuenca-dashboard/cuenca-dashboard.pyz
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
EXPOSE 8098
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-I", "/opt/cuenca-dashboard/cuenca-dashboard.pyz", "healthcheck", "--config", "/etc/cuenca-dashboard/config.json"]
ENTRYPOINT ["python", "-I", "/opt/cuenca-dashboard/cuenca-dashboard.pyz"]
CMD ["serve", "--config", "/etc/cuenca-dashboard/config.json"]
