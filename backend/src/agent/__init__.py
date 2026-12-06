"""The rolemgr chat agent (Phase 2: read-only + guided setup).

chat-api imports only from here and from src.agent.interface:

    from src.agent import build_user_message, llm_configured, run_turn, tools_for
"""

from src.agent.llm import llm_configured
from src.agent.loop import build_user_message, run_turn
from src.agent.tools import tools_for

__all__ = ["build_user_message", "llm_configured", "run_turn", "tools_for"]
