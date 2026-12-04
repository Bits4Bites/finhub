import logging

from fastapi import APIRouter, BackgroundTasks, Body, HTTPException, Query, Request, Response, status

from .. import config
from ..schemas import ai_portfolio_construction as schemas_construction
from ..schemas import async_task
from ..schemas.base_req_resp import BaseResponse
from ..services import msai_build_portfolio as service_build_portfolio
from ..services import portfolio_verification
from . import async_task as router_async_task
from . import proxy_handler

router = APIRouter(prefix="/ai", tags=["ai"])

_TASK_TYPE = "build_portfolio"
_ASYNC_RESPONSES = {
    202: {
        "model": schemas_construction.BuildPortfolioAsyncResponse,
        "description": "The portfolio-construction task started or is still running.",
    },
    404: {"model": BaseResponse, "description": "The task was not found."},
    422: router_async_task.validation_error_response(
        "The portfolio input or forwarding-timeout header is invalid.",
        schemas_construction.BuildPortfolioAsyncResponse,
        BaseResponse,
    ),
    500: {
        "model": schemas_construction.BuildPortfolioAsyncResponse | BaseResponse,
        "description": "The background task failed unexpectedly.",
    },
    502: {
        "model": schemas_construction.BuildPortfolioAsyncResponse | BaseResponse,
        "description": "The requested portfolio result is unavailable.",
    },
}


