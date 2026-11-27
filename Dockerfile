# syntax=docker/dockerfile:1
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN addgroup --system bot && adduser --system --ingroup bot bot

WORKDIR /app
COPY requirements.txt ./
RUN --mount=type=secret,id=build_ca \
    if test -r /run/secrets/build_ca; then export PIP_CERT=/run/secrets/build_ca; fi \
    && python -m pip install pip==26.3 \
    && python -m pip install --require-hashes -r requirements.txt

COPY --chown=bot:bot --chmod=u=rwX,go= app ./app
USER bot

CMD ["python", "-m", "app.bot"]
