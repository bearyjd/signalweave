"""Collect in one folder what an install needs from the internet, for a server and its Raspberry Pis where there is none
(experimental).

    python3 scripts/offline_bundle.py make                               # with internet; writes ~/signalweave-<version>
    python3 scripts/offline_bundle.py make --nodes-only                  # without the server: only what the Pis need
    python3 scripts/offline_bundle.py check ~/signalweave-<version>      # is every file whole, does it fit this folder?
    python3 scripts/offline_bundle.py image signalweave:<version>        # with internet: a lost server image anew
    python3 scripts/signalweave_init.py --node porch --bundle ~/signalweave-<version>      # a new server (podman)
    python3 scripts/pi_deploy.py --host user@pi --node porch --bundle ~/signalweave-<version>

`make` downloads about 85 MB from PyPI and GitHub (1 MB with --no-camera). For the server it also builds the image as
an upgrade does and needs podman on an amd64 machine. Everything else here uses no network. The packages, the detector
model and the broker have to be those that this folder's source names by hash. The server image is what the maker built:
nothing here can prove from which source. The bundle is not signed: `check` finds damage, and who made the bundle is
known only by comparing the fingerprint (docs/INSTALL.md, ADR-0039, ADR-0040).
To update or restore a server from a bundle, see docs/INSTALL.md, "Update from a bundle".

Exit status: 0 done, 1 not done, or the bundle is damaged or does not fit.
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import venv
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import fetch_model
import pi_install
import signalweave_init

ROOT = Path(__file__).resolve().parents[1]
FORMAT = 1
SUMS, ABOUT, START, LICENSE = "SHA256SUMS", "bundle.json", "START.txt", "model/LICENSE"
MODEL = f"model/{pi_install.MODEL}"
SOURCE, SERVER, BROKER = "source.bundle", "server-amd64.tar.gz", "broker-amd64.tar.gz"  # only together
FOLDERS = ("wheels", "model")
WHEEL = re.compile(r"wheels/[A-Za-z0-9_.]{1,60}-[A-Za-z0-9_.+]{1,30}(-[a-z0-9_.]{1,120}){3}\.whl")
VERSION = re.compile(r"[0-9A-Za-z.]{1,20}-([0-9a-f]{12})")
PYTHON = re.compile(r"3\.[1-9][0-9]")
PROCESSORS = ("aarch64", "x86_64")
PYTHONS = ("3.13", "3.11")  # Raspberry Pi OS of 2025 and of 2023
CAMERA_FROM = 12  # the camera packages need Python 3.12
GLIBC = 28  # both systems have a newer one, 2.36 and 2.41
PLATFORMS = (f"manylinux_2_{GLIBC}", "manylinux_2_27", "manylinux_2_17", "manylinux2014")  # pip adds no older ones
SMALL = 2**16  # more than the texts of a bundle have
WHOLE = "Every file is as it was when the bundle was made. This does not say who made it."


class Faults(ValueError):
    """What is wrong with a bundle, each in a line of its own."""

    def __init__(self, title: str, faults: list[str]) -> None:
        super().__init__("\n  ".join([title, *faults]))


@dataclass(frozen=True)
class Bundle:
    """One whose files are whole and which says what it is. Whether it fits is asked with `misfits`."""
    path: Path
    files: dict[str, str]  # name: SHA-256
    fingerprint: str
    version: str
    commit: str
    made: datetime
    nodes: list[tuple[str, str, bool]]  # processor, Python, with the camera packages
    images: tuple[str, str] | None  # the ids of the server's and the broker's; None without a server

    def loads(self) -> list[tuple[Path, str, str]]:
        """What a server needs loaded: the archive, the image's id, and the name that it gets here."""
        server, broker = self.images
        return [(self.path / SERVER, server, f"localhost/signalweave:{self.version}"),
                (self.path / BROKER, broker, f"localhost/signalweave-broker:{broker[:12]}")]

    def wheels(self) -> dict[Path, str]:
        return {self.path / name: digest for name, digest in self.files.items() if WHEEL.fullmatch(name)}

    def wheels_for(self, machine: str, python: str, libc: int, vision: bool, root: Path) -> list[Path]:
        """The packages that one Pi needs. ValueError if they are not all here."""
        if not any(node[:2] == (machine, python) and node[2] >= vision for node in self.nodes):
            raise ValueError(f"the bundle has no packages for Python {python} on {machine}" + " with a camera" * vision
                             + f". It has them for: {self.describe()}")
        found, missing = pi_install.select(self.wheels(), (root / pi_install.LOCK).read_text(),
                                           pi_install.names(vision), machine, python, libc)
        if missing:
            raise ValueError(f"for Python {python} on {machine} with glibc 2.{libc} the bundle lacks "
                             + ", ".join(missing))
        return found

    def describe(self) -> str:
        return "; ".join(f"Python {python} on {machine}, {'with' if camera else 'without'} a camera"
                         for machine, python, camera in self.nodes)

    def compare(self) -> str:
        return f"{WHOLE}\nCompare: {self.fingerprint}\nwith what its maker told you by another way than the bundle."


