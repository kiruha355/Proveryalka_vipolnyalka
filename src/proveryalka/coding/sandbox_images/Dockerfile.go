FROM golang:1.23-alpine
RUN adduser -D -u 10001 -s /bin/sh sandbox
USER 10001:10001
WORKDIR /workspace
