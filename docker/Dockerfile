# syntax=docker/dockerfile:1
#
# Test platform for Salt formulas and extensions: a SaltStack NG container
# image (Salt onedir in /opt/saltstack/salt) with systemd as PID 1, sshd and
# the tools tests commonly need. salt-minion and salt-master are installed as
# systemd units but not enabled.
#
# systemd needs a writable cgroup and tmpfs /run, e.g.:
#
#   docker run -d --name test --privileged --cgroupns=private \
#     --tmpfs /run --tmpfs /run/lock IMAGE
#   docker exec test salt-call --local state.apply
#
# Built by `scripts/images.py docker-build` from the repository root:
#
#   scripts/images.py docker-build --os debian-13 --arch x86_64 --version 4009.0.0

ARG BASE_IMAGE=ghcr.io/saltstackng/salt:latest

FROM ${BASE_IMAGE}

ARG BASE_IMAGE
ARG OS
ARG VERSION
ARG SOURCE=https://github.com/SaltStackNG/testing-toolchain

LABEL org.opencontainers.image.title="SaltStack NG test platform ${OS}" \
      org.opencontainers.image.description="SaltStack NG with systemd and sshd for testing Salt formulas and extensions" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.base.name="${BASE_IMAGE}" \
      org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.vendor="SaltStack NG" \
      org.opencontainers.image.licenses="Apache-2.0" \
      io.saltstackng.os="${OS}"

ENV container=docker

# systemd, sshd, the tools tests commonly need and the kitchen-salt
# verifier's dependencies (ruby, gem, git, patch)
RUN set -eu; \
    if command -v apt-get >/dev/null; then \
        apt-get update; \
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
            systemd systemd-sysv dbus openssh-server openssh-client sudo \
            ca-certificates curl gnupg iproute2 iputils-ping procps \
            findutils hostname less tar gzip xz-utils lsb-release \
            ruby ruby-dev git patch; \
        rm -rf /var/lib/apt/lists/*; \
    elif command -v dnf >/dev/null; then \
        dnf install -y --allowerasing --setopt=install_weak_deps=False \
            systemd dbus openssh-server openssh-clients sudo \
            ca-certificates curl gnupg2 iproute iputils procps-ng \
            findutils hostname less tar gzip xz which \
            ruby ruby-devel git-core patch; \
        dnf clean all; \
        rm -rf /var/cache/dnf; \
    elif command -v zypper >/dev/null; then \
        zypper --non-interactive install --no-recommends \
            systemd dbus-1 openssh-server openssh-clients sudo \
            ca-certificates curl gpg2 iproute2 iputils procps \
            findutils hostname less tar gzip xz which gawk \
            ruby ruby-devel git-core patch; \
        zypper clean --all; \
    else \
        echo "${BASE_IMAGE} has none of apt-get, dnf or zypper" >&2; \
        exit 1; \
    fi; \
    test -x /usr/lib/systemd/systemd

COPY files/systemd/ /etc/systemd/system/

# Salt on the default PATH, also for systemd units and SSH sessions; the
# minion and master stay disabled, a test enables the role it needs.
# Host keys are generated on the first boot, not baked into the image, by
# sshd-keygen@ on RHEL-like systems and ssh-host-keys.service elsewhere.
# /etc/shadow with mode 0000 (RHEL-like) is made readable by its owner,
# root: hosts with the AppArmor unix-chkpwd profile (Ubuntu 25.04+) deny
# unix_chkpwd the capability to read it otherwise, which breaks PAM, e.g.
# SSH logins. sssd, which authselect configures on RHEL-like systems, does
# not run in a container: user and group lookups use the local files only.
# kitchen-salt runs its verifier with /opt/chef/embedded/bin/{ruby,gem}.
# Units that cannot work in a container are masked.
RUN set -eu; \
    for binary in /opt/saltstack/salt/salt /opt/saltstack/salt/salt-* /opt/saltstack/salt/spm; do \
        if [ -f "${binary}" ] && [ -x "${binary}" ]; then ln -sf "${binary}" /usr/bin/; fi; \
    done; \
    salt-call --version; \
    mkdir -p /etc/salt/minion.d /etc/salt/master.d /srv/salt /srv/pillar; \
    rm -f /etc/ssh/ssh_host_*; \
    for file in /etc/shadow /etc/gshadow; do \
        if [ -e "${file}" ] && [ "$(stat -c %a "${file}")" = 0 ]; then chmod 0400 "${file}"; fi; \
    done; \
    if [ -f /etc/nsswitch.conf ]; then \
        sed -i -E '/^(passwd|group|shadow|gshadow|netgroup|automount|services|sudoers):/s/[[:space:]]+sss\b//' \
            /etc/nsswitch.conf; \
    fi; \
    mkdir -p /opt/chef/embedded/bin; \
    ln -sf "$(command -v ruby)" /opt/chef/embedded/bin/ruby; \
    ln -sf "$(command -v gem)" /opt/chef/embedded/bin/gem; \
    if [ ! -e /usr/lib/systemd/system/sshd-keygen@.service ]; then \
        systemctl enable ssh-host-keys.service; \
    fi; \
    if [ -e /usr/lib/systemd/system/sshd.service ]; then \
        systemctl enable sshd.service; \
    else \
        systemctl enable ssh.service; \
        if [ -e /usr/lib/systemd/system/ssh.socket ]; then \
            systemctl disable ssh.socket; \
        fi; \
    fi; \
    systemctl mask \
        dev-hugepages.mount sys-fs-fuse-connections.mount \
        systemd-remount-fs.service systemd-firstboot.service systemd-modules-load.service \
        systemd-udevd.service systemd-udev-trigger.service \
        getty.target console-getty.service; \
    systemctl set-default multi-user.target

STOPSIGNAL SIGRTMIN+3

CMD ["/usr/lib/systemd/systemd"]
