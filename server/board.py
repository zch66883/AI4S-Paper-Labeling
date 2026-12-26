"""Small, read-only projection for the block dashboard."""

from collections import Counter


def dashboard_rows(rows):
    """Each live block occupies one Agent slot on its owning device."""
    workspaces = []
    for row in rows:
        devices = Counter()
        blocks = []
        for block in row["blocks"] or ():
            state = block["state"]
            if state == "running":
                # Reflect timeouts without sweeping or renewing any database locks.
                if (block.get("until") or 0) <= row["server_time"]:
                    state = "error" if (block.get("failures") or 0) >= 1 else "pending"
                elif block.get("device"):
                    devices[block["device"]] += 1
            blocks.append({"batch": block["batch"], "state": state})
        workspaces.append({
            "name": row["name"],
            "blocks": blocks,
            "devices": [{"device": device, "agents": devices[device]} for device in sorted(devices)],
        })
    return workspaces
