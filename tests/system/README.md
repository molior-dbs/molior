# System tests

`tests/system/system-tests.sh` creates a throwaway k3d cluster with its own registry, deploys molior with the
Helm chart (`charts/`, values `tests/system/values.yaml`), runs pytest from a test runner pod inside the cluster
against `http://web:8000`, collects the results, and removes the cluster, the registry and their volumes.
The current kubectl context and `~/.kube/config` are not touched. The same script is meant for CI.

```
make system-tests                       # all suites (smoke, valid-1.4 and 1.5), as in CI
make system-tests TEST=valid-1.4/validation_tests.py::test_build_order
tests/system/system-tests.sh            # smoke tests
tests/system/system-tests.sh smoke/test_api.py -k token
KEEP=1 tests/system/system-tests.sh     # keep the cluster for debugging, remove it with CLEANUP_ONLY=test-<pid>
```

Needs docker, k3d, helm, kubectl, python3 and the image `molior-base:dev` (`make system-tests` builds it when it is
missing, or `make docker-images`).
Results (junit xml, screenshots of failed UI tests, server logs (`<container>-previous.log`: the log before a container restart), server coverage) go to `RESULTS_DIR`
(default `./system-test-results`).

| File | What |
|---|---|
| `system-tests.sh` | cluster, images, install, test run, results, cleanup |
| `values.yaml` | Helm values for the test install |
| `test.Dockerfile` | molior image for the tests: the molior deb from the working copy, test and coverage tools, server coverage |
| `test-web.Dockerfile` | test runner image: pytest, requests, selenium with headless chromium |
| `ctzpos-cups.tar.xz` | repository for `test_mirror` of valid-1.4 (one package, signed), served by the test runner pod (git lfs) |
| `conftest.py` | fixtures: API client (`public`, `admin`), unique names, screenshots on failure |
| `moliortest.py` | API client and test settings |
| `webtest.py` | web UI helpers: headless chromium, login, wait, screenshot on failure |
| `pytest_output.py` | result lines (start time, number, location, result, time) and the start line with the eta of a run of all tests (`RUN_MINUTES` in `conftest.py`, 25); also used by `tests/deploy` |
| `smoke/` | smoke tests: API and web UI, no mirror and no build |
| `valid-1.4/` | the validation tests of molior 1.4, ported to the current API (not changed for new tests) |
| `1.5/` | tests of molior 1.5 features and fixes: API and web UI; a few build a test repository (`test_trigger_build_version.py`, `test_overlay_pinning.py`: a build in an overlay pins the overlay, `test_rerelease.py`: re-release after a rolling mirror update, with a mirror of the `test_mirror` repository) |
