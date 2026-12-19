# a11y_bridge.py
import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib

INTERACTIVE_ROLES = {
    "push button", "toggle button", "menu item", "check box",
    "radio button", "text", "document text", "entry", "paragraph",
    "link", "page tab", "combo box",
}


def _get_bbox(node) -> tuple[int, int, int, int]:
    try:
        comp = node.get_component_iface()
        if comp:
            rect = comp.get_extents(Atspi.CoordType.SCREEN)
            if rect:
                return (rect.x, rect.y, rect.width, rect.height)
    except Exception:
        pass
    return (0, 0, 0, 0)


def get_active_elements(max_elements=150, target_app=None):
    desktop = Atspi.get_desktop(0)
    elements = []

    def walk(node, depth=0):
        if not node or depth > 30 or len(elements) >= max_elements:
            return
        try:
            role = node.get_role_name()
            if role == "password text":
                return

            state_set = node.get_state_set()
            if not (
                state_set.contains(Atspi.StateType.SHOWING)
                and state_set.contains(Atspi.StateType.VISIBLE)
            ):
                return

            name = (node.get_name() or "").strip()
            is_text = role in {"text", "document text", "entry", "paragraph"}
            if not is_text:
                try:
                    is_text = node.get_editable_text_iface() is not None
                except Exception:
                    is_text = False

            if is_text and not name:
                name = "(text area)"

            if (role in INTERACTIVE_ROLES or is_text) and name:
                bbox = _get_bbox(node)
                if bbox[2] > 0 and bbox[3] > 0 or is_text:
                    elements.append({
                        "id": len(elements) + 1,
                        "role": role,
                        "name": name,
                        "bbox": bbox,
                        "node": node,
                    })

            for i in range(node.get_child_count()):
                walk(node.get_child_at_index(i), depth + 1)
        except Exception:
            return

    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if not app:
            continue
        app_name = (app.get_name() or "").lower()
        for j in range(app.get_child_count()):
            win = app.get_child_at_index(j)
            if not win:
                continue
            is_target = bool(target_app and target_app.lower() in app_name)
            is_active = win.get_state_set().contains(Atspi.StateType.ACTIVE)
            if is_target or (not target_app and is_active):
                print(f"[A11Y] Target app='{app.get_name()}' window='{win.get_name()}'", flush=True)
                walk(win)
                return elements
    return elements


def is_node_alive(node) -> bool:
    try:
        state_set = node.get_state_set()
        return (
            state_set.contains(Atspi.StateType.SHOWING)
            and state_set.contains(Atspi.StateType.VISIBLE)
        )
    except GLib.Error:
        return False


def execute_press(element, mode="dry-run"):
    x, y, w, h = element.get("bbox", (0, 0, 0, 0))
    if mode == "dry-run":
        print(f"[DRY-RUN] Would press #{element['id']} ({element['role']}: '{element['name']}') at ({x + w // 2}, {y + h // 2})")
        return True

    if mode in ("background", "drive"):
        node = element["node"]
        if not is_node_alive(node):
            print(f"[PRE-CHECK FAILED] #{element['id']} '{element['name']}' vanished or is no longer visible. Skipping.")
            return False
        try:
            action = node.get_action_iface()
            if action and action.get_n_actions() > 0:
                print(f"[{mode.upper()}] Invoking #{element['id']} '{element['name']}' via AT-SPI2")
                return action.do_action(0)
            print(f"[{mode.upper()}] Element #{element['id']} does not support direct AT-SPI2 action.")
            return False
        except GLib.Error as err:
            print(f"[STALE NODE] Could not invoke #{element['id']} '{element['name']}': {err.message}")
            return False
    return False

def execute_type(element, text, mode="dry-run"):
    if mode == "dry-run":
        print(f"[DRY-RUN] Would type {text!r} into #{element['id']} ({element['role']}: '{element['name']}')")
        return True

    if mode in ("background", "drive"):
        node = element["node"]
        if not is_node_alive(node):
            print(f"[PRE-CHECK FAILED] #{element['id']} '{element['name']}' vanished or is no longer visible. Skipping.")
            return False
        try:
            editable = node.get_editable_text_iface()
            if editable:
                print(f"[BACKGROUND] Setting text on #{element['id']} '{element['name']}' via AT-SPI2")
                return editable.set_text_contents(text)
            print(f"[BACKGROUND] Element #{element['id']} does not support direct AT-SPI2 text editing.")
            return False
        except GLib.Error as err:
            print(f"[STALE NODE] Could not type into #{element['id']} '{element['name']}': {err.message}")
            return False
    return False


if __name__ == "__main__":
    import time
    print("Switch to any app window (e.g., Files, Calculator, or Firefox) in 3 seconds...")
    time.sleep(3)
    items = get_active_elements()
    for el in items:
        print(f"#{el['id']:02d} [{el['role']}] {el['name']} @ {el['bbox']}")