#!/usr/bin/env python3
"""
Build, smoke test and publish the testing toolchain images described by
catalog.yml, locally and in .github/workflows/build-images.yml.

Two kinds of images:

docker
    <image_prefix>/<os>: the SaltStack NG image <salt_image>:<version>-<os>
    with systemd as PID 1, sshd and test tools (docker/Dockerfile).

containerdisk
    <image_prefix>/containerdisk-<os>: a KubeVirt containerDisk with the OS
    cloud image, Salt from a onedir tarball, cloud-init and a disabled
    salt-minion (containerdisk/Dockerfile).

Local example:

    scripts/images.py docker-build --os debian-13 --arch x86_64 --version 4009.0.0
    scripts/images.py docker-smoke ghcr.io/saltstackng/testing-toolchain/debian-13:4009.0.0-x86_64

    scripts/images.py qcow2 --os debian-13 --arch x86_64 \\
        --onedir salt-3009.0-onedir-linux-x86_64.tar.xz --output build/debian-13.qcow2
    scripts/images.py qcow2-smoke build/debian-13.qcow2 --arch x86_64
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.parse
import zipfile

import yaml

log = logging.getLogger("images")

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CATALOG = REPO_ROOT / "catalog.yml"
CACHE_DIR = REPO_ROOT / ".cache"
DOCKERFILE = REPO_ROOT / "docker" / "Dockerfile"
CONTAINERDISK_DOCKERFILE = REPO_ROOT / "containerdisk" / "Dockerfile"
SYSTEMD_UNITS = ("salt-minion.service", "salt-master.service")

KINDS = ("docker", "containerdisk")
# Docker tag syntax
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
ONEDIR_RE = re.compile(r"^salt-(?P<version>.+)-onedir-linux-(?P<arch>[^-]+)\.tar\.xz$")
# GNU coreutils (`<hash>  <file>`, `<hash> *<file>`) and BSD (`SHA256 (<file>) = <hash>`)
GNU_CHECKSUM_RE = re.compile(r"^(?P<hash>[0-9a-fA-F]{64,128})\s+\*?(?P<file>\S+)$")
BSD_CHECKSUM_RE = re.compile(
    r"^SHA(?:256|512) \((?P<file>[^)]+)\) = (?P<hash>[0-9a-fA-F]{64,128})$"
)
HASH_BY_LENGTH = {64: "sha256", 128: "sha512"}
# A GitHub Actions run, whose salt-<version>-onedir-linux-<arch>.tar.xz
# artifact is the onedir
RUN_URL_RE = re.compile(
    r"^https://github\.com/(?P<repo>[^/]+/[^/]+)/actions/runs/(?P<run_id>\d+)(?:/attempts/\d+)?/?$"
)
# Hosts the onedir token is sent to, to download release assets or workflow
# artifacts of private repositories
GITHUB_HOSTS = ("github.com", "api.github.com")

SMOKE_MARKER = "SALT-SMOKE-RESULT="
# Run inside the docker image and, through cloud-init, inside the VM
SMOKE_SCRIPT = textwrap.dedent(
    """\
    set -u
    rc=0
    fail() { echo "FAILED: $*"; rc=1; }
    salt-call --version || fail "salt-call --version"
    salt-call --local --retcode-passthrough state.single file.managed \\
        name=/tmp/salt-smoke contents=ok || fail "state.single file.managed"
    [ "$(cat /tmp/salt-smoke 2>/dev/null)" = ok ] || fail "/tmp/salt-smoke content"
    for unit in salt-minion salt-master; do
        state="$(systemctl is-enabled "$unit")"
        [ "$state" = disabled ] || fail "$unit is $state, expected disabled"
    done
    """
)
DOCKER_SMOKE_SCRIPT = SMOKE_SCRIPT + textwrap.dedent(
    """\
    sshd_unit=sshd
    systemctl cat sshd.service >/dev/null 2>&1 || sshd_unit=ssh
    systemctl is-active "$sshd_unit" || fail "$sshd_unit is not active"
    [ -s /etc/ssh/ssh_host_ed25519_key ] || fail "no SSH host keys"
    mkdir -p -m 0700 /root/.ssh
    ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/smoke
    cat /root/.ssh/smoke.pub >> /root/.ssh/authorized_keys
    chmod 0600 /root/.ssh/authorized_keys
    ssh -i /root/.ssh/smoke -o BatchMode=yes -o StrictHostKeyChecking=no \\
        -o UserKnownHostsFile=/dev/null root@127.0.0.1 salt-call --version \\
        || fail "salt-call over SSH"
    # As kitchen does: a regular user over SSH, then sudo
    useradd -m smoke
    echo 'smoke ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/smoke
    mkdir -p -m 0700 /home/smoke/.ssh
    cp /root/.ssh/smoke.pub /home/smoke/.ssh/authorized_keys
    chown -R smoke: /home/smoke/.ssh
    ssh -i /root/.ssh/smoke -o BatchMode=yes -o StrictHostKeyChecking=no \
        -o UserKnownHostsFile=/dev/null smoke@127.0.0.1 sudo -n salt-call --version \
        || fail "sudo salt-call over SSH as a regular user"
    /opt/chef/embedded/bin/ruby --version || fail "kitchen-salt ruby"
    /opt/chef/embedded/bin/gem --version || fail "kitchen-salt gem"
    echo "SALT-SMOKE-RESULT=$rc"
    exit $rc
    """
)
# Salt on the default PATH, also for systemd units and SSH sessions
LINK_BINARIES = (
    "set -e; for binary in /opt/saltstack/salt/salt /opt/saltstack/salt/salt-* "
    '/opt/saltstack/salt/spm; do if [ -f "$binary" ] && [ -x "$binary" ]; then '
    'ln -sf "$binary" /usr/bin/; fi; done'
)
# virt-customize --install does not know every distribution (Amazon Linux)
INSTALL_PACKAGES = (
    "set -e; "
    "if command -v dnf >/dev/null; then "
    "dnf install -y --setopt=install_weak_deps=False {packages}; dnf clean all; "
    "elif command -v apt-get >/dev/null; then "
    "export DEBIAN_FRONTEND=noninteractive; apt-get update; "
    "apt-get install -y --no-install-recommends {packages}; apt-get clean; "
    "elif command -v zypper >/dev/null; then "
    "zypper --non-interactive install --no-recommends {packages}; zypper clean --all; "
    'else echo "none of dnf, apt-get or zypper" >&2; exit 1; fi'
)
# libguestfs relabels in its appliance, which on Ubuntu has no SELinux
# support: it falls back to /.autorelabel, a relabel and reboot on every boot
# of the containerDisk. The guest's own setfiles relabels it offline instead.
SELINUX_RELABEL = (
    "set -e; . /etc/selinux/config; "
    "setfiles -F -e /proc -e /sys -e /dev -e /run "
    '"/etc/selinux/$SELINUXTYPE/contexts/files/file_contexts" /; '
    "rm -f /.autorelabel"
)
SIZE_RE = re.compile(r"^(?P<number>\d+)(?P<unit>[KMG]?)$")
UEFI_AARCH64 = (
    "/usr/share/qemu-efi-aarch64/QEMU_EFI.fd",
    "/usr/share/edk2/aarch64/QEMU_EFI.fd",
    "/usr/share/AAVMF/AAVMF_CODE.no-secboot.fd",
)


class ImagesError(Exception):
    """
    A user or environment error, reported without a traceback
    """


# ----- Helpers ------------------------------------------------------------------------------------


def load_catalog() -> dict:
    with CATALOG.open(encoding="utf-8") as rfh:
        catalog = yaml.safe_load(rfh)
    for key in ("image_prefix", "salt_image", "archs", "os"):
        if not catalog.get(key):
            raise ImagesError(f"{CATALOG.name}: '{key}' is missing")
    return catalog


def select(names: str, choices: list[str], what: str) -> list[str]:
    """
    Resolve a comma separated selection, or 'all', against the catalog
    """
    if names.strip() in ("", "all"):
        return list(choices)
    selected = list(dict.fromkeys(n.strip() for n in names.split(",") if n.strip()))
    unknown = [n for n in selected if n not in choices]
    if unknown:
        raise ImagesError(f"Unknown {what} {', '.join(unknown)}, choose from: {', '.join(choices)}")
    return selected


def check_os_arch(catalog: dict, os_name: str, arch: str) -> None:
    select(os_name, list(catalog["os"]), "os")
    select(arch, list(catalog["archs"]), "arch")


def check_version(version: str) -> None:
    if not TAG_RE.match(version):
        raise ImagesError(f"{version!r} is not a valid image tag")


def image_name(prefix: str, kind: str, os_name: str) -> str:
    if kind == "docker":
        return f"{prefix}/{os_name}"
    return f"{prefix}/containerdisk-{os_name}"


def set_gh_outputs(**outputs: str) -> None:
    for name, value in outputs.items():
        log.info("output %s=%s", name, value)
    github_output = os.environ.get("GITHUB_OUTPUT")
    if not github_output:
        return
    with open(github_output, "a", encoding="utf-8") as wfh:
        for name, value in outputs.items():
            wfh.write(f"{name.replace('_', '-')}={value}\n")


def run(*cmdline: str | pathlib.Path, **kwargs) -> subprocess.CompletedProcess:
    args = [str(arg) for arg in cmdline]
    log.info("+ %s", shlex.join(args))
    check = kwargs.pop("check", True)
    try:
        return subprocess.run(args, check=check, **kwargs)
    except FileNotFoundError as exc:
        raise ImagesError(f"{args[0]} is not installed") from exc


def require(*binaries: str) -> None:
    missing = [binary for binary in binaries if not shutil.which(binary)]
    if missing:
        raise ImagesError(f"Required tools are not installed: {', '.join(missing)}")


def download(url: str, dest: pathlib.Path, token: str = "") -> None:
    """
    Download a URL with curl, retrying transient errors. A token is only sent
    to GitHub, curl drops it when redirected to another host.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    cmdline = ["curl", "--fail", "--location", "--silent", "--show-error"]
    cmdline += ["--retry", "5", "--retry-all-errors", "--output", str(partial)]
    if token and urllib.parse.urlsplit(url).hostname in GITHUB_HOSTS:
        log.info("Sending the onedir token to %s", urllib.parse.urlsplit(url).hostname)
        # From stdin, not the command line, to keep it out of the process list
        cmdline += ["--header", "@-"]
        run(*cmdline, url, input=f"Authorization: Bearer {token}\n", text=True)
    else:
        run(*cmdline, url)
    partial.replace(dest)


