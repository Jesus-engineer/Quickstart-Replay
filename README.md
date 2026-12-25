# Quickstart Replay

Quickstart Replay aims to verify a project’s Quickstart from a clean Git checkout and identify the first documented step that fails. The first milestone tracks the FastAPI example used to develop the verifier. See [BP-01 and its tasks on GitHub](https://github.com/Jesus-engineer/Quickstart-Replay/milestone/1).

## Plan a Quickstart

Install the CLI from this repository with `python -m pip install -e .` using Python 3.11 or newer. The planner needs Git and reads the README from the selected commit. You can generate a plan on Linux or Windows for the Linux/Bash profile.

```bash
quickstart-replay plan --repo . --ref HEAD --readme examples/fastapi-compose/README.md --section "Healthy Quickstart (Linux)" --out plan.json
```

The JSON records the commit SHA, the README's SHA-256 digest, and each command's original line number and argument list. The curl step expects HTTP 200 by default. Set `--expect-status` if the documented check expects another status. Planning reads the commands without executing them.

Select one exact heading with `bash` or `sh` code fences and one simple command per line. The profile supports `cd` and `cp` within the checkout, `docker compose up` with detach, build, and wait options, and one `curl` check against a loopback HTTP(S) URL. A missing or repeated heading or an unsupported step produces `BLOCKED` with exit code 2.

## Validate a saved plan

On Linux with Git, curl, Docker, and the Docker Compose plugin, run the preflight against a plan generated for a repository on that host.

```bash
quickstart-replay run --plan plan.json --out run-base
```

The command checks out the pinned commit in a temporary clone, compares the README digest and command list, and records `READY` in `run-base/preflight.json`. `READY` confirms preflight. To start the fixture and check HTTP, follow the Docker instructions below. An invalid plan, an unsupported host, or a missing prerequisite produces `BLOCKED` with exit code 2.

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
