# Recurring review findings

## Herdr placement (#45)

- Before handing off or closing a new pane, reject pane, tab and terminal IDs seen in **any** pre-create snapshot. A stale second listing can omit an existing tab. Check current ownership against the latest listing.
- Check conflicting focus flags on both workspace and tab creation. A nonfocused workspace and root pane do not override a focused tab in the reply.

Regression cases: `skills/herdr-delegate/tests/test_hdlib_isolation.py` (`test_stale_second_pane_list_cannot_replay_existing_tab`, `test_fresh_tab_focus_flag_conflict_aborts_with_verified_cleanup`).
