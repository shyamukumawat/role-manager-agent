# rolemgr

An open-source, **governed access-management agent** for cloud platforms (AWS first).

- Ask questions like *"what can Alice do?"* across an AWS Organization
- Create and remove users, and grant or revoke access, **with human approval and a tamper-evident audit log**
- Permission levels for the operators themselves (viewer / admin / super_admin)
- Pluggable LLMs (Claude, GPT, DeepSeek, Gemini). The LLM is only the interface; code holds the authority.
- Scope is **access management only**: rolemgr never does day-to-day operations (S3, EC2, deploys).

> Status: **Phase 2**: foundation (login, users, AWS connections, account discovery, IAM snapshot)
> plus a read-only chat agent (`rolemgr chat`) with guided AWS setup. Approval-gated changes
> (plans/grants) arrive in Phase 3.

## Chat
```
$ rolemgr chat
you: what can bob do in prod?
  thinking: looking up bob's policies and groups...
  🔎 Looking up bob's access…   ✓ 3 policies, 1 group
🤖 Bob can ...
```
The LLM only sees typed, read-only tools. AWS secrets are typed into a hidden prompt and go
straight to the API, never to the model. Claude (Opus 5.5) ships first; other providers plug in
behind the same interface.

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

See `CONVENTIONS.md` for how the code is organized, and `docs/api/phase1.md` / `phase2.md` for the API contract.
