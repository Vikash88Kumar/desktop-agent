# mcp_server.py
from mcp.server.fastmcp import FastMCP
from a11y_bridge import get_active_elements, execute_press, execute_type
from safety_gate import RISKY_RE

mcp = FastMCP("linux-desktop-agent")


@mcp.tool()
def list_elements(app_name: str = "") -> str:
    """List interactive UI elements in the active or named Linux app window."""
    elements = get_active_elements(150, target_app=app_name or None)
    if not elements:
        return "No accessible elements found."
    return "\n".join(f"#{el['id']:02d} [{el['role']}] {el['name']}" for el in elements)


@mcp.tool()
def press_element(element_id: int, app_name: str = "", mode: str = "background") -> str:
    """Press a UI button by its AT-SPI2 ID (blocks risky actions automatically)."""
    elements = get_active_elements(150, target_app=app_name or None)
    el = next((e for e in elements if e["id"] == element_id), None)
    if not el:
        return f"Element #{element_id} not found."
    if RISKY_RE.search(el["name"]):
        return f"BLOCKED: '{el['name']}' matched a sensitive keyword."
    ok = execute_press(el, mode)
    return f"Pressed #{element_id} '{el['name']}' -> {'ok' if ok else 'failed'}"


@mcp.tool()
def type_element(element_id: int, text: str, app_name: str = "", mode: str = "background") -> str:
    """Set text on an editable UI element via AT-SPI2."""
    elements = get_active_elements(150, target_app=app_name or None)
    el = next((e for e in elements if e["id"] == element_id), None)
    if not el:
        return f"Element #{element_id} not found."
    ok = execute_type(el, text, mode)
    return f"Typed into #{element_id} '{el['name']}' -> {'ok' if ok else 'failed'}"


if __name__ == "__main__":
    mcp.run()