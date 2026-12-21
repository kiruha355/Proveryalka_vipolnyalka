FROM eclipse-temurin:21-jdk-alpine
RUN adduser -D -u 10001 -s /bin/sh sandbox \
 && apk add --no-cache maven
USER 10001:10001
WORKDIR /workspace
