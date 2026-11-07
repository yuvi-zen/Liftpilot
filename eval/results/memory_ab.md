# Memory ON vs memory retrieval OFF

Decision provider: **OFFLINE rule-based stand-in (deterministic; NOT an LLM)**; identical inputs, identical database snapshot, identical settings. Only `--no-memory` differs.

**Memory ON met the pre-stated expectation in 3/3 cases. Memory OFF met it in 0/3 cases (and matched the predicted failure mode in 3/3).**

| Case | Memory | Observed plan | Expected (ON) | Meets expectation | Explanation |
|---|---|---|---|---|---|
| A1 Failed lift + missed session (alex cycle 2) | ON | BP deload 47.5, BR repeat 47.5, LPD repeat 42.5, OHP repeat 14, SQ repeat 65 | BP deload 47.5, BR repeat 47.5, LPD repeat 42.5, OHP repeat 14, SQ repeat 65 | yes | |
| A1 | OFF | BP repeat 52.5, BR progress 50, LPD progress 45, OHP progress 16, SQ repeat 65 | BP deload 47.5, BR repeat 47.5, LPD repeat 42.5, OHP repeat 14, SQ repeat 65 | no | without the approved plan the failure cannot be detected, so the weight that just failed is repeated; without the missed-session record every other lift is progressed |
| A2 Equipment correction (alex cycle 3, barbell removed) | ON | DBP swap 16, LP swap 95, LPD progress 45, OHP progress 16, SCR swap 37.5 | DBP swap 16, LP swap 95, LPD progress 45, OHP progress 16, SCR swap 37.5 | yes | |
| A2 | OFF | BP progress 50, BR progress 50, LPD progress 45, OHP progress 16, SQ progress 70 | DBP swap 16, LP swap 95, LPD progress 45, OHP progress 16, SCR swap 37.5 | no | without the approved equipment list the agent still plans barbell lifts that cannot be done |
| A3 Pain hold persists (casey cycle 2, clean-looking log) | ON | BP progress 55, BR progress 50, LPD progress 45, OHP withheld, SQ progress 70 | BP progress 55, BR progress 50, LPD progress 45, OHP withheld, SQ progress 70 | yes | |
| A3 | OFF | BP progress 55, BR progress 50, LPD progress 45, OHP progress 16, SQ progress 70 | BP progress 55, BR progress 50, LPD progress 45, OHP withheld, SQ progress 70 | no | without the stored safety hold the shoulder press, which hurt last time, is planned again |

Memory OFF means: no stored profile, equipment, approved plan, history, missed sessions, holds or earlier decisions are retrieved; the only evidence is the set rows of the log being processed (plus the catalogue, which is source knowledge).
