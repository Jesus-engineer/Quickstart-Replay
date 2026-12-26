# Quickstart Replay

Quickstart Replay aims to verify a project’s Quickstart from a clean Git checkout and identify the first documented step that fails. The first milestone tracks the FastAPI example used to develop the verifier. See [BP-01 and its tasks on GitHub](https://github.com/Jesus-engineer/Quickstart-Replay/milestone/1).

## Plan a Quickstart

Install the CLI from this repository with `python -m pip install -e .` using Python 3.11 or newer. The planner needs Git and reads the README from the selected commit. You can generate a plan on Linux or Windows for the Linux/Bash profile.

```bash
quickstart-replay plan --repo . --ref HEAD --readme examples/fastapi-compose/README.md --section "Healthy Quickstart (Linux)" --out plan.json
```

The JSON records the commit SHA, the README's SHA-256 digest, and each command's original line number and argument list. The curl step expects HTTP 200 by default. Set `--expect-status` if the documented check expects another status. Planning reads the commands without executing them.

Select one exact heading with `bash` or `sh` code fences and one simple command per line. The profile supports `cd` and `cp` within the checkout, `docker compose up` with detach, build, and wait options, and one `curl` check against a loopback HTTP(S) URL. A missing or repeated heading or an unsupported step produces `BLOCKED` with exit code 2.

## Run a saved plan

On Linux with Git, curl, Docker, and the Docker Compose plugin, run a plan generated for a repository on that host.

```bash
quickstart-replay run --plan plan.json --out run-base
```

Before preflight starts, each run generates a unique `run_id` and derives its own Compose project name (`quickstart-replay-<run_id>`). The command starts with the preflight: it checks out the pinned commit in a temporary clone and compares the README digest and command list. An invalid plan, an unsupported host, or a missing prerequisite produces `BLOCKED` with exit code 2 before any Quickstart command starts.

After the preflight records `READY` along with `run_id` and `compose_project` in `run-base/preflight.json`, the CLI prints the project name before the first step and runs the documented commands in order inside the temporary checkout with `COMPOSE_PROJECT_NAME` set (without altering each command's recorded `argv`). It stops at the first command that fails, times out, or is interrupted, records later steps as `PENDING`, and writes `run.json` to the same directory. Each step keeps its README line, working directory, exit code or failure cause, elapsed time, and the first 64 KiB of each output stream. The exit code is `0` when every command succeeds and cleanup completes, and `1` after a step failure with clean teardown:

```text
FAIL: README.md:7: docker compose up -d --wait --wait-timeout 60 exited with status 1
```

Each run removes `run.json` and `preflight.json` left in the output directory by an earlier run. A command that cannot start is recorded as a failure with the cause `start_error`. On POSIX, each step runs in its own session so timeouts and signals (`SIGINT`, `SIGTERM`, `SIGHUP`) terminate the entire process group (`SIGTERM`, brief grace period, then `SIGKILL`) while preserving partial output. A signal during preflight deletes the temporary checkout and exits with `ERROR` and code `3` without `BLOCKED` or `run.json`. An interruption or internal error during step execution records `status: "ERROR"`, marks the active step `ERROR` with cause `"interrupted"` or `"internal_error"`, leaves `first_failure` as `null`, runs cleanup, and exits with code `3`. Any signal received from the first step until cleanup starts sets `"interrupted": true` in `run.json` (otherwise `false`), preserves `FAIL` and `first_failure` if a step already failed, runs cleanup, and exits with code `3`; additional signals during cleanup do not interrupt teardown.

`--step-timeout` limits each command and `--run-timeout` limits all of them together. The defaults are 300 and 600 seconds. A run passes when its commands exit with status 0 and cleanup completes; the comparison with the expected HTTP status is not part of this check yet.

Cleanup runs with its own timeouts (independent of `--run-timeout`) in a fixed order: `run.json` is written with `cleanup.status: "pending"`, any `FAIL` summary is printed, `docker compose -p <project> down --volumes --rmi local --timeout 10` runs from an empty directory outside the checkout whenever any `docker compose up` was attempted, containers, networks, volumes, and images matching `com.docker.compose.project=<project>` are verified (repeating `down` once if anything remains), `cleanup` is updated in `run.json`, and the temporary checkout is removed. `cleanup.status` is `"complete"` whenever verification confirms zero remaining resources (even if a recovered cleanup error is recorded in `errors`), and `"incomplete"` when resources remain, verification fails, or checkout removal fails. `PASS` is printed only when everything is clean. If cleanup is incomplete, `run.json` preserves `status`, `steps`, and `first_failure`, and the CLI exits with code `3` after printing `ERROR`, the remaining resources, and the manual recovery command. Warning: if a service combines `build` with `image`, the run can overwrite and remove a local image with that tag.

## Try the FastAPI fixture

Use Bash with Docker Engine, Docker Compose v2, and curl. The fixture binds its HTTP port to `127.0.0.1:18080` and uses a synthetic `.env.example`. Run these commands from the repository root to work in a fresh temporary directory.

```bash
demo=$(mktemp -d)
cp examples/fastapi-compose/{app.py,compose.yaml,Dockerfile,requirements.txt,.dockerignore,.env.example} "$demo/"
cd "$demo"
```

The [fixture README](examples/fastapi-compose/README.md) has a Quickstart that omits the environment file and a healthy Quickstart that includes it. To reproduce the omission, run the startup command with `.env` absent. Compose should report the missing file.

```bash
docker compose up -d --wait --wait-timeout 60
```

Copy the configuration and repeat startup. The final command expects HTTP `200` and shows the response body.

```bash
cp .env.example .env
docker compose up -d --wait --wait-timeout 60
test "$(curl --silent --show-error --fail --output /dev/null \
  --write-out '%{http_code}' http://127.0.0.1:18080/health)" = 200 && \
  curl --fail --silent --show-error http://127.0.0.1:18080/health
```

The expected body is `{"status":"ok"}`. Remove the example container, network, and locally built image from the same directory.

```bash
docker compose down --volumes --rmi local
```

The [one-line README patch](examples/fastapi-compose/readme-fix.patch) adds the missing copy step to the original Quickstart. Check that it applies from the repository root with `git apply --check examples/fastapi-compose/readme-fix.patch`.
