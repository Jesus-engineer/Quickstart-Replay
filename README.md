# Quickstart Replay

Quickstart Replay aims to verify a project’s Quickstart from a clean Git checkout and identify the first documented step that fails. The first milestone tracks the FastAPI example used to develop the verifier. See [BP-01 and its tasks on GitHub](https://github.com/Jesus-engineer/Quickstart-Replay/milestone/1).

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
