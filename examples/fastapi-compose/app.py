import os

from fastapi import FastAPI


app = FastAPI(title=os.environ["APP_NAME"])


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
