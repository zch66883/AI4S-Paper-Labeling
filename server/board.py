"""Small, read-only projection for the block dashboard."""

from collections import Counter


def effective_state(block, now):
    """Lost leases go back to the queue without adding a labeling failure."""
    if block["state"] == "running" and (block.get("until") or 0) <= now:
        return "error" if (block.get("failures") or 0) >= 2 else "pending"
    return block["state"]


def dashboard_rows(rows):
    """Each live block occupies one Agent slot on its owning device."""
    workspaces = []
    for row in rows:
        devices = Counter()
        blocks = []
        for block in row["blocks"] or ():
            state = effective_state(block, row["server_time"])
            if state == "running" and block.get("device"):
                devices[block["device"]] += 1
            blocks.append({"batch": block["batch"], "state": state})
        workspaces.append({
            "name": row["name"],
            "blocks": blocks,
            "devices": [{"device": device, "agents": devices[device]} for device in sorted(devices)],
        })
    return workspaces
