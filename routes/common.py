"""Request guards shared by the application and route modules."""
from fastapi import FastAPI, HTTPException


def ensure_not_shutting_down(app: FastAPI) -> None:
    if getattr(app.state, "shutting_down", False):
        raise HTTPException(status_code=503, detail="服務正在關閉中")
