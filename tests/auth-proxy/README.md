# Test auth proxy

`molior-auth.py` is a small auth proxy for tests (`auth_proxy` in `molior.yml`, chart `molior.authProxy`). It
checks the users of its configuration, as an auth proxy in front of LDAP would. The real auth proxy is outside of this
repository.

Protocol (the client is `molior/molior/auth_proxy.py`):

| Request | Response |
|---|---|
| `POST /login` `{"username": "...", "password": "..."}` | `200` `{"username", "firstname", "lastname", "email"}`: login ok |
| | `401`: wrong user or password |
| `GET /health` | `200` |

## As the sidecar of the molior pod

The chart runs an auth proxy as the sidecar `molior-auth` of the molior pod when `molior.authProxy.sidecar.image` is
set; molior then calls it on `http://localhost:<port>/login` (default port 8080, `MOLIOR_AUTH_PORT` in the sidecar).
`molior.authProxy.sidecar.config` is the configuration of the auth proxy: the ConfigMap `molior-auth-config`,
`/etc/molior-auth/config.yml` in the sidecar (`MOLIOR_AUTH_CONFIG`); a change restarts the molior pod. Without a
sidecar, `molior.authProxy.url` is the URL of an auth proxy outside of the pod.

The test proxy runs in the molior image (python3 only, no other image needed):

1. `make auth-proxy-test`: the ConfigMap `molior-auth-test` with `molior-auth.py` (the test users are in the
   `config` of `values.yaml`).
2. Add `tests/auth-proxy/values.yaml` as a second values file and set the image to the molior image of the
   instance, e.g.:

   ```sh
   helm upgrade --namespace=molior molior charts/ -f <instance values> -f tests/auth-proxy/values.yaml \
       --set molior.authProxy.sidecar.image=<registry>/molior:<version>
   ```

3. Log in as `proxyuser` with the password in `values.yaml`.

The system tests (`tests/system/system-tests.sh`) always run it this way; `tests/system/smoke/test_api.py`
`test_login_through_the_auth_proxy` logs in through it.
