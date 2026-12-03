# FastAPI Compose fixture

## Quickstart (Linux)

```bash
cd examples/fastapi-compose
docker compose up -d --wait --wait-timeout 60
curl --fail --silent --show-error http://127.0.0.1:18080/health
```

## Healthy Quickstart (Linux)

```bash
cd examples/fastapi-compose
cp .env.example .env
docker compose up -d --wait --wait-timeout 60
curl --fail --silent --show-error http://127.0.0.1:18080/health
```
