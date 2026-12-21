# speedcheck in a container: core providers only (no browser).
#
#   docker build -t speedcheck .
#   docker run --rm speedcheck run --json
#   docker run -d --name speedcheck -v speedcheck-data:/data speedcheck monitor --every 30m
#   docker run -d -p 9283:9283 -v speedcheck-data:/data speedcheck serve --host 0.0.0.0
#
# History lives in /data; mount a volume there to keep it.

FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim
# iputils-ping lets speedcheck measure latency to the default gateway.
RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels \
    && useradd --create-home --uid 10001 speedcheck \
    && mkdir /data && chown speedcheck /data
USER speedcheck
ENV SPEEDCHECK_DATA_DIR=/data \
    SPEEDCHECK_NO_UPDATE_CHECK=1 \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 9283
ENTRYPOINT ["speedcheck"]
CMD ["run"]
