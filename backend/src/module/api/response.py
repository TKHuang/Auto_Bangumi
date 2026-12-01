from fastapi.responses import JSONResponse

from module.domain.value_objects import ResponseModel
from module.services.mikan_errors import ServiceError


def u_response(response_model: ResponseModel):
    content = {
        "msg_en": response_model.msg_en,
        "msg_zh": response_model.msg_zh,
    }
    if response_model.error_type is not None:
        content["error_type"] = response_model.error_type
    if response_model.data is not None:
        content["data"] = response_model.data
    return JSONResponse(status_code=response_model.status_code, content=content)


def error_response(error: ServiceError) -> JSONResponse:
    """``{status: false, error_code, msg_en, msg_zh, ...data}`` with its status."""
    return JSONResponse(status_code=error.status_code, content=error.body())
