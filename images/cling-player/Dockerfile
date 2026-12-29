# syntax=docker/dockerfile:1
# A DLNA renderer on the UPnP library Cling, see docs/players.md.
# Build from this directory: docker build -t lab/cling-player:latest .
FROM debian:trixie-slim AS build
RUN apt-get update \
    && apt-get install -y --no-install-recommends default-jdk-headless \
    && rm -rf /var/lib/apt/lists/*
# Cling 2.1.2 and its helper library are not on Maven Central, so they are built here
ADD --checksum=sha256:d2c07e0f4b01a392ceeb9771b4d7dcda6a13657c980e7ae788136b7a03892da4 \
    https://github.com/4thline/cling/archive/0ca10d5e73bdc8062eeffad57d67dd8ee260379c.tar.gz \
    /tmp/cling.tar.gz
ADD --checksum=sha256:d1fb3bf914ab592da637e591dcb0c1a3a397dc76d7e05f22aca991298c59b361 \
    https://github.com/4thline/seamless/archive/50c0fe2af31ce0ae4f08292de61cba1ff8c426f7.tar.gz \
    /tmp/seamless.tar.gz
# interfaces Cling is compiled against
ADD --checksum=sha256:91c77044a50c481636c32d916fd89c9118a72195390452c81065080f957de7ff \
    https://repo1.maven.org/maven2/javax/inject/javax.inject/1/javax.inject-1.jar /jars/
ADD --checksum=sha256:1f10b2204cc77c919301f20ff90461c3df1b6e6cb148be1c2d22107f4851d423 \
    https://repo1.maven.org/maven2/javax/enterprise/cdi-api/1.0/cdi-api-1.0.jar /jars/
ADD --checksum=sha256:377d8bde87ac6bc7f83f27df8e02456d5870bb78c832dac656ceacc28b016e56 \
    https://repo1.maven.org/maven2/javax/servlet/javax.servlet-api/3.0.1/javax.servlet-api-3.0.1.jar \
    /jars/
RUN mkdir /cling /seamless \
    && tar xzf /tmp/cling.tar.gz -C /cling --strip-components=1 \
    && tar xzf /tmp/seamless.tar.gz -C /seamless --strip-components=1
COPY *.java /player/
# the export is for Cling's own HTTP client, which the player replaces but Cling refers to
RUN sources=/player \
    && for module in /cling/core /cling/support /seamless/util /seamless/xml /seamless/http; do \
        sources="$sources:$module/src/main/java"; \
    done \
    && javac -proc:none -nowarn -encoding UTF-8 \
        --add-exports java.base/sun.net.www.protocol.http=ALL-UNNAMED \
        -cp "/jars/*" -sourcepath "$sources" -d /classes /player/ClingPlayer.java \
    && cp -r /cling/support/src/main/resources/. /seamless/xml/src/main/resources/. /classes/

# the players image brings the ffmpeg that fetches and decodes the audio
FROM lab/players:latest
RUN apt-get update \
    && apt-get install -y --no-install-recommends default-jre-headless \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /jars /opt/cling-player/jars
COPY --from=build /classes /opt/cling-player/classes
ENTRYPOINT ["java", "-Djava.net.preferIPv4Stack=true", "-cp", "/opt/cling-player/classes:/opt/cling-player/jars/*", "ClingPlayer"]
