# SaltStack NG testing toolchain

Test platforms for Salt formulas and extensions, built from
[SaltStack NG](https://github.com/SaltStackNG/salt) for `x86_64` and `arm64`:

| Kind | Image | Contents |
|------|-------|----------|
| `docker` | `ghcr.io/saltstackng/testing-toolchain/<os>:<version>` | `ghcr.io/saltstackng/salt:<version>-<os>` with systemd as PID 1, sshd and test tools |
| `containerdisk` | `ghcr.io/saltstackng/testing-toolchain/containerdisk-<os>:<version>` | KubeVirt containerDisk: the OS cloud image with the Salt onedir and cloud-init |

Operating systems (`catalog.yml`): `almalinux-9`, `amazonlinux-2023`,
`centos-stream-9`, `debian-12`, `debian-13`, `opensuse-leap-16`,
`rockylinux-9`, `ubuntu-2204`, `ubuntu-2404`, `ubuntu-2604`.

In both kinds Salt lives in `/opt/saltstack/salt` with its commands linked
into `/usr/bin`, and `salt-minion.service` / `salt-master.service` are
installed but **not enabled**: a test or the first boot chooses the role.

## Using the images

### docker

systemd needs a writable cgroup and a tmpfs `/run`:

```sh
docker run -d --name test --privileged --cgroupns=private \
  --tmpfs /run --tmpfs /run/lock \
  -v ./states:/srv/salt \
  ghcr.io/saltstackng/testing-toolchain/debian-13:4009.0.0
docker exec test salt-call --local state.apply
docker exec test systemctl enable --now salt-minion
```

sshd runs with host keys generated on the first boot. Root logs in with a
key, e.g. for salt-ssh: mount or copy it to `/root/.ssh/authorized_keys`.

Installed on top of Salt: systemd, dbus, openssh server and client, sudo,
curl, gnupg, iproute, ping, procps, findutils, hostname, less, tar, gzip,
xz, which.

### containerdisk

The minion is disabled, so its configuration and role are set with
cloud-init at first boot:

```yaml
apiVersion: kubevirt.io/v1
kind: VirtualMachine
metadata:
  name: salt-minion
spec:
  runStrategy: Always
  template:
    spec:
      domain:
        resources:
          requests:
            memory: 2Gi
        devices:
          disks:
            - name: root
              disk: {bus: virtio}
            - name: cloudinit
              disk: {bus: virtio}
      volumes:
        - name: root
          containerDisk:
            image: ghcr.io/saltstackng/testing-toolchain/containerdisk-debian-13:4009.0.0
        - name: cloudinit
          cloudInitNoCloud:
            userData: |
              #cloud-config
              write_files:
                - path: /etc/salt/minion.d/master.conf
                  content: |
                    master: salt-master.example.svc
              runcmd:
                - systemctl enable --now salt-minion
```

The disks also have `qemu-guest-agent`. `/etc/machine-id` is empty, so every
VM gets its own.

## Building in CI

`.github/workflows/build-images.yml` runs manually (**Actions → Build
Images → Run workflow**):

| Input | Description |
|-------|-------------|
| `version` | SaltStack NG version, e.g. `4009.0.0`: the tag of the docker base image `ghcr.io/saltstackng/salt:<version>-<os>` and of every built image |
| `onedir-url` | containerdisk only: where Salt comes from. Either the URL of a SaltStackNG/salt Actions run, e.g. `https://github.com/SaltStackNG/salt/actions/runs/52543841012`, whose `salt-*-onedir-linux-<arch>.tar.xz` artifacts are used, or the URL of the onedir tarball with `{arch}` replaced by `x86_64` / `arm64`, e.g. `https://example.com/salt-3009.0-onedir-linux-{arch}.tar.xz` |
| `kind` | `all`, `docker` or `containerdisk` |
| `os` | Comma separated operating systems, or `all` |
| `arch` | `all`, `x86_64` or `arm64` |
| `push` | Push the images to ghcr.io |
| `latest` | Also tag the pushed images `latest` |

Every OS and arch is built on a native runner (`ubuntu-24.04`,
`ubuntu-24.04-arm`), smoke tested, pushed by digest and merged into one
multi-arch tag per kind and OS. The tags are only created when every
selected build succeeded.

Smoke tests:

- docker: boots systemd (must reach `running`, no failed units), runs
  `salt-call --version` and a `file.managed` state, checks the minion and
  master are disabled, sshd is active and `salt-call` works over SSH.
- containerdisk: boots the qcow2 in QEMU (BIOS on x86_64 and UEFI on arm64,
  as KubeVirt does) with a cloud-init NoCloud seed that runs the same Salt
  checks and powers off; the result is read from the serial console.

Access:

- The docker kind pulls `ghcr.io/saltstackng/salt` with the workflow's
  `GITHUB_TOKEN`. While that package is private, grant this repository read
  access in its package settings (**Manage Actions access**).
- `onedir-url` may point at an Actions run, a public URL, a release asset or a
  workflow artifact of the API (`https://api.github.com/repos/<owner>/<repo>/actions/artifacts/<id>/zip`,
  the zip is unpacked). Artifacts are only kept for a few days (7 for the
  onedir of SaltStackNG/salt CI), an expired one is reported as such.
  Downloading artifacts needs a token even from a public repository: for
  github.com URLs the `ONEDIR_TOKEN` secret, or else `GITHUB_TOKEN`, is sent.
  If `GITHUB_TOKEN` is refused, add an `ONEDIR_TOKEN` secret with read access
  to the Actions of SaltStackNG/salt (fine-grained token, `Actions: read`).

## Building locally

Requirements: Python 3.10+ with PyYAML, Docker with buildx; for containerdisk
also `virt-customize` (`libguestfs-tools libguestfs-xfs isc-dhcp-client` on
Debian/Ubuntu), `qemu-img`, `qemu-system-*`, `cloud-localds`
(`cloud-image-utils`) and, for arm64, `qemu-efi-aarch64`.

```sh
# docker: build, then boot and test it
scripts/images.py docker-build --os debian-13 --arch x86_64 --version 4009.0.0
scripts/images.py docker-smoke ghcr.io/saltstackng/testing-toolchain/debian-13:4009.0.0-x86_64

# containerdisk: qcow2 from a onedir path, URL or Actions run URL (artifacts
# need ONEDIR_TOKEN, e.g. ONEDIR_TOKEN=$(gh auth token)), smoke test, then the image
scripts/images.py qcow2 --os debian-13 --arch x86_64 \
  --onedir salt-3009.0-onedir-linux-x86_64.tar.xz --output build/debian-13-x86_64.qcow2
scripts/images.py qcow2-smoke build/debian-13-x86_64.qcow2 --arch x86_64
scripts/images.py containerdisk-build --os debian-13 --arch x86_64 --version 4009.0.0 \
  --qcow2 build/debian-13-x86_64.qcow2
```

`docker-build --base-image` overrides the SaltStack NG base image. Cloud
images and downloaded onedirs are cached in `.cache/`, cloud images are
verified against the distribution's checksum file on every run.

## Adding an operating system

Add an entry under `os` in `catalog.yml`. The `docker` kind needs
`ghcr.io/saltstackng/salt:<version>-<os>` to exist (`pkg/images/images.yml`
in SaltStackNG/salt); the `containerdisk` kind needs the cloud image's
checksum file URL and the image file name glob in it, per arch.