def digits(sums: bytes) -> str:
    """The fingerprint: what `sha256sum SHA256SUMS` begins with, in groups to read aloud."""
    start = hashlib.sha256(sums).hexdigest()[:20]
    return " ".join(start[n:n + 4] for n in range(0, 20, 4))


def allowed(name: str) -> bool:
    return name in (ABOUT, START, MODEL, LICENSE, SOURCE, SERVER, BROKER) or WHEEL.fullmatch(name) is not None


def small_file(path: Path) -> bytes:
    """A text of the bundle, once `present` or lstat said that it is a plain file."""
    try:
        with path.open("rb") as f:
            data = f.read(SMALL + 1)
    except OSError as exc:
        raise Faults("The bundle cannot be used:", [f"{path.name} cannot be read: {exc.strerror}"]) from None
    if len(data) > SMALL:
        raise Faults("The bundle cannot be used:", [f"{path.name} is far too large"])
    return data


def present(directory: Path) -> tuple[list[str], list[str]]:
    """The names of the plain files in a bundle, without the list itself, and everything that has no place there."""
    files, faults = [], []
    for folder in ("", *FOLDERS):
        if folder and not (directory / folder).is_dir():
            continue  # what it should hold is missed by the list
        for entry in sorted(os.scandir(directory / folder), key=lambda e: e.name):
            name = f"{folder}/{entry.name}" if folder else entry.name
            if entry.name.startswith("._") or entry.name == ".DS_Store":
                faults.append(f"{ascii(name)} was added by macOS: delete it")
            elif entry.is_symlink():
                faults.append(f"{ascii(name)} is a link")
            elif entry.is_dir() and name in FOLDERS:
                continue
            elif not (allowed(name) or name == SUMS):
                faults.append(f"{ascii(name)} has no place in a bundle that this version knows")
            elif not entry.is_file():
                faults.append(f"{name} is no plain file")
            elif name != SUMS:
                files.append(name)
    return files, faults


def whole(directory: Path) -> tuple[dict[str, str], str]:
    """{name: SHA-256} of every file, and the fingerprint. Faults names all that is damaged, missing or too many."""
    title = f"The bundle {directory} is damaged or not complete:"
    if not directory.is_dir():
        raise ValueError(f"there is no folder {directory}")
    if not stat.S_ISREG(os.lstat(directory / SUMS).st_mode if os.path.lexists(directory / SUMS) else 0):
        raise Faults(title, [f"{SUMS} is missing or is no plain file"])
    sums, listed = small_file(directory / SUMS), {}
    files, faults = present(directory)
    for number, line in enumerate(sums.decode(errors="replace").removesuffix("\n").split("\n"), 1):
        entry = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not entry or not allowed(entry[2]) or entry[2] in listed:
            faults.append(f"line {number} of {SUMS} is not as `make` writes it")
        else:
            listed[entry[2]] = entry[1]
    faults += [f"{name} is missing" for name in listed if not os.path.lexists(directory / name)]
    faults += [f"{name} is missing" for name in (ABOUT, START) if name not in listed]
    for name in files:
        if name not in listed:
            faults.append(f"{name} is not in {SUMS}")
        else:
            try:
                if pi_install.file_hash(directory / name) != listed[name]:
                    faults.append(f"{name} was changed or damaged")
            except OSError as exc:  # so does a stick fail
                faults.append(f"{name} cannot be read: {exc.strerror}")
    if faults:
        raise Faults(title, faults)
    return listed, digits(sums)


