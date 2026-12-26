"""A path that an image declares as VOLUME gets an anonymous volume in every new container, if nothing else is
mounted there. When the container is made again, or removed without `-v`, that volume stays behind, and podman has
2048 locks for all containers and volumes of a user. tests/offline_smoke.sh counts them with a real podman."""
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# VOLUME of each pinned image. A new pin needs a line: podman image inspect -f '{{json .Config.Volumes}}' <reference>
VOLUMES = {
    "eclipse-mosquitto:2@sha256:fa12172a051310efe5bcb7a6a11b77bd5faacb82cbacd7742aa758bf024fd8e4":
        ["/mosquitto/data", "/mosquitto/log"],
    "prom/prometheus:latest@sha256:e04987641b57704f408e31f6373ba4138ecf27cb4a165d24aabb6c38fddd0f06": ["/prometheus"],
}


def blocks(name):
    """Each service, and each part that services take over (`x-...: &name`), with what it takes over itself in front."""
    text = re.sub(r"(?m)(^|\s)#.*$", "", (ROOT / name).read_text())
    shared, found = {}, {}
    for head, body in re.findall(r"(?m)^(x-[\w-]+: &[\w-]+)\n((?:[ ]{2}.*\n|\s*\n)+)", text):
        shared[head.partition("&")[2]] = body
    services = re.search(r"(?m)^services:\n((?:[ ]{2}.*\n|\s*\n)+)", text)[1]
    for service, body in re.findall(r"(?m)^  ([\w-]+):\n((?:[ ]{4}.*\n|\s*\n)+)", services):
        found[service] = whole(body, shared)
    return found


def whole(body, shared):
    """YAML's merge: a key of the service replaces the one that it takes over."""
    keys = dict(re.findall(r"(?m)^ {2,4}([\w<-]+):(.*\n(?:^ {5,}.*\n|^ {4,}- .*\n|\s*\n)*)", body))
    if taken := keys.pop("<<", None):
        return whole(shared[taken.strip().lstrip("*")], shared) | keys
    return keys


def mounted(keys):
    """Paths in the container that have a named volume, a file of the host, or a tmpfs."""
    paths = set(re.findall(r'"?(/[^\s":,\]]+)', keys.get("tmpfs", "")))
    return paths | set(re.findall(r"(?m)[\w}.-]:(/[^\s\":,\]]+)", keys.get("volumes", "")))


def test_every_volume_of_an_image_has_a_mount_in_the_compose_files():
    own = re.findall(r"(?m)^VOLUME (\S+)$", (ROOT / "infrastructure/docker/Dockerfile.python").read_text())
    assert own == ["/data"]
    seen = set()
    for name in ("compose.secure.yml", "docker-compose.yml"):
        for service, keys in blocks(name).items():
            if "build" in keys:
                needs = own
            else:
                pin = re.search(r"docker\.io/(?:library/)?([^}\s]+)", keys["image"])[1]
                needs = VOLUMES[pin]
            seen.add((name, service))
            assert set(needs) <= mounted(keys), f"{service} in {name} gets an anonymous volume"
    assert len(seen) == 9  # none was overlooked


def test_containers_are_removed_with_their_anonymous_volumes():
    """`podman rm -f` leaves them behind, also of a container that was started with `--rm`."""
    folders = [ROOT / f for f in ("scripts", "apps", "packages", "adapters", "tests")]
    me = Path(__file__).name
    found = []
    for path in (p for f in folders for p in f.rglob("*") if p.suffix in (".py", ".sh") and p.name != me):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split(" # ")[0]
            if re.search(r"""(?:podman|\$ENGINE|\$\{?ENGINE\}?|ENGINE|eng)["', ]+rm["', ]+-f(?!["', ]+-v)""", code) \
                    and not line.lstrip().startswith("#"):
                found.append(f"{path.relative_to(ROOT)}:{number}: {code.strip()}")
    # its count would show nothing if it removed them itself; and what a test looks for in a text
    allowed = ("podman rm -f -a", 'in caplog.text')
    assert [f for f in found if not any(a in f for a in allowed)] == []


def test_the_command_of_the_guide_removes_only_empty_anonymous_unused_volumes(tmp_path):
    """Whether one is empty is for `rmdir` to say, in one step with the removal: a look before it can be too old, and a
    listing in the shell cannot tell a file whose name is a line break from none."""
    guide = (ROOT / "docs/INSTALL.md").read_text()
    script = re.search(r"```sh\n(list=\$\(podman volume ls [^`]+?)```", guide)[1]
    volumes = tmp_path / "volumes"
    names = ("empty1", "full", "newline", "late", "locked", "busy", "empty2")
    fake = tmp_path / "podman"
    wanted = "{{if .Anonymous}}{{.Name}}{{end}}"
    fake.write_text(f"""#!/bin/bash
echo "$*" >> {tmp_path}/calls
case "$1 $2" in
  "volume ls") [[ "$*" == *"--filter dangling=true"* && "$*" == *"{wanted}"* && -z "$DOWN" ]] || exit 125
    printf '%s\\n' empty1 '' full newline late locked busy empty2 ;;
  "volume inspect") [[ "$*" != *late* ]] || echo x > "{volumes}/late/_data/file"; echo "{volumes}/${{@: -1}}/_data" ;;
  "unshare rmdir") [ $# = 3 ] && [[ "$3" != *locked* ]] || exit 2; rmdir "$3" ;;
  "volume rm") [ $# = 3 ] && [ "$3" != busy ] || exit 2; rm -r "{volumes}/$3" ;;
  *) exit 9 ;;
esac
""")
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    for shell in ("bash", "sh"):
        for name in names:
            (volumes / name / "_data").mkdir(parents=True, exist_ok=True)
        (volumes / "full/_data/.hidden").write_text("x")
        (volumes / "newline/_data/\n").write_text("x")
        out = subprocess.run([shell, "-c", script], env=env | {"DOWN": "1"}, capture_output=True, text=True, timeout=30)
        assert "podman does not answer" in out.stdout and len(list(volumes.iterdir())) == len(names)
        subprocess.run([shell, "-c", script], env=env, capture_output=True, timeout=30)
        assert sorted(p.name for p in volumes.iterdir()) == ["busy", "full", "late", "locked", "newline"]
        assert (volumes / "late/_data/file").exists() and (volumes / "newline/_data/\n").exists()
    removed = {c.split()[-1] for c in (tmp_path / "calls").read_text().splitlines() if c.startswith("volume rm")}
    assert removed == {"empty1", "empty2", "busy"}
