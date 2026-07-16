from knuth.core.invocations import ToolInvocation
from knuth.core.tools import ToolResult
from knuth_cli.tools.files import EditFileTool
from knuth_cli.tools.search import GlobTool, GrepTool
from knuth_toold.base import Tool, ToolManifest, ToolRuntimeContext
from knuth_toold.builtins import PythonTool, ReadFileTool, ShellTool, WriteFileTool


class CliToolProvider:
    name = "knuth-cli"
    _BINDING_REVISION = "knuth-cli-tools:v1"

    def __init__(self) -> None:
        tools = (
            EditFileTool(),
            GlobTool(),
            GrepTool(),
        )
        self._tools: dict[str, Tool] = {tool.manifest.name: tool for tool in tools}

    async def list_tools(self) -> list[ToolManifest]:
        return [tool.manifest for tool in self._tools.values()]

    def binding_revision(self, _run_id: str, _tool_name: str) -> str:
        return self._BINDING_REVISION

    async def call_tool(
        self,
        invocation: ToolInvocation,
        ctx: ToolRuntimeContext,
    ) -> ToolResult:
        return await self._tools[invocation.tool_name].invoke(invocation, ctx)


def create_cli_tool_provider() -> CliToolProvider:
    return CliToolProvider()


__all__ = [
    "CliToolProvider",
    "EditFileTool",
    "GlobTool",
    "GrepTool",
    "ReadFileTool",
    "ShellTool",
    "WriteFileTool",
    "create_cli_tool_provider",
]
