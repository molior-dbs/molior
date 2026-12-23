# Development Setup

This guide covers running the full Molior stack locally using k3d (Kubernetes in Docker).

## Clone the repositories

The main development repositories (checked out side by side):

```sh
git clone https://github.com/molior-dbs/molior
git clone https://github.com/molior-dbs/molior-web2
```

The directory layout should be:
```
./molior/
./molior-web2/
```

All subsequent commands are run from inside the `molior/` directory.

The following related source repositories are part of the molior 1.5 project version
and will be built inside the cluster:

```sh
git clone https://github.com/molior-dbs/aiofile
git clone https://github.com/neolynx/launchy
git clone https://github.com/molior-dbs/molior-tools
```

---

## Prerequisites

- Linux host with `podman` or `docker` installed
- `kubectl` and `helm` available in `PATH`
- `k3d`, install it with:

```sh
make install-deps
```

> This downloads k3d (pinned version, checksum verified) to `~/.local/bin/k3d`. Make sure `~/.local/bin` is in your `PATH`.

`make help` lists the targets by workflow. The targets that talk to Kubernetes (`install`, `upgrade`, `uninstall`,
`restart`, `logs`, ...) use the current kubectl context, they do not pick a context themselves. The k3d targets
(`create-cluster`, `delete-cluster`, `deploy`) work on the cluster and the registry named by `K3D_CLUSTER`.

### Podman or docker

The Makefile uses `podman` if it is installed, else `docker`. `DOCKERCMD=docker` (environment or command line)
selects docker on a host with both; podman and docker can be installed side by side, their images and containers are
separate. With podman, `make deploy` pushes with `--tls-verify=false`: the k3d registry serves plain HTTP, and podman,
unlike docker, does not allow that for `localhost`.

k3d talks to the docker API: with podman it needs `DOCKER_HOST` pointing to a podman socket. The podman socket and
the podman CLI have to use the same podman (rootless or rootful), so that the images built by `make docker-images` are
the images that `make deploy` pushes:

