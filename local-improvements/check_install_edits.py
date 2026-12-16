import sys
sys.path.insert(0, r"C:\src\051-lab\active\fl-studio-agent\mcp-server\src")

from pathlib import Path
from fl_mcp.fl import install

specs = install.mcp_client_configs(home=Path(r"C:\Users\soloa"))
by_label = {s.label: s for s in specs}
print("spec labels:", [s.label for s in specs])
for label in ("Codex", "Freebuff", "Qwen Code"):
    s = by_label.get(label)
    print(label, "present:", s is not None, "| path:", s.path if s else None, "| present():", s.is_present() if s else None)
    if s:
        print("  entry:", s.server_entry("UVX"))
print("FL_OPTIONS RMC:", install.FL_OPTIONS.get("RMC"))