async def _get_build_portfolio_result(
    req: schemas_construction.BuildPortfolioRequest,
) -> schemas_construction.BuildPortfolioResponse:
    try:
        result = await service_build_portfolio.ai_build_portfolio(
            portfolio=req.current_allocation,
            country=req.country,
            investor_theme=req.investor_theme,
        )
    except portfolio_verification.PortfolioInputError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except (
        portfolio_verification.PortfolioVerificationError,
        service_build_portfolio.PortfolioConstructionAIError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    return schemas_construction.BuildPortfolioResponse(status=200, message="ok", data=result)


@router.post(
    "/build_portfolio",
    response_model=schemas_construction.BuildPortfolioResponse,
    response_model_exclude_none=True,
    responses={
        422: router_async_task.validation_error_response(
            "The portfolio input or forwarding-timeout header is invalid.",
            BaseResponse,
        ),
        502: {
            "model": BaseResponse,
            "description": "The requested portfolio result is unavailable.",
        },
    },
)
async def build_portfolio(
    http_request: Request,
    req: schemas_construction.BuildPortfolioRequest = Body(description="The build portfolio request."),
) -> schemas_construction.BuildPortfolioResponse | Response:
    """Construct a research-backed target portfolio for the caller.

    Args:
        req: Country, investor theme, and optional starting
            allocation. Zero-share positions are ignored; a request with no
            positive-share positions is constructed from scratch.

    Returns:
        A ``Scratch`` or ``Seeded`` portfolio construction in ``data``. The
        action plan is null when neither a budget nor positive current
        holdings are available.
    """

    proxy_response = await proxy_handler.handle_if_proxy(
        config.settings_finhub_proxy.proxy_mode,
        config.settings_finhub_proxy.url_ai_task_node,
        http_request,
    )
    if proxy_response is not None:
        return proxy_response

    return await _get_build_portfolio_result(req)


async def _run_build_portfolio_task(
    task_id: str,
    req: schemas_construction.BuildPortfolioRequest,
) -> None:
    try:
        result = await _get_build_portfolio_result(req)
    except HTTPException as exc:
        await router_async_task.task_store.fail(
            task_id,
            _TASK_TYPE,
            status_code=exc.status_code,
            message=str(exc.detail),
        )
        return
    except Exception:
        logging.exception("Build portfolio task '%s' failed.", task_id)
        await router_async_task.task_store.fail(
            task_id,
            _TASK_TYPE,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
        return

    await router_async_task.task_store.complete(
        task_id,
        _TASK_TYPE,
        result,
    )


async def _poll_task(
    task_id: str,
    response: Response,
) -> schemas_construction.BuildPortfolioAsyncResponse:
    task_entry = await router_async_task.task_store.load(task_id, _TASK_TYPE)
    task_state = task_entry.state
    task_info = async_task.AsyncTaskInfo(task_id=task_id, state=task_state)
    if task_state == async_task.TASK_STATE_RUNNING:
        response.status_code = status.HTTP_202_ACCEPTED
        return schemas_construction.BuildPortfolioAsyncResponse(
            status=status.HTTP_202_ACCEPTED,
            message="Task is running",
            extra=task_info,
        )
    if task_state == async_task.TASK_STATE_FAILED:
        failure_status = task_entry.failure_http_status
        response.status_code = failure_status
        return schemas_construction.BuildPortfolioAsyncResponse(
            status=failure_status,
            message=task_entry.message or "Task failed",
            extra=task_info,
        )

    result = schemas_construction.BuildPortfolioResponse.model_validate(task_entry.result)
    return schemas_construction.BuildPortfolioAsyncResponse(
        status=result.status,
        message=result.message,
        data=result.data,
        extra=task_info,
    )


@router.post(
    "/start_build_portfolio_async",
    response_model=schemas_construction.BuildPortfolioAsyncResponse,
    response_model_exclude_none=True,
    responses={
        400: {
            "model": BaseResponse,
            "description": "A request body is required to start a task.",
        },
        **_ASYNC_RESPONSES,
    },
    openapi_extra={"requestBody": {"required": True}},
)
async def start_build_portfolio_async(
    background_tasks: BackgroundTasks,
    response: Response,
    http_request: Request,
    req: schemas_construction.BuildPortfolioRequest | None = Body(
        None,
        description="The build portfolio request.",
    ),
) -> schemas_construction.BuildPortfolioAsyncResponse | Response:
    """Start or reuse an asynchronous portfolio-construction task.

    Args:
        req: Required country, investor theme, and optional starting allocation.

    Returns:
        A task identifier and state in ``extra``, or the current outcome of an
        equivalent task. Poll ``/ai/poll_build_portfolio_async`` with the task
        ID to retrieve the constructed portfolio.
    """

    proxy_response = await proxy_handler.handle_if_proxy(
        config.settings_finhub_proxy.proxy_mode,
        config.settings_finhub_proxy.url_ai_task_node,
        http_request,
    )
    if proxy_response is not None:
        return proxy_response

    if req is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request body is required when starting a task",
        )

    task_id, is_new = await router_async_task.task_store.start(_TASK_TYPE, req)
    if not is_new:
        return await _poll_task(task_id, response)

    background_tasks.add_task(_run_build_portfolio_task, task_id, req)
    response.status_code = status.HTTP_202_ACCEPTED
    return schemas_construction.BuildPortfolioAsyncResponse(
        status=status.HTTP_202_ACCEPTED,
        message="Task started",
        extra=async_task.AsyncTaskInfo(task_id=task_id, state=async_task.TASK_STATE_RUNNING),
    )


@router.post(
    "/poll_build_portfolio_async",
    response_model=schemas_construction.BuildPortfolioAsyncResponse,
    response_model_exclude_none=True,
    responses=_ASYNC_RESPONSES,
)
async def poll_build_portfolio_async(
    response: Response,
    http_request: Request,
    task_id: str = Query(description="Task ID returned by the corresponding start endpoint."),
) -> schemas_construction.BuildPortfolioAsyncResponse | Response:
    """Read the current public state of a portfolio-construction task.

    Args:
        task_id: Identifier returned by ``start_build_portfolio_async``;
            surrounding whitespace is ignored.

    Returns:
        Task state in ``extra``, the completed portfolio in ``data``, or a
        failure status and message when construction is unsuccessful.
    """

    proxy_response = await proxy_handler.handle_if_proxy(
        config.settings_finhub_proxy.proxy_mode,
        config.settings_finhub_proxy.url_ai_task_node,
        http_request,
    )
    if proxy_response is not None:
        return proxy_response

    return await _poll_task(task_id.strip(), response)
