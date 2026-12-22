# Hollow Hill Run Log

Date: 2026-12-21
Run type: Strict-agency end-to-end scenario validation
Scenario: hollow-hill

## Purpose
Validate Sprint 1 P0 behavior updates end-to-end and confirm the NPC can complete Hollow Hill without objective leakage before reading the visitor ledger.

## Service startup
- NPCWORLD started: http://127.0.0.1:8110
- NPCAGENT started: http://127.0.0.1:8120
- NPCSUPERVISOR started: http://127.0.0.1:8130

## Pre-run validation summary
- NPCWORLD targeted tests passed (6/6).
- NPCSUPERVISOR targeted tests passed (12/12 and 13/13 in prior targeted pass).
- NPCAGENT targeted tests passed (28/28 and 23/23 in prior targeted pass).

## End-to-end progress checkpoints
Checkpoint snapshots emitted every 5 steps during the live run:

- step_count=5, last_code=MOVED, stopped=false, stop_reason=null, complete=false
- step_count=10, last_code=MOVED, stopped=false, stop_reason=null, complete=false
- step_count=15, last_code=INSPECTED_ITEM, stopped=false, stop_reason=null, complete=false
- step_count=20, last_code=INSPECTED_ITEM, stopped=false, stop_reason=null, complete=false
- step_count=25, last_code=INSPECTED_ITEM, stopped=false, stop_reason=null, complete=false
- step_count=30, last_code=INSPECTED_ITEM, stopped=false, stop_reason=null, complete=false
- step_count=35, last_code=MOVED, stopped=false, stop_reason=null, complete=false
- step_count=40, last_code=TOOK, stopped=false, stop_reason=null, complete=false
- step_count=45, last_code=MOVED, stopped=false, stop_reason=null, complete=false
- step_count=50, last_code=MOVED, stopped=false, stop_reason=null, complete=false
- step_count=55, last_code=null, stopped=false, stop_reason=clarification_required, complete=false
- step_count=60, last_code=OBSERVED, stopped=false, stop_reason=null, complete=false
- step_count=65, last_code=null, stopped=false, stop_reason=clarification_required, complete=false
- step_count=70, last_code=null, stopped=false, stop_reason=clarification_required, complete=false
- step_count=75, last_code=CHALLENGE_COMPLETED, stopped=false, stop_reason=null, complete=false
- step_count=80, last_code=INSPECTED_ITEM, stopped=false, stop_reason=null, complete=false
- step_count=85, last_code=DROPPED, stopped=false, stop_reason=null, complete=false, pending=moss_seal,copper_bell
- step_count=87, last_code=DROPPED, stopped=true, stop_reason=objective_complete, complete=true

## Final run summary
- episode_id: episode-0001
- turn: 87
- step_count: 87
- stopped: true
- stop_reason: objective_complete
- world_complete: true
- pending: []
- last_world_code: DROPPED
- final_supervisor_reply: null

## Notable runtime events
- Intermittent WinError 10053 connection-aborted traces occurred in NPCAGENT response writes during long execution.
- Despite these socket abort traces, the scenario progressed and completed successfully.

## Post-run state
- Validation harness terminated services after completion.
- Ports 8110, 8120, and 8130 were not left listening after the run.
