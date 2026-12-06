# rolemgr

An open-source, **governed access-management agent** for cloud platforms (AWS first).

- Ask questions like *"what can Alice do?"* across an AWS Organization
- Create and remove users, and grant or revoke access, **with human approval and a tamper-evident audit log**
- Permission levels for the operators themselves (viewer / admin / super_admin)
- Pluggable LLMs (Claude, GPT, DeepSeek, Gemini). The LLM is only the interface; code holds the authority.
- Scope is **access management only**: rolemgr never does day-to-day operations (S3, EC2, deploys).

> Status: **Phase 1** (foundation: login, users, AWS connections, account discovery, IAM snapshot).
> The agent/chat arrives in Phase 2, and plans/grants in Phase 3.

## Repo layout
```
backend/   FastAPI API + background worker (src/ is the package)
cli/       `rolemgr` command-line client
frontend/  placeholder (web app later)
infra/     Docker + AWS CloudFormation templates
docs/      API contract, setup guides
```

## Development
```bash
uv sync --all-packages
uv run pytest
uv run ruff check .
```

See `CONVENTIONS.md` for how the code is organized, and `docs/api/phase1.md` for the API contract.
