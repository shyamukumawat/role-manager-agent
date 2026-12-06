"""GET /setup/templates[/{name}]: the CloudFormation templates for AWS setup."""

from fastapi import APIRouter, Depends, Response

from src.auth.deps import CurrentUser, require
from src.common import capabilities as caps
from src.setup import service
from src.setup.schemas import TemplateList

router = APIRouter(prefix="/setup", tags=["setup"])


@router.get("/templates", response_model=TemplateList)
def list_templates(_: CurrentUser = Depends(require(caps.INVENTORY_READ))) -> TemplateList:
    return TemplateList(items=service.list_templates())


# `:path` so names containing "/" (e.g. "../x") reach the service and get template_not_found.
@router.get("/templates/{name:path}", response_class=Response,
            responses={200: {"content": {"application/yaml": {}}}})
def get_template(name: str, _: CurrentUser = Depends(require(caps.INVENTORY_READ))) -> Response:
    return Response(content=service.read_template(name), media_type="application/yaml")
