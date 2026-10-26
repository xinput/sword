"""Navigation pages: the phone "More" list."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from sword.web.deps import render

router = APIRouter()


@router.get("/more")
def more(request: Request) -> Response:
    return render(request, "more.html")
