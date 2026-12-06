from pydantic import BaseModel


class TemplateOut(BaseModel):
    name: str
    size: int
    description: str | None = None


class TemplateList(BaseModel):
    items: list[TemplateOut]
