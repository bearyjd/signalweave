# Your own git host

SignalWeave runs from a copy of this folder. It does not need GitHub to run: no script reads the address of a git remote. A server (amd64)
and a Pi can also be installed without internet, from a bundle made on a computer that has it (experimental, with limits:
[Without internet](INSTALL.md#8-without-internet)).

## Make your copy

Start from a new clone, so that only what is published goes to your copy:

```sh
git clone https://github.com/bearyjd/signalweave.git signalweave-copy
cd signalweave-copy
```

Do not push a folder that you work in with `--mirror` or `--all`: that also sends local branches that you may never have meant to share.

**A computer of yours with SSH** (the smallest way; no web pages). On that computer, which needs only git and SSH:

```sh
git init --bare --initial-branch=main ~/signalweave.git
```

Then, in the new clone:

```sh
git remote add mine you@your-host:signalweave.git
git push mine main --tags
```

**Forgejo, Gitea, GitLab or another web host.** Make an empty repository there, without a README, then:

```sh
git remote add mine <the address that the host shows>
git push mine main --tags
```

## Use your copy

The address below is the one for the SSH way; for a web host, use the address that it shows.

```sh
git clone you@your-host:signalweave.git
```

For a server that is installed already, in its folder:

```sh
git remote set-url origin you@your-host:signalweave.git
git fetch origin && git switch main && git pull
```

`git switch main` is needed in a folder that came from a bundle or was put back with `git checkout`: it is on no branch.

Then update as usual ([Update](INSTALL.md#update)). A server that was installed from a bundle downloads nothing until you say so: follow
[When the server gets internet](INSTALL.md#when-the-server-gets-internet) instead, with your copy's address.

## Get new versions into your copy

In the clone that you made above, where `origin` is still GitHub. If your copy only follows GitHub:

```sh
git pull origin main
git push mine main --tags
```

If you have committed to your copy yourself, take those commits first, or git stops and nothing is pushed:

```sh
git pull mine main
git pull --no-rebase origin main
git push mine main --tags
```

## What does not come with it

| Part | On another host |
|---|---|
| Checks on each change (`.github/workflows/ci.yml`) | Not tried anywhere but GitHub. Forgejo and Gitea can read this file, but their runners and where they fetch actions from differ. Lint, tests and image builds also run by hand: `scripts/ci_local.sh` |
| Dependency update requests (`.github/dependabot.yml`) | GitHub only |
| Issues and pull requests | Stay on GitHub; git does not carry them |

## Downloads that remain

Your copy holds the source, not what it is built from. An install with internet still fetches system packages (git, openssl, podman and
others), Python packages (PyPI), container images, a SQLite package (`snapshot.debian.org`) and, for a camera, the detector model (GitHub
releases, `scripts/fetch_model.py`). A bundle carries most of these, but not the system packages: those have to be on each machine
already ([Without internet](INSTALL.md#8-without-internet)).
