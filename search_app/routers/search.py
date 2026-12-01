import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from search_app.dependencies import StoreDep, get_user_auth
from search_app.schemas import UserAuth
from search_app.web.templates import templates
from shared.search.ranking import CANDIDATE_LIMIT

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["search"])

_PAGE_SIZE = 20


@router.post("/search", response_class=HTMLResponse)
async def search(
    request: Request,
    store: StoreDep,
    auth: Annotated[UserAuth, Depends(get_user_auth)],
    query: Annotated[str, Form()],
    limit: Annotated[int, Form(ge=1, le=_PAGE_SIZE)],
    offset: Annotated[int, Form(ge=0, le=CANDIDATE_LIMIT - _PAGE_SIZE)] = 0,
) -> HTMLResponse:
    hits, timings = await store.search.search(query, limit=limit, offset=offset)
    logger.info(
        "Search %r: %s hits from offset %s",
        query,
        len(hits),
        offset,
        extra={"category": "search", "user_id": auth.user_id},
    )
    has_more = len(hits) == limit and offset + len(hits) < CANDIDATE_LIMIT
    return templates.TemplateResponse(
        request=request,
        name="results.html",
        context={
            "hits": hits,
            "timings": timings,
            "media_base_url": store.media_base_url,
            "query": query,
            "offset": offset,
            "page_size": limit,
            "has_more": has_more,
        },
    )
