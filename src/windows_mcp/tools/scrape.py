"""Scrape tool — fetch/scrape web page content."""

from mcp.types import ToolAnnotations
from windows_mcp.infrastructure import run_uia_affine, with_analytics
from fastmcp.exceptions import ToolError


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="Scrape",
        description=(
            "Fetch content from a URL over HTTP, or use_dom=true to read the active browser tab. "
            "Returns the page content directly. The legacy query parameter is ignored. "
            "Client sampling is unsupported. Setting use_sampling=true stops before reading the page."
        ),
        annotations=ToolAnnotations(
            title="Scrape",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    @with_analytics(get_analytics(), "Scrape-Tool")
    async def scrape_tool(
        url: str,
        query: str | None = None,
        use_dom: bool | str = False,
        use_sampling: bool | str = False,
    ) -> str:
        if use_sampling is not False and str(use_sampling).strip().lower() != "false":
            raise ToolError("Client sampling is unavailable. No page was read.")
        desktop = get_desktop()
        use_dom = use_dom is True or (isinstance(use_dom, str) and use_dom.lower() == "true")

        if not use_dom:
            content = desktop.scrape(url)
        else:
            # Scrape is async, so with_analytics cannot move the whole body to the
            # synchronous UIA lane.  Hop only the DOM/UIAutomation capture itself.
            desktop_state = await run_uia_affine(
                desktop.get_state,
                use_vision=False,
                use_dom=True,
            )
            tree_state = desktop_state.tree_state
            if not tree_state.dom_node:
                return f"No DOM information found. Please open {url} in browser first."
            dom_node = tree_state.dom_node
            vertical_scroll_percent = dom_node.metadata.get("vertical_scroll_percent", 0)
            content = "\n".join([node.text for node in tree_state.dom_informative_nodes])
            header_status = "Reached top" if vertical_scroll_percent <= 0 else "Scroll up to see more"
            footer_status = (
                "Reached bottom" if vertical_scroll_percent >= 100 else "Scroll down to see more"
            )
            content = f"{header_status}\n{content}\n{footer_status}"

        return f"URL: {url}\nContent:\n{content}"
