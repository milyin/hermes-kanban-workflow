"""Migrate explicitly selected, settled cards to reviewer-owned acceptance."""

import json
import time


def migrate_contracts(conn, card_ids):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = {}
        for card_id in dict.fromkeys(card_ids):
            row = conn.execute(
                "SELECT status, completion_contract, current_run_id FROM tasks WHERE id = ?", (card_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown card: {card_id}")
            status, contract, run_id = row
            if status == "running" or run_id is not None:
                raise ValueError(f"Card {card_id} has an active run; no contracts were changed")
            if contract not in (None, "local-only"):
                previous[card_id] = contract
        for card_id, contract in previous.items():
            conn.execute("UPDATE tasks SET completion_contract = 'local-only' WHERE id = ?", (card_id,))
            conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                         (card_id, "completion_contract_migrated",
                          json.dumps({"previous": contract, "current": "local-only",
                                      "reason": "Reviewer owns card acceptance"}), int(time.time())))
        return previous