def read(directory: Path) -> Bundle:
    """The bundle, if it is whole and says what it is in the one format that is known here."""
    files, fingerprint = whole(directory)
    text = small_file(directory / ABOUT)
    try:
        about = json.loads(text)
        if type(about["format"]) is not int or about["format"] != FORMAT:
            raise Faults("The bundle cannot be used:", [
                f"it has another format than {FORMAT}, the one known here. Use this folder in the bundle's version"])
        version, commit, made, nodes = (about[key] for key in ("version", "commit", "made", "nodes"))
        named = VERSION.fullmatch(version)
        ids = about.get("server")
        images = None if ids is None else (ids["image"], ids["broker"])
        good = (set(about) - {"server"} == {"format", "version", "commit", "made", "nodes"} and named
                and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) and commit.startswith(named[1])
                and nodes and hashlib.sha256(text).hexdigest() == files[ABOUT])
        when = datetime.strptime(made, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        for node in nodes:
            good = (good and len(node) == 3 and node["architecture"] in PROCESSORS and PYTHON.fullmatch(node["python"])
                    and isinstance(node["camera"], bool))
        if ids is not None:
            good = good and len(ids) == 3 and ids["architecture"] == "amd64" and all(
                re.fullmatch(r"[0-9a-f]{64}", ident) for ident in images)
        if good:
            return Bundle(directory, files, fingerprint, version, commit, when,
                          [(node["architecture"], node["python"], node["camera"]) for node in nodes], images)
    except Faults:
        raise
    except (ValueError, KeyError, TypeError, RecursionError):  # said below, without a word of the file itself
        pass
    raise Faults("The bundle cannot be used:", [f"{ABOUT} is not as `make` writes it"])


def mispacked(bundle: Bundle, root: Path) -> list[str]:
    """Where its parts are not those that the source in `root` names: packages and model by hash, all that it claims."""
    text, faults, used = (root / pi_install.LOCK).read_text(), [], set()
    for machine, python, camera in bundle.nodes:
        found, missing = pi_install.select(bundle.wheels(), text, pi_install.names(camera), machine, python,
                                           GLIBC)
        used.update(found)
        if missing:
            faults.append(f"for Python {python} on {machine} it lacks, in the version and with a hash of this folder's "
                          f"list and under its own name: {', '.join(missing)}")
    faults += [f"wheels/{path.name} is not one of the packages that this folder's list asks for, or has another's name"
               for path in sorted(bundle.wheels().keys() - used)]
    wanted = {MODEL: fetch_model.SHA256, LICENSE: fetch_model.LICENSE_SHA256} if any(n[2] for n in bundle.nodes) else {}
    for name in (MODEL, LICENSE):
        if bundle.files.get(name) != wanted.get(name):
            faults.append(f"{name} is not the one that this folder names")
    return faults


class Hashed:
    """A file that is read once: its hash is known when it has been copied."""

    def __init__(self, file):
        self.file, self.hash = file, hashlib.sha256()

    def read(self, size: int) -> bytes:
        data = self.file.read(size)
        self.hash.update(data)
        return data


def copy_image(path: Path, ident: str, out) -> tuple[str, str | None] | None:
    """The image `ident` out of an archive of `podman save`, into a new archive that has this image, without a name, and
    nothing else. Returns what it says of itself: its processor, and the version of its source. None if it is not whole
    in there, and then the new archive is none that podman can load.

    podman never gets the file from the bundle. It reads some archives in another way than Python does, and could find a
    second image there, with a name that it would take away from an image of this machine. Here only the content counts:
    the id is the hash of the configuration, which has the hash of every layer."""
    config, layers = b"", set()

    def add(name: str, size: int, file) -> None:
        entry = tarfile.TarInfo(name)
        entry.size = size
        new.addfile(entry, file)
    try:
        with (gzip.open(path) as whole, tarfile.open(fileobj=whole, mode="r|") as tar,
              tarfile.open(fileobj=out, mode="w|", format=tarfile.USTAR_FORMAT) as new):
            for entry in tar:
                if entry.name == f"{ident}.json" and entry.size <= 16 * SMALL:
                    config = tar.extractfile(entry).read()
                elif entry.isfile() and re.fullmatch(r"[0-9a-f]{64}\.tar", entry.name) and entry.name not in layers:
                    content = Hashed(tar.extractfile(entry))
                    add(entry.name, entry.size, content)
                    if f"{content.hash.hexdigest()}.tar" != entry.name:
                        return None
                    layers.add(entry.name)
            about = json.loads(config)
            wanted = [f"{layer.removeprefix('sha256:')}.tar" for layer in about["rootfs"]["diff_ids"]]
            if hashlib.sha256(config).hexdigest() != ident or set(wanted) != layers:
                return None
            says = [v.removeprefix("SW_VERSION=") for v in about["config"]["Env"] if v.startswith("SW_VERSION=")]
            found = f"{about['os']}/{about['architecture']}", says[0] if says else None
            listed = json.dumps([{"Config": f"{ident}.json", "RepoTags": None, "Layers": wanted}]).encode()
            for name, text in ((f"{ident}.json", config), ("manifest.json", listed)):
                add(name, len(text), io.BytesIO(text))
        return found
    except (tarfile.TarError, OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, AttributeError,
            RecursionError):
        return None


def wrong_server(bundle: Bundle, root: Path) -> list[str]:
    """Where the server's parts are not what they say, or the broker is not the one that the source in `root` pins."""
    there = [name for name in (SOURCE, SERVER, BROKER) if name in bundle.files]
    if not bundle.images:
        return [f"{name} is there, but {ABOUT} names no server" for name in there]
    if len(there) < 3:
        return [f"{name} is missing" for name in (SOURCE, SERVER, BROKER) if name not in there]
    faults = []
    for (path, ident, _), version in zip(bundle.loads(), (bundle.version, None), strict=True):
        with open(os.devnull, "wb") as nowhere:
            machine, says = copy_image(path, ident, nowhere) or (None, None)
        if machine != "linux/amd64" or version and says != version:
            faults.append(f"{path.name} is not the image that {ABOUT} names")
    if bundle.images[1] != signalweave_init.broker_pin(root)[1]:
        faults.append(f"{BROKER} is not the broker that this folder names")
    heads = signalweave_init.Host().run(["git", "bundle", "list-heads", str(bundle.path / SOURCE)])
    if not heads or heads[0] or heads[1].split() != [bundle.commit, "HEAD"]:
        faults.append(f"{SOURCE} is not the source of the commit that {ABOUT} names")
    return faults


def misfits(bundle: Bundle, root: Path) -> list[str]:
    """Why this bundle is not one for the source in `root`."""
    host = signalweave_init.Host()
    here, head = signalweave_init.source_version(host, root), host.run(["git", "-C", str(root), "rev-parse", "HEAD"])
    faults = []
    if here != bundle.version:
        faults.append(f"the bundle is for version {bundle.version}, and this folder is {here}. "
                      + ("Commit or undo the changes in this folder first" if not VERSION.fullmatch(here) else
                         f"If the bundle is newer: git merge --ff-only {bundle.commit} (after git fetch). "
                         "If it is older, make a new one"))
    elif not head or head[1].strip() != bundle.commit:
        faults.append(f"{ABOUT} names another commit than its version")
    return faults + mispacked(bundle, root) + wrong_server(bundle, root)


def usable(directory: Path, root: Path) -> Bundle:
    """The check that comes before every use: whole, understood and made for this folder. Changes nothing."""
    bundle = read(directory)
    if faults := misfits(bundle, root):
        raise Faults(f"The bundle {directory} does not fit this folder:", faults)
    return bundle


def age(made: datetime, now: datetime) -> str:
    days = (now - made).days
    if now < made:
        return "later than this machine's clock says"
    return "today" if not days else f"{days} day{'s' * (days != 1)} ago"


def download(python: str, text: str, wanted: Path, dest: Path, machine: str, version: str) -> None:
    """The packages of the list in `text`, for another machine than this one, through the pip of `python`."""
    wanted.write_text(text)
    platforms = [part for name in PLATFORMS for part in ("--platform", f"{name}_{machine}")]
    if subprocess.run([python, "-m", "pip", "download", "--quiet", "--no-input", "--disable-pip-version-check",
                       "--require-hashes", "--no-deps", "--only-binary=:all:", "--implementation", "cp",
                       "--python-version", version, *platforms, "--dest", str(dest), "-r", str(wanted)]).returncode:
        raise ValueError(f"the packages for Python {version} on {machine} could not be collected: see above")


def save(ident: str, dest: Path) -> None:
    """The image without its name, and compressed without a date, so that the same image gives the same file."""
    with tempfile.TemporaryFile(dir=dest.parent) as plain:  # and not a pipe: `feed` ends podman at any interrupt
        done = signalweave_init.Host().feed(["podman", "save", "--format", "docker-archive", ident], lambda f: None,
                                            into=plain)
        if not done or done[0]:
            raise ValueError("podman could not save an image: see above")
        plain.seek(0)
        with dest.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as out:
            shutil.copyfileobj(plain, out)


def export(root: Path, commit: str, dest: Path) -> None:
    """The files of the commit, as git keeps them, into the new folder `dest`. Nothing in the working tree counts, nor
    what git is told to ignore, to leave out of an archive or to change on the way out."""
    git = ["git", "-C", str(root), "--no-replace-objects"]
    listed = subprocess.run([*git, "ls-tree", "-r", "-z", commit], capture_output=True)
    lines = [line.split(b"\t", 1) for line in listed.stdout.split(b"\0") if line]
    files = [(*about.split(), name) for about, name in lines]
    if listed.returncode or not files:
        raise ValueError("git did not say which files the commit has")
    if odd := [os.fsdecode(name) for mode, _, _, name in files if mode not in (b"100644", b"100755")]:
        raise Faults("These are no plain files, and no image is built with them:", odd)
    held = subprocess.run([*git, "cat-file", "--batch"], input=b"".join(ident + b"\n" for _, _, ident, _ in files),
                          capture_output=True)
    old, data = os.umask(0o022), io.BytesIO(held.stdout)
    try:
        for mode, kind, ident, name in files:
            said = data.readline().split()  # its id, its kind and its size
            if held.returncode or said[:2] != [ident, kind]:
                raise ValueError("git did not give the files of the commit")
            path = dest / os.fsdecode(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.read(int(said[2])))
            path.chmod(0o755 if mode == b"100755" else 0o644)
            data.read(1)  # the end of its line
    finally:
        os.umask(old)


def build(host: signalweave_init.Host, root: Path, commit: str, version: str, engine: str = "podman") -> str:
    """The id of a server image that was built from the commit now. It gets no name: an image that has the name of this
    version already can come from a working tree, so it is neither used nor replaced. The same goes for single steps in
    podman's cache: it does not see with which options (`-v`) an earlier build ran them."""
    with tempfile.TemporaryDirectory() as tmp:
        source, ident = Path(tmp) / "source", Path(tmp) / "id"
        export(root, commit, source)
        done = host.feed([engine, "build", "--no-cache", "--iidfile", str(ident), "--build-arg",
                         f"SW_VERSION={version}", "-f", "infrastructure/docker/Dockerfile.python", "."],
                         lambda f: None, timeout=3600, cwd=source)  # `feed` ends its helpers too at an interrupt
        if not done or done[0]:
            raise ValueError("the server's image could not be built:\n" + (done[1][-2000:].strip() if done else ""))
        built = ident.read_text().strip().removeprefix("sha256:")
    if signalweave_init.image_version(host, engine, built, sure=True) != version:
        raise ValueError("the server's image that was built does not carry the version of this source")
    return built


def build_again(host: signalweave_init.Host, root: Path, name: str) -> str:
    """A server image that was lost, from the commit in its name and under that name. What was done, in words."""
    if not (tag := signalweave_init.BUILT_TAG.fullmatch(name)) or tag[2] == "nogit":
        raise ValueError(f"{ascii(name)} is no image that can be built from a commit: signalweave:<version>-<commit>")
    if not (found := signalweave_init.engine_of(host)):
        raise ValueError("podman with podman-compose, or docker compose, is needed")
    engine = found[0]
    taken = f"another image has the name {name}. Take that away first: " + (
        f"podman untag {name} {name}" if engine == "podman" else
        f"docker rmi {name} (if it has no other name, that deletes it)")
    if signalweave_init.image_id(host, engine, name):
        if signalweave_init.image_version(host, engine, name, sure=True) == tag[1]:
            return f"{name} is here already."
        raise ValueError(taken)
    # every object whose id begins so: a branch or tag of that name does not count
    said = host.run(["git", "-C", str(root), "rev-parse", f"--disambiguate={tag[2]}"])
    commits = [ident for ident in (said[1].split() if said and not said[0] else [])
               if host.run(["git", "-C", str(root), "cat-file", "-t", ident]) == (0, "commit\n")]
    if len(commits) != 1:
        raise ValueError(f"this folder does not have the commit {tag[2]}. With internet: git fetch. If the folder came "
                         "out of a bundle, first the line git remote set-url in docs/INSTALL.md")
    text = host.run(["git", "-C", str(root), "--no-replace-objects", "show", f"{commits[0]}:pyproject.toml"])
    if not text or text[0] or f"{signalweave_init.base_version(text[1])}-{tag[2]}" != tag[1]:
        raise ValueError(f"the commit {tag[2]} is not of the version that {name} names")
    built = build(host, root, commits[0], tag[1], engine)
    if signalweave_init.image_id(host, engine, name):  # building takes minutes
        raise ValueError(taken)
    host.run([engine, "tag", built, name])
    if signalweave_init.image_id(host, engine, name) != built:
        raise ValueError(f"the image was built, but it could not be named {name}")
    return f"{name} is here again, built from its commit."


def server_parts(host: signalweave_init.Host, root: Path, dest: Path, commit: str, version: str) -> dict[str, str]:
    """The source with its history, the server image, built from that commit, and the pinned broker."""
    done = host.run(["git", "-C", str(root), "bundle", "create", str(dest / SOURCE), "HEAD"], timeout=600)
    if not done or done[0]:
        raise ValueError("git could not write the source")
    server = build(host, root, commit, version)
    pinned, broker = signalweave_init.broker_pin(root)
    if not signalweave_init.fetch_image(host, "podman", pinned):
        raise ValueError(f"the broker image could not be downloaded: podman pull {pinned}")
    if signalweave_init.image_id(host, "podman", pinned) != broker:
        raise ValueError("the broker image is not the one whose id is in infrastructure/docker/broker-images.txt")
    save(server, dest / SERVER)
    save(broker, dest / BROKER)
    return {"architecture": "amd64", "image": server, "broker": broker}


def start_text(name: str, camera: bool, server: bool) -> str:
    vision = " --vision" * camera
    note = "--vision is for a Pi with a camera." if camera else "There are no camera packages in this bundle."
    needs = """
The server (amd64) needs these from its own system, they are not in this folder: git, openssl, podman and
podman-compose, and Python 3.11 or later.
""" * server
    init = f"""
4. A new server. The programs that check this folder from here on come out of it: if the fingerprint in step 2 was
   another one, or you have none to compare with, do not go on. The first line only
   if there is no SignalWeave folder yet:

       git clone -c user.email=signalweave@localhost ~/{name}/source.bundle ~/signalweave
       cd ~/signalweave
       python3 scripts/signalweave_init.py --check --bundle ~/{name}
       python3 scripts/signalweave_init.py --node <name> --bundle ~/{name}

   A server that runs already, from an earlier bundle: first the folder, then the server. The backup it makes and the
   way back are in the guide:

       cd ~/signalweave
       git fetch ~/{name}/source.bundle HEAD && git merge --ff-only FETCH_HEAD
       python3 scripts/server_upkeep.py upgrade --bundle ~/{name}

   A server from its backup, on a new computer, after the clone:

       python3 scripts/server_upkeep.py restore <backup> --bundle ~/{name}
""" * server
    return f"""SignalWeave without internet: {name}
{needs}
Before a Pi goes where there is no internet: it needs the package python3-venv, which is not in this folder. With
internet: sudo apt install python3-venv. The check of step {4 + server} says if it is missing.

1. Copy this folder to the server's own disk, and use the copy. A stick can fail or be swapped.
2. Compare the first 20 characters that this shows with those that the maker gave you:

       cd ~/{name}
       sha256sum SHA256SUMS

   They must come to you by another way than this folder: on paper or by phone, never on the same stick. That is why
   they are not written here. Whoever can change a file can also change the list of files.
3. Look for damage. This says nothing if every file is whole:

       sha256sum --quiet -c SHA256SUMS
{init}
{4 + server}. The Pis. In the SignalWeave folder of the server, in the same version as this bundle:

       python3 scripts/offline_bundle.py check ~/{name}
       python3 scripts/pi_deploy.py check --host user@<pi> --node <name>{vision} --bundle ~/{name}
       python3 scripts/pi_deploy.py --host user@<pi> --node <name>{vision} --bundle ~/{name}

   {note}

The guide is docs/INSTALL.md, "Without internet". This is experimental.
"""


def make(args: argparse.Namespace, root: Path) -> Bundle:
    """Collect, check and only then give the folder its name."""
    if not importlib.util.find_spec("ensurepip"):  # as on Debian and Ubuntu without that package
        raise ValueError("this Python cannot make an environment with pip: sudo apt install python3-venv")
    host = signalweave_init.Host()
    head = host.run(["git", "-C", str(root), "rev-parse", "HEAD"])
    changes = host.run(["git", "-C", str(root), "status", "--porcelain"])
    version, commit = signalweave_init.source_version(host, root), head[1].strip() if head else ""
    # the image is built from the commit, but the packages, the broker and the programs that run now are of this folder
    if changes == (0, ""):  # what git was told not to look at, it does not say, and the version neither
        changes = (0, "\n".join(signalweave_init.changed_files(host, root)))
    if not VERSION.fullmatch(version) or not changes or changes != (0, ""):
        raise ValueError("a bundle is made from a committed version, in a git checkout. Not committed here:\n"
                         + (changes[1].rstrip() if changes else "git is missing"))
    if not args.nodes_only:
        if os.uname().machine != "x86_64" or not host.which("podman"):
            raise ValueError("the server's image is made on an amd64 computer with podman. For the Pis alone: "
                             "--nodes-only")
        if host.run(["git", "-C", str(root), "rev-parse", "--is-shallow-repository"]) != (0, "false\n"):
            raise ValueError("this folder has only a part of the history, and nobody could clone from that. "
                             "Get the rest: git fetch --unshallow")
    out = args.out.absolute()
    name, camera = f"signalweave-{version}", not args.no_camera
    final, dest = out / name, out / f"{name}.unfinished"
    if os.path.lexists(final):
        raise ValueError(f"{final} exists. Use it, or delete it first")
    if os.path.lexists(dest):
        raise ValueError(f"{dest} is what a try that was cut off left. It is no bundle: delete it first")
    nodes = [(machine, python, camera and int(python[2:]) >= CAMERA_FROM)
             for machine in dict.fromkeys(args.node_arch or PROCESSORS[:1])
             for python in dict.fromkeys(PYTHONS + tuple(args.node_python or ()))]
    print("Downloading from PyPI" + " and GitHub: about 85 MB" * camera + "."
          + " And what the server's image is built from." * (not args.nodes_only), file=sys.stderr)
    (dest / "wheels").mkdir(parents=True)
    try:
        server = {} if args.nodes_only else {"server": server_parts(host, root, dest, commit, version)}
        with tempfile.TemporaryDirectory() as tmp:
            venv.create(Path(tmp) / "venv", with_pip=True)
            for machine, python, vision in nodes:
                download(str(Path(tmp) / "venv/bin/python"), pi_install.locked(
                    (root / pi_install.LOCK).read_text(), pi_install.names(vision)), Path(tmp) / "list",
                    dest / "wheels", machine, python)
        if camera:
            (dest / "model").mkdir()
            fetch_model.fetch(fetch_model.URL, fetch_model.SHA256, dest / MODEL)
            fetch_model.fetch(fetch_model.LICENSE_URL, fetch_model.LICENSE_SHA256, dest / LICENSE)
        (dest / START).write_text(start_text(name, camera, bool(server)))
        (dest / ABOUT).write_text(json.dumps({
            "format": FORMAT, "version": version, "commit": commit, "made": f"{host.now():%Y-%m-%dT%H:%M:%SZ}",
            "nodes": [{"architecture": m, "python": p, "camera": c} for m, p, c in nodes], **server}, indent=1) + "\n")
        (dest / SUMS).write_text("".join(f"{pi_install.file_hash(dest / file)}  {file}\n"
                                         for file in present(dest)[0]))
        os.sync()  # a stick is pulled out early
        usable(dest, root)
        dest.rename(final)
        os.sync()
    except BaseException:
        with contextlib.suppress(OSError):
            shutil.rmtree(dest)
        raise
    return read(final)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    new = sub.add_parser("make", help="collect a bundle; needs internet and git")
    new.add_argument("--nodes-only", action="store_true", help="only what the Pis need, without the server")
    new.add_argument("--out", type=Path, default=Path.home(), help="where to put it (default: your home folder)")
    new.add_argument("--no-camera", action="store_true", help="without the camera packages and the detector model")
    new.add_argument("--node-python", action="append", metavar="3.14", help="also for this Python on a Pi "
                     f"(always: {', '.join(PYTHONS)})")
    new.add_argument("--node-arch", action="append", choices=PROCESSORS, help="the processor (default: aarch64, a Pi)")
    old = sub.add_parser("check", help="is every file whole, and does the bundle fit this folder? changes nothing")
    old.add_argument("bundle", type=Path)
    lost = sub.add_parser("image", help="build a lost server image again from the commit in its name; needs internet")
    lost.add_argument("name", help="as the settings file has it: signalweave:<version>-<commit>")
    return ap


def run(args: argparse.Namespace) -> int:
    if args.action == "make":
        if odd := [python for python in args.node_python or () if not PYTHON.fullmatch(python)]:
            raise ValueError(f"--node-python takes a version such as 3.14, not {odd[0]}")
        bundle = make(args, ROOT)
        size = sum((bundle.path / name).stat().st_size for name in bundle.files)
        print(f"{bundle.path} is ready: {size / 1e6:.0f} MB, for {'a server on amd64, and ' * bool(bundle.images)}"
              f"{bundle.describe()}.\n"
              f"Its fingerprint: {bundle.fingerprint}\nWrite it down or read it out by phone. It must not travel "
              "with the bundle.")
        return 0
    if args.action == "image":
        print(build_again(signalweave_init.Host(), ROOT, args.name))
        return 0
    bundle = read(args.bundle)
    print(f"{bundle.compare()}\nIt says: version {bundle.version}, made {bundle.made:%Y-%m-%d} "
          f"({age(bundle.made, datetime.now(timezone.utc))}), for {'a server on amd64, and ' * bool(bundle.images)}"
          f"{bundle.describe()}.")
    if faults := misfits(bundle, ROOT):
        raise Faults("It does not fit this folder:", faults)
    print("It fits this folder.")
    return 0


def main() -> int:
    args = parser().parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Not done: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
