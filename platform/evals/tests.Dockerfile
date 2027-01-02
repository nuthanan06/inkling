# What the portal's tests run in. Built with the network on; the tests then run with it off.
FROM python:3.13-slim
RUN pip install --no-cache-dir --disable-pip-version-check pytest==8.4.2
WORKDIR /app
