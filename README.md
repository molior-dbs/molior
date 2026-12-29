[![CI](https://github.com/molior-dbs/molior/actions/workflows/ci.yml/badge.svg)](https://github.com/molior-dbs/aptly/actions)
[![Codecov](https://codecov.io/gh/molior-dbs/molior/branch/dev/graph/badge.svg)](https://codecov.io/gh/molior-dbs/molior)

<div align="center"><img src="doc/img/moliorlogo_large.png"/><p><strong>Debian Build System</strong></p></div>

# About Molior

Molior is based on [aptly](https://www.aptly.info) for managing Debian package repositories and [sbuild](https://wiki.debian.org/sbuild) for building Debian packages for multiple distributions and architectures.

Molior allows the following via WebUI, REST API or commandline tools:

* Manage Debian repository mirrors
* Manage Debian repositories grouped in projects and versions
* Manage project dependencies between base mirrors and other projects
* Provide build nodes (amd64, arm64) on VMs or bare metal for running sbuild
* Build debianized git repositories for multiple projects and architectures (i386, amd64, armhf, arm64)
* Create project deployments (ISO Installers, VM images, containers, ...)

# Table of content
<!-- vim-markdown-toc GFM -->

* [Screenshots](#screenshots)
* [Installation](#installation)
* [Components](#components)
* [Dependencies](#dependencies)
* [Usage](#usage)
    * [Login to the Web UI](#login-to-the-web-ui)
    * [Creating Mirrors](#creating-mirrors)
        * [Example Debian base mirror](#example-debian-base-mirror)
    * [Example a non-base mirrors](#example-a-non-base-mirrors)
    * [Create a project](#create-a-project)
    * [Add a source repo](#add-a-source-repo)
    * [Private GitHub repositories](#private-github-repositories)
* [Contributing](#contributing)
    * [Clone the source repositories](#clone-the-source-repositories)
    * [Build](#build)
* [Authors](#authors)

<!-- vim-markdown-toc -->

# Screenshots

<div>
  <h3>Build List</h3>
  <img src="userdoc/img/builds.png" />
  <h3>Build Log</h3>
  <img src="userdoc/img/buildlog.png"/>
  <h3>Build Context Menu</h3>
  <img src="userdoc/img/builds-failed.png"/>
  <h3>Build Errors</h3>
  <img src="userdoc/img/build-failed.png"/>
  <h3>Molior Project List</h3>
  <img src="userdoc/img/projects.png"/>
  <h3>Molior Project / Context Menu</h3>
  <img src="userdoc/img/project.png"/>
  <h3>Git Repositories</h3>
  <img src="userdoc/img/repos.png"/>
  <h3>APT Repository Mirrors</h3>
  <img src="userdoc/img/mirrors.png"/>
  <h3>Build Nodes</h3>
  <img src="userdoc/img/nodes.png"/>
</div>

# Installation

See [INSTALL.md](INSTALL.md).

# Components

The molior Debian Build System consists of the following components:

- molior-server
  - based on aiohttp
  - manages git repositories
  - manages project and versions
  - manages Debian repositories (aptly)
  - creates Debian source packages
  - provides REST API
  - provides build and deployment environments (schroot, debootstrap)
  - uses aptly REST API
  - uses PostgreSQL database
- molior-web
  - based on AngularJS, nodejs
  - uses molior REST API
- aptly
  - see http://aptly.info
  - manages Debian repository mirrors
  - manages Debian project repositories
  - provides REST API
  - contains molior specific API improvements
- molior-client
  - based on aiohttp
  - runs on build nodes
  - uses molior REST API
  - uses build environment
- molior-tools
  - create releases
  - create deployments
  - automation scripts

# Dependencies

What the images, the Debian packages, the pipeline and the system tests download, and from where.

**Docker base images** (Docker Hub, not pinned): `debian:trixie-slim` for all molior images (molior-base, molior,
molior-postgres, aptly, molior-nginx) and the test images.

**Debian packages** come from `deb.debian.org` (trixie, trixie-updates, trixie-security), with two exceptions:

| Repository | Used by | Packages |
|---|---|---|
| `http://molior.info/1.5-next` | `docker/molior/molior-base.Dockerfile`, `docker/molior/molior.Dockerfile` | `python3-launchy` (not in Debian; build and run dependency of molior-server); `molior-server` in the prod image |
| `http://repo.aptly.info/release` | `docker/aptly/aptly.Dockerfile` | `aptly` |

**Python:** Debian packages only, no pip.

**JavaScript (web UI):** the deb build (`debian/rules`) runs `npm ci --legacy-peer-deps --omit=optional` in `web/`,
which installs the packages of `web/package-lock.json` from `registry.npmjs.org` (checked against the lock file's
integrity hashes): only `react-router-dom`, `react-router` and `@remix-run/router`, which are not in Debian.
Everything else comes from Debian packages (see `web/webpack.config.js`): react, react-dom, bootstrap, ansi_up,
bootstrap-icons (SVG files; `web/bootstrap-icons-loader.js` generates the CSS of the icons in use), webpack, babel,
babel-loader, css-loader and mini-css-extract-plugin.

**CI pipeline** (`.github/`): GitHub actions pinned by commit SHA; k3d (github.com), helm (get.helm.sh) and kubectl
(dl.k8s.io) with sha256 checks; qemu and docker from the runner's apt; the CI image from ghcr.io.

**System tests** (k3d cluster): `rancher/k3s`, `registry:2`, `ghcr.io/k3d-io/k3d-tools` and the k3s system images
(coredns, local-path-provisioner, busybox, pause); at run time the tests mirror `deb.debian.org` and
`packages.microsoft.com` (dotnet) and clone the test repositories from `github.com/molior-dbs`.


# Usage

## Login to the Web UI

Point your browser to the URL of the molior server, login with admin and the password defined in /etc/molior/molior/yml.

## Creating Mirrors

### Example Debian base mirror

The following will mirror Debian/stretch for amd64 and arm64. It will take approx. 73GB of disk space.

- Click on Mirror, New Mirror
- Name: stretch
- Version: 9.9
- Continue
- Check: Basemirror
- UnCheck: Mirror Source
- Uncheck: Mirror Installer
- Distribution: stretch
- Select Architectures: amd64, arm64
- Components: main
- Source: http://httpredir.debian.org/debian (or use apt-cacher-ng URL)
- Select: Use Mirror Key
- Continue
- Add the keys (separately): EF0F382A1A7B6500 8B48AD6246925553 7638D0442B90D010 04EE7237B7D453EC
- Key Server: hkp://keyserver.ubuntu.com:80
- Confirm

Depending on the network and disk performance, this might take a 2-3 hours.

Note: if you are mirroring Debian/buster use these keys: 04EE7237B7D453EC 648ACFD622F3D138 DCC9EFBF77E11517)

## Example a non-base mirrors

Molior can create mirror of APT repositories, for example mono:

```
Name: mono
Version: 5.2
Dist: stretch
Archs: amd64
Source: http://download.mono-project.com/repo/debian
Keys: 3FA7E0328081BFF6A14DA29AA6A19B38D3D831EF
Key Server: hkp://keyserver.ubuntu.com:80
```

or Docker:

```
Name: docker
Version: 17.09
Dist: stretch
Archs: amd64
Mirror source packages: no
Base mirror: no
Components: stable
Source: https://download.docker.com/linux/debian
Key URL: https://download.docker.com/linux/debian/gpg
```

## Create a project

- Name: test
- Click new
- Project Version: 1.0
- Choose base mirror
- Choose amd64, arm64 arhcitecutres

## Add a source repo

- Click project: test
- Click project version: 1.0
- Click Repositories
- Click NEW REPOSITORY
- URL: https://github.com/neolynx/sold.git
- Click Continue
- Click Continue

## Private GitHub repositories

Molior can read private repositories as a GitHub App, instead of a GitHub user with the SSH key of molior. The App has
read-only access to the contents of the repositories it is installed on, and there is one App per molior instance.

- Login as admin
- Click Admin, Integrations, Create GitHub App (optionally with the name of the GitHub organization that owns it)
- Choose a name on GitHub, GitHub returns to molior
- Click Install on repositories and select the repositories

The App can only be installed on repositories of the GitHub user or organization that owns it. In an organization, the
administrators of other repositories add them to the App on their own, with the link in the form that adds a source repo,
unless the organization restricts this to its owners. Then add the source repo with its https URL:
https://github.com/owner/name.git

If molior already has the repository with its SSH URL, adding the https URL keeps using the SSH one: change the URL on the
Repos page instead (Edit). The build log shows the URL and whether an access token of the App is used. If GitHub gives no
token because of an error, the build log has a warning and molior tries without one: this works for public repositories.

`molior.serverUrl` (Helm) has to be the URL of the web UI in the browser. GitHub does not have to reach it. Repositories
with an SSH URL still use the SSH key. Private git submodules are not supported.

Every user who may add a source repo to a project can build every repository the App is installed on.

# Contributing

You are welcome to contribute to the project !

- Feel free to open issues with questions, suggestions and improvements
- Pull requests are welcome, please consider the following:
    - Follow the rules of [PEP8](http://legacy.python.org/dev/peps/pep-0008/)
    - Use [Google docstrings](http://sphinxcontrib-napoleon.readthedocs.io/en/latest/example_google.html). (for automated docs generation)
    - Make changes backward compatible and upgradeable (especially the database changes)
    - Unit test the changes, whenever possible

The following chapters describe how to setup a development environment.
For building Debian packages in molior, the creation of a Debian mirror is required. This needs approximately 80GB of free disk space.

## Clone the source repositories

The following source respositories are needed:

```shell
# molior
git clone https://github.com/molior-dbs/molior.git
git clone https://github.com/molior-dbs/molior-web2.git

# optionally:
git clone https://github.com/neolynx/launchy.git
git clone https://github.com/molior-dbs/aiofile.git
```

## Build

All git repositories are debianized. Build dependencies can be installed by running the following in a git repo:
```
apt-get build-dep .
```

Debian packages can be build with:
```
debuild -us -uc -b
```

# Authors

- André Roth
- Karol Swiderski
- Benjamin Fassbind