def file_hash(path: pathlib.Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as rfh:
        for chunk in iter(lambda: rfh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_checksums(text: str) -> dict[str, str]:
    checksums = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = GNU_CHECKSUM_RE.match(line) or BSD_CHECKSUM_RE.match(line)
        if match:
            checksums[match.group("file")] = match.group("hash").lower()
    return checksums


def kvm_available() -> bool:
    return os.access("/dev/kvm", os.R_OK | os.W_OK)


# ----- matrix -------------------------------------------------------------------------------------


def cmd_matrix(args: argparse.Namespace) -> None:
    """
    Generate the build matrices from the catalog
    """
    catalog = load_catalog()
    kinds = select(args.kind, list(KINDS), "kind")
    oses = select(args.os, list(catalog["os"]), "os")
    archs = select(args.arch, list(catalog["archs"]), "arch")
    if args.version:
        check_version(args.version)
    if "containerdisk" in kinds:
        if not args.onedir_url:
            raise ImagesError("The containerdisk kind needs the onedir tarball URL")
        is_run = RUN_URL_RE.match(args.onedir_url.strip())
        if len(archs) > 1 and "{arch}" not in args.onedir_url and not is_run:
            raise ImagesError(
                "The onedir URL needs an {arch} placeholder to build "
                f"{' and '.join(archs)}, or select one architecture"
            )
    matrices = {}
    merge = []
    for kind in KINDS:
        include = []
        if kind in kinds:
            for os_name in oses:
                for arch in archs:
                    include.append(
                        {
                            "os": os_name,
                            "arch": arch,
                            "platform": catalog["archs"][arch]["platform"],
                            "runner": catalog["archs"][arch]["runner"],
                        }
                    )
                merge.append({"kind": kind, "os": os_name})
        matrices[kind] = json.dumps({"include": include}) if include else ""
    set_gh_outputs(
        docker=matrices["docker"],
        containerdisk=matrices["containerdisk"],
        merge=json.dumps({"include": merge}),
        archs=str(len(archs)),
    )


# ----- docker -------------------------------------------------------------------------------------


def push_by_digest_args(image: str, metadata_file: pathlib.Path) -> list[str]:
    return [
        "--output",
        f"type=image,name={image},push-by-digest=true,name-canonical=true,push=true",
        "--metadata-file",
        str(metadata_file),
    ]


def read_digest(metadata_file: pathlib.Path) -> str:
    return json.loads(metadata_file.read_text(encoding="utf-8"))["containerimage.digest"]


def cmd_docker_build(args: argparse.Namespace) -> None:
    """
    Build the docker test image of one OS and architecture
    """
    catalog = load_catalog()
    check_os_arch(catalog, args.os, args.arch)
    check_version(args.version)
    base_image = args.base_image or f"{catalog['salt_image']}:{args.version}-{args.os}"
    image = image_name(args.image_prefix or catalog["image_prefix"], "docker", args.os)
    platform = catalog["archs"][args.arch]["platform"]
    log.info("Building %s for %s from %s", image, platform, base_image)
    cmdline = [
        "docker", "buildx", "build",
        "--platform", platform,
        "--file", str(DOCKERFILE),
        "--build-arg", f"BASE_IMAGE={base_image}",
        "--build-arg", f"OS={args.os}",
        "--build-arg", f"VERSION={args.version}",
    ]  # fmt: skip
    if args.source:
        cmdline += ["--build-arg", f"SOURCE={args.source}"]
    if args.cache:
        cmdline += ["--cache-from", args.cache, "--cache-to", f"{args.cache},mode=max"]
    with tempfile.TemporaryDirectory(prefix="images-") as tmpdir:
        metadata_file = pathlib.Path(tmpdir) / "metadata.json"
        if args.push_by_digest:
            cmdline += push_by_digest_args(image, metadata_file)
        else:
            image_ref = f"{image}:{args.version}-{args.arch}"
            cmdline += ["--load", "--tag", image_ref]
        run(*cmdline, REPO_ROOT)
        if args.push_by_digest:
            digest = read_digest(metadata_file)
            log.info("Pushed %s@%s", image, digest)
            set_gh_outputs(digest=digest)
        else:
            set_gh_outputs(image_ref=image_ref)


def cmd_docker_smoke(args: argparse.Namespace) -> None:
    """
    Boot the docker image with systemd and check Salt, the units and sshd
    """
    name = f"images-smoke-{os.getpid()}"
    run(
        "docker", "run", "--detach", "--name", name,
        "--privileged", "--cgroupns=private",
        "--tmpfs", "/run", "--tmpfs", "/run/lock",
        args.image_ref,
    )  # fmt: skip
    try:
        # systemctl fails until systemd has set up its bus, then waits for the boot
        state = ""
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            ret = run(
                "docker", "exec", name, "systemctl", "is-system-running", "--wait",
                check=False, capture_output=True, text=True,
            )  # fmt: skip
            state = ret.stdout.strip()
            if state not in ("", "offline", "initializing", "starting"):
                break
            time.sleep(2)
        log.info("systemd state: %s", state)
        if state != "running":
            run("docker", "exec", name, "systemctl", "--failed", "--no-pager", check=False)
            run("docker", "logs", name, check=False)
            raise ImagesError(f"systemd is {state or 'not responding'}, expected running")
        ret = run("docker", "exec", name, "sh", "-c", DOCKER_SMOKE_SCRIPT, check=False)
        if ret.returncode != 0:
            raise ImagesError(f"The smoke test of {args.image_ref} failed")
    finally:
        run("docker", "rm", "--force", name, check=False, stdout=subprocess.DEVNULL)
    log.info("The smoke test of %s passed", args.image_ref)


# ----- containerdisk ------------------------------------------------------------------------------


def cloud_image_dir(os_name: str, arch: str) -> pathlib.Path:
    return CACHE_DIR / "cloud-images" / os_name / arch


def resolve_cloud_image(catalog: dict, os_name: str, arch: str) -> tuple[str, str, str]:
    """
    The URL, file name and checksum of the OS cloud image, from the
    distribution's checksum file
    """
    spec = catalog["os"][os_name]["cloud_image"]
    arch_name = spec["arch_names"][arch]
    checksums_url = spec["checksums"].format(arch=arch_name)
    pattern = spec["file"].format(arch=arch_name)
    with tempfile.TemporaryDirectory(prefix="images-checksums-") as tmpdir:
        checksums_file = pathlib.Path(tmpdir) / "checksums"
        download(checksums_url, checksums_file)
        checksums = parse_checksums(checksums_file.read_text(encoding="utf-8"))
    matches = sorted(name for name in checksums if fnmatch.fnmatchcase(name, pattern))
    if len(matches) != 1:
        raise ImagesError(
            f"Expected one image matching {pattern!r} in {checksums_url}, "
            f"found {len(matches) or 'none'}: {', '.join(matches)}"
        )
    filename = matches[0]
    url = checksums_url.rsplit("/", 1)[0] + "/" + filename
    return url, filename, checksums[filename]


def fetch_cloud_image(catalog: dict, os_name: str, arch: str) -> pathlib.Path:
    """
    Download the OS cloud image into the cache and verify its checksum
    """
    url, filename, expected = resolve_cloud_image(catalog, os_name, arch)
    algorithm = HASH_BY_LENGTH[len(expected)]
    cache = cloud_image_dir(os_name, arch)
    image = cache / filename
    # Only the current image is kept, e.g. in the CI cache
    if cache.is_dir():
        for stale in cache.iterdir():
            if stale.name != filename:
                log.info("Removing the outdated %s", stale)
                stale.unlink()
    if image.is_file() and file_hash(image, algorithm) == expected:
        log.info("Using the cached %s", image)
        return image
    download(url, image)
    actual = file_hash(image, algorithm)
    if actual != expected:
        image.unlink()
        raise ImagesError(f"{algorithm} of {url} is {actual}, expected {expected}")
    log.info("%s %s verified", filename, algorithm)
    return image


def cmd_cloud_image_checksum(args: argparse.Namespace) -> None:
    """
    Print the checksum of the current OS cloud image, e.g. as a cache key
    """
    catalog = load_catalog()
    check_os_arch(catalog, args.os, args.arch)
    _, filename, checksum = resolve_cloud_image(catalog, args.os, args.arch)
    set_gh_outputs(
        filename=filename,
        checksum=checksum,
        cache_path=str(cloud_image_dir(args.os, args.arch).relative_to(REPO_ROOT)),
    )


def run_artifact_url(repo: str, run_id: str, arch: str, token: str) -> str:
    """
    The download URL of the onedir artifact of a GitHub Actions run
    """
    with tempfile.TemporaryDirectory(prefix="images-run-") as tmpdir:
        listing = pathlib.Path(tmpdir) / "artifacts.json"
        download(
            f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100",
            listing,
            token=token,
        )
        artifacts = json.loads(listing.read_text(encoding="utf-8"))["artifacts"]
    pattern = f"salt-*-onedir-linux-{arch}.tar.xz"
    matches = [a for a in artifacts if fnmatch.fnmatchcase(a["name"], pattern)]
    if len(matches) != 1:
        raise ImagesError(
            f"Expected one {pattern} artifact in {repo} run {run_id}, found "
            f"{', '.join(a['name'] for a in matches) or 'none'}"
        )
    artifact = matches[0]
    if artifact["expired"]:
        raise ImagesError(f"The artifact {artifact['name']} of {repo} run {run_id} has expired")
    log.info("Using the artifact %s of %s run %s", artifact["name"], repo, run_id)
    return artifact["archive_download_url"]


def fetch_onedir(onedir: str, arch: str) -> pathlib.Path:
    """
    Return the onedir tarball: a local path, a GitHub Actions run URL (its
    salt-*-onedir-linux-<arch>.tar.xz artifact) or a URL ({arch} is replaced)
    downloaded into the cache. A GitHub workflow artifact zip is unpacked.
    """
    token = os.environ.get("ONEDIR_TOKEN", "")
    run_url = RUN_URL_RE.match(onedir.strip())
    if run_url:
        onedir = run_artifact_url(run_url.group("repo"), run_url.group("run_id"), arch, token)
    onedir = onedir.replace("{arch}", arch)
    if "://" not in onedir:
        path = pathlib.Path(onedir).resolve()
        if not path.is_file():
            raise ImagesError(f"The onedir tarball {path} does not exist")
        return path
    basename = pathlib.PurePosixPath(urllib.parse.urlsplit(onedir).path).name
    cache = CACHE_DIR / "onedir" / hashlib.sha256(onedir.encode()).hexdigest()[:16]
    cached = sorted(cache.glob("*.tar.xz"))
    if cached:
        log.info("Using the cached %s", cached[0])
        return cached[0]
    tarball = cache / (basename if basename.endswith(".tar.xz") else "onedir.tar.xz")
    download_file = cache / "download"
    download(onedir, download_file, token=token)
    if zipfile.is_zipfile(download_file):
        with zipfile.ZipFile(download_file) as zfh:
            members = [n for n in zfh.namelist() if n.endswith(".tar.xz")]
            if len(members) != 1:
                raise ImagesError(f"Expected one .tar.xz in the zip {onedir}, found {members}")
            tarball = cache / pathlib.PurePosixPath(members[0]).name
            with zfh.open(members[0]) as rfh, tarball.open("wb") as wfh:
                shutil.copyfileobj(rfh, wfh)
        download_file.unlink()
    else:
        download_file.replace(tarball)
    return tarball


def onedir_salt_version(tarball: pathlib.Path, arch: str) -> str:
    """
    The Salt version from the onedir file name, checking its architecture
    """
    match = ONEDIR_RE.match(tarball.name)
    if not match:
        log.warning("Cannot tell the Salt version and arch of %s from its name", tarball.name)
        return ""
    if match.group("arch") != arch:
        raise ImagesError(f"{tarball.name} is a {match.group('arch')} onedir, not {arch}")
    return match.group("version")


def parse_size(size: str) -> int:
    match = SIZE_RE.match(str(size).strip().upper())
    if not match:
        raise ImagesError(f"Invalid size {size!r}, e.g. 2G")
    return int(match.group("number")) * 1024 ** "_KMG".index(match.group("unit") or "_")


def guestfish(disk: pathlib.Path, script: str, readonly: bool = False) -> str:
    cmdline = ["guestfish", "--format=qcow2", "--add", str(disk)]
    if readonly:
        cmdline.append("--ro")
    return run(*cmdline, input="run\n" + script, capture_output=True, text=True).stdout


def grow_disk(source: pathlib.Path, dest: pathlib.Path, grow: int) -> None:
    """
    Copy the cloud image into a larger qcow2 and grow its root partition and
    file system in place: cloud images leave too little free space for the
    onedir. virt-resize is not used, it moves partitions, which breaks the
    BIOS boot of GRUB (Ubuntu 26.04, Amazon Linux); the root partition must
    be the last one on the disk, as in every cloud image of the catalog.
    """
    run("qemu-img", "convert", "-O", "qcow2", source, dest)
    run("qemu-img", "resize", "-q", dest, f"+{grow}")
    device = "/dev/sda"
    parttype = guestfish(dest, f"part-get-parttype {device}\n", readonly=True).strip()
    partitions = [
        {key: int(value) for key, value in re.findall(r"part_(num|start|end|size): (\d+)", block)}
        for block in guestfish(dest, f"part-list {device}\n", readonly=True).split("}")
        if "part_num" in block
    ]
    if not partitions:
        raise ImagesError(f"No partitions found in {source.name}")
    root = max(partitions, key=lambda part: part["size"])
    if root["end"] != max(part["end"] for part in partitions):
        raise ImagesError(
            f"The largest partition {device}{root['num']} of {source.name} is not the last one, "
            "it cannot be grown in place"
        )
    partition = f"{device}{root['num']}"
    vfs_type = guestfish(dest, f"vfs-type {partition}\n", readonly=True).strip()
    sectors = int(guestfish(dest, f"blockdev-getsz {device}\n", readonly=True))
    # Leave room for the backup GPT, 34 sectors of 512 bytes
    end_sector = sectors - (34 if parttype == "gpt" else 0) - 1
    log.info(
        "Growing %s (%s, %s) of %s by %s bytes", partition, parttype, vfs_type, source.name, grow
    )
    script = ""
    if parttype == "gpt":
        script += f"part-expand-gpt {device}\n"
    script += f"part-resize {device} {root['num']} {end_sector}\n"
    if vfs_type.startswith("ext"):
        script += f"e2fsck-f {partition}\nresize2fs {partition}\n"
    elif vfs_type == "xfs":
        script += f"mount {partition} /\nxfs-growfs /\n"
    elif vfs_type == "btrfs":
        script += f"mount {partition} /\nbtrfs-filesystem-resize /\n"
    else:
        raise ImagesError(f"Cannot grow the {vfs_type} file system of {partition}")
    guestfish(dest, script)


def cmd_qcow2(args: argparse.Namespace) -> None:
    """
    Build the containerDisk qcow2: the OS cloud image with the Salt onedir
    """
    catalog = load_catalog()
    check_os_arch(catalog, args.os, args.arch)
    require("virt-customize", "guestfish", "qemu-img")
    os_spec = catalog["os"][args.os]
    tarball = fetch_onedir(args.onedir, args.arch)
    salt_version = onedir_salt_version(tarball, args.arch)
    cloud_image = fetch_cloud_image(catalog, args.os, args.arch)
    output = pathlib.Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if not kvm_available():
        log.warning("/dev/kvm is not available, libguestfs falls back to TCG (slow)")

    with tempfile.TemporaryDirectory(prefix="images-qcow2-", dir=output.parent) as tmpdir:
        tmp = pathlib.Path(tmpdir)
        disk = tmp / "disk.qcow2"
        grow_disk(cloud_image, disk, parse_size(os_spec.get("grow", catalog.get("grow", "2G"))))
        # The tarball's top level directory is salt/
        saltstack = tmp / "saltstack"
        saltstack.mkdir()
        run("tar", "-xJf", tarball, "-C", saltstack)
        if not (saltstack / "salt" / "salt-call").is_file():
            raise ImagesError(f"{tarball.name} has no salt/salt-call, is it a Salt onedir?")
        cmdline = [
            "virt-customize", "--format", "qcow2", "--add", str(disk),
            "--memsize", "2048", "--smp", "2", "--no-selinux-relabel",
            "--copy-in", f"{saltstack}:/opt",
        ]  # fmt: skip
        for unit in SYSTEMD_UNITS:
            cmdline += [
                "--copy-in",
                f"{REPO_ROOT / 'files' / 'systemd' / unit}:/etc/systemd/system",
            ]
        units = " ".join(f"/etc/systemd/system/{unit}" for unit in SYSTEMD_UNITS)
        cmdline += [
            "--run-command", f"chown -R root:root /opt/saltstack {units} && chmod 0644 {units}",
            "--run-command", LINK_BINARIES,
            "--mkdir", "/etc/salt/minion.d", "--mkdir", "/etc/salt/master.d",
            "--mkdir", "/srv/salt", "--mkdir", "/srv/pillar",
        ]  # fmt: skip
        if os_spec.get("packages"):
            packages = " ".join(shlex.quote(package) for package in os_spec["packages"])
            cmdline += ["--run-command", INSTALL_PACKAGES.format(packages=packages)]
        cmdline += ["--run-command", "salt-call --version"]
        # virt-customize sets a random machine ID: every VM of the containerDisk
        # would share it, an empty file makes systemd generate one on first boot
        # (openSUSE ships none, systemd creates it on first boot)
        cmdline += [
            "--run-command",
            "if [ -e /etc/machine-id ]; then truncate -s 0 /etc/machine-id; fi",
        ]
        if os_spec.get("selinux"):
            cmdline += ["--run-command", SELINUX_RELABEL]
        run(*cmdline)
        # Compressed, without the unused blocks
        run("qemu-img", "convert", "-c", "-O", "qcow2", disk, output.with_suffix(".part"))
        output.with_suffix(".part").replace(output)
    run("qemu-img", "info", output)
    set_gh_outputs(qcow2=str(output), salt_version=salt_version)


def cmd_qcow2_smoke(args: argparse.Namespace) -> None:
    """
    Boot the qcow2 in QEMU with a cloud-init NoCloud seed and check Salt
    """
    require(
        "qemu-img",
        "cloud-localds",
        f"qemu-system-{'aarch64' if args.arch == 'arm64' else 'x86_64'}",
    )
    qcow2 = pathlib.Path(args.qcow2).resolve()
    if not qcow2.is_file():
        raise ImagesError(f"{qcow2} does not exist")
    kvm = kvm_available()
    timeout = args.timeout or (900 if kvm else 3600)
    script = "echo SALT-SMOKE-BEGIN\n" + SMOKE_SCRIPT + 'echo "SALT-SMOKE-RESULT=$rc"\n'
    user_data = {
        "write_files": [
            {"path": "/usr/local/sbin/salt-smoke", "permissions": "0755", "content": script}
        ],
        "runcmd": [
            [
                "sh", "-c",
                "/usr/local/sbin/salt-smoke > /var/log/salt-smoke.log 2>&1; "
                "for tty in /dev/console /dev/ttyS0 /dev/ttyAMA0; do "
                '[ -c "$tty" ] && cat /var/log/salt-smoke.log > "$tty"; done; '
                "poweroff",
            ]
        ],
    }  # fmt: skip
    with tempfile.TemporaryDirectory(prefix="images-smoke-") as tmpdir:
        tmp = pathlib.Path(tmpdir)
        tmp.joinpath("user-data").write_text(
            "#cloud-config\n" + yaml.safe_dump(user_data, sort_keys=False), encoding="utf-8"
        )
        tmp.joinpath("meta-data").write_text(
            "instance-id: salt-smoke\nlocal-hostname: salt-smoke\n", encoding="utf-8"
        )
        run("cloud-localds", tmp / "seed.iso", tmp / "user-data", tmp / "meta-data")
        overlay = tmp / "overlay.qcow2"
        run("qemu-img", "create", "-q", "-f", "qcow2", "-b", qcow2, "-F", "qcow2", overlay)
        console = tmp / "console.log"
        accel = ["-accel", "kvm", "-cpu", "host"] if kvm else ["-accel", "tcg", "-cpu", "max"]
        if args.arch == "arm64":
            firmware = next((f for f in UEFI_AARCH64 if os.path.isfile(f)), None)
            if not firmware:
                raise ImagesError("No aarch64 UEFI firmware, install qemu-efi-aarch64")
            # KubeVirt boots arm64 VMs with UEFI
            machine = ["qemu-system-aarch64", "-machine", "virt", "-bios", firmware]
        else:
            # KubeVirt boots x86_64 VMs with BIOS by default
            machine = ["qemu-system-x86_64", "-machine", "q35"]
        cmdline = machine + accel + [
            "-m", "2048", "-smp", "2",
            "-drive", f"if=virtio,file={overlay},format=qcow2",
            "-drive", f"if=virtio,file={tmp / 'seed.iso'},format=raw,readonly=on",
            "-nic", "user,model=virtio-net-pci",
            "-display", "none", "-monitor", "none",
            "-serial", f"file:{console}",
            "-no-reboot",
        ]  # fmt: skip
        log.info("Booting %s (%s), timeout %ss", qcow2.name, "KVM" if kvm else "TCG", timeout)
        started = time.monotonic()
        try:
            run(*cmdline, timeout=timeout)
        except subprocess.TimeoutExpired:
            log.error("The VM did not power off within %s seconds", timeout)
        except subprocess.CalledProcessError as exc:
            log.error("QEMU failed: %s", exc)
        output = console.read_text(encoding="utf-8", errors="replace") if console.exists() else ""
        log.info("Finished after %.0fs", time.monotonic() - started)
        results = re.findall(rf"{SMOKE_MARKER}(\d+)", output)
        if not results or results[-1] != "0":
            print(output[-20000:], file=sys.stderr)
            raise ImagesError(
                f"The smoke test of {qcow2.name} failed: "
                + (f"exit code {results[-1]}" if results else "no result on the console")
            )
        # The smoke script output, written to every console
        begin = output.rfind("SALT-SMOKE-BEGIN")
        print(output[begin : output.rfind(SMOKE_MARKER)].strip())
    log.info("The smoke test of %s passed", qcow2.name)


def cmd_containerdisk_build(args: argparse.Namespace) -> None:
    """
    Wrap the qcow2 into a KubeVirt containerDisk image
    """
    catalog = load_catalog()
    check_os_arch(catalog, args.os, args.arch)
    check_version(args.version)
    qcow2 = pathlib.Path(args.qcow2).resolve()
    if not qcow2.is_file():
        raise ImagesError(f"{qcow2} does not exist")
    image = image_name(args.image_prefix or catalog["image_prefix"], "containerdisk", args.os)
    platform = catalog["archs"][args.arch]["platform"]
    with tempfile.TemporaryDirectory(prefix="images-cd-", dir=qcow2.parent) as tmpdir:
        context = pathlib.Path(tmpdir)
        try:
            context.joinpath("image.qcow2").hardlink_to(qcow2)
        except OSError:
            shutil.copyfile(qcow2, context / "image.qcow2")
        cmdline = [
            "docker", "buildx", "build",
            "--platform", platform,
            "--file", str(CONTAINERDISK_DOCKERFILE),
            "--build-arg", f"OS={args.os}",
            "--build-arg", f"VERSION={args.version}",
            "--build-arg", f"SALT_VERSION={args.salt_version}",
        ]  # fmt: skip
        if args.source:
            cmdline += ["--build-arg", f"SOURCE={args.source}"]
        metadata_file = context / "metadata.json"
        if args.push_by_digest:
            cmdline += push_by_digest_args(image, metadata_file)
        else:
            image_ref = f"{image}:{args.version}-{args.arch}"
            cmdline += ["--load", "--tag", image_ref]
        run(*cmdline, context)
        if args.push_by_digest:
            digest = read_digest(metadata_file)
            log.info("Pushed %s@%s", image, digest)
            set_gh_outputs(digest=digest)
        else:
            set_gh_outputs(image_ref=image_ref)


# ----- merge --------------------------------------------------------------------------------------


def cmd_merge(args: argparse.Namespace) -> None:
    """
    Merge the per-arch images pushed by digest into one multi-arch tag
    """
    catalog = load_catalog()
    select(args.kind, list(KINDS), "kind")
    select(args.os, list(catalog["os"]), "os")
    check_version(args.version)
    image = image_name(args.image_prefix or catalog["image_prefix"], args.kind, args.os)
    digests_dir = pathlib.Path(args.digests_dir)
    digests = sorted(f"{image}@sha256:{path.name}" for path in digests_dir.iterdir())
    if not digests:
        raise ImagesError(f"No digests in {digests_dir}")
    if args.expected and len(digests) != args.expected:
        raise ImagesError(
            f"Expected {args.expected} digests of {image}, "
            f"found {len(digests)}: {', '.join(digests)}"
        )
    tags = ["--tag", f"{image}:{args.version}"]
    if args.latest:
        tags += ["--tag", f"{image}:latest"]
    run("docker", "buildx", "imagetools", "create", *tags, *digests)
    run("docker", "buildx", "imagetools", "inspect", f"{image}:{args.version}")


# ----- CLI ----------------------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, **kwargs):
        cmd = sub.add_parser(
            name, help=func.__doc__.strip(), description=func.__doc__.strip(), **kwargs
        )
        cmd.set_defaults(func=func)
        return cmd

    def add_build_args(cmd):
        cmd.add_argument("--os", required=True, help="Operating system from the catalog")
        cmd.add_argument("--arch", required=True, help="Architecture from the catalog")
        cmd.add_argument("--version", required=True, help="SaltStack NG version, the image tag")
        cmd.add_argument("--image-prefix", default="", help="Defaults to the catalog image_prefix")
        cmd.add_argument("--source", default="", help="org.opencontainers.image.source label")
        cmd.add_argument(
            "--push-by-digest", action="store_true",
            help="Push untagged by digest for a later merge, instead of loading into Docker",
        )  # fmt: skip

    cmd = add("matrix", cmd_matrix)
    cmd.add_argument("--kind", default="all", help="Comma separated kinds, or all")
    cmd.add_argument("--os", default="all", help="Comma separated operating systems, or all")
    cmd.add_argument("--arch", default="all", help="Comma separated architectures, or all")
    cmd.add_argument("--version", default="", help="SaltStack NG version to validate")
    cmd.add_argument(
        "--onedir-url",
        default="",
        help="Onedir tarball URL ({arch} is replaced) or GitHub Actions run URL",
    )

    cmd = add("docker-build", cmd_docker_build)
    add_build_args(cmd)
    cmd.add_argument(
        "--base-image", default="", help="Defaults to <salt_image>:<version>-<os> from the catalog"
    )
    cmd.add_argument(
        "--cache", default="", help="BuildKit cache, e.g. type=gha,scope=docker-debian-13-x86_64"
    )

    cmd = add("cloud-image-checksum", cmd_cloud_image_checksum)
    cmd.add_argument("--os", required=True, help="Operating system from the catalog")
    cmd.add_argument("--arch", required=True, help="Architecture from the catalog")

    cmd = add("docker-smoke", cmd_docker_smoke)
    cmd.add_argument("image_ref", help="The local image to test")

    cmd = add("qcow2", cmd_qcow2)
    cmd.add_argument("--os", required=True, help="Operating system from the catalog")
    cmd.add_argument("--arch", required=True, help="Architecture from the catalog")
    cmd.add_argument(
        "--onedir", required=True,
        help=(
            "Onedir tarball path, URL ({arch} is replaced; a GitHub artifact zip is unpacked) "
            "or GitHub Actions run URL"
        ),
    )  # fmt: skip
    cmd.add_argument("--output", required=True, help="Path of the qcow2 to write")

    cmd = add("qcow2-smoke", cmd_qcow2_smoke)
    cmd.add_argument("qcow2", help="The qcow2 to boot")
    cmd.add_argument("--arch", required=True, help="Architecture of the qcow2")
    cmd.add_argument("--timeout", type=int, default=0, help="Seconds, default 900 (KVM) or 3600")

    cmd = add("containerdisk-build", cmd_containerdisk_build)
    add_build_args(cmd)
    cmd.add_argument("--qcow2", required=True, help="The qcow2 built by the qcow2 command")
    cmd.add_argument("--salt-version", default="", help="Salt version label")

    cmd = add("merge", cmd_merge)
    cmd.add_argument("--kind", required=True, choices=KINDS)
    cmd.add_argument("--os", required=True, help="Operating system from the catalog")
    cmd.add_argument("--version", required=True, help="SaltStack NG version, the image tag")
    cmd.add_argument("--digests-dir", required=True, help="Directory of <digest> files")
    cmd.add_argument("--image-prefix", default="", help="Defaults to the catalog image_prefix")
    cmd.add_argument("--latest", action="store_true", help="Also tag the image as latest")
    cmd.add_argument("--expected", type=int, default=0, help="Expected number of digests (archs)")

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stderr)
    try:
        args.func(args)
    except ImagesError as exc:
        log.error("%s", exc)
        return 1
    except subprocess.CalledProcessError as exc:
        log.error("Command failed with exit code %s: %s", exc.returncode, shlex.join(exc.cmd))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
