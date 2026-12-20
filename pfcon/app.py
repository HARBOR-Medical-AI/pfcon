import logging
import os
import sys
import traceback
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from typing import Any, override

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from starlette.exceptions import HTTPException

from .__version__ import __version__
from .base_resources import JSON, IndentedJSON, answer, compute_error
from .compute.abstractmgr import ManagerException
from .compute.managers import SharedManager, get_compute_mgr
from .config import Config, DevConfig, ProdConfig
from pfcon.resources import (
    HealthCheck,
    Auth,
    PluginJobList,
    PluginJob,
    PluginJobFile,
    CopyJobList,
    CopyJob,
    UploadJobList,
    UploadJob,
    DeleteJobList,
    DeleteJob,
)


logger = logging.getLogger(__name__)

#: where a request carries its token, for the API's description: TokenRoute checks it
bearer_token = HTTPBearer(auto_error=False, description="A token of /auth-token/")

#: the most that pfcon reads of a request without a token: its credentials are small
CREDENTIALS_SIZE = 64 * 1024


class TokenRoute(APIRoute):
    """A route that takes a token, and checks it before it reads the request's body.

    FastAPI reads a body before it runs a route's dependencies. A client without a
    token could then make pfcon read a body of any size, since pfcon limits no form.
    """

    @override
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def checked(request: Request) -> Response:
            Auth.check_token(request, request.app.state.config)
            return await handler(request)

        return checked


async def http_error(request: Request, error: Exception) -> JSON:
    """Answer an HTTP error as a JSON object with its message."""
    if not isinstance(error, HTTPException):
        raise error
    if error.status_code >= 500:
        logger.error(f"{request.method} {request.url.path} failed: {error.detail}")
    content = {"message": error.detail}
    return answer(request, content, error.status_code, error.headers)


async def invalid_request(request: Request, error: Exception) -> JSON:
    """Answer a 400 that says, field by field, what a request lacks or has wrong."""
    if not isinstance(error, RequestValidationError):
        raise error
    messages = {}
    for problem in error.errors():
        place = [name for name in problem["loc"] if isinstance(name, str)]
        if problem["type"] == "missing":
            message = "Missing required parameter in the request"
        else:
            message = str(problem["msg"]).removeprefix("Value error, ")
        messages[place[-1]] = message
    return answer(request, {"message": messages}, 400)


async def server_error(request: Request, error: Exception) -> Response:
    """Log an error that pfcon did not expect, and answer a 500 that tells nothing."""
    # No server logs it. gunicorn takes an error that follows an answer for a client
    # that left, and a2wsgi never reads it.
    logger.error(f"{request.method} {request.url.path} failed", exc_info=error)
    if request.app.state.config.get("DEBUG"):  # development shows the traceback
        return PlainTextResponse("".join(traceback.format_exception(error)), 500)
    return answer(request, {"message": "Internal Server Error"}, 500)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Close the connections of the worker's compute manager when the worker stops."""
    # The manager is not made here: a2wsgi runs no lifespan. And gunicorn stops the
    # whole server when a lifespan fails to start.
    yield
    app.state.compute.close()


def create_app(config_dict: Mapping[str, Any] | None = None) -> FastAPI:
    app_mode = os.environ.get("APPLICATION_MODE", default="production")
    config_obj: Config
    if app_mode == "production":
        config_obj = ProdConfig()
    else:
        config_obj = DevConfig()

    # the settings in upper case, of the instance and of its class
    names = [name for name in dir(config_obj) if name.isupper()]
    settings = {name: getattr(config_obj, name) for name in names}
    settings.update(config_dict or {})

    debug = bool(settings.get("DEBUG"))
    json_class = IndentedJSON if debug else JSON
    app = FastAPI(
        title="pfcon",
        version=__version__,
        lifespan=lifespan,
        default_response_class=json_class,
        # A copy job can name thousands of folders, and one argument can list as many
        # paths. FastAPI's own limits would refuse such forms, so pfcon lifts both.
        form_limits={"max_fields": sys.maxsize, "max_part_size": sys.maxsize},
        # the pages that describe the API, which development mode alone has
        docs_url="/docs" if debug else None,
        redoc_url=None,
        openapi_url="/openapi.json" if debug else None,
    )
    app.state.config = settings
    app.state.json = json_class
    # the settings are read when a request first needs the manager, after a test's
    # changes
    app.state.compute = SharedManager(
        lambda: get_compute_mgr(settings["CONTAINER_ENV"], settings)
    )

    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(ManagerException, compute_error)
    app.add_exception_handler(Exception, server_error)

    # url mappings
    api = APIRouter(prefix="/api/v1", max_body_size=CREDENTIALS_SIZE)
    HealthCheck.add_to(api, "/health/", "api.healthcheck")
    Auth.add_to(api, "/auth-token/", "api.auth")

    # Client-managed job routes, which take a token
    jobs = APIRouter(
        prefix="/api/v1", route_class=TokenRoute, dependencies=[Depends(bearer_token)]
    )
    PluginJobList.add_to(jobs, "/pluginjobs/", "api.pluginjoblist")
    PluginJob.add_to(jobs, "/pluginjobs/{job_id}/", "api.pluginjob")
    PluginJobFile.add_to(jobs, "/pluginjobs/{job_id}/file/", "api.pluginjobfile")
    CopyJobList.add_to(jobs, "/copyjobs/", "api.copyjoblist")
    CopyJob.add_to(jobs, "/copyjobs/{job_id}/", "api.copyjob")
    UploadJobList.add_to(jobs, "/uploadjobs/", "api.uploadjoblist")
    UploadJob.add_to(jobs, "/uploadjobs/{job_id}/", "api.uploadjob")
    DeleteJobList.add_to(jobs, "/deletejobs/", "api.deletejoblist")
    DeleteJob.add_to(jobs, "/deletejobs/{job_id}/", "api.deletejob")

    app.include_router(api)
    app.include_router(jobs)
    return app
