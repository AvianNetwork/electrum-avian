FROM debian:bullseye@sha256:43ef0c6c3585d5b406caa7a0f232ff5a19c1402aeb415f68bcd1cf9d10180af8

# Pin the distro packages. These sources are http, not https, because apt cannot
# speak https until ca-certificates is installed -- and the step that used to
# install it first ("apt install ca-certificates" against the base image's own
# sources) no longer works: bullseye has left the live Debian mirrors, so those
# fetches now 404. Taking ca-certificates from the pinned snapshot below instead
# makes the certificate set reproducible as well. apt still verifies the
# archive's GPG signature, which is what actually authenticates a package.
COPY apt.sources.list /etc/apt/sources.list
COPY apt.preferences /etc/apt/preferences.d/snapshot
COPY apt.conf /etc/apt/apt.conf.d/99-snapshot

ENV LC_ALL=C.UTF-8 LANG=C.UTF-8
ENV DEBIAN_FRONTEND=noninteractive

RUN dpkg --add-architecture i386 && \
    apt-get update -q && \
    apt-get install -qy --allow-downgrades \
        ca-certificates \
        wget \
        gnupg2 \
        dirmngr \
        python3-software-properties \
        software-properties-common \
        git \
        p7zip-full \
        make \
        mingw-w64 \
        mingw-w64-tools \
        autotools-dev \
        autoconf \
        autopoint \
        libtool \
        gettext \
        sudo \
        nsis \
        && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get autoremove -y && \
    apt-get clean

# WineHQ's package signing key, pinned by fingerprint instead of by the digest
# of the key file. A key file's bytes change whenever it is re-exported -- one
# added signature or a refreshed expiry is enough -- and that is exactly what
# broke this build: the file still holds the same key, so a digest mismatch
# said nothing about its authenticity. The fingerprint is the key's identity.
# This is the key WineHQ publishes, and the key that actually signs the
# repository: dists/bullseye/InRelease carries its signature, issuer
# wine-devel@winehq.org.
#
# The Release.key fetched here before belonged to "Sebastian Lackner (WineHQ
# packages)" and expired on 2025-11-20. It signs nothing in the repository, so
# it is no longer installed.
RUN wget -nc https://dl.winehq.org/wine-builds/winehq.key && \
        gpg --show-keys --with-colons winehq.key \
            | awk -F: '$1=="fpr"{print $10}' \
            | grep -qx "D43F640145369C51D786DDEA76F1A20FF987672F" && \
        apt-key add winehq.key && \
        rm winehq.key && \
    apt-add-repository https://dl.winehq.org/wine-builds/debian/ && \
    apt-get update -q && \
    apt-get install -qy --allow-downgrades \
        wine-stable-amd64:amd64=8.0.1~bullseye-1 \
        wine-stable-i386:i386=8.0.1~bullseye-1 \
        wine-stable:amd64=8.0.1~bullseye-1 \
        winehq-stable:amd64=8.0.1~bullseye-1 \
        libvkd3d1:amd64=1.3~bullseye-1 \
        libvkd3d1:i386=1.3~bullseye-1 \
        && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get autoremove -y && \
    apt-get clean

# create new user to avoid using root; but with sudo access and no password for convenience.
ARG UID=1000
ENV USER="user"
ENV HOME_DIR="/home/${USER}"
ENV WORK_DIR="${HOME_DIR}/wspace" \
    PATH="${HOME_DIR}/.local/bin:${PATH}"
RUN useradd --uid $UID --create-home --shell /bin/bash ${USER}
RUN usermod -append --groups sudo ${USER}
RUN echo "%sudo ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers
WORKDIR ${WORK_DIR}
RUN chown --recursive ${USER} ${WORK_DIR}
RUN chown ${USER} /opt
USER ${USER}

RUN mkdir --parents "/opt/wine64/drive_c/electrum"
