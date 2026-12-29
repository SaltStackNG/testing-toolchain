# syntax=docker/dockerfile:1
#
# KubeVirt containerDisk: the OS cloud image with Salt from the onedir,
# cloud-init and a disabled salt-minion, see `scripts/images.py qcow2`.
# KubeVirt runs the VM as the qemu user, uid/gid 107.
#
# Built by `scripts/images.py containerdisk-build`, which puts the disk into
# the build context as image.qcow2.

FROM scratch

ARG OS
ARG VERSION
ARG SALT_VERSION
ARG SOURCE=https://github.com/SaltStackNG/testing-toolchain

LABEL org.opencontainers.image.title="SaltStack NG KubeVirt containerDisk ${OS}" \
      org.opencontainers.image.description="KubeVirt containerDisk of ${OS} with SaltStack NG and cloud-init, salt-minion disabled" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.vendor="SaltStack NG" \
      org.opencontainers.image.licenses="Apache-2.0" \
      io.saltstackng.os="${OS}" \
      io.saltstackng.salt-version="${SALT_VERSION}"

ADD --chown=107:107 image.qcow2 /disk/image.qcow2
