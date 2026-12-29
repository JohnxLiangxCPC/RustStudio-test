"""Match packets left in the joined Linux dispatch queue to saved Lite audio."""

import re


def refresh_report(output):
    """Partition pending positions by the first native decision on either input."""
    result = {}
    outcomes = {}
    restarts = {}
    deferred = {}
    pattern = re.compile(
        r"(system|microphone) refresh outcome: (exchanged|busy|no_needed_packets|"
        r"(?:system|microphone)_(?:marked|timestamp|limit)) (\d+) attempts, (\d+) pending frames")
    for line in output.splitlines():
        if line.startswith(("system deferred restart", "microphone deferred restart")):
            match = re.fullmatch(
                r"(system|microphone) deferred restart: (\d+) attempts, (\d+) pending frames", line)
            if not match or match[1] in deferred:
                raise ValueError("invalid deferred restart")
            attempts, pending = int(match[2]), int(match[3])
            if not 0 < attempts <= pending <= attempts * 1920:
                raise ValueError("impossible deferred restart")
            deferred[match[1]] = dict(attempts=attempts, pending=pending)
            continue
        if line.startswith(("system sized EMPTY restart", "microphone sized EMPTY restart",
                            "system forward restart", "microphone forward restart")):
            match = re.fullmatch(
                r"(system|microphone) (sized EMPTY|forward) restart: (\d+) extensions, "
                r"(\d+) of (\d+) pending frames covered", line)
            if not match:
                raise ValueError("invalid sized EMPTY or forward restart")
            rows = restarts.setdefault(match[1], {})
            kind = "sized_empty" if match[2] == "sized EMPTY" else "forward"
            extended, covered, pending = map(int, match.groups()[2:])
            if kind in rows or not 0 < extended <= covered <= pending <= extended * 1920:
                raise ValueError(f"impossible {match[2]} restart")
            rows[kind] = dict(extended=extended, covered=covered, pending=pending)
            continue
        if line.startswith(("system refresh outcome", "microphone refresh outcome")):
            if not (match := pattern.fullmatch(line)):
                raise ValueError("invalid refresh outcome")
            rows = outcomes.setdefault(match[1], {})
            attempts, pending = int(match[3]), int(match[4])
            if match[2] in rows or not 0 < attempts <= pending <= attempts * 1920:
                raise ValueError("invalid refresh outcome counts")
            rows[match[2]] = dict(attempts=attempts, pending=pending)
            continue
        if not line.startswith(("system pre-mix refresh", "microphone pre-mix refresh")):
            continue
        match = re.fullmatch(
            r"(system|microphone) pre-mix refresh: (\d+) attempts, (\d+) extensions, (\d+) of (\d+) pending frames covered",
            line)
        if not match or match[1] in result:
            raise ValueError("invalid pre-mix refresh trace")
        attempts, extended, covered, pending = map(int, match.groups()[1:])
        # At most four new 480-frame reads per 30 or 60 fps interval.
        if (not attempts or extended > attempts or not attempts <= pending <= attempts * 1920
                or covered > min(extended * 1920, pending - (attempts - extended))):
            raise ValueError("impossible pre-mix refresh totals")
        result[match[1]] = dict(attempts=attempts, extended=extended, covered=covered, pending=pending)
    # Older traces have totals only. Never infer an exchange from a zero
    # extension or count a deferred lookahead position as lost audio.
    if outcomes and outcomes.keys() != result.keys():
        raise ValueError("incomplete refresh outcomes")
    for name, rows in outcomes.items():
        total = result[name]
        if any(sum(row[key] for row in rows.values()) != total[key] for key in ("attempts", "pending")):
            raise ValueError("refresh outcomes disagree with totals")
        exchange = rows.get("exchanged", dict(attempts=0, pending=0))
        unchanged = exchange["attempts"] - total["extended"]
        if unchanged < 0 or total["covered"] > exchange["pending"] - unchanged:
            raise ValueError("refresh coverage exceeds exchanged positions")
    for name, held in deferred.items():
        peer = "microphone" if name == "system" else "system"
        forward = restarts.get(peer, {}).get("forward")
        if (not forward or held["attempts"] > forward["extended"]
                or "exchanged" not in outcomes.get(name, {})):
            raise ValueError("deferred restart without matching peer exchange")
        result[name]["deferred"] = held
    for name in restarts.keys() | deferred.keys():
        kinds = restarts.get(name, {})
        restart = {key: sum(row[key] for row in kinds.values()) for key in ("extended", "covered", "pending")}
        # Every such restart contributes real PCM to one exchanged read.
        # Remaining extensions can be late and cover zero pending positions.
        if name not in outcomes or "exchanged" not in outcomes[name]:
            raise ValueError("sized EMPTY or forward restart without exchange")
        total = result[name]
        exchange = outcomes[name]["exchanged"]
        extended = total["extended"] - restart["extended"]
        covered = total["covered"] - restart["covered"]
        held = deferred.get(name, dict(attempts=0, pending=0))
        pending = exchange["pending"] - restart["pending"] - held["pending"]
        attempts = exchange["attempts"] - restart["extended"] - held["attempts"]
        if (not 0 <= extended <= attempts or not attempts <= pending <= attempts * 1920
                or not 0 <= covered <= min(extended * 1920, pending - (attempts - extended))):
            raise ValueError("sized EMPTY or forward restart exceeds exchange")
        total.update(kinds)
    return result, outcomes


def probe_coverage(row, outcomes, mixed, missing, resyncs, counts):
    """Bound each exchange to one 480-frame probe read and each restart to a clock reset."""
    if (row["attempts"] * 480 > mixed or row["covered"] > 480 * row["extended"]
            or row["pending"] - row["covered"] > missing
            or any(r["pending"] > 480 * r["attempts"] for r in outcomes.values())):
        raise ValueError("probe refresh disagrees with mixer reads")
    count = covered = pending = 0
    for kind, cause in (("sized_empty", "marked"), ("forward", "forward")):
        if restart := row.get(kind):
            if (restart["extended"] > counts.get(cause, resyncs)
                    or restart["pending"] > 480 * restart["extended"]):
                raise ValueError("sized EMPTY or forward restart disagrees with clock resets or read length")
            count += restart["extended"]
            covered += restart["covered"]
            pending += restart["pending"]
    if count or "deferred" in row:
        exchange = outcomes["exchanged"]
        held = row.get("deferred", dict(attempts=0, pending=0))
        remaining = exchange["attempts"] - count - held["attempts"]
        if (count > resyncs or held["pending"] > 480 * held["attempts"]
                or exchange["pending"] - pending - held["pending"] > 480 * remaining
                or row["covered"] - covered > 480 * (row["extended"] - count)):
            raise ValueError("sized EMPTY or forward restart disagrees with probe")
