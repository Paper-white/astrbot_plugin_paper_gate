"""Paper Gate — master controller plugin entry point (skeleton).

Implementation status: initialized skeleton only.
Follow the plans in the local `plans/` folder (not tracked by Git) to implement.
"""

from astrbot.api.star import Context, Star

PLUGIN_NAME = "paper_gate"


class PaperGate(Star):
    """Master gatekeeper Star.

    Subclassing `Star` auto-registers metadata via `__init_subclass__`;
    no deprecated `@register` decorator is needed.
    """

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}

        # TODO(step-2/4/5): initialize engine, module loader and patches.
        # self.engine = ...
        # self.loader = ...
        # Register Web APIs in __init__ via context.register_web_api(...).

    async def initialize(self) -> None:
        """Load persisted rules and modules, then install interception hooks.

        TODO(step-4/5): load rules from storage, load modules/ and install guards.
        """

    async def terminate(self) -> None:
        """Restore all monkey patches and unload attached modules cleanly.

        TODO(step-5/6): uninstall hooks and clear registered module state.
        """