- Rootless podman (your user's podman):

  ```sh
  export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/podman/podman.sock
  ```

- Rootful podman (the system podman):

  ```sh
  export DOCKER_HOST=unix:///run/podman/podman.sock
  export CONTAINER_HOST=unix:///run/podman/podman.sock   # the podman CLI uses the system podman too
  ```

Some podman versions (seen with podman 4.9 and netavark 1.4) do not forward ports that are published on `0.0.0.0`
through the docker API, which k3d uses for all its ports: the ports listen but do not answer. Then create the
registry and the cluster with the commands of `make create-cluster` and `127.0.0.1` binds:

```sh
k3d registry create molior-registry --port 127.0.0.1:5000 --enforce-port-match --default-network podman
k3d cluster create molior --kubeconfig-switch-context=false --registry-use k3d-molior-registry:5000 \
    --api-port 127.0.0.1:6550 --port 127.0.0.1:8000:30080@server:0 --port 127.0.0.1:8080:30088@server:0 \
    --k3s-arg "--disable=traefik@server:0"
```

---

## 1. Create the local cluster

Creates a local k3d registry and Kubernetes cluster with the required port mappings:

```sh
make create-cluster
```

This sets up:
- A local image registry at `k3d-molior-registry:5000` (`5001` on macOS, where the AirPlay Receiver holds port 5000)
- A k3d cluster named `molior`
- Port `8000` → Molior web UI
- Port `8080` → Aptly repository

Another name: `make create-cluster K3D_CLUSTER=local` creates the cluster `local` and the registry `k3d-local-registry:5000`
(`5001` on macOS).
Pass the same `K3D_CLUSTER` to all Local Development targets.

Other host ports, e.g. for a second cluster next to an existing one: `K3D_WEB_PORT` (default 8000), `K3D_APTLY_PORT`
(8080) and `K3D_REGISTRY_PORT` (5000, 5001 on macOS, also the registry port inside the cluster). Pass them to all Local
Development targets too.

`make create-cluster` does not change the current kubectl context. Switch to the new cluster before the next steps:

```sh
kubectl config use-context k3d-molior
```

(`k3d-local` for `K3D_CLUSTER=local`.)

---

## 2. Build the Docker images

```sh
make docker-images
```

This builds `molior`, `molior-postgres`, `aptly` and `molior-nginx` (tag `dev`), and the base image `molior-base`
when it is missing.

---

## 3. Deploy the images

```sh
make deploy
```

Pushes the images into the k3d registry.

---

## 4. Install the Helm chart

```sh
make install
```

Installs molior with the `charts/` Helm chart on the cluster of the current kubectl context. `VALUES=<file>` adds a
values file, for example `make install K3D_CLUSTER=local VALUES=values-local.yaml`. Without a values file,
`make install` sets `molior.dev` (plain HTTP cookies) and `aptly.publicUrl` (`http://localhost:8080`) for k3d; with
`VALUES` the file sets them (chart defaults: `molior.dev: false`, `aptly.publicUrl: http://localhost:8080`).

The passwords are not chart values: they are read from the Secret `molior-passwords` (keys `molior-password`,
`aptly-password`, `registry-password`). `make install` creates it with random passwords if it does not exist and
prints them. `make set-passwords` changes them on the cluster of the current kubectl context: it asks for the
passwords (an empty answer keeps the current one).

For S3 publishing (`aptly.s3PublishEndpoints`), keep the credentials out of the values: `make set-s3-credentials` asks
for the optional keys `aws-access-key-id` and `aws-secret-access-key` of the same Secret, which the aptly container gets as
`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. aptly uses them for every S3 endpoint without its own
`access_key_id`. The aptly pod reads them at start, so restart it after a change.

### Build pods

The build Jobs run in the namespace `<release namespace>-builds` (e.g. `molior-builds`), which the chart creates:

- Pod Security `baseline` is enforced there.
- The NetworkPolicy `builds` allows the build pods DNS, molior (`9999`) and the APT repository (`aptly:8000`), and
  `builder.egress.cidrs` (default `0.0.0.0/0`: external mirrors, their keys and downloads of the package build).
  The aptly API (`3143`), other pods and the nodes are not in that list only if the network plugin keeps them out
  of the cidrs: Cilium does, other plugins (kube-router of k3s, Calico) need the pod and service networks and the
  node addresses in `builder.egress.except` (see `tests/system/values.yaml`).
- The build container gets no service account token, no privilege escalation, the `RuntimeDefault` seccomp profile
  and only the capabilities `CHOWN DAC_OVERRIDE FOWNER FSETID KILL SETGID SETUID AUDIT_WRITE`. `builder.pod` sets
  other capabilities, resource limits and `activeDeadlineSeconds` (see `charts/values.yaml`).

molior reads the namespace at start: restart the molior pod after an upgrade that adds it (`make restart`).

---

## 5. Monitor the pods

`make list`, `make watch`, `make logs`, `make shell`, `make psql`, `make restart` and the other Molior Maintenance
targets use the current kubectl context too:

```sh
make watch
```

Once all pods are running, Molior is available at **http://localhost:8000** and the Aptly repository at **http://localhost:8080**.

---

## Common workflows

### Rebuild molior and restart it (dev loop)

```sh
make reload
```

### Rebuild all images and install again

```sh
make redeploy
```

### Install the Helm chart again (no image rebuild, no push)

```sh
make uninstall install
```

### View logs

```sh
make logs               # molior + aptly (current context)
make logs APP=molior
make logs APP=aptly
```

### Restart, shell, database

```sh
make restart            # molior and aptly pods (current context)
make restart-molior     # molior pod (current context)
make restart-aptly      # aptly pod (current context)
make shell              # molior pod (current context), APP=aptly for aptly
make psql               # molior database (current context)
```

### Tests

```sh
make lint               # flake8 in the image molior-ci:dev (built if missing), no local flake8 needed
make unit-tests         # pytest in the same image, the source tree mounted
make system-tests       # all suites in a throwaway k3d cluster, or TEST=<pytest args>
```

---

## Teardown

```sh
make delete-cluster
```

This deletes the k3d cluster with its data (database, repositories). The registry `k3d-molior-registry` and its
images stay; remove it with `k3d registry delete k3d-molior-registry`.
