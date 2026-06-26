from __future__ import annotations

from knuth.core.types import RunStatus
from rich.console import Console
from textual.app import App, ComposeResult
from textual.widgets import Footer, Header, Input, RichLog, Static

from knuth_cli.async_workbench.controller import AsyncCLIWorkbenchController


class AsyncCLIWorkbench(App[None]):
    CSS = """
    Screen {
        layout: vertical;
    }

    #chat-stream {
        height: 1fr;
        border: solid $accent;
        padding: 0 1;
    }

    #input-bar {
        height: 3;
    }

    #status-bar {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    """

    BINDINGS = [
        ("ctrl+c", "interrupt", "Interrupt"),
        ("ctrl+q", "quit", "Quit"),
    ]

    def __init__(self, controller: AsyncCLIWorkbenchController) -> None:
        super().__init__()
        self.controller = controller
        self.controller.set_callbacks(
            on_feedback=self._append_chat,
            on_status=self._set_status,
        )

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield RichLog(id="chat-stream", wrap=True, markup=False, highlight=False)
        yield Input(placeholder="Message Knuth", id="input-bar")
        yield Static("idle", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#input-bar", Input).focus()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "input-bar":
            return
        text = event.value
        event.input.value = ""
        self.run_worker(self._submit(text), exclusive=False)

    async def _submit(self, text: str) -> None:
        try:
            await self.controller.submit_text(text)
        except Exception as exc:
            await self.controller.handle_error(exc)
        if self.controller.exit_requested:
            self.exit()

    async def action_interrupt(self) -> None:
        input_bar = self.query_one("#input-bar", Input)
        if input_bar.value:
            input_bar.value = ""
            return
        await self.controller.interrupt()

    async def action_quit(self) -> None:
        await self.controller.submit_text("/quit")
        if self.controller.exit_requested:
            self.exit()

    async def _append_chat(self, text: str) -> None:
        self.query_one("#chat-stream", RichLog).write(text)

    async def _set_status(self, text: str) -> None:
        self.query_one("#status-bar", Static).update(text)


async def run_async_workbench(
    runtime,
    console: Console,
    *,
    current_run_id: str | None = None,
    current_status: RunStatus | None = None,
) -> int:
    controller = AsyncCLIWorkbenchController(runtime)
    await controller.attach_run(current_run_id, current_status)
    app = AsyncCLIWorkbench(controller)
    await app.run_async()
    return 0
