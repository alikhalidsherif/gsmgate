from __future__ import annotations


def parse_mobile_devices(output: str) -> dict:
    result: dict = {"found": False, "connected": None, "state": None}
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    if not lines:
        return result

    header_index = -1
    connected_col = -1
    state_col = -1
    for index, line in enumerate(lines):
        lowered = line.lower().lstrip()
        if "connected" in lowered and ("name" in lowered or "device" in lowered):
            header_index = index
            columns = lowered.split()
            for position, column in enumerate(columns):
                if column.startswith("connected"):
                    connected_col = position
                elif column.startswith("state"):
                    state_col = position
            break

    data_lines = lines[header_index + 1 :] if header_index >= 0 else lines
    for line in data_lines:
        if set(line.strip()) <= set("-="):
            continue
        columns = line.split()
        if not columns:
            continue
        result["found"] = True
        if connected_col >= 0 and len(columns) > connected_col:
            token = columns[connected_col].lower()
            if token in ("yes", "no"):
                result["connected"] = token == "yes"
        elif len(columns) >= 5:
            token = columns[-2].lower() if columns[-2].lower() in ("yes", "no") else columns[4].lower()
            if token in ("yes", "no"):
                result["connected"] = token == "yes"
        if state_col >= 0 and len(columns) > state_col:
            result["state"] = columns[state_col].lower()
        elif columns:
            last = columns[-1].lower()
            if last in ("free", "inuse", "busy", "unavailable", "offline"):
                result["state"] = last
        break
    return result
